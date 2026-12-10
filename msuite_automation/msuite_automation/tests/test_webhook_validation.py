# Copyright (c) 2026, MSuite and contributors
# For license information, please see license.txt

"""Tests for Send Webhook step validation, API secret masking, and duplication (Task 7)."""

from __future__ import annotations

import json
import unittest

import frappe
from frappe.utils.password import get_decrypted_password

from msuite_automation.msuite_automation import constants as C
from msuite_automation.msuite_automation.api import automations as api
from msuite_automation.msuite_automation.engine import triggers

TITLE_PREFIX = "ZZ-WH-VAL-"
VALID_URL = "https://hooks.example.com/events"
STEP_SECRET = "super-secret-signing-key-123"
HEADER_SECRET = "bearer-header-token-456"
TRIGGER_SECRET = "inbound-webhook-secret-789"
TRIGGER_HOOK_ID = "hook-id-original-001"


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
				"first_name": "WebhookVal",
				"send_welcome_email": 0,
				"roles": [{"role": r} for r in roles],
			}
		).insert(ignore_permissions=True)
	return user_doc.name


def _base_automation_dict(
	title: str = "Valid Webhook",
	step_overrides: dict | None = None,
	trigger_overrides: dict | None = None,
) -> dict:
	"""Return a valid Messaging Automation payload dict with one Send Webhook step."""
	step = {
		"step_id": "s1",
		"step_type": C.SEND_WEBHOOK,
		"webhook_method": "POST",
		"webhook_url": VALID_URL,
		"webhook_body_mode": "Record snapshot",
		"webhook_timeout": 10,
	}
	if step_overrides:
		step.update(step_overrides)

	trig = {
		"trigger_id": "t1",
		"trigger_type": C.DOCUMENT_EVENT,
		"reference_doctype": "ToDo",
		"doc_event": "After Save",
	}
	if trigger_overrides:
		trig.update(trigger_overrides)

	return {
		"doctype": C.DOCTYPE,
		"title": f"{TITLE_PREFIX}{title}",
		"disabled": 1,
		"send_frequency": "Every time",
		"triggers": [trig],
		"steps": [step],
		"edges": [{"source_id": "t1", "source_handle": "", "target_id": "s1"}],
	}


