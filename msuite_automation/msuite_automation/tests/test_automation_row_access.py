# Copyright (c) 2026, MSuite and contributors
# For license information, please see license.txt

"""Row-level target and field-permlevel permission tests for Messaging Automation (H20)."""

from __future__ import annotations

import json
from unittest.mock import patch

import frappe
from frappe.permissions import add_user_permission
from frappe.tests import IntegrationTestCase

from msuite_automation.msuite_automation.api import automations as api
from msuite_automation.msuite_automation.engine import channels, executor, notify
from msuite_core.services.permissions.roles import WA_MANAGER

SALES_USER = "Sales User"


def _make_user(email: str, roles: list[str]) -> str:
	"""Create or update a test User with the exact role list."""
	if frappe.db.exists("User", email):
		user_doc = frappe.get_doc("User", email)
		user_doc.set("roles", [{"role": r} for r in roles])
		user_doc.save(ignore_permissions=True)
	else:
		user_doc = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "AutoRow",
				"send_welcome_email": 0,
				"roles": [{"role": r} for r in roles],
			}
		).insert(ignore_permissions=True)
	return user_doc.name


class TestAutomationRowAccess(IntegrationTestCase):
	"""Verify target DocType, row-level, and permlevel access checks on automations."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.created_users = []
		cls.created_docs = []

		cls.editor_no_crm = _make_user("auto-no-crm@example.com", [WA_MANAGER])
		cls.editor_scoped_crm = _make_user("auto-scoped-crm@example.com", [WA_MANAGER, SALES_USER])
		cls.created_users.extend([cls.editor_no_crm, cls.editor_scoped_crm])

		cls.lead_allowed = frappe.get_doc(
			{
				"doctype": "CRM Lead",
				"first_name": "AllowedLead",
				"email": "allowed-secret@example.com",
				"mobile_no": "+15550001001",
				"lead_owner": cls.editor_scoped_crm,
			}
		).insert(ignore_permissions=True)
		cls.lead_denied = frappe.get_doc(
			{
				"doctype": "CRM Lead",
				"first_name": "DeniedLead",
				"email": "denied-secret@example.com",
				"mobile_no": "+15550001002",
			}
		).insert(ignore_permissions=True)
		cls.created_docs.extend([("CRM Lead", cls.lead_allowed.name), ("CRM Lead", cls.lead_denied.name)])

		add_user_permission("CRM Lead", cls.lead_allowed.name, cls.editor_scoped_crm)

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		for dt, name in reversed(getattr(cls, "created_docs", [])):
			if frappe.db.exists(dt, name):
				frappe.delete_doc(dt, name, force=True, ignore_permissions=True)
		for email in getattr(cls, "created_users", []):
			frappe.db.delete("User Permission", {"user": email})
			if frappe.db.exists("User", email):
				frappe.delete_doc("User", email, force=True, ignore_permissions=True)
		frappe.clear_cache(doctype="CRM Lead")
		super().tearDownClass()

	def tearDown(self):
		frappe.set_user("Administrator")
		super().tearDown()

	def _notify_payload(self, title: str = "Row Access Auto", body_template: str = "Lead {{ doc.first_name }}"):
		return {
			"title": title,
			"disabled": 0,
			"send_frequency": "Every time",
			"triggers": [
				{
					"trigger_id": "t1",
					"trigger_type": "Document Event",
					"reference_doctype": "CRM Lead",
					"doc_event": "After Save",
				}
			],
			"steps": [
				{
					"step_id": "s1",
					"step_type": "Send Notification",
					"notify_in_app": 1,
					"notify_push": 0,
					"notify_email": 0,
					"notify_mode": "Specific Users",
					"notify_users": json.dumps([self.editor_scoped_crm]),
					"notify_title": "Lead update",
					"notify_body": body_template,
				}
			],
			"edges": [{"source_id": "t1", "source_handle": "", "target_id": "s1"}],
		}

	def test_save_automation_denied_without_reference_doctype_read(self):
		"""Editor without CRM Lead read cannot save an automation targeting CRM Lead."""
		frappe.set_user(self.editor_no_crm)
		with self.assertRaises(frappe.PermissionError):
			api.save_automation(self._notify_payload())

	def test_executor_skips_when_owner_cannot_read_target_record(self):
		"""Owner with CRM Lead read but excluded from record R gets Skipped run and no notification."""
		frappe.set_user(self.editor_scoped_crm)
		auto_name = api.save_automation(self._notify_payload())["name"]

		with (
			patch("frappe.sendmail") as mock_sendmail,
			patch("msuite_core.services.notifications.create_notification_log") as mock_notif,
		):
			run_name = executor.run_automation(
				name=auto_name,
				trigger_id="t1",
				doctype="CRM Lead",
				docname=self.lead_denied.name,
				skip_checks=True,
			)
			self.assertTrue(run_name)
			run_status = frappe.db.get_value("Messaging Automation Run", run_name, "status")
			self.assertEqual(run_status, "Skipped")
			run_log = frappe.db.get_value("Messaging Automation Run", run_name, "log") or ""
			self.assertIn("owner_cannot_read_target", run_log)
			mock_sendmail.assert_not_called()
			mock_notif.assert_not_called()

	def test_executor_runs_for_allowed_target_record(self):
		"""Owner with read on the target record executes the automation normally."""
		frappe.set_user(self.editor_scoped_crm)
		auto_name = api.save_automation(self._notify_payload())["name"]

		with patch("msuite_core.services.notifications.create_notification_log") as mock_notif:
			run_name = executor.run_automation(
				name=auto_name,
				trigger_id="t1",
				doctype="CRM Lead",
				docname=self.lead_allowed.name,
				skip_checks=True,
			)
		self.assertTrue(run_name)
		run_log = frappe.db.get_value("Messaging Automation Run", run_name, "log")
		self.assertEqual(frappe.db.get_value("Messaging Automation Run", run_name, "status"), "Completed", run_log)
		mock_notif.assert_called_once()

	def test_notify_blanks_permlevel_1_field_for_owner_without_access(self):
		"""Notification template referencing a permlevel-1 field renders it empty when owner lacks access."""
		frappe.set_user("Administrator")
		ps = frappe.get_doc(
			{
				"doctype": "Property Setter",
				"doctype_or_field": "DocField",
				"doc_type": "CRM Lead",
				"field_name": "email",
				"property": "permlevel",
				"property_type": "Int",
				"value": "1",
			}
		).insert(ignore_permissions=True)
		frappe.clear_cache(doctype="CRM Lead")

		try:
			frappe.set_user(self.editor_scoped_crm)
			step = frappe._dict(
				notify_title="Lead {{ doc.first_name }}",
				notify_body="Email={{ doc.email }}",
				notify_route="/crm/leads/{{ doc.name }}",
			)
			rendered = notify.render_notify(step, self.lead_allowed, owner=self.editor_scoped_crm)
			self.assertEqual(rendered["title"], "Lead AllowedLead")
			self.assertEqual(rendered["body"], "Email=")
			self.assertNotIn("allowed-secret@example.com", rendered["body"])
		finally:
			frappe.set_user("Administrator")
			ps.delete(ignore_permissions=True)
			frappe.clear_cache(doctype="CRM Lead")

	def test_send_sms_authorizes_before_render_and_opt_out(self):
		"""send_sms checks SMS Account permission before rendering or checking opt-out."""
		uid = frappe.generate_hash(length=8)
		frappe.set_user("Administrator")
		sms_acc = frappe.get_doc(
			{
				"doctype": "SMS Account",
				"account_name": f"Order Auth SMS {uid}",
				"gateway": "Twilio",
				"status": "Active",
				"is_default_outgoing": 0,
			}
		).insert(ignore_permissions=True)
		try:
			automation = frappe._dict(
				name=f"MA-SMS-{uid}",
				owner=self.editor_scoped_crm,
				sms_account=sms_acc.name,
				phone_field="mobile_no",
			)
			step = frappe._dict(step_id="s1", step_type="Send SMS", sms_message="Hi {{ doc.first_name }}")
			with (
				patch.object(channels, "render_sms", wraps=channels.render_sms) as spy_render,
				patch.object(channels, "is_opted_out", return_value=True) as spy_opt_out,
			):
				with self.assertRaises(frappe.PermissionError):
					channels.send_sms(automation, step, self.lead_allowed)
				spy_render.assert_not_called()
				spy_opt_out.assert_not_called()
		finally:
			frappe.set_user("Administrator")
			if frappe.db.exists("SMS Account", sms_acc.name):
				frappe.delete_doc("SMS Account", sms_acc.name, force=True, ignore_permissions=True)

	def test_render_sms_and_render_email_redact_permlevel_1_fields(self):
		"""render_sms and render_email omit permlevel-1 fields when automation owner lacks access."""
		frappe.set_user("Administrator")
		ps_email = frappe.get_doc(
			{
				"doctype": "Property Setter",
				"doctype_or_field": "DocField",
				"doc_type": "CRM Lead",
				"field_name": "email",
				"property": "permlevel",
				"property_type": "Int",
				"value": "1",
			}
		).insert(ignore_permissions=True)
		frappe.clear_cache(doctype="CRM Lead")
		try:
			automation = frappe._dict(
				name="MA-REDACT",
				owner=self.editor_scoped_crm,
				phone_field="mobile_no",
				email_field="first_name",
			)
			lead_doc = frappe.get_doc("CRM Lead", self.lead_allowed.name)
			sms_msg = channels.render_sms(
				automation,
				frappe._dict(sms_message="Lead {{ doc.first_name }} Email={{ doc.email }}"),
				lead_doc,
			)
			self.assertIn(sms_msg["message"], ("Lead AllowedLead Email=", "Lead AllowedLead Email=None"))
			self.assertNotIn("allowed-secret@example.com", sms_msg["message"])

			email_msg = channels.render_email(
				automation,
				frappe._dict(
					email_subject="Subject {{ doc.email }}",
					email_body="Lead {{ doc.first_name }} Email={{ doc.email }}",
				),
				lead_doc,
			)
			self.assertIn(email_msg["subject"], ("Subject ", "Subject None"))
			self.assertIn(email_msg["message"], ("Lead AllowedLead Email=", "Lead AllowedLead Email=None"))
			self.assertNotIn("allowed-secret@example.com", email_msg["subject"])
			self.assertNotIn("allowed-secret@example.com", email_msg["message"])
		finally:
			frappe.set_user("Administrator")
			ps_email.delete(ignore_permissions=True)
			frappe.clear_cache(doctype="CRM Lead")

	def test_send_notification_snapshots_doc_once(self):
		"""send_notification calls _readable_doc_snapshot only once per notification render."""
		uid = frappe.generate_hash(length=8)
		ctx = frappe._dict(
			automation=frappe._dict(name=f"MA-NOTIFY-{uid}", owner=self.editor_scoped_crm),
			doc=self.lead_allowed,
			value="",
			discriminator="",
			run=f"RUN-{uid}",
			entry={},
		)
		step = frappe._dict(
			step_id="s1",
			step_type="Send Notification",
			notify_in_app=1,
			notify_push=0,
			notify_email=0,
			notify_mode="Specific Users",
			notify_users=json.dumps([self.editor_scoped_crm]),
			notify_title="Lead {{ doc.first_name }}",
			notify_body="Body {{ doc.first_name }}",
		)
		with (
			patch.object(notify, "_readable_doc_snapshot", wraps=notify._readable_doc_snapshot) as spy_snapshot,
			patch("msuite_core.services.notifications.create_notification_log"),
		):
			outcome = notify.send_notification(ctx, step)
		self.assertEqual(outcome, "sent")
		self.assertEqual(spy_snapshot.call_count, 1)


class TestChannelMessageRowAccess(IntegrationTestCase):
	"""Verify Channel Message automation runs skip when the automation owner lacks read access."""

	def tearDown(self):
		"""Roll back transaction changes and restore Administrator user."""
		frappe.db.rollback()
		frappe.set_user("Administrator")
		super().tearDown()

	def test_channel_message_run_skipped_when_owner_cannot_read(self):
		"""Owner lacking Channel Message read permission gets a Skipped run (owner_cannot_read_target)."""
		from msuite_automation.msuite_automation import constants as C
		from msuite_automation.msuite_automation.engine import webhook as W

		restricted_owner = _make_user("auto-cm-no-read@example.com", [WA_MANAGER])
		auto_name = api.save_automation(
			{
				"title": "CM Access Denied Auto",
				"disabled": 0,
				"send_frequency": C.EVERY_TIME,
				"triggers": [
					{
						"trigger_id": "t1",
						"trigger_type": C.DOCUMENT_EVENT,
						"reference_doctype": C.CHANNEL_MESSAGE_DOCTYPE,
						"doc_event": "After Insert",
					}
				],
				"steps": [
					{
						"step_id": "s1",
						"step_type": C.SEND_WEBHOOK,
						"webhook_method": "POST",
						"webhook_url": "https://hooks.example.com/cm-access",
						"webhook_body_mode": C.WEBHOOK_BODY_MODE_SNAPSHOT,
					}
				],
				"edges": [{"source_id": "t1", "source_handle": "", "target_id": "s1"}],
			}
		)["name"]
		frappe.db.set_value(C.DOCTYPE, auto_name, "owner", restricted_owner, update_modified=False)

		cm = frappe.get_doc(
			{
				"doctype": C.CHANNEL_MESSAGE_DOCTYPE,
				"channel_type": "WhatsApp",
				"direction": C.CHANNEL_MESSAGE_INSERT_DIRECTION,
				"status": "received",
				"text_content": "Secret message",
			}
		)
		cm.flags.ignore_mandatory = True
		cm.flags.suppress_side_effects = True
		cm.insert(ignore_permissions=True, ignore_links=True)

		with (
			patch.object(W, "request_capped") as mock_post,
			patch.object(W, "validate_public_url", return_value=("hooks.example.com", ["93.184.216.34"])),
		):
			run_name = executor.run_automation(
				name=auto_name,
				trigger_id="t1",
				doctype=C.CHANNEL_MESSAGE_DOCTYPE,
				docname=cm.name,
				skip_checks=True,
			)

		self.assertTrue(run_name)
		self.assertEqual(frappe.db.get_value(C.RUN_DOCTYPE, run_name, "status"), C.RUN_STATUS_SKIPPED)
		run_log = frappe.db.get_value(C.RUN_DOCTYPE, run_name, "log") or ""
		self.assertIn("owner_cannot_read_target", run_log)
		mock_post.assert_not_called()
