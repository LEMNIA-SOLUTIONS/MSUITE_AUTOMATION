import json
import unittest
from unittest.mock import patch

import frappe

from msuite_automation.msuite_automation.api import automations as api


class TestAutomationsApi(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")

	def tearDown(self):
		frappe.db.rollback()

	def _payload(self, **kw):
		return {"title": "ZZ api", "disabled": 1,
			"triggers": [{"trigger_id": "t1", "trigger_type": "Field Change", "reference_doctype": "ToDo", "field": "status", "to_value": "Closed"}],
			"steps": [{"step_id": "s1", "step_type": "Send SMS", "sms_message": "hi"}],
			"edges": [{"source_id": "t1", "source_handle": "", "target_id": "s1"}], **kw}

	def test_save_and_get_round_trip(self):
		name = api.save_automation(self._payload())["name"]
		got = api.get_automation(name)
		self.assertEqual([t["to_value"] for t in got["triggers"]], ["Closed"])
		self.assertEqual([s["step_id"] for s in got["steps"]], ["s1"])
		got["steps"].append({"step_id": "s2", "step_type": "Send Email", "email_subject": "x"})
		api.save_automation(got)
		self.assertEqual(len(api.get_automation(name)["steps"]), 2)

	def test_graph_tables_round_trip(self):
		name = api.save_automation(self._payload(recipients=[{"reference_doctype": "ToDo", "phone_field": "description"}],
			notes=[{"note_id": "n1", "text": "remember", "pos_x": 10, "pos_y": 20}]))["name"]
		got = api.get_automation(name)
		self.assertEqual([(e["source_id"], e["target_id"]) for e in got["edges"]], [("t1", "s1")])
		self.assertEqual(got["recipients"][0]["phone_field"], "description")
		self.assertEqual(got["notes"][0]["text"], "remember")

	def test_save_twice_does_not_duplicate(self):
		p = self._payload()
		name = api.save_automation(p)["name"]
		p["name"] = name
		api.save_automation(p)
		self.assertEqual(frappe.db.count("Messaging Automation", {"title": "ZZ api"}), 1)

	def test_toggle_validates_activation(self):
		name = api.save_automation(self._payload(steps=[], edges=[]))["name"]
		with self.assertRaises(frappe.ValidationError):
			api.toggle_automation(name, 1)

	def test_list_summary_and_channels(self):
		name = api.save_automation(self._payload())["name"]
		row = next(r for r in api.get_automations(search="ZZ api")["items"] if r["name"] == name)
		self.assertEqual(row["when_summary"], "ToDo: Status → Closed")
		self.assertEqual(row["channels"], ["SMS"])

	def test_summary_from_trigger_rows(self):
		name = api.save_automation(self._payload(triggers=[
			{"trigger_id": "t1", "trigger_type": "Field Change", "reference_doctype": "ToDo", "field": "status", "to_value": "Closed"},
			{"trigger_id": "t2", "trigger_type": "Document Event", "reference_doctype": "Note", "doc_event": "After Save"}],
			edges=[{"source_id": "t1", "target_id": "s1"}, {"source_id": "t2", "target_id": "s1"}]))["name"]
		row = next(r for r in api.get_automations(search="ZZ api")["items"] if r["name"] == name)
		self.assertEqual(row["when_summary"], "ToDo: Status → Closed + 1 more")
		self.assertEqual(row["doctypes"], ["Note", "ToDo"])
		self.assertIn(name, [r["name"] for r in api.get_automations(reference_doctype="Note")["items"]])
		self.assertIn(name, [r["name"] for r in api.get_automations(trigger_type="Document Event")["items"]])

	def test_stats_by_trigger_rows(self):
		before = api.get_stats()
		api.save_automation(self._payload())
		after = api.get_stats()
		self.assertEqual(after["by_trigger"].get("Field Change", 0), before["by_trigger"].get("Field Change", 0) + 1)
		self.assertIn("ToDo", after["doctypes"])

	def test_list_summary_with_no_triggers(self):
		self.assertEqual(api.when_summary({"triggers": []}), "")

	def test_duplicate(self):
		name = api.save_automation(self._payload())["name"]
		copy = api.duplicate_automation(name)["name"]
		self.assertEqual(frappe.db.get_value("Messaging Automation", copy, ["title", "disabled"]), ("ZZ api (copy)", 1))

	def test_doctype_fields_delivery_note(self):
		fields = api.get_doctype_fields("Delivery Note")
		self.assertTrue(any(f["fieldname"] == "sales_order.status" for f in fields))
		self.assertFalse(any(f["fieldtype"] in ("Section Break", "Table") for f in fields))

	def test_get_ig_step_meta_matches_backend_constants(self):
		from msuite_core import constants as c
		from msuite_automation.msuite_automation import constants as automation_constants
		meta = api.get_ig_step_meta()
		self.assertEqual(meta["title_max"], c.MESSENGER_TEMPLATE_TITLE_MAX)
		self.assertEqual(meta["subtitle_max"], c.MESSENGER_TEMPLATE_SUBTITLE_MAX)
		self.assertEqual(meta["button_title_max"], c.MESSENGER_BUTTON_TITLE_MAX)
		self.assertEqual(meta["expiry_min"], automation_constants.IG_CONSENT_MIN_EXPIRY_DAYS)
		self.assertEqual(meta["expiry_default"], automation_constants.IG_CONSENT_DEFAULT_EXPIRY_DAYS)
		self.assertEqual(meta["image_source_post"], c.IG_CONSENT_IMAGE_SOURCE_POST)
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			api.get_ig_step_meta()

	def test_permission(self):
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			api.get_automations()

	def test_bulk_delete_with_missing_name(self):
		real = api.save_automation(self._payload())["name"]
		missing = "NONEXISTENT_AUTO_TEST_XYZ"
		res = api.bulk_delete_automations([real, missing])
		self.assertEqual(res["deleted"], [real])
		self.assertEqual(res["failed"], [{"name": missing, "error": "Not found"}])
		self.assertFalse(frappe.db.exists("Messaging Automation", real))
		with self.assertRaises(frappe.DoesNotExistError):
			api.delete_automation(missing)

	def _ensure_wa_manager(self):
		email = "test_wa_mgr_api@example.com"
		if not frappe.db.exists("User", email):
			u = frappe.new_doc("User")
			u.email = email
			u.first_name = "Test WA Mgr"
			u.flags.ignore_permissions = True
			u.insert()
			u.add_roles("WhatsApp Manager")
		return email

	def test_get_automation_applies_fieldlevel_read_permissions(self):
		p = self._payload()
		p["triggers"][0]["condition"] = "doc.status == 'Closed'"
		name = api.save_automation(p)["name"]
		with unittest.mock.patch.object(frappe.model.document.Document, "apply_fieldlevel_read_permissions") as mock_apply:
			api.get_automation(name)
			mock_apply.assert_called_once()

	def test_duplicate_preserves_condition_for_manager(self):
		mgr = self._ensure_wa_manager()
		frappe.set_user("Administrator")
		p = self._payload()
		p["triggers"][0]["condition"] = "doc.status == 'Closed'"
		name = api.save_automation(p)["name"]

		frappe.set_user(mgr)
		try:
			copy_name = api.duplicate_automation(name)["name"]
			frappe.set_user("Administrator")
			copy_doc = frappe.get_doc("Messaging Automation", copy_name)
			self.assertEqual(copy_doc.triggers[0].condition, "doc.status == 'Closed'")
		finally:
			frappe.set_user("Administrator")

	def test_save_ignores_condition_without_permission(self):
		mgr = self._ensure_wa_manager()
		frappe.set_user(mgr)
		try:
			p = self._payload()
			p["triggers"][0]["condition"] = "True"
			name = api.save_automation(p)["name"]
			frappe.set_user("Administrator")
			saved = frappe.get_doc("Messaging Automation", name)
			self.assertEqual(saved.triggers[0].condition, "")
		finally:
			frappe.set_user("Administrator")

	def test_save_keeps_saved_condition_without_permission(self):
		mgr = self._ensure_wa_manager()
		p = self._payload()
		p["triggers"][0]["condition"] = "doc.x"
		name = api.save_automation(p)["name"]
		frappe.set_user(mgr)
		try:
			got = api.get_automation(name)
			got["triggers"][0]["condition"] = ""
			api.save_automation(got)
			frappe.set_user("Administrator")
			saved = frappe.get_doc("Messaging Automation", name)
			self.assertEqual(saved.triggers[0].condition, "doc.x")
		finally:
			frappe.set_user("Administrator")

	def test_delete_automation_checks_delete_permission(self):
		p = self._payload()
		name = api.save_automation(p)["name"]
		with unittest.mock.patch("msuite_automation.msuite_automation.api.automations.check_delete") as mock_check_del:
			api.delete_automation(name)
			mock_check_del.assert_called_once_with("Messaging Automation")

		name2 = api.save_automation(p)["name"]
		with unittest.mock.patch("msuite_automation.msuite_automation.api.automations.check_delete") as mock_check_del:
			api.bulk_delete_automations([name2])
			mock_check_del.assert_called_once_with("Messaging Automation")

	def test_dispatched_counts_run_sends(self):
		before = api.get_stats()["dispatched"]
		name = api.save_automation(self._payload())["name"]
		for n in (2, 3):
			frappe.get_doc({"doctype": "Messaging Automation Run", "automation": name, "status": "Completed", "log": "[]",
				"sent_count": n}).insert(ignore_permissions=True, ignore_links=True)
		self.assertEqual(api.get_stats()["dispatched"], before + 5)

	def _todo(self):
		return frappe.get_doc({"doctype": "ToDo", "description": "ZZ test run"}).insert(ignore_permissions=True).name

	@patch("msuite_automation.msuite_automation.engine.channels.send_to_phone")
	def test_test_automation_dry_run(self, send):
		docname = self._todo()
		runs_before = frappe.db.count("Messaging Automation Run")
		out = api.test_automation(self._payload(), docname, "t1")
		self.assertIn("filters", out)
		self.assertEqual([s["step_id"] for s in out["steps"]], ["s1"])
		self.assertEqual(frappe.db.count("Messaging Automation Run"), runs_before)
		send.assert_not_called()

	def test_test_automation_missing_record(self):
		with self.assertRaises(frappe.DoesNotExistError):
			api.test_automation(self._payload(), "does-not-exist")

	def test_test_automation_checks_record_permission(self):
		docname = self._todo()
		frappe.set_user("Guest")
		try:
			with self.assertRaises(frappe.PermissionError):
				api.test_automation(self._payload(), docname)
		finally:
			frappe.set_user("Administrator")

	def test_test_automation_ignores_unsaved_condition_without_permission(self):
		docname = self._todo()
		with patch("frappe.model.meta.Meta.get_permlevel_access", return_value=[0]):
			out = api.test_automation(self._payload(triggers=[
				{"trigger_id": "t1", "trigger_type": "Document Event", "reference_doctype": "ToDo", "doc_event": "After Save", "condition": "False"}
			]), docname)
		self.assertTrue(out["filters"]["passed"])  # unsaved condition "False" ignored

	def test_get_runs_newest_first_and_bad_log(self):
		name = api.save_automation(self._payload())["name"]
		for i, log in enumerate(['[{"step_id": "s1", "step_type": "Send SMS", "result": "sent", "at": "x"}]', "not json"]):
			frappe.get_doc({"doctype": "Messaging Automation Run", "automation": name, "status": "Completed", "log": log,
				"sent_count": 1 - i}).insert(ignore_permissions=True, ignore_links=True)
		runs = api.get_runs(name)
		self.assertEqual(len(runs), 2)
		self.assertEqual(runs[0]["log"], [])  # newest = the corrupt one
		self.assertEqual(runs[1]["log"][0]["result"], "sent")
		self.assertEqual(len(api.get_runs(name, limit=1)), 1)

	def test_aut113_failed_run_error_in_get_runs_and_last_run(self):
		name = api.save_automation(self._payload(title="ZZ failed run test"))["name"]
		failed_log = json.dumps([
			{"step_id": "s1", "step_type": "Send SMS", "result": "sent"},
			{"step_id": "s2", "step_type": "Send WhatsApp", "result": "error", "error": "WhatsApp provider timeout"},
		])
		frappe.get_doc({
			"doctype": "Messaging Automation Run",
			"automation": name,
			"status": "Failed",
			"log": failed_log,
		}).insert(ignore_permissions=True, ignore_links=True)

		runs = api.get_runs(name)
		self.assertEqual(len(runs), 1)
		self.assertEqual(runs[0].get("error"), "WhatsApp provider timeout")

		list_res = api.get_automations(search="ZZ failed run test")
		item = next(it for it in list_res["items"] if it["name"] == name)
		self.assertIsNotNone(item.get("last_run"))
		self.assertEqual(item["last_run"].get("status"), "Failed")
		self.assertEqual(item["last_run"].get("error"), "WhatsApp provider timeout")

	def test_aut114_retry_run_validations_and_success(self):
		name = api.save_automation(self._payload(title="ZZ retry test"))["name"]

		# 1. Missing run
		with self.assertRaises(frappe.DoesNotExistError):
			api.retry_run("non_existent_run_id")

		# 2. Non-Failed run rejected
		completed_run = frappe.get_doc({
			"doctype": "Messaging Automation Run",
			"automation": name,
			"status": "Completed",
			"log": "[]",
		}).insert(ignore_permissions=True, ignore_links=True)
		with self.assertRaises(frappe.ValidationError):
			api.retry_run(completed_run.name)

		# 3. Invalid context rejected
		invalid_ctx_run = frappe.get_doc({
			"doctype": "Messaging Automation Run",
			"automation": name,
			"status": "Failed",
			"context": "",
			"log": "[]",
		}).insert(ignore_permissions=True, ignore_links=True)
		with self.assertRaises(frappe.ValidationError):
			api.retry_run(invalid_ctx_run.name)

		# 4. Successful retry calls enqueue_run with skip_checks=True and returns new run name
		frappe.db.set_value("Messaging Automation", name, "disabled", 0)
		ctx_data = {
			"value": "42", "discriminator": "disc", "doc_dict": {"field": "val"}, "phone": "+919876543210",
			"event_version": 7, "vars": {"k": "v"},
		}
		failed_run = frappe.get_doc({
			"doctype": "Messaging Automation Run",
			"automation": name,
			"trigger_id": "t1",
			"reference_doctype": "ToDo",
			"reference_name": "TD-1",
			"status": "Failed",
			"context": json.dumps(ctx_data),
			"log": json.dumps([{"result": "error", "error": "timeout"}]),
		}).insert(ignore_permissions=True, ignore_links=True)

		with patch("msuite_automation.msuite_automation.engine.executor.enqueue_run", return_value="new_run_name_123") as mock_enqueue:
			res = api.retry_run(failed_run.name)
			self.assertEqual(res, {"name": "new_run_name_123"})
			mock_enqueue.assert_called_once_with(
				name=name,
				trigger_id="t1",
				doctype="ToDo",
				docname="TD-1",
				value="42",
				discriminator="disc",
				doc_dict={"field": "val"},
				skip_checks=True,
				phone="+919876543210",
				retry=True,
				retry_of=failed_run.name,
				event_version=7,
				vars={"k": "v"},
			)

		# 5. Permission denied for guest
		with patch("msuite_automation.msuite_automation.api.automations.check_write", side_effect=frappe.PermissionError):
			with self.assertRaises(frappe.PermissionError):
				api.retry_run(failed_run.name)

	def _failed_run(self, automation, ref_name, context):
		return frappe.get_doc({
			"doctype": "Messaging Automation Run", "automation": automation, "trigger_id": "t1",
			"reference_doctype": "ToDo", "reference_name": ref_name, "status": "Failed",
			"context": json.dumps(context), "log": "[]",
		}).insert(ignore_permissions=True, ignore_links=True)

	def test_retry_run_refuses_a_paused_automation(self):
		"""A paused automation never runs, so the retry would silently do nothing: refuse with a clear message."""
		name = api.save_automation(self._payload(title="ZZ retry paused"))["name"]  # saved disabled
		run = self._failed_run(name, "TD-1", {"value": "", "doc_dict": {"name": "TD-1"}})
		with patch("msuite_automation.msuite_automation.engine.executor.enqueue_run") as enqueue:
			with self.assertRaises(frappe.ValidationError) as cm:
				api.retry_run(run.name)
			enqueue.assert_not_called()
		self.assertIn("Turn the automation on", str(cm.exception))

	def test_retry_run_refuses_when_the_record_is_gone_and_nothing_was_saved(self):
		name = api.save_automation(self._payload(title="ZZ retry gone"))["name"]
		frappe.db.set_value("Messaging Automation", name, "disabled", 0)
		run = self._failed_run(name, "ZZ-NO-SUCH-TODO", {"value": "Closed"})
		with patch("msuite_automation.msuite_automation.engine.executor.enqueue_run") as enqueue:
			with self.assertRaises(frappe.ValidationError) as cm:
				api.retry_run(run.name)
			enqueue.assert_not_called()
		self.assertIn("no longer exists", str(cm.exception))

	def test_retry_run_allows_a_deleted_record_when_the_run_saved_its_data(self):
		name = api.save_automation(self._payload(title="ZZ retry saved"))["name"]
		frappe.db.set_value("Messaging Automation", name, "disabled", 0)
		run = self._failed_run(name, "ZZ-NO-SUCH-TODO", {"value": "Closed", "doc_dict": {"doctype": "ToDo", "name": "ZZ-NO-SUCH-TODO"}})
		with patch("msuite_automation.msuite_automation.engine.executor.enqueue_run", return_value="new1"):
			self.assertEqual(api.retry_run(run.name), {"name": "new1"})

	def test_get_runs_negative_limit(self):
		name = api.save_automation(self._payload())["name"]
		runs = api.get_runs(name, limit=-1)
		self.assertIsInstance(runs, list)

	def test_aut120_get_runs_merges_channel_message_status(self):
		name = api.save_automation(self._payload(title="ZZ aut120 merge test"))["name"]
		log_data = json.dumps([
			{"step_id": "wa1", "step_type": "Send WhatsApp", "result": "sent", "message": "CM-TEST-1"},
			{"step_id": "wa2", "step_type": "Send WhatsApp", "result": "sent", "message": "CM-TEST-2"},
		])
		frappe.get_doc({
			"doctype": "Messaging Automation Run",
			"automation": name,
			"status": "Completed",
			"log": log_data,
		}).insert(ignore_permissions=True, ignore_links=True)

		real_get_all = frappe.get_all
		cm_calls = []

		def mock_get_all(doctype, *args, **kwargs):
			if doctype == "Channel Message":
				cm_calls.append((doctype, kwargs))
				return [
					{"name": "CM-TEST-1", "status": "read", "status_error": None},
					{"name": "CM-TEST-2", "status": "failed", "status_error": "User blocked sender"},
				]
			return real_get_all(doctype, *args, **kwargs)

		with patch("frappe.get_all", side_effect=mock_get_all):
			runs = api.get_runs(name)

		self.assertEqual(len(runs), 1)
		self.assertEqual(len(cm_calls), 1)
		self.assertEqual(runs[0]["log"][0]["status"], "read")
		self.assertEqual(runs[0]["log"][1]["status"], "failed")
		self.assertEqual(runs[0]["log"][1]["status_error"], "User blocked sender")

	def _run_with_message(self, title, run_status="Completed"):
		name = api.save_automation(self._payload(title=title))["name"]
		frappe.get_doc({"doctype": "Messaging Automation Run", "automation": name, "status": run_status,
			"log": json.dumps([{"step_id": "wa", "step_type": "Send WhatsApp", "result": "sent", "message": "CM-T-1"}])}
		).insert(ignore_permissions=True, ignore_links=True)
		return name

	def _get_runs_with_cm(self, name, status, error=None):
		real = frappe.get_all
		def fake(doctype, *a, **kw):
			if doctype == "Channel Message":
				return [{"name": "CM-T-1", "status": status, "status_error": error}]
			return real(doctype, *a, **kw)
		with patch("frappe.get_all", side_effect=fake):
			return api.get_runs(name)

	def test_aut120_delivery_failure_shows_run_as_failed(self):
		name = self._run_with_message("ZZ aut120 delivery failed")
		run = self._get_runs_with_cm(name, "Failed", "User blocked sender")[0]
		self.assertEqual((run["status"], run["error"], run["delivery_failed"]), ("Failed", "User blocked sender", True))

	def test_aut120_delivered_message_keeps_run_completed(self):
		name = self._run_with_message("ZZ aut120 delivered")
		run = self._get_runs_with_cm(name, "Delivered")[0]
		self.assertEqual((run["status"], run["error"], run["delivery_failed"]), ("Completed", "", False))

	def test_aut120_failed_without_reason_uses_generic_error(self):
		name = self._run_with_message("ZZ aut120 no reason")
		run = self._get_runs_with_cm(name, "Failed")[0]
		self.assertEqual(run["status"], "Failed")
		self.assertTrue(run["error"])

	def test_aut120_stored_failed_run_is_not_marked_delivery_failed(self):
		name = self._run_with_message("ZZ aut120 stored failed", run_status="Failed")
		run = self._get_runs_with_cm(name, "Failed", "x")[0]
		self.assertFalse(run["delivery_failed"])

	def test_aut123_get_runs_reads_failure_reason_from_channel_message(self):
		name = self._run_with_message("ZZ aut123 failure reason")
		real = frappe.get_all
		def fake(doctype, *a, **kw):
			if doctype == "Channel Message":
				return [{"name": "CM-T-1", "status": "failed", "status_error": None, "failure_reason": "Meta error: Phone number blocked"}]
			return real(doctype, *a, **kw)
		with patch("frappe.get_all", side_effect=fake):
			runs = api.get_runs(name)
		self.assertEqual(len(runs), 1)
		self.assertEqual(runs[0]["status"], "Failed")
		self.assertEqual(runs[0]["error"], "Meta error: Phone number blocked")
		self.assertEqual(runs[0]["log"][0]["failure_reason"], "Meta error: Phone number blocked")

	def test_aut124_get_runs_extracts_skip_reason_for_skipped_run(self):
		name = api.save_automation(self._payload(title="ZZ aut124 skipped run"))["name"]
		frappe.get_doc({
			"doctype": "Messaging Automation Run",
			"automation": name,
			"status": "Skipped",
			"log": json.dumps([{"step_id": "wa", "step_type": "Send WhatsApp", "result": "skipped: no recipient"}]),
		}).insert(ignore_permissions=True, ignore_links=True)
		runs = api.get_runs(name)
		self.assertEqual(len(runs), 1)
		self.assertEqual(runs[0]["status"], "Skipped")
		self.assertEqual(runs[0]["error"], "skipped: no recipient")

	def test_aut124_crm_deal_doctype_fields_includes_primary_contact_mobile(self):
		fields = api.get_doctype_fields("CRM Deal")
		opt = next((f for f in fields if f["fieldname"] == "primary_contact_mobile"), None)
		self.assertIsNotNone(opt)
		self.assertEqual(opt["options"], "Phone")

	def test_failed_run_channel_message_failure_reason_merged_into_error(self):
		"""CRIT-1: Stored Failed run merges Channel Message failure_reason into r['error'].

		Args:
			None.

		Returns:
			None. Asserts run error carries Channel Message failure_reason.

		Raises:
			None.

		Side Effects:
			Inserts a test automation and run in DB, cleans up via rollback in tearDown.
		"""
		name = self._run_with_message("ZZ failed with cm failure reason", run_status="Failed")
		real = frappe.get_all

		def fake(doctype, *a, **kw):
			if doctype == "Channel Message":
				return [{"name": "CM-T-1", "status": "failed", "status_error": None, "failure_reason": "Meta failure: Phone number blocked"}]
			return real(doctype, *a, **kw)

		with patch("frappe.get_all", side_effect=fake):
			runs = api.get_runs(name)
		self.assertEqual(len(runs), 1)
		self.assertEqual(runs[0]["status"], "Failed")
		self.assertIn("Meta failure: Phone number blocked", runs[0]["error"])
		self.assertFalse(runs[0]["delivery_failed"])

	def test_get_automations_last_run_skipped_carries_skip_reason(self):
		"""MED-3: get_automations last-run error for a Skipped run carries skip reason.

		Args:
			None.

		Returns:
			None. Asserts last_run error carries the skip reason.

		Raises:
			None.

		Side Effects:
			Inserts a test automation and run in DB, cleans up via rollback in tearDown.
		"""
		name = api.save_automation(self._payload(title="ZZ skipped last run"))["name"]
		frappe.get_doc({
			"doctype": "Messaging Automation Run",
			"automation": name,
			"status": "Skipped",
			"log": json.dumps([{"step_id": "s1", "step_type": "Send WhatsApp", "outcome_status": "skipped", "reason": "no recipient"}]),
		}).insert(ignore_permissions=True, ignore_links=True)
		out = api.get_automations(search="ZZ skipped last run")
		self.assertEqual(len(out["items"]), 1)
		last_run = out["items"][0]["last_run"]
		self.assertIsNotNone(last_run)
		self.assertEqual(last_run["status"], "Skipped")
		self.assertEqual(last_run["error"], "skipped: no recipient")


	def test_aut120_get_runs_empty_log_no_channel_message_query(self):
		name = api.save_automation(self._payload(title="ZZ aut120 empty log"))["name"]
		frappe.get_doc({
			"doctype": "Messaging Automation Run",
			"automation": name,
			"status": "Completed",
			"log": "[]",
		}).insert(ignore_permissions=True, ignore_links=True)

		real_get_all = frappe.get_all
		cm_calls = []

		def mock_get_all(doctype, *args, **kwargs):
			if doctype == "Channel Message":
				cm_calls.append((doctype, kwargs))
				return []
			return real_get_all(doctype, *args, **kwargs)

		with patch("frappe.get_all", side_effect=mock_get_all):
			runs = api.get_runs(name)

		self.assertEqual(len(runs), 1)
		self.assertEqual(len(cm_calls), 0)
		self.assertEqual(runs[0]["log"], [])

	def test_aut120_get_runs_permission_denied_for_guest(self):
		name = api.save_automation(self._payload())["name"]
		with patch("msuite_automation.msuite_automation.api.automations.check_read", side_effect=frappe.PermissionError):
			with self.assertRaises(frappe.PermissionError):
				api.get_runs(name)

	def test_paging_and_total_count(self):
		for i in range(3):
			api.save_automation(self._payload(title=f"ZZ page {i}"))
		first = api.get_automations(search="ZZ page", page_length=2)
		self.assertEqual((len(first["items"]), first["total_count"]), (2, 3))
		rest = api.get_automations(search="ZZ page", start=2, page_length=2)
		self.assertEqual(len(rest["items"]), 1)
		self.assertNotIn(rest["items"][0]["name"], [r["name"] for r in first["items"]])
		self.assertEqual(len(api.get_automations(search="ZZ page")["items"]), 3)  # default page_length (50) returns all 3
		self.assertEqual(len(api.get_automations(search="ZZ page", page_length=0)["items"]), 3)  # 0 falls back to default (50)
		self.assertNotIn("stats", first)

	def test_server_side_filters(self):
		name = api.save_automation(self._payload(title="ZZ filter"))["name"]
		self.assertIn(name, [r["name"] for r in api.get_automations(search="ZZ filter", trigger_type="Field Change", enabled="0", reference_doctype="ToDo")["items"]])
		self.assertEqual(api.get_automations(search="ZZ filter", enabled="1")["items"], [])
		self.assertEqual(api.get_automations(search="ZZ filter", trigger_type="Schedule")["items"], [])

	def test_get_stats_is_global(self):
		before = api.get_stats()
		api.save_automation(self._payload(title="ZZ stats"))
		after = api.get_stats()
		self.assertEqual(after["total"], before["total"] + 1)
		self.assertEqual(after["active"], before["active"])  # saved paused
		self.assertEqual(after["by_trigger"].get("Field Change", 0), before["by_trigger"].get("Field Change", 0) + 1)
		self.assertIn("ToDo", after["doctypes"])
		self.assertEqual(after["doctypes"], sorted(after["doctypes"]))

	def _channel_message_status_payload(self, step):
		"""Build a Channel Message status-change automation payload with one step."""
		return {
			"title": "ZZ cm status test",
			"disabled": 1,
			"triggers": [
				{
					"trigger_id": "t1",
					"trigger_type": "Field Change",
					"reference_doctype": "Channel Message",
					"field": "status",
					"to_value": "delivered",
				}
			],
			"steps": [step],
			"edges": [{"source_id": "t1", "source_handle": "", "target_id": step["step_id"]}],
		}

	def test_status_trigger_with_send_whatsapp_rejected(self):
		"""Channel Message status trigger with Send WhatsApp is refused with exact error message."""
		from msuite_automation.msuite_automation.constants import STATUS_TRIGGER_SEND_STEP_ERROR

		payload = self._channel_message_status_payload(
			{"step_id": "s1", "step_type": "Send WhatsApp"}
		)
		with self.assertRaises(frappe.ValidationError) as ctx:
			api.save_automation(payload)
		self.assertEqual(str(ctx.exception), STATUS_TRIGGER_SEND_STEP_ERROR)

	def test_status_trigger_with_all_forbidden_send_steps_rejected(self):
		"""All outbound channel send step types are refused behind a Channel Message status trigger."""
		from msuite_automation.msuite_automation.constants import STATUS_TRIGGER_FORBIDDEN_SEND_STEPS

		for step_type in STATUS_TRIGGER_FORBIDDEN_SEND_STEPS:
			with self.subTest(step_type=step_type):
				payload = self._channel_message_status_payload({"step_id": "s1", "step_type": step_type})
				with self.assertRaises(frappe.ValidationError):
					api.save_automation(payload)

	def _channel_message_trigger_payload(self, trigger: dict, step_type: str) -> dict:
		"""Build a one-trigger, one-step payload on ``Channel Message`` for the guard tests."""
		payload = self._channel_message_status_payload({"step_id": "s1", "step_type": step_type})
		payload["triggers"] = [{"trigger_id": "t1", "reference_doctype": "Channel Message", **trigger}]
		return payload

	def test_update_style_triggers_with_send_steps_rejected(self):
		"""Every Channel Message trigger a send can start again is refused with a send step."""
		cases = [
			{"trigger_type": "Field Change", "field": "status", "to_value": "delivered"},
			{"trigger_type": "Field Change", "field": "status_error"},
			{"trigger_type": "Document Event", "doc_event": "After Save"},
			{"trigger_type": "Document Event", "doc_event": "Before Save"},
			{"trigger_type": "Document Event", "doc_event": "Before Validate"},
		]
		for trigger in cases:
			with self.subTest(trigger=trigger):
				payload = self._channel_message_trigger_payload(trigger, "Send WhatsApp")
				with self.assertRaises(frappe.ValidationError):
					api.save_automation(payload)

	def test_update_trigger_with_webhook_allowed_on_any_event(self):
		"""Webhook steps stay allowed behind update-style triggers."""
		payload = self._channel_message_trigger_payload(
			{"trigger_type": "Document Event", "doc_event": "After Save"}, "Send Webhook"
		)
		payload["steps"][0].update(
			webhook_method="POST", webhook_url="https://hooks.example.com/save", webhook_body_mode="Record snapshot"
		)
		self.assertTrue(api.save_automation(payload)["name"])

	def test_status_trigger_with_send_webhook_allowed(self):
		"""Channel Message status trigger with Send Webhook saves cleanly."""
		payload = self._channel_message_status_payload(
			{
				"step_id": "s1",
				"step_type": "Send Webhook",
				"webhook_method": "POST",
				"webhook_url": "https://hooks.example.com/status",
				"webhook_body_mode": "Record snapshot",
			}
		)
		res = api.save_automation(payload)
		self.assertTrue(res["name"])

	def test_inbound_insert_trigger_with_send_whatsapp_allowed(self):
		"""Channel Message After Insert trigger (auto-reply) allows Send WhatsApp."""
		tpl = frappe.get_doc(
			{
				"doctype": "WhatsApp Templates",
				"template_name": "zz_cm_inbound_reply",
				"category": "UTILITY",
				"language": "en",
				"status": "APPROVED",
				"template": "Hi there",
			}
		)
		tpl.flags.ignore_permissions = True
		tpl.flags.ignore_validate = True
		with patch("msuite_whatsapp.services.templates.template_service.push_to_meta"):
			tpl.insert(ignore_permissions=True)

		payload = {
			"title": "ZZ cm inbound autoreply",
			"disabled": 1,
			"triggers": [
				{
					"trigger_id": "t1",
					"trigger_type": "Document Event",
					"reference_doctype": "Channel Message",
					"doc_event": "After Insert",
				}
			],
			"steps": [{"step_id": "s1", "step_type": "Send WhatsApp", "template": tpl.name}],
			"edges": [{"source_id": "t1", "source_handle": "", "target_id": "s1"}],
		}
		res = api.save_automation(payload)
		self.assertTrue(res["name"])

	def test_status_trigger_with_send_whatsapp_rejected_on_doc_insert(self):
		"""Desk/Document.insert() also refuses send steps behind a Channel Message status trigger."""
		from msuite_automation.msuite_automation.constants import STATUS_TRIGGER_SEND_STEP_ERROR

		payload = self._channel_message_status_payload({"step_id": "s1", "step_type": "Send WhatsApp"})
		doc = frappe.get_doc({"doctype": "Messaging Automation", **payload})
		with self.assertRaises(frappe.ValidationError) as ctx:
			doc.insert(ignore_permissions=True)
		self.assertEqual(str(ctx.exception), STATUS_TRIGGER_SEND_STEP_ERROR)
