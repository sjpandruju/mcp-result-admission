"""Exercise actual threads, using events/barriers rather than sleeps."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
import unittest

from result_admission import Operation, Policy, Reason, ToolResult, Workflow
from result_admission.simulation import travel_workflow

TIMEOUT = 5


class ConcurrencyTests(unittest.TestCase):
    def test_concurrent_dispatches_get_unique_monotonic_attempts(self):
        workflow = travel_workflow(Policy.DEPENDENCY_CHECK)
        with ThreadPoolExecutor(max_workers=8) as pool:
            records = list(pool.map(lambda _: workflow.dispatch("flight-search"), range(32)))
        self.assertEqual(sorted(r.attempt for r in records), list(range(1, 33)))
        self.assertEqual(len({r.dispatch_id for r in records}), 32)
        self.assertTrue(all(r.inputs["arrival_deadline"] == 18 for r in records))
        latest = max(records, key=lambda record: record.attempt)
        for record in records:
            decision = workflow.complete(record, ToolResult({"arrival_hour": 16}))
            self.assertEqual(decision.accepted, record is latest)

    def test_concurrent_duplicate_delivery_commits_only_once(self):
        workflow = travel_workflow(Policy.DEPENDENCY_CHECK)
        task = workflow.dispatch("flight-search")
        start = Barrier(2, timeout=TIMEOUT)

        def finish(hour):
            start.wait()
            return workflow.complete(task, ToolResult({"arrival_hour": hour}))

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(finish, 12)
            second = pool.submit(finish, 16)
            reasons = [first.result(TIMEOUT).reason, second.result(TIMEOUT).reason]
        self.assertCountEqual(reasons, [Reason.ACCEPTED, Reason.DUPLICATE_COMPLETION])
        self.assertIn(workflow.last_commit("flight-search").result.data["arrival_hour"], (12, 16))

    def test_revisions_and_completions_have_a_consistent_order(self):
        # The scheduler may choose either order; neither outcome may represent
        # admitting a stale result at the new revision.
        for _ in range(20):
            workflow = travel_workflow(Policy.DEPENDENCY_CHECK)
            task = workflow.dispatch("flight-search")
            start = Barrier(2, timeout=TIMEOUT)

            def finish():
                start.wait()
                return workflow.complete(task, ToolResult({"arrival_hour": 16}))

            def revise():
                start.wait()
                return workflow.update_state({"arrival_deadline": 14})

            with ThreadPoolExecutor(max_workers=2) as pool:
                completion = pool.submit(finish)
                revision = pool.submit(revise)
                decision = completion.result(TIMEOUT)
                self.assertEqual(revision.result(TIMEOUT), 2)
            if decision.accepted:
                self.assertEqual(workflow.last_commit("flight-search").plan_version, 1)
            else:
                self.assertEqual(decision.reason, Reason.DEPENDENCY_CHANGED)
                self.assertIsNone(workflow.last_commit("flight-search"))

    def test_check_and_commit_share_lock_with_state_update(self):
        validating = Event()
        allow_validation_to_finish = Event()
        update_entered = Event()

        def validator(result, current):
            validating.set()
            if not allow_validation_to_finish.wait(TIMEOUT):
                raise TimeoutError("test did not release validation")
            return result["arrival_hour"] <= current["deadline"]

        workflow = Workflow("thread-test", {"deadline": 18}, {
            "search": Operation(("deadline",), validator),
        }, Policy.DEPENDENCY_CHECK)
        task = workflow.dispatch("search")

        def update():
            update_entered.set()
            return workflow.update_state({"deadline": 14})

        with ThreadPoolExecutor(max_workers=2) as pool:
            completion = pool.submit(workflow.complete, task, ToolResult({"arrival_hour": 16}))
            try:
                self.assertTrue(validating.wait(TIMEOUT))
                # White-box assertion: validation really runs under the state lock.
                self.assertTrue(workflow._lock.locked())
                revision = pool.submit(update)
                self.assertTrue(update_entered.wait(TIMEOUT))
                self.assertFalse(revision.done())
            finally:
                allow_validation_to_finish.set()
            self.assertTrue(completion.result(TIMEOUT).accepted)
            self.assertEqual(revision.result(TIMEOUT), 2)
        # Commit occurred before revision; it is historical, not newly valid.
        self.assertEqual(workflow.last_commit("search").plan_version, 1)
        self.assertEqual(workflow.plan_version, 2)

    def test_dispatch_captures_atomic_batch_under_concurrent_revision(self):
        workflow = travel_workflow(Policy.DEPENDENCY_CHECK)
        start = Barrier(2, timeout=TIMEOUT)

        def dispatch():
            start.wait()
            return workflow.dispatch("flight-search")

        def revise():
            start.wait()
            workflow.update_state({"destination": "MSN", "arrival_deadline": 14})

        with ThreadPoolExecutor(max_workers=2) as pool:
            capture = pool.submit(dispatch)
            revision = pool.submit(revise)
            task = capture.result(TIMEOUT)
            revision.result(TIMEOUT)
        snapshot = dict(task.inputs)
        self.assertIn(snapshot, [
            {"destination": "ORD", "arrival_deadline": 18},
            {"destination": "MSN", "arrival_deadline": 14},
        ])
        self.assertEqual({dep.version for dep in task.dependencies}, {task.plan_version})


if __name__ == "__main__":
    unittest.main()
