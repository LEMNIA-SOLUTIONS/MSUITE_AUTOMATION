"""Tests for the MSuite Automation Desk Workspace."""

import json
from pathlib import Path

import frappe
from frappe.desk.desktop import get_workspaces
from frappe.modules.import_file import import_file_by_path
from frappe.tests.utils import FrappeTestCase

from msuite_core.services.permissions.roles import (
	ADMIN,
	SYSTEM_MANAGER,
	WA_MANAGER,
	WA_USER,
)

WORKSPACE_NAME = "MSuite Automation"
WORKSPACE_MODULE = "MSuite Automation"
EXPECTED_ROLES = (SYSTEM_MANAGER, ADMIN, WA_MANAGER, WA_USER)
WORKSPACE_JSON_PATH = (
	Path(__file__).resolve().parents[1] / "workspace" / "msuite_automation" / "msuite_automation.json"
)
NO_ROLE_USER_EMAIL = "test_automation_no_role@example.com"
MANAGER_USER_EMAIL = "test_automation_manager@example.com"


def _ensure_test_user(email: str, roles: list[str]) -> str:
	"""Create or reset a test user with the exact given roles.

	Args:
		email: User email / docname.
		roles: Role names to assign to the user.

	Returns:
		The user's email address.
	"""
	if frappe.db.exists("User", email):
		user = frappe.get_doc("User", email)
		user.roles = []
	else:
		user = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "Workspace",
				"last_name": "Tester",
				"enabled": 1,
				"user_type": "System User",
			}
		)
	for role in roles:
		user.append("roles", {"role": role})
	user.save(ignore_permissions=True)
	return email


def _visible_workspace_names_for(user_email: str) -> set[str]:
	"""Return visible Workspace names from Frappe v16 get_workspaces() for a user.

	Args:
		user_email: User to impersonate.

	Returns:
		Set of Workspace names visible to that user.
	"""
	prev_user = frappe.session.user
	try:
		frappe.set_user(user_email)
		frappe.local.request_cache.clear()
		result = get_workspaces()
		return {page["name"] for page in result.get("pages", [])}
	finally:
		frappe.set_user(prev_user)
		frappe.local.request_cache.clear()


class TestAutomationWorkspace(FrappeTestCase):
	"""Verify the MSuite Automation Desk Workspace for backend-only installs."""

	def test_workspace_json_roles_match_constants(self):
		"""Workspace JSON roles must match msuite_core.services.permissions.roles constants."""
		self.assertTrue(
			WORKSPACE_JSON_PATH.exists(),
			f"Workspace JSON not found at {WORKSPACE_JSON_PATH}",
		)
		data = json.loads(WORKSPACE_JSON_PATH.read_text(encoding="utf-8"))
		json_roles = [row["role"] for row in data.get("roles", [])]
		self.assertEqual(set(json_roles), set(EXPECTED_ROLES))
		self.assertEqual(data.get("module"), WORKSPACE_MODULE)
		self.assertEqual(data.get("public"), 1)

	def test_workspace_exists_and_loads(self):
		"""Workspace exists after migrate and loads with frappe.get_doc."""
		self.assertTrue(frappe.db.exists("Workspace", WORKSPACE_NAME))
		doc = frappe.get_doc("Workspace", WORKSPACE_NAME)
		self.assertEqual(doc.module, WORKSPACE_MODULE)
		self.assertEqual(doc.public, 1)
		self.assertEqual(doc.is_hidden, 0)

	def test_linked_doctypes_exist_and_allow_manager_role(self):
		"""Every linked DocType in links and shortcuts exists and grants Manager role."""
		doc = frappe.get_doc("Workspace", WORKSPACE_NAME)
		linked_doctypes = {
			row.link_to
			for row in [*doc.links, *doc.shortcuts]
			if row.link_to
			and getattr(row, "link_type", None) in (None, "DocType")
			and getattr(row, "type", None) != "Card Break"
		}
		self.assertTrue(linked_doctypes, "Workspace must link at least one DocType")
		for doctype_name in sorted(linked_doctypes):
			self.assertTrue(
				frappe.db.exists("DocType", doctype_name),
				f"Linked DocType {doctype_name!r} does not exist",
			)
			meta = frappe.get_meta(doctype_name)
			perm_roles = {perm.role for perm in meta.permissions}
			self.assertIn(
				WA_MANAGER,
				perm_roles,
				f"DocType {doctype_name!r} is missing {WA_MANAGER!r} permission",
			)

	def test_workspace_visibility_by_role(self):
		"""Workspace is visible to WhatsApp Manager and hidden from a no-role user."""
		no_role_user = _ensure_test_user(NO_ROLE_USER_EMAIL, [])
		manager_user = _ensure_test_user(MANAGER_USER_EMAIL, [WA_MANAGER])

		self.assertNotIn(WORKSPACE_NAME, _visible_workspace_names_for(no_role_user))
		self.assertIn(WORKSPACE_NAME, _visible_workspace_names_for(manager_user))

	def test_reimport_creates_no_duplicates(self):
		"""Importing the Workspace JSON twice (as in repeated migrate) creates no duplicates."""
		import_file_by_path(str(WORKSPACE_JSON_PATH), force=True)
		import_file_by_path(str(WORKSPACE_JSON_PATH), force=True)
		count = frappe.db.count("Workspace", {"name": WORKSPACE_NAME})
		self.assertEqual(count, 1)
