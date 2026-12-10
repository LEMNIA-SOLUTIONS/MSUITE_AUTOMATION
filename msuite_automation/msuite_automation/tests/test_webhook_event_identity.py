"""Tests for webhook event identity in runs, retries, resume, and _sent_nodes (spec 5.14, Task 6)."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, now_datetime

from msuite_automation.msuite_automation import constants as C
from msuite_automation.msuite_automation.api import automations as api
from msuite_automation.msuite_automation.engine import executor
from msuite_automation.msuite_automation.engine import triggers
from msuite_automation.msuite_automation.engine import webhook as W
from msuite_automation.msuite_automation.engine import webhook_ledger as L

URL = "https://hooks.example.com/events"
TITLE_PREFIX = "ZZ-WH-ID-"


def _reply(status=200, body=b'{"ok": true}'):
	"""Return a mocked request_capped response tuple."""
	return (status, {}, body)


class TestWebhookEventIdentity(unittest.TestCase):
	"""Verify event_version persistence, deduplication across triggers/retries/resumes, and _sent_nodes."""

	def setUp(self):
		"""Patch HTTP and background enqueueing; track created records for cleanup."""
		frappe.set_user("Administrator")
		self.created_autos: list[str] = []
		self.created_todos: list[str] = []
		self.created_outboxes: list[str] = []

		self.send = patch.object(W, "request_capped", return_value=_reply()).start()
		self.validate = patch.object(W, "validate_public_url", return_value=("hooks.example.com", ["93.184.216.34"])).start()
		self.enqueue = patch.object(executor, "enqueue_safely").start()
		self.addCleanup(patch.stopall)

	def tearDown(self):
		"""Delete committed test rows (ledger, runs, outbox, automations, ToDos)."""
		frappe.db.rollback()
		for auto_name in self.created_autos:
			frappe.db.delete(C.WEBHOOK_DELIVERY_DOCTYPE, {"automation": auto_name})
			run_names = frappe.get_all(C.RUN_DOCTYPE, filters={"automation": auto_name}, pluck="name")
			for rn in run_names:
				frappe.db.delete("Automation Run Path", {"parent": rn})
				frappe.db.delete(C.RUN_DOCTYPE, {"name": rn})
			if frappe.db.exists(C.DOCTYPE, auto_name):
				frappe.delete_doc(C.DOCTYPE, auto_name, ignore_permissions=True, force=True)
		for ob in self.created_outboxes:
			if frappe.db.exists(C.OUTBOX_DOCTYPE, ob):
				frappe.delete_doc(C.OUTBOX_DOCTYPE, ob, ignore_permissions=True, force=True)
		for td in self.created_todos:
			if frappe.db.exists("ToDo", td):
				frappe.delete_doc("ToDo", td, ignore_permissions=True, force=True)
		triggers.clear_cache()
		frappe.db.commit()

	def _make_todo(self, description: str = "Task 6 test") -> frappe.model.document.Document:
		"""Insert and commit a ToDo document for testing."""
		doc = frappe.get_doc({"doctype": "ToDo", "description": description}).insert(ignore_permissions=True)
		self.created_todos.append(doc.name)
		frappe.db.commit()
		return doc

	def _make_automation(self, title: str, triggers_cfg: list[dict], steps_cfg: list[dict], edges_cfg: list[dict], send_frequency: str = "Every time") -> str:
		"""Insert and commit a Messaging Automation document."""
		doc = frappe.get_doc({
			"doctype": C.DOCTYPE,
			"title": f"{TITLE_PREFIX}{title}",
			"disabled": 0,
			"send_frequency": send_frequency,
			"triggers": triggers_cfg,
			"steps": steps_cfg,
			"edges": edges_cfg,
		})
		doc.flags.ignore_plan_gate = True
		doc.insert(ignore_permissions=True, ignore_links=True)
		self.created_autos.append(doc.name)
		triggers.clear_cache()
		frappe.db.commit()
		return doc.name

	def _webhook_step(self, step_id: str = "s1", url: str = URL) -> dict:
		"""Build a Send Webhook step dict."""
		return {
			"step_id": step_id,
			"step_type": C.SEND_WEBHOOK,
			"webhook_method": "POST",
			"webhook_url": url,
			"webhook_body_mode": "Record snapshot",
			"webhook_timeout": 10,
		}

	def test_two_triggers_on_one_insert_send_once(self):
		"""After Insert and After Save on one insert: 2 runs, 1 HTTP call, second run skipped: duplicate and Completed."""
		auto = self._make_automation(
			"two-triggers",
			triggers_cfg=[
				{"trigger_id": "t1", "trigger_type": C.DOCUMENT_EVENT, "reference_doctype": "ToDo", "doc_event": "After Insert"},
				{"trigger_id": "t2", "trigger_type": C.DOCUMENT_EVENT, "reference_doctype": "ToDo", "doc_event": "After Save"},
			],
			steps_cfg=[self._webhook_step("s1")],
			edges_cfg=[
				{"source_id": "t1", "source_handle": "", "target_id": "s1"},
				{"source_id": "t2", "source_handle": "", "target_id": "s1"},
			],
		)
		todo = self._make_todo("Insert event")
		r1 = executor.run_automation(auto, "t1", "ToDo", todo.name, skip_checks=True)
		r2 = executor.run_automation(auto, "t2", "ToDo", todo.name, skip_checks=True)
		self.assertTrue(r1)
		self.assertTrue(r2)
		self.assertEqual(self.send.call_count, 1)

		run2 = frappe.get_doc(C.RUN_DOCTYPE, r2)
		self.assertEqual(run2.status, C.RUN_STATUS_COMPLETED)
		log2 = json.loads(run2.log or "[]")
		step_entries = [e for e in log2 if e.get("step_id") == "s1"]
		self.assertEqual(len(step_entries), 1)
		self.assertEqual(step_entries[0].get("result"), f"skipped: {C.WEBHOOK_REASON_DUPLICATE}")

	def test_enqueue_run_called_twice_for_one_event_sends_once(self):
		"""Calling enqueue_run twice for one event delivers 1 HTTP call."""
		auto = self._make_automation(
			"double-enqueue",
			triggers_cfg=[{"trigger_id": "t1", "trigger_type": C.DOCUMENT_EVENT, "reference_doctype": "ToDo", "doc_event": "After Save"}],
			steps_cfg=[self._webhook_step("s1")],
			edges_cfg=[{"source_id": "t1", "source_handle": "", "target_id": "s1"}],
		)
		todo = self._make_todo("Double enqueue")
		ob1 = executor.enqueue_run(auto, "t1", "ToDo", todo.name, skip_checks=True)
		ob2 = executor.enqueue_run(auto, "t1", "ToDo", todo.name, skip_checks=True)
		self.created_outboxes.extend([ob1, ob2])
		frappe.db.commit()

		executor.deliver_outbox(ob1)
		executor.deliver_outbox(ob2)
		self.assertEqual(self.send.call_count, 1)

	def test_two_saves_with_different_modified_send_twice(self):
		"""Two saves of the same record with different modified timestamps produce 2 HTTP calls."""
		auto = self._make_automation(
			"two-saves",
			triggers_cfg=[{"trigger_id": "t1", "trigger_type": C.DOCUMENT_EVENT, "reference_doctype": "ToDo", "doc_event": "After Save"}],
			steps_cfg=[self._webhook_step("s1")],
			edges_cfg=[{"source_id": "t1", "source_handle": "", "target_id": "s1"}],
		)
		todo = self._make_todo("First save")
		executor.run_automation(auto, "t1", "ToDo", todo.name, skip_checks=True)

		frappe.db.set_value("ToDo", todo.name, "modified", add_to_date(todo.modified, seconds=5), update_modified=False)
		frappe.db.commit()
		executor.run_automation(auto, "t1", "ToDo", todo.name, skip_checks=True)
		self.assertEqual(self.send.call_count, 2)

	def test_schedule_trigger_uses_nowdate_per_day(self):
		"""Schedule trigger on two dates makes 2 calls; twice on the same date makes 1 call."""
		auto = self._make_automation(
			"schedule-dates",
			triggers_cfg=[{
				"trigger_id": "t1",
				"trigger_type": C.SCHEDULE,
				"reference_doctype": "ToDo",
				"schedule_frequency": "Daily",
				"condition": "doc.description",
			}],
			steps_cfg=[self._webhook_step("s1")],
			edges_cfg=[{"source_id": "t1", "source_handle": "", "target_id": "s1"}],
			send_frequency=C.ONCE_PER_DAY,
		)
		todo = self._make_todo("Schedule doc")
		with patch.object(executor, "nowdate", return_value="2026-12-09"):
			executor.run_automation(auto, "t1", "ToDo", todo.name, skip_checks=True)
			executor.run_automation(auto, "t1", "ToDo", todo.name, skip_checks=True)
		self.assertEqual(self.send.call_count, 1)

		with patch.object(executor, "nowdate", return_value="2026-12-10"):
			executor.run_automation(auto, "t1", "ToDo", todo.name, skip_checks=True)
		self.assertEqual(self.send.call_count, 2)

	def test_resume_after_wait_preserves_original_event_version(self):
		"""After Wait, reloaded doc has newer modified; pre-wait step is not re-called and ctx.event_version stays original."""
		auto = self._make_automation(
			"wait-resume",
			triggers_cfg=[{"trigger_id": "t1", "trigger_type": C.DOCUMENT_EVENT, "reference_doctype": "ToDo", "doc_event": "After Save"}],
			steps_cfg=[
				self._webhook_step("s1"),
				{"step_id": "w1", "step_type": C.WAIT, "wait_value": 1, "wait_unit": "Minutes"},
				self._webhook_step("s2"),
			],
			edges_cfg=[
				{"source_id": "t1", "source_handle": "", "target_id": "s1"},
				{"source_id": "s1", "source_handle": "", "target_id": "w1"},
				{"source_id": "w1", "source_handle": "", "target_id": "s2"},
			],
		)
		todo = self._make_todo("Wait resume")
		orig_modified = str(todo.modified)
		run_name = executor.run_automation(auto, "t1", "ToDo", todo.name, skip_checks=True)
		self.assertEqual(self.send.call_count, 1)

		# Update doc modified and make the waiting path due
		new_modified = add_to_date(todo.modified, seconds=30)
		frappe.db.set_value("ToDo", todo.name, "modified", new_modified, update_modified=False)
		past = add_to_date(now_datetime(), minutes=-5)
		frappe.db.sql("update `tabAutomation Run Path` set resume_at=%s where parent=%s and status='Waiting'", (past, run_name))
		frappe.db.set_value(C.RUN_DOCTYPE, run_name, "resume_at", past, update_modified=False)
		frappe.db.commit()

		observed_versions: list[str | None] = []
		orig_send_webhook = W.send_webhook

		def _capture_send_webhook(ctx, step):
			observed_versions.append(ctx.get("event_version"))
			return orig_send_webhook(ctx, step)

		with patch.object(W, "send_webhook", side_effect=_capture_send_webhook):
			executor.resume_waiting_runs([run_name])

		# s1 was not called again; only s2 was called after resume
		self.assertEqual(self.send.call_count, 2)
		self.assertEqual(observed_versions, [orig_modified])

	def test_crash_after_call_before_persist_never_resends(self):
		"""Crash after HTTP call and before _persist: redeliver_outbox, sweep_stuck_runs, retry_run make 0 extra calls."""
		auto = self._make_automation(
			"crash-before-persist",
			triggers_cfg=[{"trigger_id": "t1", "trigger_type": C.DOCUMENT_EVENT, "reference_doctype": "ToDo", "doc_event": "After Save"}],
			steps_cfg=[self._webhook_step("s1")],
			edges_cfg=[{"source_id": "t1", "source_handle": "", "target_id": "s1"}],
		)
		todo = self._make_todo("Crash before persist")
		ob = executor.enqueue_run(auto, "t1", "ToDo", todo.name, skip_checks=True)
		self.created_outboxes.append(ob)
		frappe.db.commit()

		with patch.object(executor, "_persist", side_effect=RuntimeError("simulated crash before persist")):
			executor.deliver_outbox(ob)
		self.assertEqual(self.send.call_count, 1)

		run_name = frappe.db.get_value(C.RUN_DOCTYPE, {"automation": auto}, "name")
		self.assertEqual(frappe.db.get_value(C.RUN_DOCTYPE, run_name, "status"), C.RUN_STATUS_FAILED)

		# Simulate stale outbox row left behind on worker kill + redeliver_outbox
		ob_stale = executor.enqueue_run(auto, "t1", "ToDo", todo.name, skip_checks=True)
		self.created_outboxes.append(ob_stale)
		stale_time = add_to_date(now_datetime(), minutes=-20)
		frappe.db.set_value(C.OUTBOX_DOCTYPE, ob_stale, {"status": executor.OUTBOX_STATUS_PROCESSING, "claimed_at": stale_time}, update_modified=False)
		frappe.db.commit()
		executor.redeliver_outbox()
		executor.deliver_outbox(ob_stale)
		self.assertEqual(self.send.call_count, 1)

		# Simulate stale Running run + sweep_stuck_runs
		stuck_run = frappe.get_doc({
			"doctype": C.RUN_DOCTYPE,
			"automation": auto,
			"trigger_id": "t1",
			"status": "Running",
			"reference_doctype": "ToDo",
			"reference_name": todo.name,
			"context": json.dumps({"event_version": str(todo.modified)}),
			"log": "[]",
		}).insert(ignore_permissions=True, ignore_links=True)
		frappe.db.set_value(C.RUN_DOCTYPE, stuck_run.name, "modified", add_to_date(now_datetime(), minutes=-60), update_modified=False)
		frappe.db.commit()
		executor.sweep_stuck_runs()
		self.assertEqual(frappe.db.get_value(C.RUN_DOCTYPE, stuck_run.name, "status"), C.RUN_STATUS_FAILED)

		# retry_run on the failed run -> 0 extra calls
		retry_res = api.retry_run(run_name)
		self.created_outboxes.append(retry_res["name"])
		frappe.db.commit()
		executor.deliver_outbox(retry_res["name"])
		self.assertEqual(self.send.call_count, 1)

	def test_stale_sending_then_retry_run_uses_same_idempotency_key(self):
		"""Crash during call (stale Sending) -> retry_run sends 1 call with original idempotency key; 2nd retry sends 0."""
		auto = self._make_automation(
			"stale-sending",
			triggers_cfg=[{"trigger_id": "t1", "trigger_type": C.DOCUMENT_EVENT, "reference_doctype": "ToDo", "doc_event": "After Save"}],
			steps_cfg=[self._webhook_step("s1")],
			edges_cfg=[{"source_id": "t1", "source_handle": "", "target_id": "s1"}],
		)
		todo = self._make_todo("Stale sending")
		event_version = str(todo.modified)
		expected_key = L.build_delivery_key(auto, "s1", "ToDo", todo.name, event_version)

		failed_run = frappe.get_doc({
			"doctype": C.RUN_DOCTYPE,
			"automation": auto,
			"trigger_id": "t1",
			"status": C.RUN_STATUS_FAILED,
			"reference_doctype": "ToDo",
			"reference_name": todo.name,
			"context": json.dumps({"value": "", "discriminator": "", "event_version": event_version}),
			"log": "[]",
		}).insert(ignore_permissions=True, ignore_links=True)

		# Insert stale Sending ledger row
		L.claim(expected_key, automation=auto, step_id="s1", reference_doctype="ToDo", reference_name=todo.name, run=failed_run.name)
		stale_claimed = add_to_date(now_datetime(), seconds=-(C.WEBHOOK_SENDING_STALE_SECONDS + 30))
		frappe.db.set_value(C.WEBHOOK_DELIVERY_DOCTYPE, expected_key, "claimed_at", stale_claimed, update_modified=False)
		frappe.db.commit()

		# Bump doc.modified so we also prove retry_run keeps the original event_version, not new modified
		frappe.db.set_value("ToDo", todo.name, "modified", add_to_date(todo.modified, seconds=15), update_modified=False)
		frappe.db.commit()

		res1 = api.retry_run(failed_run.name)
		self.created_outboxes.append(res1["name"])
		frappe.db.commit()
		executor.deliver_outbox(res1["name"])
		self.assertEqual(self.send.call_count, 1)

		sent_headers = self.send.call_args.kwargs.get("app_headers") or {}
		self.assertEqual(sent_headers.get(C.HDR_IDEMPOTENCY), expected_key)
		self.assertEqual(frappe.db.get_value(C.WEBHOOK_DELIVERY_DOCTYPE, expected_key, "state"), C.WEBHOOK_STATE_SENT)

		# Second retry_run -> 0 calls
		res2 = api.retry_run(failed_run.name)
		self.created_outboxes.append(res2["name"])
		frappe.db.commit()
		executor.deliver_outbox(res2["name"])
		self.assertEqual(self.send.call_count, 1)

	def test_retry_run_skips_webhook_already_sent(self):
		"""retry_run on a failed run whose webhook step is Sent makes 0 calls for that step."""
		auto = self._make_automation(
			"retry-sent",
			triggers_cfg=[{"trigger_id": "t1", "trigger_type": C.DOCUMENT_EVENT, "reference_doctype": "ToDo", "doc_event": "After Save"}],
			steps_cfg=[
				self._webhook_step("s1"),
				{"step_id": "s2", "step_type": C.UPDATE_FIELD, "update_field": "status", "update_value": "Closed"},
			],
			edges_cfg=[
				{"source_id": "t1", "source_handle": "", "target_id": "s1"},
				{"source_id": "s1", "source_handle": "", "target_id": "s2"},
			],
		)
		todo = self._make_todo("Retry sent")
		# Run s1 succeeds; make s2 fail by using a broken Update Field or forcing run Failed
		run_name = executor.run_automation(auto, "t1", "ToDo", todo.name, skip_checks=True)
		self.assertEqual(self.send.call_count, 1)
		frappe.db.set_value(C.RUN_DOCTYPE, run_name, "status", C.RUN_STATUS_FAILED, update_modified=False)
		frappe.db.commit()

		res = api.retry_run(run_name)
		self.created_outboxes.append(res["name"])
		frappe.db.commit()
		executor.deliver_outbox(res["name"])
		self.assertEqual(self.send.call_count, 1)

	def test_two_paths_join_into_one_webhook_step_sends_once(self):
		"""Two parallel paths joining into one Send Webhook step make 1 call."""
		auto = self._make_automation(
			"join-paths",
			triggers_cfg=[{"trigger_id": "t1", "trigger_type": C.DOCUMENT_EVENT, "reference_doctype": "ToDo", "doc_event": "After Save"}],
			steps_cfg=[
				{"step_id": "s_a", "step_type": C.UPDATE_FIELD, "update_field": "status", "update_value": "Open"},
				{"step_id": "s_b", "step_type": C.UPDATE_FIELD, "update_field": "priority", "update_value": "Low"},
				self._webhook_step("s_join"),
			],
			edges_cfg=[
				{"source_id": "t1", "source_handle": "", "target_id": "s_a"},
				{"source_id": "t1", "source_handle": "", "target_id": "s_b"},
				{"source_id": "s_a", "source_handle": "", "target_id": "s_join"},
				{"source_id": "s_b", "source_handle": "", "target_id": "s_join"},
			],
		)
		todo = self._make_todo("Join paths")
		executor.run_automation(auto, "t1", "ToDo", todo.name, skip_checks=True)
		self.assertEqual(self.send.call_count, 1)

	def test_same_url_in_two_automations_sends_twice(self):
		"""Same URL in two different automations for the same record makes 2 calls."""
		auto1 = self._make_automation(
			"same-url-1",
			triggers_cfg=[{"trigger_id": "t1", "trigger_type": C.DOCUMENT_EVENT, "reference_doctype": "ToDo", "doc_event": "After Save"}],
			steps_cfg=[self._webhook_step("s1", url=URL)],
			edges_cfg=[{"source_id": "t1", "source_handle": "", "target_id": "s1"}],
		)
		auto2 = self._make_automation(
			"same-url-2",
			triggers_cfg=[{"trigger_id": "t1", "trigger_type": C.DOCUMENT_EVENT, "reference_doctype": "ToDo", "doc_event": "After Save"}],
			steps_cfg=[self._webhook_step("s1", url=URL)],
			edges_cfg=[{"source_id": "t1", "source_handle": "", "target_id": "s1"}],
		)
		todo = self._make_todo("Two automations")
		executor.run_automation(auto1, "t1", "ToDo", todo.name, skip_checks=True)
		executor.run_automation(auto2, "t1", "ToDo", todo.name, skip_checks=True)
		self.assertEqual(self.send.call_count, 2)

	def test_sent_nodes_includes_sent_ledger_row_even_when_log_lacks_it(self):
		"""_sent_nodes(retry_of) includes a webhook step_id with a Sent ledger row even if run.log is empty."""
		auto = self._make_automation(
			"sent-nodes-ledger",
			triggers_cfg=[{"trigger_id": "t1", "trigger_type": C.DOCUMENT_EVENT, "reference_doctype": "ToDo", "doc_event": "After Save"}],
			steps_cfg=[self._webhook_step("s1")],
			edges_cfg=[{"source_id": "t1", "source_handle": "", "target_id": "s1"}],
		)
		todo = self._make_todo("Sent nodes ledger")
		run = frappe.get_doc({
			"doctype": C.RUN_DOCTYPE,
			"automation": auto,
			"trigger_id": "t1",
			"status": C.RUN_STATUS_FAILED,
			"reference_doctype": "ToDo",
			"reference_name": todo.name,
			"log": "[]",
		}).insert(ignore_permissions=True, ignore_links=True)
		key = L.build_delivery_key(auto, "s1", "ToDo", todo.name, str(todo.modified))
		L.claim(key, automation=auto, step_id="s1", reference_doctype="ToDo", reference_name=todo.name, run=run.name)
		L.finish(key, C.WEBHOOK_STATE_SENT, http_status=200, run=run.name)

		sent = executor._sent_nodes(run.name)
		self.assertIn("s1", sent)
