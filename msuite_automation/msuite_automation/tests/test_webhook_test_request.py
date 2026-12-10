# Copyright (c) 2026, MSuite and contributors
# For license information, please see license.txt

"""Tests for send_test_webhook, get_webhook_step_meta, and Send Webhook dry-run preview (Task 8)."""

from __future__ import annotations

import json
import unittest
from unittest.mock import MagicMock, patch

import frappe

from msuite_core.constants import WEBHOOK_ALLOWED_METHODS
from msuite_core.utils.safe_fetch import UnsafeUrlError
from msuite_automation.msuite_automation import constants as C
from msuite_automation.msuite_automation.api import automations as api
from msuite_automation.msuite_automation.engine import preview
from msuite_automation.msuite_automation.engine import webhook as W
from msuite_automation.msuite_automation.engine.webhook_request import sign

TITLE_PREFIX = "ZZ-WH-TEST-"
VALID_URL = "https://hooks.example.com/test-event"
STORED_SIGNING_SECRET = "stored-signing-secret-xyz"
STORED_HEADER_VALUE = "Bearer stored-header-token-abc"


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
				"first_name": "WebhookTest",
				"send_welcome_email": 0,
				"roles": [{"role": r} for r in roles],
			}
		).insert(ignore_permissions=True)
	return user_doc.name


def _automation_payload(title: str = "Test Webhook", step_overrides: dict | None = None, name: str | None = None) -> dict:
	"""Build a Messaging Automation dict with one Send Webhook step."""
	step = {
		"step_id": "s1",
		"step_type": C.SEND_WEBHOOK,
		"webhook_method": "POST",
		"webhook_url": VALID_URL,
		"webhook_body_mode": "Record snapshot",
		"webhook_timeout": 10,
		"webhook_headers": [],
	}
	if step_overrides:
		step.update(step_overrides)
	payload = {
		"doctype": C.DOCTYPE,
		"title": f"{TITLE_PREFIX}{title}",
		"disabled": 1,
		"send_frequency": "Every time",
		"triggers": [
			{
				"trigger_id": "t1",
				"trigger_type": C.DOCUMENT_EVENT,
				"reference_doctype": "ToDo",
				"doc_event": "After Save",
			}
		],
		"steps": [step],
		"edges": [{"source_id": "t1", "source_handle": "", "target_id": "s1"}],
	}
	if name:
		payload["name"] = name
	return payload


class FakeCache:
	"""In-memory cache stub for testing frappe.rate_limiter.rate_limit."""

	def __init__(self):
		self.counters: dict[str, int] = {}

	def make_key(self, key, *args, **kwargs):
		return key.encode() if isinstance(key, str) else key

	def set(self, key, val, ex=None, nx=False):
		if nx and key in self.counters:
			return False
		self.counters[key] = val
		return True

	def incrby(self, key, amount=1):
		self.counters[key] = self.counters.get(key, 0) + amount
		return self.counters[key]

	def ttl(self, key):
		return 60

	def expire(self, key, ttl):
		return True

	def get_value(self, key, *args, **kwargs):
		return self.counters.get(key)

	def set_value(self, key, val, expires_in_sec=None, *args, **kwargs):
		self.counters[key] = val

	def pipeline(self):
		raise AttributeError("no pipeline")


