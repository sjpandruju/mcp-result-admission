"""Unit tests for the lifecycle and application-level safety boundaries."""
from dataclasses import FrozenInstanceError
import unittest

from result_admission import Operation, Policy, Reason, ToolResult, Workflow
from result_admission.simulation import travel_workflow


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.workflow = travel_workflow(Policy.DEPENDENCY_CHECK)

    def test_accept_commits_current_result(self):
        record = self.workflow.dispatch("flight-search")
        result = ToolResult({"arrival_hour": 16})
        decision = self.workflow.complete(record, result)
        self.assertEqual(decision.reason, Reason.ACCEPTED)
        commit = self.workflow.last_commit("flight-search")
        self.assertIsNotNone(commit)
        self.assertEqual(commit.task, record)
        self.assertEqual(commit.result, result)
        self.assertEqual(commit.plan_version, 1)

    def test_rejection_does_not_commit(self):
        record = self.workflow.dispatch("flight-search")
        self.workflow.update_state({"arrival_deadline": 14})
        decision = self.workflow.complete(record, ToolResult({"arrival_hour": 16}))
        self.assertEqual(decision.reason, Reason.DEPENDENCY_CHANGED)
        self.assertEqual(decision.detail, "arrival_deadline")
        self.assertIsNone(self.workflow.last_commit("flight-search"))

    def test_old_completion_cannot_overwrite_new_commit(self):
        old = self.workflow.dispatch("flight-search")
        new = self.workflow.dispatch("flight-search")
        self.assertTrue(self.workflow.complete(new, ToolResult({"arrival_hour": 12})).accepted)
        self.assertEqual(
            self.workflow.complete(old, ToolResult({"arrival_hour": 16})).reason,
            Reason.SUPERSEDED,
        )
        self.assertEqual(self.workflow.last_commit("flight-search").task, new)
        self.assertEqual(self.workflow.last_commit("flight-search").result.data["arrival_hour"], 12)

    def test_new_attempt_need_not_finish_to_supersede_old(self):
        old = self.workflow.dispatch("flight-search")
        self.workflow.dispatch("flight-search")
        self.assertEqual(
            self.workflow.complete(old, ToolResult({"arrival_hour": 16})).reason,
            Reason.SUPERSEDED,
        )

    def test_cancellation_does_not_need_plan_revision(self):
        record = self.workflow.dispatch("flight-search")
        self.workflow.cancel(record)
        self.assertEqual(self.workflow.plan_version, 1)
        self.assertEqual(
            self.workflow.complete(record, ToolResult({"arrival_hour": 16})).reason,
            Reason.NOT_WANTED,
        )

    def test_unrelated_change_does_not_invalidate_exchange(self):
        record = self.workflow.dispatch("exchange-rate")
        self.workflow.update_state({"arrival_deadline": 14})
        self.assertTrue(
            self.workflow.complete(record, ToolResult({"rate": 0.92})).accepted
        )

    def test_plan_only_change_preserves_dependencies(self):
        record = self.workflow.dispatch("flight-search")
        self.workflow.revise_plan()
        self.assertTrue(
            self.workflow.complete(record, ToolResult({"arrival_hour": 16})).accepted
        )

    def test_no_op_update_does_not_increment_revision(self):
        record = self.workflow.dispatch("flight-search")
        self.assertEqual(self.workflow.update_state({"arrival_deadline": 18}), 1)
        self.assertTrue(
            self.workflow.complete(record, ToolResult({"arrival_hour": 16})).accepted
        )

    def test_restoring_value_does_not_restore_version(self):
        record = self.workflow.dispatch("flight-search")
        self.workflow.update_state({"arrival_deadline": 14})
        self.workflow.update_state({"arrival_deadline": 18})
        self.assertEqual(
            self.workflow.complete(record, ToolResult({"arrival_hour": 16})).reason,
            Reason.DEPENDENCY_CHANGED,
        )

    def test_batch_revision_and_dispatch_snapshot(self):
        old = self.workflow.dispatch("flight-search")
        self.assertEqual(
            self.workflow.update_state({"destination": "MSN", "arrival_deadline": 14}), 2
        )
        new = self.workflow.dispatch("flight-search")
        self.assertEqual(new.plan_version, 2)
        self.assertEqual(new.attempt, 2)
        self.assertEqual(dict(new.inputs), {"destination": "MSN", "arrival_deadline": 14})
        self.assertEqual(dict(old.inputs), {"destination": "ORD", "arrival_deadline": 18})
        self.assertEqual({dep.version for dep in new.dependencies}, {2})

    def test_invalid_batch_is_atomic(self):
        with self.assertRaises(KeyError):
            self.workflow.update_state({"arrival_deadline": 14, "unknown": 1})
        self.assertEqual(self.workflow.plan_version, 1)
        self.assertEqual(self.workflow.dispatch("flight-search").inputs["arrival_deadline"], 18)

    def test_snapshot_and_result_cannot_be_mutated_by_callers(self):
        record = self.workflow.dispatch("flight-search")
        with self.assertRaises(FrozenInstanceError):
            record.attempt = 99
        with self.assertRaises(TypeError):
            record.inputs["arrival_deadline"] = 0
        source = {"arrival_hour": 16}
        result = ToolResult(source)
        source["arrival_hour"] = 20
        with self.assertRaises(TypeError):
            result.data["arrival_hour"] = 20
        self.assertTrue(self.workflow.complete(record, result).accepted)

    def test_missing_or_invalid_payload_is_rejected(self):
        for payload in ({}, {"arrival_hour": "16"}, {"arrival_hour": True},
                        {"arrival_hour": -1}, {"arrival_hour": 20}):
            with self.subTest(payload=payload):
                record = self.workflow.dispatch("flight-search")
                self.assertEqual(
                    self.workflow.complete(record, ToolResult(payload)).reason,
                    Reason.CONSTRAINT_VIOLATION,
                )

    def test_tool_errors_never_commit_under_any_policy(self):
        for policy in Policy:
            with self.subTest(policy=policy):
                workflow = travel_workflow(policy)
                record = workflow.dispatch("flight-search")
                self.assertEqual(
                    workflow.complete(
                        record, ToolResult({"message": "failed"}, is_error=True)
                    ).reason,
                    Reason.TOOL_ERROR,
                )
                self.assertIsNone(workflow.last_commit("flight-search"))

    def test_duplicate_completion_never_replaces_first_commit(self):
        for policy in Policy:
            with self.subTest(policy=policy):
                workflow = travel_workflow(policy)
                task = workflow.dispatch("flight-search")
                first = ToolResult({"arrival_hour": 16})
                self.assertTrue(workflow.complete(task, first).accepted)
                self.assertEqual(
                    workflow.complete(task, ToolResult({"arrival_hour": 13})).reason,
                    Reason.DUPLICATE_COMPLETION,
                )
                self.assertEqual(workflow.last_commit("flight-search").result, first)

    def test_foreign_record_is_rejected_even_if_fields_identical(self):
        local = self.workflow.dispatch("flight-search")
        foreign = travel_workflow(Policy.DEPENDENCY_CHECK).dispatch("flight-search")
        self.assertEqual(local, foreign)
        self.assertEqual(
            self.workflow.complete(foreign, ToolResult({"arrival_hour": 16})).reason,
            Reason.UNKNOWN_TASK,
        )
        with self.assertRaises(ValueError):
            self.workflow.cancel(foreign)

    def test_handles_are_scoped_by_server(self):
        first = self.workflow.dispatch("flight-search")
        second = self.workflow.dispatch("exchange-rate")
        self.workflow.bind_handle(first, "server-1", "123")
        self.workflow.bind_handle(second, "server-2", "123")
        self.assertTrue(self.workflow.complete_by_handle(
            "server-1", "123", ToolResult({"arrival_hour": 16})
        ).accepted)
        self.assertTrue(self.workflow.complete_by_handle(
            "server-2", "123", ToolResult({"rate": 0.92})
        ).accepted)

    def test_handle_binding_after_local_cancellation(self):
        task = self.workflow.dispatch("flight-search")
        self.workflow.cancel(task)
        self.workflow.bind_handle(task, "server-1", "123")
        self.assertEqual(self.workflow.complete_by_handle(
            "server-1", "123", ToolResult({"arrival_hour": 16})
        ).reason, Reason.NOT_WANTED)

    def test_unknown_handle_and_conflicting_bindings(self):
        task = self.workflow.dispatch("flight-search")
        self.workflow.bind_handle(task, "server", "123")
        self.workflow.bind_handle(task, "server", "123")
        with self.assertRaises(ValueError):
            self.workflow.bind_handle(task, "server", "456")
        other = self.workflow.dispatch("exchange-rate")
        with self.assertRaises(ValueError):
            self.workflow.bind_handle(other, "server", "123")
        self.assertEqual(self.workflow.complete_by_handle(
            "unknown", "123", ToolResult({"arrival_hour": 16})
        ).reason, Reason.UNKNOWN_TASK)

    def test_missing_declared_dependency_is_configuration_error(self):
        with self.assertRaises(ValueError):
            Workflow("test", {"deadline": 18}, {
                "operation": Operation(("missing",), lambda result, values: True),
            }, Policy.DEPENDENCY_CHECK)

    def test_invalid_snapshot_types_are_rejected(self):
        with self.assertRaises(TypeError):
            ToolResult({"nested": []})
        with self.assertRaises(ValueError):
            ToolResult({"rate": float("nan")})

    def test_validator_exception_fails_closed(self):
        def broken_validator(result, current):
            raise RuntimeError("validation unavailable")
        workflow = Workflow("test", {"deadline": 18}, {
            "search": Operation(("deadline",), broken_validator),
        }, Policy.DEPENDENCY_CHECK)
        task = workflow.dispatch("search")
        self.assertEqual(
            workflow.complete(task, ToolResult({"arrival_hour": 16})).reason,
            Reason.VALIDATION_ERROR,
        )
        self.assertIsNone(workflow.last_commit("search"))


if __name__ == "__main__":
    unittest.main()
