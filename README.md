# MCP result admission

Decide whether a late tool result should still be used.

With the [MCP Tasks extension](https://tasks.extensions.modelcontextprotocol.io/specification/2026-07-28/tasks),
a tool call can run in the background and return its result later. By then the
user may have changed a requirement, or the agent may have started a newer
attempt. The call still reports success, but the result no longer fits.

This repository implements a check that runs between receiving a result and
writing it to workflow state. It compares what the task depended on at dispatch
with what is true now, and accepts or rejects the result with a reason. It also
includes two simpler policies to compare against.

It is plain Python with no dependencies. You don't need an MCP server, a model,
or network access to run it.

## Quick start

Requires Python 3.10 or later. From the repository root:

```sh
python mcp_result_admission.py             # compare the three policies
python mcp_result_admission.py --explain   # also show the reason for each decision
python mcp_result_admission.py --json      # machine-readable output
python -m unittest discover -s tests -v    # run the tests
```

The expected `--explain` output is in
[results/reference-results.txt](results/reference-results.txt).

## Usage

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

# Build the tool request from task.inputs, then bind the task ID the MCP
# server returns. The server string should identify the session.
workflow.bind_handle(task, "travel-server/session-1", "task-123")

workflow.update_state({"deadline": 14})

# The search finishes, but it was run for the old deadline.
decision = workflow.complete_by_handle(
    "travel-server/session-1",
    "task-123",
    ToolResult({"arrival_hour": 16}),
)

print(decision.reason.value)  # dependency_changed
assert not decision.accepted
assert workflow.last_commit("flight-search") is None
```

You declare which state fields each operation depends on, and supply a validator
for its results. No model is involved in the decision.

## How it works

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

`dispatch()` records the version and value of each declared dependency and
assigns an attempt number. When the result arrives, the dependency check asks,
in order:

1. Is the task still wanted?
2. Are all of its dependencies at the versions it started with?
3. Is it the latest attempt of this operation?
4. Does the result satisfy the current constraints?

The check and the commit happen under one lock, and so does every other change to
workflow state. Changing a field bumps its version, so changing a value and then
changing it back still invalidates older tasks.

Unknown tasks, duplicate deliveries, and tool errors are rejected before any
policy runs. If a validator raises an exception, the result is rejected.

Each decision carries a reason such as `dependency_changed`,
`superseded_attempt`, `not_wanted`, or `constraint_violation`, which you can log
or attach to a trace.

## Policy comparison

- **Accept all:** use every successful result.
- **Plan version:** use a result only if the plan version has not changed.
- **Dependency check:** the four checks above.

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

I wrote the six scenarios and decided the right answer for each one, so this is
not a benchmark. It shows how each policy behaves on known inputs. It says nothing
about MCP servers, models, or how often these cases happen in production.

### Scenarios

| Scenario | What happens before the candidate result arrives |
| --- | --- |
| Deadline | Flight search starts with an 18:00 deadline; the deadline changes to 14:00; the flight result says 16:00. |
| Unrelated change | Exchange-rate lookup starts; the arrival deadline changes; the same currency pair is still needed. |
| Older attempt | Attempt 2 starts and completes with a 13:00 arrival; attempt 1 then returns a 16:00 arrival. |
| Canceled | The application marks the dispatch as not wanted; a successful result still arrives. |
| Current | The flight search returns 16:00 against the unchanged 18:00 deadline. |
| Constraint violation | The flight search returns 20:00 against the unchanged 18:00 deadline. |

Each policy gets a fresh workflow for every scenario. Only the last result to
arrive is counted. Hours are whole numbers on a single day, and the flight
validator checks only the arrival time.

## Limitations

- This is a reference implementation, not an MCP client or server. In a real
  integration, retrieve the final tool result, convert it to a `ToolResult`, and
  run the check before the result reaches the model.
- `cancel()` marks a task as not wanted. It does not stop remote work or undo side
  effects. Tools that change things need their own approval checks and
  idempotency keys.
- State lives in memory, in one process, and task records are never evicted. For
  production, use a transactional store or another form of concurrency control.
- `last_commit()` returns the last accepted result, which may have gone stale
  since. Check it against the current state before relying on it.
- State and results are flat records of JSON scalars. Nested payloads are not
  supported.
- Validators run while the lock is held. Keep them fast and free of I/O, and don't
  call back into the workflow from one.
- The check is only as good as the declared dependencies. If you miss one, a stale
  result can get through. If you declare too many, good results are thrown away.
  Data that changes outside the workflow, such as prices, needs its own freshness
  check.

## Layout

```text
mcp_result_admission.py    Command-line entry point
result_admission/
    engine.py              Workflow state, policies, and admission check
    simulation.py          Travel scenarios and output
tests/                     Unit, scenario, and threading tests
results/                   Expected output
```

## License

Apache 2.0. See [LICENSE](LICENSE).