class TestWebhookTestRequest(unittest.TestCase):
	"""Tests for send_test_webhook, get_webhook_step_meta, and Send Webhook dry-run preview."""

	@classmethod
	def setUpClass(cls):
		"""Create a restricted user without Messaging Automation access and a test ToDo record."""
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.no_access_user = _make_user("wh-test-no-access@example.com", ["Guest"])
		cls.todo = frappe.get_doc({"doctype": "ToDo", "description": "Webhook test todo"}).insert(ignore_permissions=True)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		"""Remove test user and test ToDo record."""
		frappe.set_user("Administrator")
		if frappe.db.exists("ToDo", cls.todo.name):
			frappe.delete_doc("ToDo", cls.todo.name, force=True, ignore_permissions=True)
		if frappe.db.exists("User", cls.no_access_user):
			frappe.delete_doc("User", cls.no_access_user, force=True, ignore_permissions=True)
		frappe.db.commit()
		super().tearDownClass()

	def setUp(self):
		"""Patch network calls and ensure Administrator user."""
		frappe.set_user("Administrator")
		self.send = patch.object(W, "request_capped").start()
		self.send.return_value = (200, {}, b'{"received": true}')
		self.validate = patch.object(W, "validate_public_url").start()
		self.validate.return_value = ("hooks.example.com", ["93.184.216.34"])
		self.addCleanup(patch.stopall)

	def tearDown(self):
		"""Clean up test automations and ledger rows."""
		frappe.set_user("Administrator")
		frappe.db.rollback()
		for name in frappe.get_all(C.DOCTYPE, filters={"title": ("like", f"{TITLE_PREFIX}%")}, pluck="name"):
			frappe.db.delete(C.WEBHOOK_DELIVERY_DOCTYPE, {"automation": name})
			frappe.delete_doc(C.DOCTYPE, name, force=True, ignore_permissions=True)
		frappe.db.commit()

	def test_send_test_webhook_sends_one_call_with_test_header_and_no_side_effects(self):
		"""Test request sends 1 call with X-MSuite-Test: true and writes 0 ledger or run rows."""
		ledger_before = frappe.db.count(C.WEBHOOK_DELIVERY_DOCTYPE)
		runs_before = frappe.db.count(C.RUN_DOCTYPE)
		payload = _automation_payload(
			step_overrides={
				"webhook_headers": [{"header_name": "Authorization", "header_value": STORED_HEADER_VALUE}],
				"webhook_signing_secret": STORED_SIGNING_SECRET,
			}
		)

		res = api.send_test_webhook(json.dumps(payload), "s1", docname=self.todo.name)

		self.assertEqual(self.send.call_count, 1)
		kwargs = self.send.call_args.kwargs
		self.assertEqual(kwargs["app_headers"][C.HDR_TEST], "true")
		self.assertEqual(res["verdict"], "sent")
		self.assertIsNone(res["error"])
		self.assertEqual(res["response"]["status"], 200)
		self.assertEqual(res["response"]["body"], '{"received": true}')
		self.assertIn("duration_ms", res["response"])
		self.assertEqual(res["request"]["method"], "POST")
		self.assertEqual(res["request"]["url"], VALID_URL)
		self.assertIn("Authorization", res["request"]["header_names"])
		self.assertIn(C.HDR_TEST, res["request"]["header_names"])

		# Secrets and header values must never appear in the response JSON
		dumped = json.dumps(res)
		self.assertNotIn(STORED_HEADER_VALUE, dumped)
		self.assertNotIn(STORED_SIGNING_SECRET, dumped)
		self.assertNotIn(kwargs["app_headers"][C.HDR_SIGNATURE], dumped)

		# Ledger and runs untouched
		self.assertEqual(frappe.db.count(C.WEBHOOK_DELIVERY_DOCTYPE), ledger_before)
		self.assertEqual(frappe.db.count(C.RUN_DOCTYPE), runs_before)

	def test_webhook_trigger_without_doctype_can_test_with_body_override(self):
		"""An unsaved Webhook trigger has no DocType yet. The test request must still work with a body override."""
		payload = _automation_payload()
		payload["triggers"] = [{"trigger_id": "t1", "trigger_type": C.WEBHOOK_TRIGGER, "reference_doctype": ""}]

		res = api.send_test_webhook(json.dumps(payload), "s1", body_override='{"order": 1}')

		self.assertEqual(self.send.call_count, 1)
		self.assertEqual(res["verdict"], "sent")

	def test_webhook_trigger_snapshot_without_record_asks_for_record_or_override(self):
		"""Snapshot body with no record and no override gets the normal hint, not 'Choose a DocType first'."""
		payload = _automation_payload()
		payload["triggers"] = [{"trigger_id": "t1", "trigger_type": C.WEBHOOK_TRIGGER, "reference_doctype": ""}]

		with self.assertRaises(frappe.ValidationError) as ctx:
			api.send_test_webhook(json.dumps(payload), "s1")

		self.assertIn("body override", str(ctx.exception))
		self.assertEqual(self.send.call_count, 0)

	def test_masked_secrets_resolved_from_saved_automation(self):
		"""Masked signing secret and header value are replaced with stored secrets before signing/sending."""
		saved = api.save_automation(
			_automation_payload(
				title="Saved For Mask",
				step_overrides={
					"webhook_headers": [{"header_name": "X-Api-Key", "header_value": STORED_HEADER_VALUE}],
					"webhook_signing_secret": STORED_SIGNING_SECRET,
				},
			)
		)
		frappe.db.commit()

		unsaved_edit = _automation_payload(
			title="Saved For Mask",
			name=saved["name"],
			step_overrides={
				"webhook_headers": [{"header_name": "X-Api-Key", "header_value": C.WEBHOOK_SECRET_MASK}],
				"webhook_signing_secret": "****",
			},
		)

		res = api.send_test_webhook(json.dumps(unsaved_edit), "s1", docname=self.todo.name)

		self.assertEqual(res["verdict"], "sent")
		self.assertEqual(self.send.call_count, 1)
		kwargs = self.send.call_args.kwargs
		self.assertEqual(kwargs["headers"]["X-Api-Key"], STORED_HEADER_VALUE)
		ts = int(kwargs["app_headers"][C.HDR_TIMESTAMP])
		expected_sig = sign(STORED_SIGNING_SECRET, ts, kwargs["body"])
		self.assertEqual(kwargs["app_headers"][C.HDR_SIGNATURE], expected_sig)
		self.assertNotIn(STORED_HEADER_VALUE, json.dumps(res))
		self.assertNotIn(STORED_SIGNING_SECRET, json.dumps(res))

	def test_masked_secret_on_unsaved_automation_raises_validation_error(self):
		"""Masked secret without a saved automation raises ValidationError."""
		payload = _automation_payload(
			step_overrides={"webhook_signing_secret": C.WEBHOOK_SECRET_MASK}
		)
		with self.assertRaises(frappe.ValidationError):
			api.send_test_webhook(json.dumps(payload), "s1", docname=self.todo.name)
		self.assertEqual(self.send.call_count, 0)

	def test_unsafe_url_returns_blocked_with_zero_calls(self):
		"""Unsafe URL yields verdict 'blocked', response None, and 0 HTTP calls."""
		self.validate.side_effect = UnsafeUrlError("private IP")
		payload = _automation_payload()

		res = api.send_test_webhook(json.dumps(payload), "s1", docname=self.todo.name)

		self.assertEqual(res["verdict"], "blocked")
		self.assertIsNone(res["response"])
		self.assertIn("private IP", res["error"])
		self.assertEqual(self.send.call_count, 0)

	def test_5xx_returns_ambiguous_with_single_call(self):
		"""5xx response returns verdict 'ambiguous' and makes exactly 1 call (no retry)."""
		self.send.return_value = (500, {}, b"internal error")
		payload = _automation_payload()

		res = api.send_test_webhook(json.dumps(payload), "s1", docname=self.todo.name)

		self.assertEqual(res["verdict"], "ambiguous")
		self.assertEqual(res["response"]["status"], 500)
		self.assertEqual(self.send.call_count, 1)

	def test_permission_denied_without_write_access(self):
		"""User without write access on Messaging Automation gets PermissionError."""
		frappe.set_user(self.no_access_user)
		payload = _automation_payload()
		with self.assertRaises(frappe.PermissionError):
			api.send_test_webhook(json.dumps(payload), "s1", docname=self.todo.name)

	def test_permission_denied_without_read_on_docname(self):
		"""User without read access on docname gets PermissionError."""
		payload = _automation_payload()
		real_has_perm = frappe.has_permission

		def deny_todo_read(doctype, ptype="read", doc=None, *args, **kwargs):
			if doctype == "ToDo" and ptype == "read" and doc == self.todo.name:
				return False
			return real_has_perm(doctype, ptype, doc=doc, *args, **kwargs)

		with patch("frappe.has_permission", side_effect=deny_todo_read):
			with self.assertRaises(frappe.PermissionError):
				api.send_test_webhook(json.dumps(payload), "s1", docname=self.todo.name)

	def test_rate_limit_blocks_11th_call_per_minute(self):
		"""11th call within 60 seconds for the same user raises RateLimitExceededError."""
		frappe.local.request = MagicMock()
		fake_cache = FakeCache()
		payload = json.dumps(_automation_payload(step_overrides={"webhook_body_mode": "None"}))

		with patch("frappe.rate_limiter.frappe.cache", fake_cache):
			for _ in range(C.WEBHOOK_TEST_RATE_PER_MINUTE):
				api.send_test_webhook(payload, "s1", body_override='{"ok": true}')
			with self.assertRaises(frappe.RateLimitExceededError):
				api.send_test_webhook(payload, "s1", body_override='{"ok": true}')

	def test_missing_record_and_override_with_snapshot_raises_validation_error(self):
		"""No docname and no body_override with Record snapshot body mode raises ValidationError."""
		payload = _automation_payload(step_overrides={"webhook_body_mode": "Record snapshot"})
		with self.assertRaises(frappe.ValidationError):
			api.send_test_webhook(json.dumps(payload), "s1")

	def test_missing_record_with_doc_template_in_url_raises_validation_error(self):
		"""No docname with {{ doc.name }} in URL raises ValidationError even when body_override is given."""
		payload = _automation_payload(step_overrides={"webhook_url": "https://hooks.example.com/{{ doc.name }}"})
		with self.assertRaises(frappe.ValidationError):
			api.send_test_webhook(json.dumps(payload), "s1", body_override='{"x": 1}')

	def test_real_run_still_sends_after_test_request(self):
		"""A real send_webhook after send_test_webhook for the same record still sends."""
		saved = api.save_automation(_automation_payload(title="Real After Test"))
		frappe.db.commit()
		doc = frappe.get_doc(C.DOCTYPE, saved["name"])

		api.send_test_webhook(json.dumps(_automation_payload(name=saved["name"])), "s1", docname=self.todo.name)
		self.assertEqual(self.send.call_count, 1)

		ctx = frappe._dict(
			automation=doc,
			doc=self.todo,
			run="RUN-TEST-AFTER",
			trigger_id="t1",
			vars={},
			value="",
			discriminator="",
			event_version=str(self.todo.modified),
			entry={},
		)
		outcome = W.send_webhook(ctx, doc.steps[0])
		self.assertEqual(outcome.outcome_status, C.STEP_STATUS_SENT)
		self.assertEqual(self.send.call_count, 2)

	def test_get_webhook_step_meta_matches_constants_and_checks_read_perm(self):
		"""get_webhook_step_meta returns exact constants and denies users without read access."""
		meta = api.get_webhook_step_meta()
		self.assertEqual(meta["methods"], list(WEBHOOK_ALLOWED_METHODS))
		self.assertEqual(meta["body_modes"], list(C.WEBHOOK_BODY_MODES))
		self.assertEqual(
			meta["timeout"],
			{
				"default": C.WEBHOOK_DEFAULT_TIMEOUT_SECONDS,
				"min": C.WEBHOOK_TIMEOUT_MIN_SECONDS,
				"max": C.WEBHOOK_TIMEOUT_MAX_SECONDS,
			},
		)
		self.assertEqual(meta["max_headers"], C.WEBHOOK_MAX_HEADERS)
		self.assertEqual(meta["secret_mask"], C.WEBHOOK_SECRET_MASK)

		frappe.set_user(self.no_access_user)
		with self.assertRaises(frappe.PermissionError):
			api.get_webhook_step_meta()

	def test_dry_run_preview_for_send_webhook(self):
		"""Dry run returns rendered webhook preview, marks unsafe URLs blocked, makes 0 calls, writes 0 rows."""
		ledger_before = frappe.db.count(C.WEBHOOK_DELIVERY_DOCTYPE)
		runs_before = frappe.db.count(C.RUN_DOCTYPE)

		payload = _automation_payload(
			step_overrides={
				"webhook_url": "https://hooks.example.com/{{ doc.doctype }}",
				"webhook_query": '{"id": "{{ doc.name }}"}',
				"webhook_headers": [{"header_name": "X-Custom", "header_value": "secret-val"}],
			}
		)
		automation = frappe.get_doc(payload)
		res = preview.dry_run(automation, self.todo, "t1")

		self.assertEqual(self.send.call_count, 0)
		self.assertEqual(frappe.db.count(C.WEBHOOK_DELIVERY_DOCTYPE), ledger_before)
		self.assertEqual(frappe.db.count(C.RUN_DOCTYPE), runs_before)

		step_row = res["steps"][0]
		self.assertEqual(step_row["channels"], ["webhook"])
		self.assertEqual(step_row["method"], "POST")
		self.assertEqual(step_row["url"], "https://hooks.example.com/ToDo")
		self.assertEqual(step_row["query"], {"id": self.todo.name})
		self.assertIn("X-Custom", step_row["header_names"])
		self.assertNotIn("secret-val", json.dumps(step_row))
		self.assertEqual(step_row["verdict"], "ok")
		self.assertTrue(step_row["body"])

		# Blocked URL in dry run
		self.validate.side_effect = UnsafeUrlError("loopback")
		blocked_res = preview.dry_run(automation, self.todo, "t1")
		self.assertEqual(blocked_res["steps"][0]["verdict"], "blocked")
		self.assertEqual(self.send.call_count, 0)
