"""Phase 3 Round 1 correctness tests for msuite_automation (M8, M43, M44)."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, now_datetime

from msuite_automation.msuite_automation.api import automations as api
from msuite_automation.msuite_automation.constants import (
	OUTBOX_DOCTYPE,
	RUN_DOCTYPE,
	RUN_STATUS_FAILED,
	SCHEDULE,
	SEND_SMS,
	SEND_WHATSAPP,
)
from msuite_automation.msuite_automation.engine import executor


class TestM8OutboxDurability(unittest.TestCase):
	def setUp(self):
		super().setUp()
		frappe.db.delete(OUTBOX_DOCTYPE)
		self._created_runs: list[str] = []

	def tearDown(self):
		frappe.db.rollback()
		for run_name in self._created_runs:
			if frappe.db.exists(RUN_DOCTYPE, run_name):
				frappe.delete_doc(RUN_DOCTYPE, run_name, force=True, ignore_permissions=True)
		frappe.db.delete(OUTBOX_DOCTYPE)
		frappe.db.commit()
		super().tearDown()

	def test_outbox_and_run_schema_have_claim_and_idempotency_fields(self):
		outbox_meta = frappe.get_meta(OUTBOX_DOCTYPE)
		self.assertTrue(outbox_meta.has_field("status"), "Outbox missing status field")
		self.assertTrue(outbox_meta.has_field("claimed_at"), "Outbox missing claimed_at field")
		status_opts = (outbox_meta.get_field("status").options or "").splitlines()
		self.assertIn("Pending", status_opts)
		self.assertIn("Processing", status_opts)

		run_meta = frappe.get_meta(RUN_DOCTYPE)
		self.assertTrue(run_meta.has_field("idempotency_key"), "Run missing idempotency_key field")

	def test_deliver_outbox_keeps_row_on_exception_and_deletes_after_run(self):
		row = frappe.get_doc(
			{
				"doctype": OUTBOX_DOCTYPE,
				"payload": json.dumps({"name": "A", "trigger_id": "t1", "doctype": "ToDo", "docname": "X"}),
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()

		with patch.object(executor, "run_automation", side_effect=RuntimeError("worker boom")):
			with self.assertRaises(RuntimeError):
				executor.deliver_outbox(row.name)

		self.assertTrue(frappe.db.exists(OUTBOX_DOCTYPE, row.name), "Outbox row must not be deleted on crash")
		self.assertEqual(frappe.db.get_value(OUTBOX_DOCTYPE, row.name, "status"), "Processing")
		self.assertIsNotNone(frappe.db.get_value(OUTBOX_DOCTYPE, row.name, "claimed_at"))

		# Second delivery while Processing does nothing until re-queued
		with patch.object(executor, "run_automation") as run_mock:
			executor.deliver_outbox(row.name)
		run_mock.assert_not_called()

	def test_second_delivery_finds_existing_run_by_idempotency_key_and_does_nothing(self):
		row = frappe.get_doc(
			{
				"doctype": OUTBOX_DOCTYPE,
				"payload": json.dumps({"name": "A", "trigger_id": "t1", "doctype": "ToDo", "docname": "X"}),
			}
		).insert(ignore_permissions=True)
		existing_run = frappe.get_doc(
			{
				"doctype": RUN_DOCTYPE,
				"automation": "A",
				"trigger_id": "t1",
				"status": "Completed",
				"reference_doctype": "ToDo",
				"reference_name": "X",
				"idempotency_key": row.name,
			}
		).insert(ignore_permissions=True, ignore_links=True)
		self._created_runs.append(existing_run.name)
		frappe.db.commit()

		with patch.object(executor, "run_automation") as run_mock:
			executor.deliver_outbox(row.name)

		run_mock.assert_not_called()
		self.assertFalse(frappe.db.exists(OUTBOX_DOCTYPE, row.name))

	def test_redeliver_outbox_requeues_stale_processing_rows_respecting_conf(self):
		stale = frappe.get_doc(
			{
				"doctype": OUTBOX_DOCTYPE,
				"payload": json.dumps({"name": "A", "trigger_id": "t1", "doctype": "ToDo", "docname": "X"}),
				"status": "Processing",
				"claimed_at": add_to_date(now_datetime(), minutes=-20),
			}
		).insert(ignore_permissions=True)
		fresh = frappe.get_doc(
			{
				"doctype": OUTBOX_DOCTYPE,
				"payload": json.dumps({"name": "A", "trigger_id": "t1", "doctype": "ToDo", "docname": "Y"}),
				"status": "Processing",
				"claimed_at": add_to_date(now_datetime(), minutes=-2),
			}
		).insert(ignore_permissions=True)
		frappe.db.set_value(OUTBOX_DOCTYPE, stale.name, "creation", add_to_date(now_datetime(), minutes=-25), update_modified=False)
		frappe.db.commit()

		with patch.dict(frappe.conf, {"msuite_outbox_claim_timeout_minutes": 10}):
			with patch("frappe.enqueue") as enq_mock:
				executor.redeliver_outbox()

		self.assertEqual(frappe.db.get_value(OUTBOX_DOCTYPE, stale.name, "status"), "Pending")
		self.assertIsNone(frappe.db.get_value(OUTBOX_DOCTYPE, stale.name, "claimed_at"))
		self.assertEqual(frappe.db.get_value(OUTBOX_DOCTYPE, fresh.name, "status"), "Processing")
		enqueued_outboxes = [c.kwargs.get("outbox") for c in enq_mock.call_args_list]
		self.assertIn(stale.name, enqueued_outboxes)
		self.assertNotIn(fresh.name, enqueued_outboxes)


class TestM43ScheduledFilters(unittest.TestCase):
	def setUp(self):
		super().setUp()
		self._todos: list[str] = []

	def tearDown(self):
		frappe.db.rollback()
		for t in self._todos:
			if frappe.db.exists("ToDo", t):
				frappe.delete_doc("ToDo", t, force=True, ignore_permissions=True)
		frappe.db.commit()
		super().tearDown()

	def test_non_matching_prefix_does_not_starve_matching_records(self):
		# Create 4 non-matching ToDos (Priority=Low) followed by 2 matching ToDos (Priority=High)
		prefix_names = []
		for i in range(4):
			d = frappe.get_doc({"doctype": "ToDo", "description": f"M43-prefix-{i}", "priority": "Low"}).insert(ignore_permissions=True)
			self._todos.append(d.name)
			prefix_names.append(d.name)

		match_names = []
		for i in range(2):
			d = frappe.get_doc({"doctype": "ToDo", "description": f"M43-match-{i}", "priority": "High"}).insert(ignore_permissions=True)
			self._todos.append(d.name)
			match_names.append(d.name)

		auto_doc = frappe._dict(
			name="AUTO-M43-TEST",
			disabled=0,
			send_frequency="Every time",
			skip_return_documents=0,
			triggers=[
				frappe._dict(
					trigger_id="t1",
					trigger_type=SCHEDULE,
					reference_doctype="ToDo",
					condition=None,
					filter_logic="All",
				)
			],
			filters=[
				frappe._dict(trigger_id="t1", field="priority", operator="=", value="High"),
				frappe._dict(trigger_id="t1", field="description", operator="contains", value="M43-match-"),
			],
		)

		enqueued_batches = []

		def capture_enqueue(name, trigger_id, doctype, docnames):
			enqueued_batches.extend(docnames)

		with patch("frappe.get_doc", return_value=auto_doc), \
			patch.object(executor, "SCHEDULE_CEILING", 3), \
			patch.object(executor, "enqueue_batch", side_effect=capture_enqueue):
			executor.run_scheduled("AUTO-M43-TEST", trigger_id="t1")

		for m in match_names:
			self.assertIn(m, enqueued_batches, f"Matching record {m} was starved by non-matching prefix")
		for p in prefix_names:
			self.assertNotIn(p, enqueued_batches)


class TestM44ManualRetry(unittest.TestCase):
	def setUp(self):
		super().setUp()
		self._created_autos: list[str] = []
		self._created_runs: list[str] = []
		self._created_todos: list[str] = []
		frappe.db.delete(OUTBOX_DOCTYPE)

	def tearDown(self):
		frappe.db.rollback()
		for r in self._created_runs:
			if frappe.db.exists(RUN_DOCTYPE, r):
				frappe.delete_doc(RUN_DOCTYPE, r, force=True, ignore_permissions=True)
		for a in self._created_autos:
			if frappe.db.exists("Messaging Automation", a):
				frappe.delete_doc("Messaging Automation", a, force=True, ignore_permissions=True)
		for t in self._created_todos:
			if frappe.db.exists("ToDo", t):
				frappe.delete_doc("ToDo", t, force=True, ignore_permissions=True)
		frappe.db.delete(OUTBOX_DOCTYPE)
		frappe.db.commit()
		super().tearDown()

	def _make_two_step_automation(self):
		auto = frappe.get_doc(
			{
				"doctype": "Messaging Automation",
				"title": f"M44 Test {frappe.generate_hash(length=6)}",
				"disabled": 0,
				"send_frequency": "Every time",
				"triggers": [
					{
						"trigger_id": "t1",
						"trigger_type": "Document Event",
						"doc_event": "After Insert",
						"reference_doctype": "ToDo",
					}
				],
				"steps": [
					{
						"step_id": "s_sms",
						"step_type": SEND_SMS,
						"message_body": "Hello",
					},
					{
						"step_id": "s_wa",
						"step_type": SEND_WHATSAPP,
						"template": "dummy_tpl",
					},
				],
				"edges": [
					{"source_id": "t1", "target_id": "s_sms"},
					{"source_id": "s_sms", "target_id": "s_wa"},
				],
			}
		).insert(ignore_permissions=True, ignore_links=True)
		self._created_autos.append(auto.name)
		return auto

	def test_retry_skips_already_sent_sms_step_and_runs_failed_whatsapp_step(self):
		frappe.set_user("Administrator")
		auto = self._make_two_step_automation()
		todo = frappe.get_doc({"doctype": "ToDo", "description": "M44 test"}).insert(ignore_permissions=True)
		self._created_todos.append(todo.name)

		failed_run = frappe.get_doc(
			{
				"doctype": RUN_DOCTYPE,
				"automation": auto.name,
				"trigger_id": "t1",
				"status": RUN_STATUS_FAILED,
				"reference_doctype": "ToDo",
				"reference_name": todo.name,
				"context": json.dumps({"value": "", "discriminator": ""}),
				"log": json.dumps(
					[
						{"path_id": "p1", "node_id": "s_sms", "step_id": "s_sms", "step_type": SEND_SMS, "result": "sent", "outcome_status": "sent"},
						{"path_id": "p1", "node_id": "s_wa", "step_id": "s_wa", "step_type": SEND_WHATSAPP, "result": "error", "outcome_status": "error", "error": "timeout"},
					]
				),
			}
		).insert(ignore_permissions=True, ignore_links=True)
		self._created_runs.append(failed_run.name)
		frappe.db.commit()

		with patch("frappe.enqueue"), \
			patch("msuite_automation.msuite_automation.engine.steps.channels.send_sms", return_value={"ok": True}) as sms_mock, \
			patch("msuite_automation.msuite_automation.engine.steps.channels.send_whatsapp", return_value={"ok": True}) as wa_mock:
			res = api.retry_run(failed_run.name)
			executor.deliver_outbox(res["name"])

		sms_mock.assert_not_called()
		wa_mock.assert_called_once()

	def test_retry_cap_enforced_with_clear_error(self):
		frappe.set_user("Administrator")
		auto = self._make_two_step_automation()
		todo = frappe.get_doc({"doctype": "ToDo", "description": "M44 cap test"}).insert(ignore_permissions=True)
		self._created_todos.append(todo.name)

		failed_run = frappe.get_doc(
			{
				"doctype": RUN_DOCTYPE,
				"automation": auto.name,
				"trigger_id": "t1",
				"status": RUN_STATUS_FAILED,
				"reference_doctype": "ToDo",
				"reference_name": todo.name,
				"context": json.dumps({"value": ""}),
			}
		).insert(ignore_permissions=True, ignore_links=True)
		self._created_runs.append(failed_run.name)
		frappe.db.commit()

		with patch.dict(frappe.conf, {"msuite_automation_max_manual_retries": 2}), \
			patch("frappe.enqueue"):
			api.retry_run(failed_run.name)
			api.retry_run(failed_run.name)
			with self.assertRaises(frappe.ValidationError) as ctx:
				api.retry_run(failed_run.name)
		self.assertIn("2", str(ctx.exception))
