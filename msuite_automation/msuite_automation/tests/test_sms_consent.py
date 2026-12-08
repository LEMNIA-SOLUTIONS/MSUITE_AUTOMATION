"""Tests for automation SMS consent delegation and fallback in engine/channels.py (Batch F Task 2)."""

from __future__ import annotations

import importlib
import sys
import types
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from msuite_automation.msuite_automation.engine import channels

CH = "msuite_automation.msuite_automation.engine.channels"


@contextmanager
def _patch_canonical_sms_opt_out(return_value: bool):
	"""Patch ``msuite_sms.sms.services.consent.is_sms_opted_out`` without editing msuite_sms.

	Args:
		return_value: Boolean value the patched ``is_sms_opted_out`` should return.

	Yields:
		MagicMock: The mock replacing ``is_sms_opted_out``.
	"""
	mod_name = "msuite_sms.sms.services.consent"
	try:
		importlib.import_module(mod_name)
	except ModuleNotFoundError:
		stub = types.ModuleType(mod_name)
		stub.is_sms_opted_out = MagicMock(return_value=return_value)
		with patch.dict(sys.modules, {mod_name: stub}):
			yield stub.is_sms_opted_out
		return

	with patch(f"{mod_name}.is_sms_opted_out", return_value=return_value) as mock_fn:
		yield mock_fn


