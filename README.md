# MCP result admission

A standard-library Python companion to **When MCP tool results arrive too late**.

A tool may finish successfully after the agent's plan, user constraints, or
attempt ordering has changed. This repository illustrates three ways to decide
whether an asynchronous result should enter workflow state. It does not require
an MCP server, an LLM, network access, credentials, or cloud resources.

## Quick start

Requires Python 3.10 or later. From the repository root:

```sh
python mcp_result_admission.py
python mcp_result_admission.py --explain
python -m unittest discover -s tests -v
```

For machine-readable results:

```sh
python mcp_result_admission.py --json
```

There are no third-party dependencies. The GitHub Actions workflow is configured
to exercise the example and tests on Python 3.10–3.14. The checked-in reference
output is in [results/reference-results.txt](results/reference-results.txt).

## Reproducing the article's comparison

Each scenario starts with a fresh workflow for each policy. The tool completions
are synthetic and deliberately ordered; the expected validity of each result is
specified independently in the tests.

- **Accept all:** accept each successfully completed result.
- **Plan version:** reject a successful result if its recorded plan version
  differs from the current plan version.
- **Dependency check:** reject a successful result if it is no longer wanted,
  any declared dependency version has changed, a newer attempt has started, or
  the result violates a current constraint.

| Scenario | Accept all | Plan version | Dependency check |
| --- | --- | --- | --- |
| Arrival deadline changes | Accept | Reject | Reject |
| An unrelated requirement changes | Accept | Reject | Accept |
| An older attempt finishes after a newer one | Accept | Accept | Reject |
| A canceled task is marked as not wanted | Accept | Accept | Reject |
| The result is current and valid | Accept | Accept | Accept |
| The result breaks an unchanged constraint | Accept | Accept | Reject |

| Policy | Invalid results accepted (of 4) | Valid results rejected (of 2) | Correct decisions (of 6) |
| --- | ---: | ---: | ---: |
| Accept all | 4 | 0 | 2 |
| Plan version | 3 | 1 | 2 |
| Dependency check | 0 | 0 | 6 |

These are **six hand-constructed, illustrative cases, not a benchmark**. They
show the behavior of these policies for known inputs. They are not measurements
of MCP implementations, model behavior, real-world failure frequency, latency,
or production reliability. An invalid result includes both obsolete results and
results that violate an unchanged constraint.

### Scenario setup

| Scenario | What happens before the candidate result arrives |
| --- | --- |
| Deadline | Flight search starts with an 18:00 deadline; the deadline changes to 14:00; the flight result says 16:00. |
| Unrelated change | Exchange-rate lookup starts; the arrival deadline changes; the same currency pair is still needed. |
| Older attempt | Attempt 2 starts and completes with a 13:00 arrival; attempt 1 then returns a 16:00 arrival. |
| Canceled | The application marks the dispatch as not wanted; a successful result still arrives. |
| Current | The flight search returns 16:00 against the unchanged 18:00 deadline. |
| Constraint violation | The flight search returns 20:00 against the unchanged 18:00 deadline. |

Only the candidate completion is counted in each row. The newer successful
completion in the older-attempt scenario is setup: it demonstrates exactly what
the late result could overwrite.

## Implementation

```mermaid
flowchart TD
    A["Dispatch: capture dependency versions and attempt"] --> B["Bind returned task handle"]
    B --> C["Retrieve terminal result"]
    C --> E["Acquire workflow lock"]
    E --> D{"Known task, first terminal delivery, no tool error?"}
    D -- No --> R["Reject with reason; release lock"]
    D -- Yes --> F{"Selected admission policy passes?"}
    F -- No --> R
    F -- Yes --> G["Commit result under same lock"]
    G --> H["Release lock; application receives decision"]
```

The common lifecycle guards, policy check and commit execute inside a single
lock acquisition. The application coordinates subsequent consumption with the
current workflow revision.

The flight example keeps an intentionally small structured state: destination,
arrival deadline, and currency pair. Hours are integers on a simplified
same-day clock. The flight validator checks the arrival deadline and result
shape; a real travel application would also validate dates, time zones,
destinations, fare rules, and other constraints. The exchange-rate validator
checks that the synthetic rate is positive; the example does not model external
rate freshness.

### Admission checklist

The dependency policy checks four conditions in order:

1. Is the dispatch still wanted?
2. Does each captured dependency version equal its current version?
3. Is this still the latest attempt of its operation?
4. Does the result satisfy the current operation validator?

The check and result commit use the same lock. Updates to constraints,
dispatches, cancellation, handle binding and plan revision also use that lock.
Dispatch captures dependency values as well as versions, so a caller can
construct tool arguments from the same snapshot used by the admission check.

