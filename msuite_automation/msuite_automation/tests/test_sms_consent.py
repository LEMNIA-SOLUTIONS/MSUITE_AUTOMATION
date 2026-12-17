"""Tests for automation SMS consent delegation and fallback in engine/channels.py (Batch F Task 2)."""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from msuite_automation.msuite_automation.engine import channels

CH = "msuite_automation.msuite_automation.engine.channels"


_real_channel_app = channels.channel_app


@contextmanager
def _sms_channel(module):
	"""Replace the SMS module Automation gets from its hook; ``None`` means the SMS app is not on the site."""
	with patch.object(channels, "channel_app", side_effect=lambda c: module if c == "SMS" else _real_channel_app(c)):
		yield module


@contextmanager
def _patch_canonical_sms_opt_out(return_value: bool):
	"""Give Automation an SMS channel whose opt-out check answers ``return_value``; yields that check's mock."""
	fake = MagicMock(is_opted_out=MagicMock(return_value=return_value), get_default_account=MagicMock(return_value=None))
	with _sms_channel(fake):
		yield fake.is_opted_out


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

	def test_sms_delegates_to_msuite_sms_when_installed_true(self):
		"""With msuite_sms installed, SMS is_opted_out delegates to is_sms_opted_out and returns True."""
		phone = "+919900112299"
		with (
			_patch_canonical_sms_opt_out(True) as mock_canonical,
		):
			self.assertTrue(channels.is_opted_out("SMS", phone))
			mock_canonical.assert_called_once_with(phone)

	def test_sms_delegates_to_msuite_sms_when_installed_false(self):
		"""With msuite_sms installed, SMS is_opted_out trusts is_sms_opted_out returning False."""
		phone = "+919900112298"
		self._make_contact(phone, unsubscribed_sms=1)
		with (
			_patch_canonical_sms_opt_out(False) as mock_canonical,
		):
			self.assertFalse(channels.is_opted_out("SMS", phone))
			mock_canonical.assert_called_once_with(phone)

	def test_send_sms_raises_recipient_opted_out_when_msuite_sms_flags_opt_out(self):
		"""send_sms raises RecipientOptedOut and never calls provider when msuite_sms flags opt-out."""
		phone = "+919900112297"
		automation = frappe._dict(
			name="AUTO-SMS-CONSENT",
			owner="Administrator",
			phone_field="phone",
		)
		step = frappe._dict(step_id="s1", step_type="Send SMS", sms_message="Hello")
		doc = frappe._dict(doctype="ToDo", name="TODO-CONSENT-1", phone=phone)

		with _patch_canonical_sms_opt_out(True) as mock_canonical:
			sms = channels.channel_app("SMS")
			with self.assertRaises(channels.RecipientOptedOut):
				channels.send_sms(automation, step, doc)
			mock_canonical.assert_called_once()
			sms.send_single.assert_not_called()

	def test_fallback_real_recipient_contact_unsubscribed_sms(self):
		"""Without msuite_sms, fallback finds real Recipient Contact with unsubscribed_sms=1."""
		phone = "+919900112296"
		self._make_recipient_list_contact(phone, unsubscribed_sms=1)
		with _sms_channel(None):
			self.assertTrue(channels.is_opted_out("SMS", phone))

	def test_fallback_real_contact_unsubscribed_sms(self):
		"""Without msuite_sms, fallback finds real Contact with unsubscribed_sms=1."""
		phone = "+919900112295"
		self._make_contact(phone, unsubscribed_sms=1)
		with _sms_channel(None):
			self.assertTrue(channels.is_opted_out("SMS", phone))

	def test_fallback_contact_whatsapp_only_not_sms_opted_out(self):
		"""A Contact flagged for WhatsApp only is not opted out of SMS."""
		phone = "+919900112294"
		self._make_contact(phone, unsubscribed_whatsapp=1, unsubscribed_sms=0)
		with _sms_channel(None):
			self.assertFalse(channels.is_opted_out("SMS", phone))

	def test_fallback_two_contacts_same_number_one_flagged(self):
		"""Same number on two Contacts where only one is flagged returns True."""
		phone = "+919900112293"
		self._make_contact(phone, unsubscribed_sms=0)
		self._make_contact(phone, unsubscribed_sms=1)
		with _sms_channel(None):
			self.assertTrue(channels.is_opted_out("SMS", phone))

	def test_fallback_unflagged_number_returns_false(self):
		"""A Contact with unsubscribed_sms=0 is not opted out of SMS."""
		phone = "+919900112292"
		self._make_contact(phone, unsubscribed_sms=0)
		with _sms_channel(None):
			self.assertFalse(channels.is_opted_out("SMS", phone))

	def test_fallback_opt_in_clears_opt_out(self):
		"""Clearing unsubscribed_sms on Contact makes fallback return False."""
		phone = "+919900112291"
		contact = self._make_contact(phone, unsubscribed_sms=1)
		with _sms_channel(None):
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
			_sms_channel(None),
			patch("frappe.db.exists", side_effect=fake_exists),
		):
			self.assertFalse(channels.is_opted_out("SMS", phone))

	def test_fallback_edge_inputs_never_raise(self):
		"""Blank, None, spaces/dashes, leading 00, no country code, and emoji/letters never raise."""
		with _sms_channel(None):
			for bad_input in (None, "", "   ", "+91 99001-12289", "00919900112289", "9900112289", "😀abc"):
				self.assertFalse(channels.is_opted_out("SMS", bad_input))

	def test_whatsapp_branch_unchanged_real_contact(self):
		"""WhatsApp branch still checks Contact.unsubscribed_whatsapp without calling msuite_sms."""
		phone = "+919900112288"
		self._make_contact(phone, unsubscribed_whatsapp=1)
		with (
			_patch_canonical_sms_opt_out(False) as mock_canonical,
		):
			self.assertTrue(channels.is_opted_out("WhatsApp", phone))
			mock_canonical.assert_not_called()

	def test_email_branch_unchanged_real_contact(self):
		"""Email branch still checks Contact.unsubscribed_email without calling msuite_sms."""
		email = f"consent-{frappe.generate_hash(length=6)}@example.com"
		self._make_contact("+919900112287", unsubscribed_email=1, email_id=email)
		with (
			patch(f"{CH}.channel_app", return_value=None),
			_patch_canonical_sms_opt_out(False) as mock_canonical,
		):
			self.assertTrue(channels.is_opted_out("Email", email))
			mock_canonical.assert_not_called()


