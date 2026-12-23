"""Compare three result admission policies on six travel scenarios."""
from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from typing import Callable

from .engine import Decision, Operation, Policy, TaskRecord, ToolResult, Values, Workflow

SERVER = "travel-tools/session-1"


def flight_valid(result: Values, current: Values) -> bool:
    arrival = result.get("arrival_hour")
    deadline = current["arrival_deadline"]
    return (
        type(arrival) is int and type(deadline) is int
        and 0 <= arrival < 24 and arrival <= deadline
    )


def exchange_valid(result: Values, _current: Values) -> bool:
    rate = result.get("rate")
    return type(rate) in (int, float) and rate > 0


def travel_workflow(policy: Policy) -> Workflow:
    return Workflow(
        "travel-demo",
        {"destination": "ORD", "arrival_deadline": 18, "currency": "USD/EUR"},
        {
            "flight-search": Operation(("destination", "arrival_deadline"), flight_valid),
            "exchange-rate": Operation(("currency",), exchange_valid),
        },
        policy,
    )


def dispatch(workflow: Workflow, operation: str) -> TaskRecord:
    record = workflow.dispatch(operation)
    workflow.bind_handle(record, SERVER, f"task-{record.dispatch_id}")
    return record


def finish(workflow: Workflow, record: TaskRecord, result: Values) -> Decision:
    return workflow.complete_by_handle(
        SERVER, f"task-{record.dispatch_id}", ToolResult(result)
    )


def changed_deadline(workflow: Workflow) -> Decision:
    flight = dispatch(workflow, "flight-search")
    workflow.update_state({"arrival_deadline": 14})
    return finish(workflow, flight, {"arrival_hour": 16})


def unrelated_change(workflow: Workflow) -> Decision:
    exchange = dispatch(workflow, "exchange-rate")
    workflow.update_state({"arrival_deadline": 14})
    return finish(workflow, exchange, {"rate": 0.92})


def superseded_attempt(workflow: Workflow) -> Decision:
    old = dispatch(workflow, "flight-search")
    new = dispatch(workflow, "flight-search")
    # The newer attempt finishes first; a late old reply must not replace it.
    first = finish(workflow, new, {"arrival_hour": 13})
    if not first.accepted:
        raise RuntimeError("scenario setup: current valid attempt was rejected")
    return finish(workflow, old, {"arrival_hour": 16})


def canceled_task(workflow: Workflow) -> Decision:
    flight = dispatch(workflow, "flight-search")
    workflow.cancel(flight)
    return finish(workflow, flight, {"arrival_hour": 16})


def current_valid(workflow: Workflow) -> Decision:
    flight = dispatch(workflow, "flight-search")
    return finish(workflow, flight, {"arrival_hour": 16})


def unchanged_constraint_violation(workflow: Workflow) -> Decision:
    flight = dispatch(workflow, "flight-search")
    return finish(workflow, flight, {"arrival_hour": 20})


@dataclass(frozen=True)
class Scenario:
    name: str
    expected_valid: bool
    simulate: Callable[[Workflow], Decision]


SCENARIOS = (
    Scenario("Arrival deadline changes", False, changed_deadline),
    Scenario("An unrelated requirement changes", True, unrelated_change),
    Scenario("An older attempt finishes after a newer one", False, superseded_attempt),
    Scenario("A canceled task is marked as not wanted", False, canceled_task),
    Scenario("The result is current and valid", True, current_valid),
    Scenario("The result breaks an unchanged constraint", False, unchanged_constraint_violation),
)


@dataclass(frozen=True)
class Outcome:
    scenario: str
    policy: Policy
    expected_valid: bool
    decision: Decision


@dataclass(frozen=True)
class Counts:
    invalid_accepted: int
    valid_rejected: int
    correct: int


def run_simulation() -> tuple[Outcome, ...]:
    """Run each scenario/policy with a fresh workflow to isolate state."""
    return tuple(
        Outcome(scenario.name, policy, scenario.expected_valid,
                scenario.simulate(travel_workflow(policy)))
        for scenario in SCENARIOS
        for policy in Policy
    )


def summarize(outcomes: tuple[Outcome, ...]) -> dict[Policy, Counts]:
    summary: dict[Policy, Counts] = {}
    for policy in Policy:
        rows = [row for row in outcomes if row.policy is policy]
        summary[policy] = Counts(
            sum(row.decision.accepted and not row.expected_valid for row in rows),
            sum(not row.decision.accepted and row.expected_valid for row in rows),
            sum(row.decision.accepted == row.expected_valid for row in rows),
        )
    return summary


def render_table(outcomes: tuple[Outcome, ...], explain: bool = False) -> str:
    width = max(len(row.scenario) for row in outcomes)
    lines = [
        f"{'Scenario':<{width}}  " + "  ".join(f"{policy.value:>16}" for policy in Policy)
    ]
    lines.append("-" * len(lines[0]))
    for scenario in SCENARIOS:
        rows = [row for row in outcomes if row.scenario == scenario.name]
        labels = ["Accept" if row.decision.accepted else "Reject" for row in rows]
        lines.append(f"{scenario.name:<{width}}  " + "  ".join(f"{label:>16}" for label in labels))
    lines.extend(["", "Policy                    Invalid accepted  Valid rejected  Correct"])
    for policy, counts in summarize(outcomes).items():
        lines.append(
            f"{policy.value:<25}{counts.invalid_accepted:>16}"
            f"{counts.valid_rejected:>16}{counts.correct:>9}/{len(SCENARIOS)}"
        )
    if explain:
        lines.extend(["", "Dependency-check decisions:"])
        for row in outcomes:
            if row.policy is Policy.DEPENDENCY_CHECK:
                detail = f" ({row.decision.detail})" if row.decision.detail else ""
                lines.append(f"- {row.scenario}: {row.decision.reason.value}{detail}")
    return "\n".join(lines)


def render_json(outcomes: tuple[Outcome, ...]) -> str:
    return json.dumps({
        "scenarios": [
            {"scenario": row.scenario, "policy": row.policy.value,
             "expected_valid": row.expected_valid, "accepted": row.decision.accepted,
             "reason": row.decision.reason.value, "detail": row.decision.detail}
            for row in outcomes
        ],
        "summary": {
            policy.value: {
                "invalid_accepted": counts.invalid_accepted,
                "valid_rejected": counts.valid_rejected,
                "correct": counts.correct,
            }
            for policy, counts in summarize(outcomes).items()
        },
    }, indent=2)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--json", action="store_true", help="emit machine-readable results")
    options.add_argument("--explain", action="store_true", help="include rejection reasons")
    args = parser.parse_args()
    outcomes = run_simulation()
    print(render_json(outcomes) if args.json else render_table(outcomes, args.explain))


if __name__ == "__main__":
    main()