class TestAutomationSmsConsent(IntegrationTestCase):
	"""Verify SMS opt-out delegation to msuite_sms and fallback with real DB records."""

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		self.created_contacts: list[str] = []
		self.created_lists: list[str] = []

	def tearDown(self):
		for name in self.created_contacts:
			if frappe.db.exists("Contact", name):
				frappe.delete_doc("Contact", name, force=True, ignore_permissions=True)
		for name in self.created_lists:
			if frappe.db.exists("Recipient List", name):
				frappe.delete_doc("Recipient List", name, force=True, ignore_permissions=True)
		frappe.db.rollback()
		super().tearDown()

	def _make_contact(
		self,
		phone_e164: str,
		*,
		unsubscribed_sms: int = 0,
		unsubscribed_whatsapp: int = 0,
		unsubscribed_email: int = 0,
		email_id: str | None = None,
	):
		"""Create and track a real Contact row for consent tests."""
		doc = frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": f"ConsentTest-{frappe.generate_hash(length=6)}",
				"phone_e164": phone_e164,
				"mobile_no": phone_e164,
				"phone_nos": [{"phone": phone_e164, "is_primary_mobile_no": 1}],
				"unsubscribed_sms": unsubscribed_sms,
				"unsubscribed_whatsapp": unsubscribed_whatsapp,
				"unsubscribed_email": unsubscribed_email,
				**(
					{
						"email_id": email_id,
						"email_normalized": email_id.lower(),
						"email_ids": [{"email_id": email_id, "is_primary": 1}],
					}
					if email_id
					else {}
				),
			}
		).insert(ignore_permissions=True)
		self.created_contacts.append(doc.name)
		return doc

	def _make_recipient_list_contact(self, phone_e164: str, *, unsubscribed_sms: int = 0):
		"""Create and track a real Recipient List with one Recipient Contact row."""
		rl = frappe.get_doc(
			{
				"doctype": "Recipient List",
				"list_name": f"RL_Consent_{frappe.generate_hash(length=6)}",
				"default_region": "IN",
				"source": "Manual",
				"contacts": [
					{
						"full_name": "Consent List Contact",
						"raw_phone": phone_e164,
						"phone_e164": phone_e164,
						"unsubscribed_sms": unsubscribed_sms,
					}
				],
			}
		).insert(ignore_permissions=True)
		self.created_lists.append(rl.name)
		return rl

	def _apps_without_sms(self) -> list[str]:
		"""Return installed apps list excluding msuite_sms."""
		return [app for app in (frappe.get_installed_apps() or []) if app != "msuite_sms"]

	def test_sms_delegates_to_msuite_sms_when_installed_true(self):
		"""With msuite_sms installed, SMS is_opted_out delegates to is_sms_opted_out and returns True."""
		phone = "+919900112299"
		apps = list(set((frappe.get_installed_apps() or []) + ["msuite_sms"]))
		with (
			patch("frappe.get_installed_apps", return_value=apps),
			_patch_canonical_sms_opt_out(True) as mock_canonical,
		):
			self.assertTrue(channels.is_opted_out("SMS", phone))
			mock_canonical.assert_called_once_with(phone)

	def test_sms_delegates_to_msuite_sms_when_installed_false(self):
		"""With msuite_sms installed, SMS is_opted_out trusts is_sms_opted_out returning False."""
		phone = "+919900112298"
		self._make_contact(phone, unsubscribed_sms=1)
		apps = list(set((frappe.get_installed_apps() or []) + ["msuite_sms"]))
		with (
			patch("frappe.get_installed_apps", return_value=apps),
			_patch_canonical_sms_opt_out(False) as mock_canonical,
		):
			self.assertFalse(channels.is_opted_out("SMS", phone))
			mock_canonical.assert_called_once_with(phone)

	def test_send_sms_raises_recipient_opted_out_when_msuite_sms_flags_opt_out(self):
		"""send_sms raises RecipientOptedOut and never calls provider when msuite_sms flags opt-out."""
		phone = "+919900112297"
		apps = list(set((frappe.get_installed_apps() or []) + ["msuite_sms"]))
		automation = frappe._dict(
			name="AUTO-SMS-CONSENT",
			owner="Administrator",
			phone_field="phone",
		)
		step = frappe._dict(step_id="s1", step_type="Send SMS", sms_message="Hello")
		doc = frappe._dict(doctype="ToDo", name="TODO-CONSENT-1", phone=phone)

		with (
			patch("frappe.get_installed_apps", return_value=apps),
			patch("msuite_sms.sms.doctype.sms_account.sms_account.get_default_account", return_value=None),
			_patch_canonical_sms_opt_out(True) as mock_canonical,
			patch(f"{CH}._require_channel_app") as mock_channel_app,
		):
			with self.assertRaises(channels.RecipientOptedOut):
				channels.send_sms(automation, step, doc)
			mock_canonical.assert_called_once()
			mock_channel_app.assert_not_called()

	def test_fallback_real_recipient_contact_unsubscribed_sms(self):
		"""Without msuite_sms, fallback finds real Recipient Contact with unsubscribed_sms=1."""
		phone = "+919900112296"
		self._make_recipient_list_contact(phone, unsubscribed_sms=1)
		with patch("frappe.get_installed_apps", return_value=self._apps_without_sms()):
			self.assertTrue(channels.is_opted_out("SMS", phone))

	def test_fallback_real_contact_unsubscribed_sms(self):
		"""Without msuite_sms, fallback finds real Contact with unsubscribed_sms=1."""
		phone = "+919900112295"
		self._make_contact(phone, unsubscribed_sms=1)
		with patch("frappe.get_installed_apps", return_value=self._apps_without_sms()):
			self.assertTrue(channels.is_opted_out("SMS", phone))

	def test_fallback_contact_whatsapp_only_not_sms_opted_out(self):
		"""A Contact flagged for WhatsApp only is not opted out of SMS."""
		phone = "+919900112294"
		self._make_contact(phone, unsubscribed_whatsapp=1, unsubscribed_sms=0)
		with patch("frappe.get_installed_apps", return_value=self._apps_without_sms()):
			self.assertFalse(channels.is_opted_out("SMS", phone))

	def test_fallback_two_contacts_same_number_one_flagged(self):
		"""Same number on two Contacts where only one is flagged returns True."""
		phone = "+919900112293"
		self._make_contact(phone, unsubscribed_sms=0)
		self._make_contact(phone, unsubscribed_sms=1)
		with patch("frappe.get_installed_apps", return_value=self._apps_without_sms()):
			self.assertTrue(channels.is_opted_out("SMS", phone))

	def test_fallback_unflagged_number_returns_false(self):
		"""A Contact with unsubscribed_sms=0 is not opted out of SMS."""
		phone = "+919900112292"
		self._make_contact(phone, unsubscribed_sms=0)
		with patch("frappe.get_installed_apps", return_value=self._apps_without_sms()):
			self.assertFalse(channels.is_opted_out("SMS", phone))

	def test_fallback_opt_in_clears_opt_out(self):
		"""Clearing unsubscribed_sms on Contact makes fallback return False."""
		phone = "+919900112291"
		contact = self._make_contact(phone, unsubscribed_sms=1)
		with patch("frappe.get_installed_apps", return_value=self._apps_without_sms()):
			self.assertTrue(channels.is_opted_out("SMS", phone))
			contact.unsubscribed_sms = 0
			contact.save(ignore_permissions=True)
			self.assertFalse(channels.is_opted_out("SMS", phone))

	def test_fallback_missing_audience_member_table_does_not_raise(self):
		"""Fallback skips Audience Member cleanly when the DocType does not exist."""
		phone = "+919900112290"
		self._make_contact(phone, unsubscribed_sms=0)
		real_exists = frappe.db.exists

		def fake_exists(doctype, *args, **kwargs):
			if doctype == "DocType" and args and args[0] == "Audience Member":
				return False
			return real_exists(doctype, *args, **kwargs)

		with (
			patch("frappe.get_installed_apps", return_value=self._apps_without_sms()),
			patch("frappe.db.exists", side_effect=fake_exists),
		):
			self.assertFalse(channels.is_opted_out("SMS", phone))

	def test_fallback_edge_inputs_never_raise(self):
		"""Blank, None, spaces/dashes, leading 00, no country code, and emoji/letters never raise."""
		with patch("frappe.get_installed_apps", return_value=self._apps_without_sms()):
			for bad_input in (None, "", "   ", "+91 99001-12289", "00919900112289", "9900112289", "😀abc"):
				self.assertFalse(channels.is_opted_out("SMS", bad_input))

	def test_whatsapp_branch_unchanged_real_contact(self):
		"""WhatsApp branch still checks Contact.unsubscribed_whatsapp without calling msuite_sms."""
		phone = "+919900112288"
		self._make_contact(phone, unsubscribed_whatsapp=1)
		apps = list(set((frappe.get_installed_apps() or []) + ["msuite_sms"]))
		with (
			patch("frappe.get_installed_apps", return_value=apps),
			_patch_canonical_sms_opt_out(False) as mock_canonical,
		):
			self.assertTrue(channels.is_opted_out("WhatsApp", phone))
			mock_canonical.assert_not_called()

	def test_email_branch_unchanged_real_contact(self):
		"""Email branch still checks Contact.unsubscribed_email without calling msuite_sms."""
		email = f"consent-{frappe.generate_hash(length=6)}@example.com"
		self._make_contact("+919900112287", unsubscribed_email=1, email_id=email)
		apps = list(set((frappe.get_installed_apps() or []) + ["msuite_sms"]))
		with (
			patch("frappe.get_installed_apps", return_value=apps),
			patch(f"{CH}.channel_app", return_value=None),
			_patch_canonical_sms_opt_out(False) as mock_canonical,
		):
			self.assertTrue(channels.is_opted_out("Email", email))
			mock_canonical.assert_not_called()
