import unittest
from unittest.mock import patch

import frappe

from msuite_automation.msuite_automation import constants as C
from msuite_automation import hooks
from msuite_automation.msuite_automation.engine import executor, triggers


class TestWebhookSchema(unittest.TestCase):
	"""Schema, constants, and registration tests for automation webhooks."""

	def tearDown(self):
		"""Roll back uncommitted test records and clear trigger cache."""
		frappe.db.rollback()
		triggers.clear_cache()

	def test_webhook_constants(self):
		"""All webhook constants exist with expected values and memberships."""
		self.assertEqual(C.SEND_WEBHOOK, "Send Webhook")
		self.assertIn(C.SEND_WEBHOOK, C.STEP_TYPES)
		self.assertIn(C.SEND_WEBHOOK, C.ACTION_TYPES)

		self.assertEqual(C.WEBHOOK_TRIGGER, "Webhook")
		self.assertIn(C.WEBHOOK_TRIGGER, C.TRIGGER_TYPES)

		self.assertEqual(C.WEBHOOK_DEFAULT_TIMEOUT_SECONDS, 10)
		self.assertEqual(C.WEBHOOK_TIMEOUT_MIN_SECONDS, 1)
		self.assertEqual(C.WEBHOOK_TIMEOUT_MAX_SECONDS, 30)
		self.assertEqual(C.WEBHOOK_MAX_REQUEST_BYTES, 1048576)
		self.assertEqual(C.WEBHOOK_MAX_RESPONSE_BYTES, 262144)
		self.assertEqual(C.WEBHOOK_LOG_RESPONSE_CHARS, 2000)
		self.assertEqual(C.WEBHOOK_MAX_HEADERS, 20)
		self.assertEqual(C.WEBHOOK_SENDING_STALE_SECONDS, 300)
		self.assertEqual(C.WEBHOOK_RETRY_DELAYS, (60, 300, 1800))
		self.assertEqual(executor.RETRY_DELAYS["webhook"], (60, 300, 1800))

		self.assertEqual(C.WEBHOOK_SAFE_RETRY_STATUSES, frozenset({429, 503}))
		self.assertEqual(C.WEBHOOK_AMBIGUOUS_STATUSES, frozenset({500, 502, 504}))
		self.assertEqual(C.WEBHOOK_DELIVERY_STATES, ("Sending", "Sent", "Failed", "Unknown"))

		self.assertEqual(C.WEBHOOK_INBOUND_MAX_BYTES, 1048576)
		self.assertEqual(C.WEBHOOK_INBOUND_MAX_BATCH, 100)
		self.assertEqual(C.WEBHOOK_INBOUND_MAX_SKEW_MS, 300000)
		self.assertEqual(C.WEBHOOK_INBOUND_DEDUPE_WINDOW_SECONDS, 300)
		self.assertEqual(C.WEBHOOK_INBOUND_RATE_PER_IP, 120)
		self.assertEqual(C.WEBHOOK_INBOUND_RATE_PER_HOOK, 600)
		self.assertTrue(isinstance(C.WEBHOOK_INBOUND_RATE_PER_IP_KEY, str) and C.WEBHOOK_INBOUND_RATE_PER_IP_KEY)
		self.assertTrue(isinstance(C.WEBHOOK_INBOUND_RATE_PER_HOOK_KEY, str) and C.WEBHOOK_INBOUND_RATE_PER_HOOK_KEY)
		self.assertEqual(C.WEBHOOK_INBOUND_RECENT_EVENTS, 20)
		self.assertEqual(C.WEBHOOK_EVENT_DOCTYPE, "Automation Webhook Event")
		self.assertEqual(C.WEBHOOK_MAX_VAR_CHARS, 1000)
		self.assertEqual(C.WEBHOOK_TEST_RATE_PER_MINUTE, 10)

		self.assertEqual(C.HDR_IDEMPOTENCY, "X-MSuite-Idempotency-Key")
		self.assertEqual(C.HDR_TIMESTAMP, "X-MSuite-Timestamp")
		self.assertEqual(C.HDR_SIGNATURE, "X-MSuite-Signature")
		self.assertEqual(C.HDR_TEST, "X-MSuite-Test")
		self.assertEqual(C.HDR_DELIVERY_ID, "X-MSuite-Delivery-Id")
		self.assertEqual(C.WEBHOOK_USER_AGENT, "MSuite-Webhook/1.0")

	def test_step_and_trigger_options_and_fields(self):
		"""Automation Step and Automation Trigger include webhook options and fields."""
		step_meta = frappe.get_meta("Automation Step")
		self.assertIn(C.SEND_WEBHOOK, step_meta.get_field("step_type").options.split("\n"))
		for f in (
			"webhook_section", "webhook_method", "webhook_url", "webhook_headers",
			"webhook_query", "webhook_body_mode", "webhook_body",
			"webhook_signing_secret", "webhook_timeout", "webhook_retry_ambiguous",
			"webhook_mappings",
		):
			self.assertTrue(step_meta.has_field(f), f"Automation Step.{f}")
		self.assertEqual(step_meta.get_field("webhook_method").default, "POST")
		self.assertEqual(step_meta.get_field("webhook_body_mode").options, "Record snapshot\nCustom JSON\nNone")
		self.assertEqual(step_meta.get_field("webhook_body_mode").default, "Record snapshot")
		self.assertEqual(step_meta.get_field("webhook_headers").options, "Automation Webhook Header")
		self.assertEqual(step_meta.get_field("webhook_mappings").options, "Automation Webhook Mapping")

		trig_meta = frappe.get_meta("Automation Trigger")
		self.assertIn(C.WEBHOOK_TRIGGER, trig_meta.get_field("trigger_type").options.split("\n"))
		for f in ("webhook_hook_id", "webhook_secret", "webhook_auth", "webhook_dedupe_path", "webhook_mappings"):
			self.assertTrue(trig_meta.has_field(f), f"Automation Trigger.{f}")
		self.assertTrue(trig_meta.get_field("webhook_hook_id").read_only)
		self.assertTrue(trig_meta.get_field("webhook_hook_id").search_index)
		self.assertEqual(trig_meta.get_field("webhook_auth").options, "MSuite signature\nBearer token")
		self.assertEqual(trig_meta.get_field("webhook_auth").default, "MSuite signature")
		self.assertEqual(trig_meta.get_field("webhook_mappings").options, "Automation Webhook Mapping")

	def test_webhook_doctypes_exist(self):
		"""All four webhook DocTypes exist with expected fields, types, and permissions."""
		hdr_meta = frappe.get_meta("Automation Webhook Header")
		self.assertTrue(hdr_meta.istable)
		self.assertTrue(hdr_meta.get_field("header_name").reqd)
		self.assertEqual(hdr_meta.get_field("header_value").fieldtype, "Password")

		map_meta = frappe.get_meta("Automation Webhook Mapping")
		self.assertTrue(map_meta.istable)
		self.assertTrue(map_meta.get_field("json_path").reqd)
		self.assertTrue(map_meta.get_field("variable_name").reqd)
		self.assertTrue(map_meta.has_field("fallback_value"))

		del_meta = frappe.get_meta("Automation Webhook Delivery")
		self.assertFalse(del_meta.istable)
		self.assertEqual(del_meta.autoname, "field:delivery_key")
		self.assertTrue(del_meta.in_create)
		for f in (
			"delivery_key", "automation", "step_id", "reference_doctype",
			"reference_name", "state", "attempts", "first_run", "last_run",
			"http_status", "claimed_at", "finished_at",
		):
			self.assertTrue(del_meta.has_field(f), f"Automation Webhook Delivery.{f}")
		del_roles = {p.role: p for p in del_meta.permissions}
		for role in ("System Manager", "MSuite Admin"):
			self.assertIn(role, del_roles)
			self.assertTrue(del_roles[role].read)
			self.assertFalse(del_roles[role].write)
			self.assertFalse(del_roles[role].create)

		evt_meta = frappe.get_meta("Automation Webhook Event")
		self.assertFalse(evt_meta.istable)
		self.assertEqual(evt_meta.autoname, "AWE-.YYYY.-.#####")
		for f in (
			"hook_id", "automation", "trigger_id", "delivery_id",
			"payload_hash", "payload", "headers", "source_ip",
			"received_at", "status",
		):
			self.assertTrue(evt_meta.has_field(f), f"Automation Webhook Event.{f}")
		self.assertEqual(evt_meta.get_field("status").options, "Received\nQueued\nIgnored\nFailed")
		evt_roles = {p.role: p for p in evt_meta.permissions}
		for role in ("WhatsApp Manager", "MSuite Admin", "System Manager"):
			self.assertIn(role, evt_roles)
			self.assertTrue(evt_roles[role].read)

	def test_event_insert_does_not_trigger_enqueue_run(self):
		"""on_doc_event ignores Automation Webhook Event even when a trigger map targets it.

		Without the skip-list entry the inbound event would start a run twice: once from
		this doc event and once from the receiver's own enqueue.
		"""
		self.assertIn(C.WEBHOOK_EVENT_DOCTYPE, triggers.SKIP_DOCTYPES)
		self.assertIn(C.WEBHOOK_EVENT_DOCTYPE, triggers.WATCH_SKIP_DOCTYPES)
		fake_map = {C.WEBHOOK_EVENT_DOCTYPE: {"events": {"After Insert": [["AUT-X", "t1"]]}, "fields": []}}
		doc = frappe.get_doc({"doctype": C.WEBHOOK_EVENT_DOCTYPE, "hook_id": "hk_skip", "status": "Received"})
		with patch.object(triggers, "get_map", return_value=fake_map), \
			patch.object(triggers, "get_watch_map", return_value={}), \
			patch("msuite_automation.msuite_automation.engine.executor.enqueue_run") as mock_enqueue:
			triggers.on_doc_event(doc, "after_insert")
		mock_enqueue.assert_not_called()

	def test_get_map_omits_webhook_trigger(self):
		"""triggers.get_map() ignores triggers with trigger_type == Webhook."""
		auto = frappe.get_doc({
			"doctype": "Messaging Automation",
			"title": "ZZ Webhook Map Test",
			"disabled": 1,
			"triggers": [{
				"trigger_id": "t_wh",
				"trigger_type": C.WEBHOOK_TRIGGER,
				"reference_doctype": "ToDo",
				"webhook_hook_id": "hk_map_test",
			}],
			"steps": [{"step_id": "s1", "step_type": "Send SMS", "sms_message": "hi"}],
			"edges": [{"source_id": "t_wh", "source_handle": "", "target_id": "s1"}],
		})
		auto.flags.ignore_plan_gate = True
		auto.insert(ignore_permissions=True, ignore_links=True)
		frappe.db.set_value("Messaging Automation", auto.name, "disabled", 0)
		triggers.clear_cache()

		trigger_map = triggers.get_map()
		todo_entry = trigger_map.get("ToDo", {"events": {}, "fields": []})
		for rows in todo_entry.get("events", {}).values():
			for row in rows:
				self.assertNotEqual(row[0], auto.name)
		for row in todo_entry.get("fields", []):
			self.assertNotEqual(row[0], auto.name)

	def test_delivery_rejects_duplicate_key(self):
		"""Inserting a second Automation Webhook Delivery with the same delivery_key fails."""
		key = "zz_test_delivery_key_1"
		d1 = frappe.get_doc({
			"doctype": "Automation Webhook Delivery",
			"delivery_key": key,
			"state": "Sending",
		})
		d1.insert(ignore_permissions=True)

		d2 = frappe.get_doc({
			"doctype": "Automation Webhook Delivery",
			"delivery_key": key,
			"state": "Sending",
		})
		with self.assertRaises(frappe.DuplicateEntryError):
			d2.insert(ignore_permissions=True)

	def test_event_rejects_duplicate_hook_and_delivery_id(self):
		"""Unique index on (hook_id, delivery_id) rejects duplicate non-empty delivery_id."""
		e1 = frappe.get_doc({
			"doctype": C.WEBHOOK_EVENT_DOCTYPE,
			"hook_id": "hk_dup_test",
			"delivery_id": "del_dup_1",
			"status": "Received",
		})
		e1.insert(ignore_permissions=True)

		e2 = frappe.get_doc({
			"doctype": C.WEBHOOK_EVENT_DOCTYPE,
			"hook_id": "hk_dup_test",
			"delivery_id": "del_dup_1",
			"status": "Received",
		})
		with self.assertRaises(frappe.DuplicateEntryError):
			e2.insert(ignore_permissions=True)

	def test_event_allows_many_rows_without_delivery_id(self):
		"""Events with no explicit delivery id (NULL) never collide on the unique index."""
		for _ in range(2):
			frappe.get_doc({
				"doctype": C.WEBHOOK_EVENT_DOCTYPE,
				"hook_id": "hk_null_test",
				"status": "Received",
			}).insert(ignore_permissions=True)
		self.assertEqual(frappe.db.count(C.WEBHOOK_EVENT_DOCTYPE, {"hook_id": "hk_null_test"}), 2)

	def test_log_clearing_doctypes_registered(self):
		"""Both webhook log DocTypes are registered in default_log_clearing_doctypes."""
		self.assertEqual(hooks.default_log_clearing_doctypes.get("Automation Webhook Delivery"), 90)
		self.assertEqual(hooks.default_log_clearing_doctypes.get("Automation Webhook Event"), 90)