class TestWebhookValidation(unittest.TestCase):
	"""Verify Send Webhook validation rules, API secret masking, secret preservation, and duplication."""

	@classmethod
	def setUpClass(cls):
		"""Create a restricted user without Messaging Automation access."""
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.no_access_user = _make_user("wh-no-access@example.com", ["Sales User"])

	@classmethod
	def tearDownClass(cls):
		"""Remove the restricted test user."""
		frappe.set_user("Administrator")
		if frappe.db.exists("User", cls.no_access_user):
			frappe.delete_doc("User", cls.no_access_user, force=True, ignore_permissions=True)
		frappe.db.commit()
		super().tearDownClass()

	def setUp(self):
		"""Track created automations for cleanup."""
		frappe.set_user("Administrator")
		self.created_autos: list[str] = []

	def tearDown(self):
		"""Clean up created automations and clear trigger cache."""
		frappe.set_user("Administrator")
		frappe.db.rollback()
		for name in self.created_autos:
			if frappe.db.exists(C.DOCTYPE, name):
				frappe.delete_doc(C.DOCTYPE, name, force=True, ignore_permissions=True)
		triggers.clear_cache()
		frappe.db.commit()

	def _insert_auto(self, payload: dict):
		"""Insert a Messaging Automation document with plan gate bypassed."""
		doc = frappe.get_doc(payload)
		doc.flags.ignore_plan_gate = True
		doc.insert(ignore_permissions=True)
		self.created_autos.append(doc.name)
		frappe.db.commit()
		return doc

	def test_invalid_webhook_steps_rejected_with_exact_messages(self):
		"""Each invalid Send Webhook configuration raises frappe.ValidationError with the expected message."""
		cases = [
			(
				"disallowed method TRACE",
				{"webhook_method": "TRACE"},
				"Step s1: HTTP method must be one of GET, POST, PUT, PATCH, DELETE",
			),
			(
				"blank URL",
				{"webhook_url": "   "},
				"Step s1: webhook URL cannot be empty",
			),
			(
				"http scheme",
				{"webhook_url": "http://x"},
				"Step s1: webhook URL must use https:// with a valid host",
			),
			(
				"ftp scheme",
				{"webhook_url": "ftp://x"},
				"Step s1: webhook URL must use https:// with a valid host",
			),
			(
				"bad query JSON",
				{"webhook_query": "{not json"},
				"Step s1: query params must be a valid JSON object",
			),
			(
				"non-object query JSON",
				{"webhook_query": '["a", "b"]'},
				"Step s1: query params must be a valid JSON object",
			),
			(
				"bad header name",
				{"webhook_headers": [{"header_name": "Bad Name", "header_value": "v"}]},
				"Step s1: invalid header name Bad Name",
			),
			(
				"denylisted header Host",
				{"webhook_headers": [{"header_name": "Host", "header_value": "v"}]},
				"Step s1: header Host is not allowed",
			),
			(
				"denylisted prefix x-msuite-a",
				{"webhook_headers": [{"header_name": "x-msuite-a", "header_value": "v"}]},
				"Step s1: header x-msuite-a is not allowed",
			),
			(
				"21 headers exceeds max",
				{
					"webhook_headers": [
						{"header_name": f"X-H-{i}", "header_value": "v"} for i in range(21)
					]
				},
				f"Step s1: at most {C.WEBHOOK_MAX_HEADERS} headers are allowed",
			),
			(
				"duplicate headers case-insensitive",
				{
					"webhook_headers": [
						{"header_name": "X-A", "header_value": "1"},
						{"header_name": "x-a", "header_value": "2"},
					]
				},
				"Step s1: duplicate header x-a",
			),
			(
				"timeout 31 above max",
				{"webhook_timeout": 31},
				f"Step s1: timeout must be between {C.WEBHOOK_TIMEOUT_MIN_SECONDS} and {C.WEBHOOK_TIMEOUT_MAX_SECONDS} seconds",
			),
			(
				"Custom JSON without body",
				{"webhook_body_mode": "Custom JSON", "webhook_body": ""},
				"Step s1: body is required when body mode is Custom JSON",
			),
			(
				"Custom JSON with bad JSON",
				{"webhook_body_mode": "Custom JSON", "webhook_body": "{bad"},
				"Step s1: body must be a valid JSON object",
			),
			(
				"GET with Record snapshot body mode",
				{"webhook_method": "GET", "webhook_body_mode": "Record snapshot"},
				"Step s1: GET requests must use body mode None",
			),
		]
		for label, overrides, expected_msg in cases:
			with self.subTest(label=label):
				doc = frappe.get_doc(_base_automation_dict(title=label, step_overrides=overrides))
				doc.flags.ignore_plan_gate = True
				with self.assertRaises(frappe.ValidationError) as ctx:
					doc.validate()
				self.assertEqual(str(ctx.exception), expected_msg)

	def test_valid_webhook_edge_cases_accepted(self):
		"""Jinja URL, timeout 0, GET with body_mode None, and 20 headers are accepted."""
		doc_tpl = frappe.get_doc(
			_base_automation_dict(
				title="jinja-url-timeout-0",
				step_overrides={
					"webhook_url": "{{ doc.permalink }}",
					"webhook_timeout": 0,
					"webhook_query": '{"id": "{{ doc.name }}"}',
					"webhook_body_mode": "Custom JSON",
					"webhook_body": '{"msg": "{{ doc.description }}"}',
					"webhook_headers": [
						{"header_name": f"X-Custom-{i}", "header_value": "val"} for i in range(20)
					],
				},
			)
		)
		doc_tpl.flags.ignore_plan_gate = True
		doc_tpl.validate()

		doc_get = frappe.get_doc(
			_base_automation_dict(
				title="get-none",
				step_overrides={"webhook_method": "GET", "webhook_body_mode": "None"},
			)
		)
		doc_get.flags.ignore_plan_gate = True
		doc_get.validate()

	def test_get_automation_masks_all_webhook_secrets(self):
		"""get_automation replaces set webhook secrets with WEBHOOK_SECRET_MASK and never leaks raw secrets."""
		doc = self._insert_auto(
			_base_automation_dict(
				title="mask-check",
				step_overrides={
					"webhook_signing_secret": STEP_SECRET,
					"webhook_headers": [
						{"header_name": "Authorization", "header_value": HEADER_SECRET},
						{"header_name": "X-Empty", "header_value": ""},
					],
				},
				trigger_overrides={
					"trigger_type": C.WEBHOOK_TRIGGER,
					"reference_doctype": "",
					"doc_event": "",
					"webhook_hook_id": TRIGGER_HOOK_ID,
					"webhook_secret": TRIGGER_SECRET,
				},
			)
		)
		res = api.get_automation(doc.name)
		serialized = json.dumps(res, default=str)
		self.assertNotIn(STEP_SECRET, serialized)
		self.assertNotIn(HEADER_SECRET, serialized)
		self.assertNotIn(TRIGGER_SECRET, serialized)

		self.assertEqual(res["steps"][0]["webhook_signing_secret"], C.WEBHOOK_SECRET_MASK)
		self.assertEqual(res["steps"][0]["webhook_headers"][0]["header_value"], C.WEBHOOK_SECRET_MASK)
		self.assertFalse(res["steps"][0]["webhook_headers"][1].get("header_value"))
		self.assertEqual(res["triggers"][0]["webhook_secret"], C.WEBHOOK_SECRET_MASK)

	def test_save_automation_preserves_secrets_when_masked(self):
		"""Saving the masked payload from get_automation preserves all stored secrets in __Auth."""
		doc = self._insert_auto(
			_base_automation_dict(
				title="preserve-secrets",
				step_overrides={
					"webhook_signing_secret": STEP_SECRET,
					"webhook_headers": [{"header_name": "X-Token", "header_value": HEADER_SECRET}],
				},
				trigger_overrides={
					"trigger_type": C.WEBHOOK_TRIGGER,
					"reference_doctype": "",
					"doc_event": "",
					"webhook_hook_id": TRIGGER_HOOK_ID,
					"webhook_secret": TRIGGER_SECRET,
				},
			)
		)
		masked = api.get_automation(doc.name)
		self.assertEqual(masked["steps"][0]["webhook_signing_secret"], C.WEBHOOK_SECRET_MASK)

		api.save_automation(masked)
		frappe.db.commit()

		reloaded = frappe.get_doc(C.DOCTYPE, doc.name)
		self.assertEqual(
			get_decrypted_password("Automation Step", reloaded.steps[0].name, "webhook_signing_secret"),
			STEP_SECRET,
		)
		self.assertEqual(
			get_decrypted_password(
				"Automation Webhook Header",
				reloaded.steps[0].webhook_headers[0].name,
				"header_value",
			),
			HEADER_SECRET,
		)
		self.assertEqual(
			get_decrypted_password("Automation Trigger", reloaded.triggers[0].name, "webhook_secret"),
			TRIGGER_SECRET,
		)

	def test_second_save_from_stale_client_keeps_hook_id_and_secret(self):
		"""A save whose trigger row has a blank hook id and secret (stale client) must not rotate either."""
		payload = _base_automation_dict(
			title="stale-second-save",
			trigger_overrides={"trigger_type": C.WEBHOOK_TRIGGER, "reference_doctype": "", "doc_event": ""},
		)
		first = api.save_automation(payload)
		self.created_autos.append(first["name"])
		self.assertEqual(len(first["webhook_secrets"]), 1)
		stored = frappe.get_doc(C.DOCTYPE, first["name"]).triggers[0]
		hook_id = stored.webhook_hook_id
		secret = get_decrypted_password("Automation Trigger", stored.name, "webhook_secret")
		self.assertTrue(hook_id and secret)

		# The client never saw the server values, so it sends the same blank trigger fields again.
		stale = dict(payload, name=first["name"])
		second = api.save_automation(stale)
		frappe.db.commit()

		self.assertNotIn("webhook_secrets", second)
		reloaded = frappe.get_doc(C.DOCTYPE, first["name"]).triggers[0]
		self.assertEqual(reloaded.webhook_hook_id, hook_id)
		self.assertEqual(get_decrypted_password("Automation Trigger", reloaded.name, "webhook_secret"), secret)

	def test_save_rejects_nested_tables_sent_as_text_instead_of_losing_rows(self):
		"""A JSON string in webhook_headers or webhook_mappings is an error, never a silent drop."""
		for field, step_value in (
			("webhook_headers", '[{"header_name": "X-A", "header_value": "v"}]'),
			("webhook_mappings", '[{"json_path": "a", "variable_name": "b"}]'),
		):
			with self.subTest(field=field):
				payload = _base_automation_dict(title=f"text-{field}", step_overrides={field: step_value})
				with self.assertRaises(frappe.ValidationError) as ctx:
					api.save_automation(payload)
				self.assertIn(field, str(ctx.exception))

	def test_duplicate_automation_copies_step_secrets_and_clears_trigger_hook(self):
		"""duplicate_automation copies step/header secrets on server and clears Webhook trigger hook_id/secret."""
		doc = self._insert_auto(
			_base_automation_dict(
				title="dup-source",
				step_overrides={
					"webhook_signing_secret": STEP_SECRET,
					"webhook_headers": [{"header_name": "X-Api-Key", "header_value": HEADER_SECRET}],
				},
				trigger_overrides={
					"trigger_type": C.WEBHOOK_TRIGGER,
					"reference_doctype": "",
					"doc_event": "",
					"webhook_hook_id": TRIGGER_HOOK_ID,
					"webhook_secret": TRIGGER_SECRET,
				},
			)
		)
		dup_res = api.duplicate_automation(doc.name)
		self.created_autos.append(dup_res["name"])
		frappe.db.commit()

		copy_doc = frappe.get_doc(C.DOCTYPE, dup_res["name"])
		self.assertEqual(
			get_decrypted_password("Automation Step", copy_doc.steps[0].name, "webhook_signing_secret"),
			STEP_SECRET,
		)
		self.assertEqual(
			get_decrypted_password(
				"Automation Webhook Header",
				copy_doc.steps[0].webhook_headers[0].name,
				"header_value",
			),
			HEADER_SECRET,
		)
		copy_trig = copy_doc.triggers[0]
		self.assertTrue(copy_trig.webhook_hook_id)
		self.assertNotEqual(copy_trig.webhook_hook_id, TRIGGER_HOOK_ID)
		copy_secret = get_decrypted_password(
			"Automation Trigger",
			copy_trig.name,
			"webhook_secret",
		)
		self.assertTrue(copy_secret)
		self.assertNotEqual(copy_secret, TRIGGER_SECRET)
		self.assertEqual(dup_res.get("webhook_secrets"), {copy_trig.trigger_id: copy_secret})

	def test_unauthorized_user_denied_on_get_save_duplicate(self):
		"""User without Messaging Automation access is denied on get_automation, save_automation, duplicate_automation."""
		doc = self._insert_auto(_base_automation_dict(title="perm-check"))

		frappe.set_user(self.no_access_user)
		with self.assertRaises(frappe.PermissionError):
			api.get_automation(doc.name)
		with self.assertRaises(frappe.PermissionError):
			api.save_automation(_base_automation_dict(title="perm-save"))
		with self.assertRaises(frappe.PermissionError):
			api.duplicate_automation(doc.name)