class TestSmsChannelHook(IntegrationTestCase):
	def test_the_sms_channel_is_found_through_the_real_hook(self):
		"""No mocks: the hook the SMS app registers resolves to a module with what Automation calls."""
		if "msuite_sms" not in frappe.get_installed_apps():
			self.skipTest("msuite_sms is not installed on this site")

		sms = channels.channel_app("SMS")

		for name in ("is_opted_out", "get_default_account", "authorize_account", "send_single"):
			self.assertTrue(callable(getattr(sms, name, None)), name)


class TestSendSmsAccountChecks(IntegrationTestCase):
	"""send_sms authorizes the SMS account through the SMS channel Automation gets from its hook."""

	def _send(self, sms, account=None):
		automation = frappe._dict(name="AUTO-SMS", owner="owner@example.com", phone_field="phone", sms_account=account)
		step = frappe._dict(step_id="s1", step_type="Send SMS", sms_message="Hi")
		doc = frappe._dict(doctype="ToDo", name="TODO-1", phone="+919900112200")
		with _sms_channel(sms), patch.object(channels, "is_opted_out", return_value=False), patch.object(
			channels, "resolve_phone", return_value="+919900112200"
		), patch.object(channels, "render_sms", return_value={"to": "+919900112200", "message": "Hi"}):
			if sms is not None:
				sms.send_single.return_value = MagicMock(ok=True)
			return channels.send_sms(automation, step, doc)

	def test_a_named_account_is_authorized_for_the_automation_owner(self):
		sms = MagicMock()

		self.assertTrue(self._send(sms, account="SMS-1"))

		sms.authorize_account.assert_called_once_with("SMS-1", user="owner@example.com")
		sms.get_default_account.assert_not_called()
		sms.send_single.assert_called_once()

	def test_without_a_named_account_the_default_is_authorized(self):
		sms = MagicMock(get_default_account=MagicMock(return_value="SMS-DEFAULT"))

		self._send(sms)

		sms.authorize_account.assert_called_once_with("SMS-DEFAULT", user="owner@example.com")

	def test_no_account_anywhere_needs_read_permission_on_sms_account(self):
		sms = MagicMock(get_default_account=MagicMock(return_value=None))

		with patch("frappe.has_permission", return_value=False), self.assertRaises(frappe.PermissionError):
			self._send(sms)

	def test_a_refused_authorization_stops_the_send(self):
		sms = MagicMock(authorize_account=MagicMock(side_effect=frappe.PermissionError))

		with self.assertRaises(frappe.PermissionError):
			self._send(sms, account="SMS-1")

	def test_without_the_sms_app_the_send_fails_before_rendering_or_checking_opt_out(self):
		automation = frappe._dict(name="AUTO-SMS", owner="owner@example.com", phone_field="phone", sms_account="SMS-1")
		step = frappe._dict(step_id="s1", step_type="Send SMS", sms_message="Hi")
		doc = frappe._dict(doctype="ToDo", name="TODO-1", phone="+919900112200")

		with _sms_channel(None), patch.object(channels, "render_sms") as render, patch.object(
			channels, "is_opted_out"
		) as opted_out:
			with self.assertRaises(RuntimeError):
				channels.send_sms(automation, step, doc)

		render.assert_not_called()
		opted_out.assert_not_called()


class TestSaveWithoutSmsChannel(IntegrationTestCase):
	"""Saving an automation that names an SMS Account must not skip the permission check when the channel is missing."""

	def _doc(self, **values):
		doc = frappe.new_doc("Messaging Automation")
		doc.sms_account = values.get("sms_account")
		return doc

	def test_a_named_account_without_the_channel_needs_read_permission_on_sms_account(self):
		with _sms_channel(None), patch("frappe.db.exists", return_value=True), patch(
			"frappe.has_permission", return_value=False
		), self.assertRaises(frappe.PermissionError):
			self._doc(sms_account="SMS-1")._validate_access_permissions()

	def test_a_permitted_user_saves(self):
		with _sms_channel(None), patch("frappe.db.exists", return_value=True), patch("frappe.has_permission", return_value=True):
			self._doc(sms_account="SMS-1")._validate_access_permissions()

	def test_no_sms_account_anywhere_asks_nothing(self):
		with _sms_channel(None), patch("frappe.has_permission", return_value=False):
			self._doc()._validate_access_permissions()
