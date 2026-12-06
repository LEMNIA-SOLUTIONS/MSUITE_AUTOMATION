"""D4 role-gate tests for msuite_automation (real users, mocked external calls)."""

from __future__ import annotations

import uuid

import frappe
from frappe.tests import IntegrationTestCase
from msuite_core.services.permissions.roles import ADMIN, WA_MANAGER, WA_USER

from msuite_automation.msuite_automation.api import automations as automations_api
from msuite_automation.msuite_automation.engine import notify


def _make_user(prefix: str, role: str | None = None) -> str:
	email = f"d4-auto-{prefix}-{uuid.uuid4().hex[:8]}@example.com"
	prev = getattr(frappe.flags, "in_import", False)
	frappe.flags.in_import = True
	try:
		doc = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": prefix[:20],
				"send_welcome_email": 0,
			}
		)
		if role:
			doc.append("roles", {"role": role})
		doc.insert(ignore_permissions=True)
	finally:
		frappe.flags.in_import = prev
	return email


class TestD4AutomationRoleGates(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.created_users: list[str] = []
		cls.wa_manager = _make_user("wa-mgr", WA_MANAGER)
		cls.wa_user = _make_user("wa-usr", WA_USER)
		cls.msuite_admin = _make_user("ms-admin", ADMIN)
		cls.no_role = _make_user("no-role", None)
		cls.created_users.extend([cls.wa_manager, cls.wa_user, cls.msuite_admin, cls.no_role])

		cls.automation = frappe.get_doc(
			{
				"doctype": "Messaging Automation",
				"title": f"D4 Auto {uuid.uuid4().hex[:6]}",
				"disabled": 1,
			}
		).insert(ignore_permissions=True)

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		if frappe.db.exists("Messaging Automation", cls.automation.name):
			frappe.delete_doc("Messaging Automation", cls.automation.name, ignore_permissions=True, force=True)
		for email in cls.created_users:
			if frappe.db.exists("User", email):
				frappe.delete_doc("User", email, ignore_permissions=True, force=True)
		super().tearDownClass()

	def tearDown(self):
		frappe.set_user("Administrator")
		super().tearDown()

	def test_readable_doc_snapshot_allows_msuite_admin_permlevel_fields(self):
		# Social Account has permlevel-1 secret fields (e.g. access_token)
		doc_dict = {
			"doctype": "Social Account",
			"account_name": "D4 Test Social",
			"access_token": "secret-token-value",
		}
		admin_snap = notify._readable_doc_snapshot(doc_dict, owner=self.msuite_admin)
		self.assertEqual(admin_snap.get("access_token"), "secret-token-value")

		user_snap = notify._readable_doc_snapshot(doc_dict, owner=self.wa_user)
		self.assertNotIn("access_token", user_snap)

		norole_snap = notify._readable_doc_snapshot(doc_dict, owner=self.no_role)
		self.assertNotIn("access_token", norole_snap)

	def test_automation_write_endpoints_gate_manager_vs_user_and_norole(self):
		for caller in (self.wa_user, self.no_role):
			frappe.set_user(caller)
			with self.assertRaises(frappe.PermissionError):
				automations_api.toggle_automation(self.automation.name, 1)
			self.assertEqual(
				frappe.db.get_value("Messaging Automation", self.automation.name, "disabled"),
				1,
			)
			with self.assertRaises(frappe.PermissionError):
				automations_api.duplicate_automation(self.automation.name)
			with self.assertRaises(frappe.PermissionError):
				automations_api.save_automation({"title": "D4 Should Fail", "disabled": 1})

		frappe.set_user(self.wa_manager)
		saved = automations_api.save_automation(
			{"name": self.automation.name, "title": f"{self.automation.title} Updated", "disabled": 1}
		)
		self.assertEqual(saved["name"], self.automation.name)
		res = automations_api.toggle_automation(self.automation.name, 0)
		self.assertEqual(res["disabled"], 1)
		dup = automations_api.duplicate_automation(self.automation.name)
		self.assertTrue(frappe.db.exists("Messaging Automation", dup["name"]))
		frappe.set_user("Administrator")
		frappe.delete_doc("Messaging Automation", dup["name"], ignore_permissions=True, force=True)