A constraint change increments that field's version and the plan revision.
Unrelated plan changes need not invalidate all tasks. Version numbers are
monotonic: changing a value away and back still invalidates an older snapshot.

### Using the pattern

```python
from result_admission import Operation, Policy, ToolResult, Workflow


def meets_deadline(result, current):
    arrival = result.get("arrival_hour")
    return type(arrival) is int and 0 <= arrival <= current["deadline"]


workflow = Workflow(
    "travel-1",
    {"deadline": 18},
    {"flight-search": Operation(("deadline",), meets_deadline)},
    Policy.DEPENDENCY_CHECK,
)

task = workflow.dispatch("flight-search")

# An application could construct its actual tool request from task.inputs.
# The following strings stand in for a server/session identity and task ID
# returned by an MCP server.
workflow.bind_handle(task, "travel-server/session-1", "task-123")

workflow.update_state({"deadline": 14})

# Stand-in for a successfully retrieved terminal tool result.
decision = workflow.complete_by_handle(
    "travel-server/session-1",
    "task-123",
    ToolResult({"arrival_hour": 16}),
)

print(decision.reason.value)  # dependency_changed
assert not decision.accepted
assert workflow.last_commit("flight-search") is None
```

The application chooses and declares operation dependencies; no LLM is involved
in the policy decision. The task and result records are immutable snapshots.
Record identifiers are local to a workflow, and bound handles include the
server/session identity.

The illustration also adds a few common lifecycle protections to all policies:
unknown task identities, duplicate terminal deliveries, and normalized tool
errors are rejected before the policy comparison. These cases are not counted
in the original six scenarios. A malformed or failing validator fails closed
in the dependency-check policy. The baselines intentionally omit the four
dependency admission checks according to their definitions.

Structured reasons (e.g. `dependency_changed`, `superseded_attempt`,
`not_wanted`, `constraint_violation`) make a decision inspectable.
An application could add those decisions, the dispatch plan version and the
attempt to its telemetry; this repository does not export telemetry.

## Tests

The tests cover all 18 cells of the comparison independently, the original
aggregate counts, and additional implementation behavior, including:

- Current versus stale dependencies, including value changes that are reversed.
- Unrelated revisions and unchanged constraints.
- Cancellation and superseded attempts.
- Rejected results leaving the last commit unchanged.
- Immutable snapshots and malformed payloads.
- Handle lookup, tool-error rejection and duplicate completion protection.
- Real threaded dispatch, completion, and state-update interleavings.

The threaded tests allow either valid serialization order where operations race.
They do not depend on a prescribed scheduler order or sleep-based timing.

## Boundaries and integration considerations

- This is an **application-level reference implementation**, not an MCP client,
  server, protocol-conformance test or live Tasks integration. In a real adapter,
  bind the returned task handle to the dispatch, retrieve the terminal tool
  result, normalize it, and run the policy before consuming it. Task status
  notifications alone are not treated as tool result payloads here.
- A local cancellation marks a task as not wanted. It does not stop remote work
  or undo a side effect. Side-effecting tools need authorization, idempotency
  and reconciliation at the execution boundary.
- The lock is local to one in-memory workflow and process. It does not provide
  distributed atomicity, durability, recovery after restart, or exactly-once
  execution. A production implementation needs transactional or equivalent
  concurrency control and durable task identity/attempt tracking.
- `last_commit()` returns the last admitted result at its commit revision. A
  later state change can make it obsolete. A consumer must coordinate subsequent
  use with the current workflow state (for example, through a transaction,
  revision check or serialized event loop). The example does not retroactively
  invalidate historical commits.
- State and results are flat immutable JSON-scalar records; nested production
  payloads need a suitable immutable snapshot/serialization strategy. This
  demo retains task records in memory and has no expiry or eviction policy.
- A validator must be a bounded, pure, deterministic function of the result and
  current declared dependencies. It runs under the state lock and must not call
  back into the workflow, perform network I/O, or mutate external state.
- Missing dependencies, external state changes, or overly broad dependency sets
  can compromise correctness or cause unnecessary rework. Production systems
  must choose dependency sets and freshness rules carefully.

## Repository structure

```text
mcp_result_admission.py        Command-line runner
result_admission/
    engine.py                  Lifecycle, policies and atomic commit
    simulation.py              Six travel scenarios and reporting
tests/
    test_engine.py             Lifecycle and admission rules
    test_simulation.py         Article comparison and CLI output
    test_concurrency.py        Threaded lifecycle tests
results/
    reference-results.txt      Reproducible expected command output
.github/workflows/ci.yml       Automated test matrix
```
