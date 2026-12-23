"""In-memory, deterministic result admission for one workflow.

MCP transport and tool execution are deliberately outside this module.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from math import isfinite
from threading import Lock
from types import MappingProxyType
from typing import Callable, Mapping, TypeAlias

Scalar: TypeAlias = str | int | float | bool | None
Values: TypeAlias = Mapping[str, Scalar]
Validator: TypeAlias = Callable[[Values, Values], bool]


def _snapshot(values: Values) -> Values:
    """Copy a flat record whose values are immutable JSON scalars."""
    copied: dict[str, Scalar] = {}
    for key, value in values.items():
        if not isinstance(key, str):
            raise TypeError("record keys must be strings")
        if type(value) not in (str, int, float, bool, type(None)):
            raise TypeError(f"{key}: expected an immutable JSON scalar")
        if isinstance(value, float) and not isfinite(value):
            raise ValueError(f"{key}: non-finite values are not supported")
        copied[key] = value
    return MappingProxyType(copied)


class Policy(str, Enum):
    ACCEPT_ALL = "Accept all"
    PLAN_VERSION = "Plan version"
    DEPENDENCY_CHECK = "Dependency check"


class Reason(str, Enum):
    ACCEPTED = "accepted"
    PLAN_CHANGED = "plan_changed"
    NOT_WANTED = "not_wanted"
    DEPENDENCY_CHANGED = "dependency_changed"
    SUPERSEDED = "superseded_attempt"
    CONSTRAINT_VIOLATION = "constraint_violation"
    VALIDATION_ERROR = "validation_error"
    TOOL_ERROR = "tool_error"
    UNKNOWN_TASK = "unknown_task"
    DUPLICATE_COMPLETION = "duplicate_completion"


@dataclass(frozen=True)
class Decision:
    reason: Reason
    detail: str = ""

    @property
    def accepted(self) -> bool:
        return self.reason is Reason.ACCEPTED


@dataclass(frozen=True)
class Operation:
    """Declare dependencies and a pure, local result validator.

    The validator receives the result and the current *declared* dependency
    values. It must be quick, deterministic and non-reentrant.
    """

    dependencies: tuple[str, ...]
    validate: Validator

    def __post_init__(self) -> None:
        object.__setattr__(self, "dependencies", tuple(self.dependencies))
        if len(set(self.dependencies)) != len(self.dependencies):
            raise ValueError("duplicate operation dependencies")


@dataclass(frozen=True)
class Dependency:
    key: str
    version: int
    value: Scalar


@dataclass(frozen=True)
class TaskRecord:
    """Immutable dispatch snapshot; relevance lives in Workflow."""

    workflow_id: str
    dispatch_id: int
    operation: str
    attempt: int
    plan_version: int
    dependencies: tuple[Dependency, ...]

    @property
    def inputs(self) -> Values:
        """Captured dependency values, suitable for constructing tool inputs."""
        return MappingProxyType({dep.key: dep.value for dep in self.dependencies})


@dataclass(frozen=True)
class ToolResult:
    """Normalized synthetic tool response, not an MCP protocol object."""

    data: Values
    is_error: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "data", _snapshot(self.data))


@dataclass(frozen=True)
class Commit:
    """An immutable record of an admission at a specific revision."""

    task: TaskRecord
    result: ToolResult
    plan_version: int


class Workflow:
    """Atomically capture dispatch state, mutate it, and admit completions.

    One instance represents one workflow inside one process. Every shared
    mutation and every admission/commit uses the same lock.
    """

    def __init__(
        self, workflow_id: str, initial: Values,
        operations: Mapping[str, Operation], policy: Policy,
    ) -> None:
        if not workflow_id:
            raise ValueError("workflow_id must not be empty")
        self._workflow_id = workflow_id
        self._policy = Policy(policy)
        self._values = dict(_snapshot(initial))
        self._operations = dict(operations)
        for name, operation in self._operations.items():
            missing = set(operation.dependencies) - self._values.keys()
            if missing:
                raise ValueError(f"{name}: unknown dependencies {sorted(missing)}")
        self._versions = dict.fromkeys(self._values, 1)
        self._plan_version = 1
        self._latest_attempt: dict[str, int] = {}
        self._records: dict[int, TaskRecord] = {}
        self._wanted: set[int] = set()
        self._completed: set[int] = set()
        self._handles: dict[tuple[str, str], int] = {}
        self._bound: set[int] = set()
        self._commits: dict[str, Commit] = {}
        self._lock = Lock()

    @property
    def plan_version(self) -> int:
        with self._lock:
            return self._plan_version

    def dispatch(self, operation: str) -> TaskRecord:
        """Capture versions AND values, assigning a new attempt atomically."""
        with self._lock:
            spec = self._operations[operation]
            attempt = self._latest_attempt.get(operation, 0) + 1
            record = TaskRecord(
                self._workflow_id, len(self._records) + 1, operation, attempt,
                self._plan_version,
                tuple(
                    Dependency(key, self._versions[key], self._values[key])
                    for key in spec.dependencies
                ),
            )
            self._latest_attempt[operation] = attempt
            self._records[record.dispatch_id] = record
            self._wanted.add(record.dispatch_id)
            return record

    def bind_handle(self, record: TaskRecord, server: str, task_id: str) -> None:
        """Associate a returned handle with a dispatch.

        Use a server identity scoped to the actual authenticated MCP session.
        No network request is performed.
        """
        if not server or not task_id:
            raise ValueError("server and task_id must not be empty")
        with self._lock:
            self._require_record(record)
            key = (server, task_id)
            existing = self._handles.get(key)
            if existing == record.dispatch_id:
                return  # Idempotent binding of the same handle.
            if existing is not None or record.dispatch_id in self._bound:
                raise ValueError("handle or dispatch is already bound")
            self._handles[key] = record.dispatch_id
            self._bound.add(record.dispatch_id)

    def update_state(self, changes: Values) -> int:
        """Apply a batch of changed constraints and bump the plan once.

        Versions are monotonic; A -> B -> A still invalidates old snapshots.
        A no-op update does not change any version.
        """
        changes = _snapshot(changes)
        with self._lock:
            if set(changes) - self._values.keys():
                raise KeyError("cannot update undeclared state keys")
            changed = [
                key for key, value in changes.items()
                if type(value) is not type(self._values[key])
                or value != self._values[key]
            ]
            for key in changed:
                self._values[key] = changes[key]
                self._versions[key] += 1
            if changed:
                self._plan_version += 1
            return self._plan_version

    def revise_plan(self) -> int:
        """Revise the plan without changing any declared state dependency."""
        with self._lock:
            self._plan_version += 1
            return self._plan_version

    def cancel(self, record: TaskRecord) -> None:
        """Mark a dispatch as not wanted locally; does not cancel remote work."""
        with self._lock:
            self._require_record(record)
            self._wanted.discard(record.dispatch_id)

    def complete(self, record: TaskRecord, result: ToolResult) -> Decision:
        """Admit by local dispatch identity (e.g. immediate tool responses)."""
        with self._lock:
            if self._records.get(record.dispatch_id) is not record:
                return Decision(Reason.UNKNOWN_TASK)
            return self._complete_locked(record, result)

    def complete_by_handle(
        self, server: str, task_id: str, result: ToolResult,
    ) -> Decision:
        """Admit a retrieved terminal result using its bound task identity."""
        with self._lock:
            dispatch_id = self._handles.get((server, task_id))
            if dispatch_id is None:
                return Decision(Reason.UNKNOWN_TASK)
            return self._complete_locked(self._records[dispatch_id], result)

    def last_commit(self, operation: str) -> Commit | None:
        """Return the last admitted result, not a guarantee of current validity."""
        with self._lock:
            return self._commits.get(operation)

    def _require_record(self, record: TaskRecord) -> None:
        if self._records.get(record.dispatch_id) is not record:
            raise ValueError("record does not belong to this workflow")

    def _complete_locked(self, record: TaskRecord, result: ToolResult) -> Decision:
        # Common lifecycle guards: compare policies only on successful results.
        if record.dispatch_id in self._completed:
            return Decision(Reason.DUPLICATE_COMPLETION)
        self._completed.add(record.dispatch_id)
        if result.is_error:
            return Decision(Reason.TOOL_ERROR)

        decision = self._admit_locked(record, result)
        if decision.accepted:
            self._commits[record.operation] = Commit(
                record, result, self._plan_version
            )
        return decision

    def _admit_locked(self, record: TaskRecord, result: ToolResult) -> Decision:
        if self._policy is Policy.ACCEPT_ALL:
            return Decision(Reason.ACCEPTED)
        if self._policy is Policy.PLAN_VERSION:
            return Decision(
                Reason.ACCEPTED if record.plan_version == self._plan_version
                else Reason.PLAN_CHANGED
            )

        # The four conditions from the article, in the same order.
        if record.dispatch_id not in self._wanted:
            return Decision(Reason.NOT_WANTED)
        for dep in record.dependencies:
            if self._versions.get(dep.key) != dep.version:
                return Decision(Reason.DEPENDENCY_CHANGED, dep.key)
        if self._latest_attempt.get(record.operation) != record.attempt:
            return Decision(Reason.SUPERSEDED)

        current = MappingProxyType({
            dep.key: self._values[dep.key] for dep in record.dependencies
        })
        try:
            valid = self._operations[record.operation].validate(result.data, current)
        except Exception:
            # Fail closed if a validator fails; do not commit its result.
            return Decision(Reason.VALIDATION_ERROR)
        if valid is not True:
            return Decision(Reason.CONSTRAINT_VIOLATION)
        return Decision(Reason.ACCEPTED)
