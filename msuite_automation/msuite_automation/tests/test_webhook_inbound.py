"""Tests for inbound Webhook trigger, receiver, secret rotation, info, and simulation (Task 9)."""

from __future__ import annotations

import json
import threading
import time
import unittest
from unittest.mock import patch

import frappe
import frappe.app
from frappe.utils import add_to_date, now_datetime
from werkzeug.datastructures import Headers
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from msuite_automation.msuite_automation import constants as C
from msuite_automation.msuite_automation.api import automations as api
from msuite_automation.msuite_automation.api import webhooks as webhook_api
from msuite_automation.msuite_automation.engine import executor, triggers
from msuite_automation.msuite_automation.engine import webhook as W
from msuite_automation.msuite_automation.engine import webhook_inbound as WI
from msuite_automation.msuite_automation.engine import webhook_request as WR

TITLE_PREFIX = "ZZ-WH-IN-"
THREAD_TIMEOUT_SECONDS = 20


class FakeRequest:
	"""Minimal Werkzeug-compatible request stub for inbound webhook tests."""

	def __init__(self, body: bytes, headers: dict | None = None, method: str = "POST", args: dict | None = None):
		self._body = body
		self.headers = Headers(headers or {})
		self.method = method
		self.content_length = len(body)
		self.host = "lemnia.localhost"
		self.args = frappe._dict(args or {})

	def get_data(self, cache: bool = True, as_text: bool = False, parse_form_data: bool = False):
		"""Return raw request body bytes or decoded text."""
		return self._body.decode("utf-8") if as_text else self._body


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

	def hget(self, *args, **kwargs):
		return {}

	def hset(self, *args, **kwargs):
		return None

	def hdel(self, *args, **kwargs):
		return None

	def delete_value(self, *args, **kwargs):
		return None


def _deliver_in_thread(site, sites_path, hook_id, body, headers, barrier, results, index):
	"""Call receive() from a separate DB connection after all threads reach the barrier."""
	frappe.init(site=site, sites_path=sites_path)
	frappe.connect()
	try:
		frappe.set_user("Guest")
		frappe.local.request = FakeRequest(body, headers=headers, args={"hook": hook_id})
		frappe.local.form_dict = frappe._dict(hook=hook_id)
		frappe.local.response = frappe._dict()
		frappe.local.request_ip = "198.51.100.77"
		barrier.wait(timeout=THREAD_TIMEOUT_SECONDS)
		with patch.object(executor, "enqueue_safely"):
			res = webhook_api.receive()
			results[index] = (frappe.local.response.get("http_status_code", 200), res)
	finally:
		frappe.destroy()


class _WebhookInboundTestBase(unittest.TestCase):
	"""Shared fixtures and cleanup for inbound webhook tests."""

	def setUp(self):
		"""Set up clean state, track created records, and mock background enqueueing."""
		frappe.set_user("Administrator")
		self.created_autos: list[str] = []
		self.created_events: list[str] = []
		self.created_users: list[str] = []
		self._prev_request = getattr(frappe.local, "request", None)
		self._prev_form_dict = getattr(frappe.local, "form_dict", frappe._dict())
		self._prev_response = getattr(frappe.local, "response", frappe._dict())
		self._prev_ip = getattr(frappe.local, "request_ip", None)

		self.enqueue_patch = patch.object(executor, "enqueue_safely").start()
		self.addCleanup(patch.stopall)

	def tearDown(self):
		"""Restore request globals and delete committed test records."""
		frappe.set_user("Administrator")
		frappe.local.request = self._prev_request
		frappe.local.form_dict = self._prev_form_dict
		frappe.local.response = self._prev_response
		frappe.local.request_ip = self._prev_ip
		frappe.db.rollback()

		for auto_name in self.created_autos:
			frappe.db.delete(C.WEBHOOK_DELIVERY_DOCTYPE, {"automation": auto_name})
			run_names = frappe.get_all(C.RUN_DOCTYPE, filters={"automation": auto_name}, pluck="name")
			for rn in run_names:
				frappe.db.delete("Automation Run Path", {"parent": rn})
				frappe.db.delete(C.RUN_DOCTYPE, {"name": rn})
			frappe.db.delete(C.WEBHOOK_EVENT_DOCTYPE, {"automation": auto_name})
			if frappe.db.exists(C.DOCTYPE, auto_name):
				frappe.delete_doc(C.DOCTYPE, auto_name, ignore_permissions=True, force=True)

		for ev_name in self.created_events:
			if frappe.db.exists(C.WEBHOOK_EVENT_DOCTYPE, ev_name):
				frappe.delete_doc(C.WEBHOOK_EVENT_DOCTYPE, ev_name, ignore_permissions=True, force=True)

		frappe.db.delete(C.OUTBOX_DOCTYPE)
		for user_email in self.created_users:
			if frappe.db.exists("User", user_email):
				frappe.delete_doc("User", user_email, ignore_permissions=True, force=True)

		triggers.clear_cache()
		frappe.db.commit()

	def _create_webhook_automation(
		self,
		title: str = "basic",
		auth_mode: str = "MSuite signature",
		dedupe_path: str = "",
		disabled: int = 0,
		filters_cfg: list[dict] | None = None,
		steps_cfg: list[dict] | None = None,
		edges_cfg: list[dict] | None = None,
	) -> tuple[str, str, str]:
		"""Create a Messaging Automation with a Webhook trigger and return (name, hook_id, secret)."""
		steps = steps_cfg if steps_cfg is not None else [
			{
				"step_id": "s1",
				"step_type": C.SEND_WEBHOOK,
				"webhook_method": "POST",
				"webhook_url": "https://hooks.example.com/out",
				"webhook_body_mode": "Record snapshot",
				"webhook_timeout": 10,
			}
		]
		edges = edges_cfg if edges_cfg is not None else [
			{"source_id": "t1", "source_handle": "", "target_id": "s1"}
		]
		payload = {
			"doctype": C.DOCTYPE,
			"title": f"{TITLE_PREFIX}{title}",
			"disabled": disabled,
			"send_frequency": "Every time",
			"triggers": [
				{
					"trigger_id": "t1",
					"label": "Inbound",
					"trigger_type": C.WEBHOOK_TRIGGER,
					"webhook_auth": auth_mode,
					"webhook_dedupe_path": dedupe_path,
				}
			],
			"filters": filters_cfg or [],
			"steps": steps,
			"edges": edges,
		}
		res = api.save_automation(json.dumps(payload))
		name = res["name"]
		self.created_autos.append(name)
		doc = frappe.get_doc(C.DOCTYPE, name)
		hook_id = doc.triggers[0].webhook_hook_id
		secret = (res.get("webhook_secrets") or {}).get("t1") or ""
		frappe.db.commit()
		return name, hook_id, secret

	def _call_receive(
		self,
		hook_id: str | None,
		body: bytes,
		headers: dict | None = None,
		ip: str = "198.51.100.10",
		as_guest: bool = True,
	) -> tuple[int, dict]:
		"""Invoke api.webhooks.receive() with a fake request and return (status_code, response_dict)."""
		prev_user = frappe.session.user
		if as_guest:
			frappe.set_user("Guest")
		frappe.local.request = FakeRequest(
			body,
			headers=headers,
			args={"hook": hook_id} if hook_id is not None else {},
		)
		frappe.local.form_dict = frappe._dict({"hook": hook_id} if hook_id is not None else {})
		frappe.local.response = frappe._dict()
		frappe.local.request_ip = ip
		try:
			with patch("frappe.rate_limiter.frappe.cache", FakeCache()):
				out = webhook_api.receive()
			status = frappe.local.response.get("http_status_code", 200)
			return status, out
		finally:
			frappe.set_user(prev_user)
			frappe.local.request = self._prev_request

	def _sign_headers(self, secret: str, body: bytes, ts_ms: int | None = None, extra: dict | None = None) -> dict:
		"""Build MSuite signature headers for a raw body."""
		now_ms = int(time.time() * 1000) if ts_ms is None else ts_ms
		sig = WR.sign(secret, now_ms, body)
		hdrs = {
			"Content-Type": "application/json",
			C.HDR_TIMESTAMP: str(now_ms),
			C.HDR_SIGNATURE: sig,
		}
		if extra:
			hdrs.update(extra)
		return hdrs

	def _make_limited_user(self, email: str = "zz_wh_limited@example.com") -> str:
		"""Create a Website User with no Messaging Automation / Event permissions."""
		if not frappe.db.exists("User", email):
			u = frappe.get_doc({
				"doctype": "User",
				"email": email,
				"first_name": "Limited",
				"user_type": "Website User",
				"send_welcome_email": 0,
			}).insert(ignore_permissions=True)
			self.created_users.append(u.name)
			frappe.db.commit()
		return email

class TestWebhookInbound(_WebhookInboundTestBase):
	"""Verify inbound Webhook trigger lifecycle, receiver security, deduplication, and APIs."""

	# ── Auth tests ────────────────────────────────────────────────────────────

	def test_auth_signature_valid_and_failures(self):
		"""Valid signature -> 202; wrong sig, missing headers, wrong body, wrong secret -> identical 401."""
		name, hook_id, secret = self._create_webhook_automation("auth-sig", auth_mode="MSuite signature")
		body = b'{"event":"lead.created"}'

		status, out = self._call_receive(hook_id, body, self._sign_headers(secret, body))
		self.assertEqual(status, 202)
		self.assertEqual(len(out["events"]), 1)

		bad_cases = [
			self._sign_headers(secret, b'{"other":1}'),  # signature of different body
			self._sign_headers("wrong-secret", body),  # wrong secret
			{C.HDR_TIMESTAMP: str(int(time.time() * 1000)), C.HDR_SIGNATURE: "0" * 64},  # wrong sig
			{},  # missing signature headers
			{C.HDR_TIMESTAMP: "not-a-number", C.HDR_SIGNATURE: "0" * 64},  # non-numeric timestamp
		]
		bodies = set()
		for hdrs in bad_cases:
			st, err = self._call_receive(hook_id, body, hdrs)
			self.assertEqual(st, 401)
			bodies.add(json.dumps(err, sort_keys=True))
		self.assertEqual(len(bodies), 1, "All 401 auth failures must return the identical body")
		self.assertEqual(frappe.db.count(C.WEBHOOK_EVENT_DOCTYPE, {"automation": name}), 1)

	def test_auth_signature_timestamp_skew(self):
		"""Timestamps 6 minutes old or 6 minutes ahead are rejected with 401."""
		_name, hook_id, secret = self._create_webhook_automation("auth-skew", auth_mode="MSuite signature")
		body = b'{"ok":true}'
		now_ms = int(time.time() * 1000)

		st_old, _ = self._call_receive(hook_id, body, self._sign_headers(secret, body, ts_ms=now_ms - 360_000))
		st_future, _ = self._call_receive(hook_id, body, self._sign_headers(secret, body, ts_ms=now_ms + 360_000))
		self.assertEqual(st_old, 401)
		self.assertEqual(st_future, 401)

	def test_auth_bearer_valid_and_invalid(self):
		"""Bearer token auth accepts exact token (202) and rejects wrong/missing token (401)."""
		_name, hook_id, secret = self._create_webhook_automation("auth-bearer", auth_mode="Bearer token")
		body = b'{"ok":true}'

		st_ok, out = self._call_receive(hook_id, body, {"Authorization": f"Bearer {secret}"})
		self.assertEqual(st_ok, 202)
		self.assertEqual(len(out["events"]), 1)

		st_bad, _ = self._call_receive(hook_id, body, {"Authorization": "Bearer wrong"})
		st_miss, _ = self._call_receive(hook_id, body, {})
		self.assertEqual(st_bad, 401)
		self.assertEqual(st_miss, 401)

	# ── Routing tests ─────────────────────────────────────────────────────────

	def test_routing_unknown_or_disabled_returns_identical_404(self):
		"""Unknown hook, disabled automation, and non-Webhook trigger return identical 404."""
		name, hook_id, _secret = self._create_webhook_automation("disabled", disabled=1)
		body = b'{"x":1}'

		st_unknown, body_unknown = self._call_receive("nonexistent-hook-id", body, {})
		st_disabled, body_disabled = self._call_receive(hook_id, body, {})
		self.assertEqual(st_unknown, 404)
		self.assertEqual(st_disabled, 404)
		self.assertEqual(body_unknown, body_disabled)

		# Missing hook parameter -> 404 with same body as unknown hook and no event
		before_count = frappe.db.count(C.WEBHOOK_EVENT_DOCTYPE)
		st_missing, body_missing = self._call_receive(None, body, {})
		self.assertEqual(st_missing, 404)
		self.assertEqual(body_missing, body_unknown)
		self.assertEqual(frappe.db.count(C.WEBHOOK_EVENT_DOCTYPE), before_count)

	# ── Body validation & Review Focus 4 ──────────────────────────────────────

	def test_body_validation_and_review_focus_4(self):
		"""Reject [], null, 'x', 123, [1], [{}, 1], >100 items with 400; accept {} and 100 items."""
		name, hook_id, secret = self._create_webhook_automation("body-val")

		invalid_bodies = [
			b"[]",
			b"null",
			b'"x"',
			b"123",
			b"[1]",
			b"[{}, 1]",
			json.dumps([{"i": i} for i in range(C.WEBHOOK_INBOUND_MAX_BATCH + 1)]).encode("utf-8"),
			b"{not-json",
			b"\xff\xfe\xfd",  # invalid UTF-8
		]
		for raw in invalid_bodies:
			st, _ = self._call_receive(hook_id, raw, self._sign_headers(secret, raw))
			self.assertEqual(st, 400, f"Expected 400 for body {raw[:40]!r}")
		self.assertEqual(frappe.db.count(C.WEBHOOK_EVENT_DOCTYPE, {"automation": name}), 0)

		# Empty object {} is valid -> 202 and 1 event with {} payload
		st_empty, out_empty = self._call_receive(hook_id, b"{}", self._sign_headers(secret, b"{}"))
		self.assertEqual(st_empty, 202)
		self.assertEqual(len(out_empty["events"]), 1)
		ev_doc = frappe.get_doc(C.WEBHOOK_EVENT_DOCTYPE, out_empty["events"][0])
		self.assertEqual(json.loads(ev_doc.payload), {})

		# Array of 100 objects -> 202 and 100 events
		batch_100 = json.dumps([{"i": i} for i in range(C.WEBHOOK_INBOUND_MAX_BATCH)]).encode("utf-8")
		st_100, out_100 = self._call_receive(hook_id, batch_100, self._sign_headers(secret, batch_100))
		self.assertEqual(st_100, 202)
		self.assertEqual(len(out_100["events"]), C.WEBHOOK_INBOUND_MAX_BATCH)

	def test_size_limit_413_before_json_parse(self):
		"""Body over WEBHOOK_INBOUND_MAX_BYTES returns 413 before parse_events or json.loads is called."""
		_name, hook_id, secret = self._create_webhook_automation("size-413")
		oversized = b"x" * (C.WEBHOOK_INBOUND_MAX_BYTES + 1)
		with patch.object(WI, "parse_events") as parse_mock:
			st, _ = self._call_receive(hook_id, oversized, self._sign_headers(secret, oversized))
		self.assertEqual(st, 413)
		parse_mock.assert_not_called()

	# ── Deduplication tests ───────────────────────────────────────────────────

	def test_dedupe_by_delivery_id_header(self):
		"""Same X-MSuite-Delivery-Id twice creates 1 event and returns the same event name."""
		name, hook_id, secret = self._create_webhook_automation("dedupe-hdr")
		body = b'{"hello":"world"}'
		hdrs = self._sign_headers(secret, body, extra={C.HDR_DELIVERY_ID: "deliv-123"})

		st1, out1 = self._call_receive(hook_id, body, hdrs)
		st2, out2 = self._call_receive(hook_id, body, hdrs)
		self.assertEqual(st1, 202)
		self.assertEqual(st2, 202)
		self.assertEqual(out1["events"], out2["events"])
		self.assertEqual(frappe.db.count(C.WEBHOOK_EVENT_DOCTYPE, {"automation": name}), 1)

	def test_dedupe_by_body_hash_window(self):
		"""Same body without delivery id deduplicates inside window and creates new event after window."""
		name, hook_id, secret = self._create_webhook_automation("dedupe-hash")
		body = b'{"k":"v"}'

		st1, out1 = self._call_receive(hook_id, body, self._sign_headers(secret, body))
		st2, out2 = self._call_receive(hook_id, body, self._sign_headers(secret, body))
		self.assertEqual(st1, 202)
		self.assertEqual(st2, 202)
		self.assertEqual(out1["events"], out2["events"])
		self.assertEqual(frappe.db.count(C.WEBHOOK_EVENT_DOCTYPE, {"automation": name}), 1)

		# Age the first event beyond WEBHOOK_INBOUND_DEDUPE_WINDOW_SECONDS
		old_time = add_to_date(now_datetime(), seconds=-(C.WEBHOOK_INBOUND_DEDUPE_WINDOW_SECONDS + 10))
		frappe.db.set_value(C.WEBHOOK_EVENT_DOCTYPE, out1["events"][0], "received_at", old_time, update_modified=False)
		frappe.db.commit()

		st3, out3 = self._call_receive(hook_id, body, self._sign_headers(secret, body))
		self.assertEqual(st3, 202)
		self.assertNotEqual(out1["events"], out3["events"])
		self.assertEqual(frappe.db.count(C.WEBHOOK_EVENT_DOCTYPE, {"automation": name}), 2)

	def test_dedupe_by_dedupe_path(self):
		"""webhook_dedupe_path extracts per-item delivery id for single and batch payloads."""
		name, hook_id, secret = self._create_webhook_automation("dedupe-path", dedupe_path="meta.id")
		body1 = json.dumps({"meta": {"id": "evt-9"}, "v": 1}).encode("utf-8")
		body2 = json.dumps({"meta": {"id": "evt-9"}, "v": 2}).encode("utf-8")

		st1, out1 = self._call_receive(hook_id, body1, self._sign_headers(secret, body1))
		st2, out2 = self._call_receive(hook_id, body2, self._sign_headers(secret, body2))
		self.assertEqual((st1, st2), (202, 202))
		self.assertEqual(out1["events"], out2["events"])
		self.assertEqual(frappe.db.count(C.WEBHOOK_EVENT_DOCTYPE, {"automation": name}), 1)

	def test_concurrent_identical_deliveries_create_one_event(self):
		"""Two concurrent identical deliveries without delivery_id create only one event."""
		name, hook_id, secret = self._create_webhook_automation("concurrent")
		body = b'{"concurrent":true}'
		hdrs = self._sign_headers(secret, body)
		barrier = threading.Barrier(2)
		results = [None, None]
		site = frappe.local.site
		sites_path = frappe.local.sites_path

		threads = [
			threading.Thread(
				target=_deliver_in_thread,
				args=(site, sites_path, hook_id, body, hdrs, barrier, results, idx),
			)
			for idx in range(2)
		]
		for t in threads:
			t.start()
		for t in threads:
			t.join(timeout=THREAD_TIMEOUT_SECONDS)

		self.assertEqual(results[0][0], 202)
		self.assertEqual(results[1][0], 202)
		self.assertEqual(results[0][1]["events"], results[1][1]["events"])
		self.assertEqual(frappe.db.count(C.WEBHOOK_EVENT_DOCTYPE, {"automation": name}), 1)

	# ── Run & Permission tests ────────────────────────────────────────────────

	def test_real_run_bound_to_event_and_retry_run(self):
		"""Receiving an event enqueues and executes one run bound to the event; retry_run works."""
		name, hook_id, secret = self._create_webhook_automation("real-run")
		body = b'{"lead":"Ada"}'
		st, out = self._call_receive(hook_id, body, self._sign_headers(secret, body))
		self.assertEqual(st, 202)
		ev_name = out["events"][0]

		outbox_name = frappe.get_all(C.OUTBOX_DOCTYPE, pluck="name")[0]
		with (
			patch.object(W, "validate_public_url", return_value=("hooks.example.com", ["93.184.216.34"])),
			patch.object(W, "request_capped", return_value=(500, {}, b"err")) as send_mock,
		):
			executor.deliver_outbox(outbox_name)
		self.assertEqual(send_mock.call_count, 1)

		runs = frappe.get_all(C.RUN_DOCTYPE, filters={"automation": name}, fields=["name", "status", "reference_doctype", "reference_name"])
		self.assertEqual(len(runs), 1)
		self.assertEqual(runs[0].reference_doctype, C.WEBHOOK_EVENT_DOCTYPE)
		self.assertEqual(runs[0].reference_name, ev_name)
		self.assertEqual(runs[0].status, "Failed")

		# retry_run on the failed inbound run works
		frappe.set_user("Administrator")
		retry_res = api.retry_run(runs[0].name)
		self.assertIn("name", retry_res)

	def test_owner_without_read_on_event_skips_run(self):
		"""If automation owner loses read permission on Automation Webhook Event, run is Skipped."""
		name, hook_id, secret = self._create_webhook_automation("owner-perm")
		limited = self._make_limited_user()
		frappe.db.set_value(C.DOCTYPE, name, "owner", limited, update_modified=False)
		frappe.db.commit()

		body = b'{"x":1}'
		st, out = self._call_receive(hook_id, body, self._sign_headers(secret, body))
		self.assertEqual(st, 202)
		ev_name = out["events"][0]

		executor.run_automation(name, "t1", C.WEBHOOK_EVENT_DOCTYPE, ev_name)
		run = frappe.get_all(C.RUN_DOCTYPE, filters={"automation": name}, fields=["status", "log"])[0]
		self.assertEqual(run.status, "Skipped")
		self.assertIn("owner_cannot_read_target", run.log)

	def test_inserting_event_outside_receive_starts_no_run(self):
		"""Direct insert of Automation Webhook Event does not trigger any automation run."""
		_name, hook_id, _secret = self._create_webhook_automation("direct-insert")
		ev = frappe.get_doc({
			"doctype": C.WEBHOOK_EVENT_DOCTYPE,
			"hook_id": hook_id,
			"payload": '{"a":1}',
			"status": "Received",
			"received_at": now_datetime(),
		}).insert(ignore_permissions=True)
		self.created_events.append(ev.name)
		self.assertEqual(frappe.db.count(C.OUTBOX_DOCTYPE), 0)

	# ── Storage tests ─────────────────────────────────────────────────────────

	def test_storage_strips_secret_headers_and_stores_data_safely(self):
		"""Authorization/signature headers are never stored; SQL/script strings and 10k keys are stored as data."""
		_name, hook_id, secret = self._create_webhook_automation("storage", auth_mode="Bearer token")
		big_payload = {f"k{i}": i for i in range(10000)}
		big_payload["sqli"] = "'; DROP TABLE `tabUser`; --"
		big_payload["xss"] = "<script>alert(1)</script>"
		body = json.dumps(big_payload).encode("utf-8")

		hdrs = {
			"Authorization": f"Bearer {secret}",
			C.HDR_SIGNATURE: "should-not-be-stored",
			C.HDR_TIMESTAMP: "123456",
			"User-Agent": "TestClient/1.0",
			"Content-Type": "application/json",
		}
		st, out = self._call_receive(hook_id, body, hdrs, ip="203.0.113.5")
		self.assertEqual(st, 202)
		ev = frappe.get_doc(C.WEBHOOK_EVENT_DOCTYPE, out["events"][0])
		self.assertEqual(ev.source_ip, "203.0.113.5")
		stored_headers = json.loads(ev.headers)
		self.assertNotIn("Authorization", stored_headers)
		self.assertNotIn(C.HDR_SIGNATURE, stored_headers)
		self.assertNotIn(C.HDR_TIMESTAMP, stored_headers)
		self.assertEqual(stored_headers.get("User-Agent"), "TestClient/1.0")
		stored_payload = json.loads(ev.payload)
		self.assertEqual(len(stored_payload), 10002)
		self.assertEqual(stored_payload["sqli"], "'; DROP TABLE `tabUser`; --")

	# ── Rate limit tests ──────────────────────────────────────────────────────

	def test_rate_limit_per_ip_and_per_hook(self):
		"""Request 121 from one IP raises RateLimitExceededError; per-hook limit blocks across IPs."""
		_name, hook_id, secret = self._create_webhook_automation("ratelimit", auth_mode="Bearer token")
		body = b'{"rl":1}'
		hdrs = {"Authorization": f"Bearer {secret}"}
		fake_cache = FakeCache()

		frappe.set_user("Guest")
		frappe.local.request = FakeRequest(body, headers=hdrs, args={"hook": hook_id})
		frappe.local.form_dict = frappe._dict(hook=hook_id)
		frappe.local.response = frappe._dict()
		frappe.local.request_ip = "198.51.100.99"

		with (
			patch("frappe.rate_limiter.frappe.cache", fake_cache),
			patch.object(WI, "store_event", return_value=("AWE-FAKE", True)),
		):
			for _ in range(C.WEBHOOK_INBOUND_RATE_PER_IP):
				webhook_api.receive()
			with self.assertRaises(frappe.RateLimitExceededError):
				webhook_api.receive()

		# Per-hook limit with small configured override and rotating IPs
		fake_cache2 = FakeCache()
		with (
			patch("frappe.rate_limiter.frappe.cache", fake_cache2),
			patch("msuite_automation.msuite_automation.api.webhooks.get_int_conf", side_effect=lambda k, d, **kw: 3 if k == C.WEBHOOK_INBOUND_RATE_PER_HOOK_KEY else d),
			patch.object(WI, "store_event", return_value=("AWE-FAKE", True)),
		):
			for idx in range(3):
				frappe.local.request_ip = f"198.51.100.{idx + 1}"
				webhook_api.receive()
			frappe.local.request_ip = "198.51.100.250"
			with self.assertRaises(frappe.RateLimitExceededError):
				webhook_api.receive()

	# ── Secret, info, simulate, and controller save tests ─────────────────────

	def test_secret_rotation_info_simulate_and_permissions(self):
		"""Secret shown once on create/rotate; masked in get_automation; info/simulate leak no secret; write perm enforced."""
		name, hook_id, old_secret = self._create_webhook_automation("apis")
		self.assertTrue(hook_id)
		self.assertTrue(old_secret)

		# get_automation masks secret
		loaded = api.get_automation(name)
		self.assertEqual(loaded["triggers"][0]["webhook_secret"], C.WEBHOOK_SECRET_MASK)

		# rotate_webhook_secret returns new secret once; old fails, new works
		rot = api.rotate_webhook_secret(name, "t1")
		new_secret = rot["secret"]
		self.assertTrue(new_secret)
		self.assertNotEqual(new_secret, old_secret)

		body = b'{"rot":1}'
		st_old, _ = self._call_receive(hook_id, body, self._sign_headers(old_secret, body))
		st_new, _ = self._call_receive(hook_id, body, self._sign_headers(new_secret, body))
		self.assertEqual(st_old, 401)
		self.assertEqual(st_new, 202)

		# get_inbound_webhook_info has url, auth, recent_events, curl with <SECRET>, no real secret
		info = api.get_inbound_webhook_info(name, "t1")
		self.assertIn(hook_id, info["url"])
		self.assertEqual(info["auth"], "MSuite signature")
		self.assertIn("<SECRET>", info["curl"])
		self.assertNotIn(new_secret, json.dumps(info, default=str))
		self.assertEqual(len(info["recent_events"]), 1)

		# simulate_inbound creates 0 events, 0 runs, and leaks no secret
		before_events = frappe.db.count(C.WEBHOOK_EVENT_DOCTYPE, {"automation": name})
		before_runs = frappe.db.count(C.RUN_DOCTYPE, {"automation": name})
		sim = api.simulate_inbound(name, "t1", '{"lead":"Test"}')
		self.assertEqual(frappe.db.count(C.WEBHOOK_EVENT_DOCTYPE, {"automation": name}), before_events)
		self.assertEqual(frappe.db.count(C.RUN_DOCTYPE, {"automation": name}), before_runs)
		self.assertNotIn(new_secret, json.dumps(sim, default=str))
		self.assertTrue(sim["trigger"]["matches"])

		# Invalid JSON in simulate_inbound raises ValidationError
		with self.assertRaises(frappe.ValidationError):
			api.simulate_inbound(name, "t1", "{bad json")

		# User without write access is denied on all three APIs
		limited = self._make_limited_user()
		frappe.set_user(limited)
		for fn, args in [
			(api.rotate_webhook_secret, (name, "t1")),
			(api.get_inbound_webhook_info, (name, "t1")),
			(api.simulate_inbound, (name, "t1", "{}")),
		]:
			with self.assertRaises(frappe.PermissionError):
				fn(*args)

	def test_trigger_save_validation_and_defaults(self):
		"""Webhook trigger forces reference_doctype, creates unique hook_id, ignores Document Event fields."""
		name1, hook1, _s1 = self._create_webhook_automation("save-1")
		doc1 = frappe.get_doc(C.DOCTYPE, name1)
		self.assertEqual(doc1.triggers[0].reference_doctype, C.WEBHOOK_EVENT_DOCTYPE)

		# Saving with Document Event fields still succeeds and keeps hook_id unique
		payload2 = {
			"doctype": C.DOCTYPE,
			"title": f"{TITLE_PREFIX}save-2",
			"disabled": 1,
			"send_frequency": "Every time",
			"triggers": [
				{
					"trigger_id": "t1",
					"trigger_type": C.WEBHOOK_TRIGGER,
					"webhook_auth": "Bearer token",
					"doc_event": "After Save",
					"field": "nonexistent_field",
				}
			],
			"steps": [],
			"edges": [],
		}
		res2 = api.save_automation(json.dumps(payload2))
		self.created_autos.append(res2["name"])
		doc2 = frappe.get_doc(C.DOCTYPE, res2["name"])
		self.assertEqual(doc2.triggers[0].reference_doctype, C.WEBHOOK_EVENT_DOCTYPE)
		self.assertNotEqual(doc2.triggers[0].webhook_hook_id, hook1)

		# Owner without read on Automation Webhook Event fails validation
		limited = self._make_limited_user()
		frappe.set_user(limited)
		try:
			doc3 = frappe.get_doc({
				"doctype": C.DOCTYPE,
				"title": f"{TITLE_PREFIX}save-no-perm",
				"owner": limited,
				"disabled": 1,
				"triggers": [{"trigger_id": "t1", "trigger_type": C.WEBHOOK_TRIGGER, "webhook_auth": "Bearer token"}],
			})
			doc3.flags.ignore_plan_gate = True
			with self.assertRaises(frappe.ValidationError):
				doc3.insert(ignore_permissions=True)
		finally:
			frappe.set_user("Administrator")

	def test_auth_non_ascii_values_return_false_without_crashing(self):
		"""Non-ASCII signature headers and bearer tokens return False instead of raising TypeError."""
		body = b'{"ok":true}'
		now_ms = int(time.time() * 1000)
		self.assertFalse(WI.verify_signature("ascii-secret", str(now_ms), "é🎉", body, now_ms))
		self.assertFalse(WI.verify_signature("séc🚀et", str(now_ms), "0" * 64, body, now_ms))
		self.assertFalse(WI.verify_bearer("ascii-secret", "Bearer é🎉"))
		self.assertFalse(WI.verify_bearer("séc🚀et", "Bearer wrong"))

	def test_batch_duplicate_entry_rollback_preserves_earlier_items(self):
		"""A DuplicateEntryError rollback on item 2 in a batch must not discard item 1 or its outbox row."""
		name, hook_id, secret = self._create_webhook_automation("batch-dup-race", dedupe_path="id")

		existing = frappe.get_doc({
			"doctype": C.WEBHOOK_EVENT_DOCTYPE,
			"hook_id": hook_id,
			"automation": name,
			"trigger_id": "t1",
			"delivery_id": "dup-2",
			"payload_hash": "0" * 64,
			"status": C.WEBHOOK_EVENT_STATUS_QUEUED,
			"received_at": now_datetime(),
			"payload": '{"id":"dup-2"}',
			"headers": "{}",
		}).insert(ignore_permissions=True)
		self.created_events.append(existing.name)
		frappe.db.commit()

		batch_body = json.dumps([
			{"id": "ok-1", "v": 1},
			{"id": "dup-2", "v": 2},
		]).encode("utf-8")

		orig_get_value = frappe.db.get_value
		dup_lookup_count = {"n": 0}

		def _racy_get_value(doctype, filters=None, fieldname="name", *args, **kwargs):
			if (
				doctype == C.WEBHOOK_EVENT_DOCTYPE
				and isinstance(filters, dict)
				and filters.get("delivery_id") == "dup-2"
			):
				dup_lookup_count["n"] += 1
				if dup_lookup_count["n"] == 1:
					return None
			return orig_get_value(doctype, filters, fieldname, *args, **kwargs)

		with patch.object(frappe.db, "get_value", side_effect=_racy_get_value):
			st, out = self._call_receive(hook_id, batch_body, self._sign_headers(secret, batch_body))

		self.assertEqual(st, 202)
		self.assertEqual(len(out["events"]), 2)
		first_event_name = out["events"][0]
		self.assertEqual(out["events"][1], existing.name)
		self.assertTrue(frappe.db.exists(C.WEBHOOK_EVENT_DOCTYPE, first_event_name))
		outbox_rows = frappe.get_all(C.OUTBOX_DOCTYPE, fields=["name", "payload"])
		matching = [r for r in outbox_rows if json.loads(r.payload).get("docname") == first_event_name]
		self.assertEqual(len(matching), 1)


class TestReceiveThroughFrappeRequestParsing(_WebhookInboundTestBase):
	"""Verify receive() through real Werkzeug Request + frappe.app.make_form_dict parsing."""

	def _call_receive_real(
		self,
		query_string: dict | None,
		body_bytes: bytes,
		headers: dict | None = None,
		content_type: str = "application/json",
		ip: str = "203.0.113.9",
		cache: FakeCache | None = None,
	) -> tuple[int, dict]:
		"""Build a real Werkzeug Request, run frappe.app.make_form_dict, and call receive()."""
		prev_user = frappe.session.user
		frappe.set_user("Guest")
		env = EnvironBuilder(
			method="POST",
			path="/api/method/msuite_automation.msuite_automation.api.webhooks.receive",
			query_string=query_string or {},
			data=body_bytes,
			content_type=content_type,
			headers=headers or {},
		).get_environ()
		request = Request(env)
		frappe.local.request = request
		frappe.app.make_form_dict(request)
		frappe.local.response = frappe._dict()
		frappe.local.request_ip = ip
		try:
			with patch("frappe.rate_limiter.frappe.cache", cache or FakeCache()):
				out = webhook_api.receive()
			status = frappe.local.response.get("http_status_code", 200)
			return status, out
		finally:
			frappe.set_user(prev_user)
			frappe.local.request = self._prev_request

	def test_real_request_json_object_array_and_body_hook_override(self):
		"""Signed JSON object, JSON array of 2, and body containing 'hook':'other' all route via ?hook= -> 202."""
		_name, hook_id, secret = self._create_webhook_automation("real-parse")

		obj_body = b'{"event":"lead.created","amount":42}'
		st_obj, out_obj = self._call_receive_real(
			{"hook": hook_id},
			obj_body,
			self._sign_headers(secret, obj_body),
		)
		self.assertEqual(st_obj, 202)
		self.assertEqual(len(out_obj["events"]), 1)
		ev_obj = frappe.get_doc(C.WEBHOOK_EVENT_DOCTYPE, out_obj["events"][0])
		self.assertEqual(json.loads(ev_obj.payload), json.loads(obj_body))

		arr_body = b'[{"n":1},{"n":2}]'
		st_arr, out_arr = self._call_receive_real(
			{"hook": hook_id},
			arr_body,
			self._sign_headers(secret, arr_body),
		)
		self.assertEqual(st_arr, 202)
		self.assertEqual(len(out_arr["events"]), 2)
		self.assertEqual(
			[json.loads(frappe.get_doc(C.WEBHOOK_EVENT_DOCTYPE, n).payload) for n in out_arr["events"]],
			json.loads(arr_body),
		)

		override_body = b'{"hook":"other","ok":true}'
		st_ovr, out_ovr = self._call_receive_real(
			{"hook": hook_id},
			override_body,
			self._sign_headers(secret, override_body),
		)
		self.assertEqual(st_ovr, 202)
		self.assertEqual(len(out_ovr["events"]), 1)
		ev_ovr = frappe.get_doc(C.WEBHOOK_EVENT_DOCTYPE, out_ovr["events"][0])
		self.assertEqual(json.loads(ev_ovr.payload), json.loads(override_body))

	def test_real_request_form_encoded_missing_hook_and_wrong_sig(self):
		"""Form-encoded POST -> 400; missing ?hook= -> identical 404; wrong signature -> 401."""
		_name, hook_id, secret = self._create_webhook_automation("real-errors")

		form_body = b"a=1&b=2"
		st_form, _ = self._call_receive_real(
			{"hook": hook_id},
			form_body,
			self._sign_headers(secret, form_body),
			content_type="application/x-www-form-urlencoded",
		)
		self.assertEqual(st_form, 400)

		st_unknown, body_unknown = self._call_receive_real(
			{"hook": "unknown-hook-id"},
			b'{"x":1}',
		)
		st_missing, body_missing = self._call_receive_real(
			None,
			b'{"x":1}',
		)
		self.assertEqual(st_unknown, 404)
		self.assertEqual(st_missing, 404)
		self.assertEqual(body_missing, body_unknown)

		st_sig, _ = self._call_receive_real(
			{"hook": hook_id},
			b'{"x":1}',
			{C.HDR_TIMESTAMP: str(int(time.time() * 1000)), C.HDR_SIGNATURE: "0" * 64},
		)
		self.assertEqual(st_sig, 401)

	def test_real_request_non_ascii_auth_returns_identical_401(self):
		"""Non-ASCII signature header and bearer token return 401 with the standard auth-error body."""
		_name1, sig_hook, _s1 = self._create_webhook_automation("real-nonascii-sig", auth_mode="MSuite signature")
		_name2, br_hook, _s2 = self._create_webhook_automation("real-nonascii-br", auth_mode="Bearer token")
		body = b'{"x":1}'

		st_std, body_std = self._call_receive_real(
			{"hook": sig_hook},
			body,
			{C.HDR_TIMESTAMP: str(int(time.time() * 1000)), C.HDR_SIGNATURE: "0" * 64},
		)
		self.assertEqual(st_std, 401)

		st_sig_na, body_sig_na = self._call_receive_real(
			{"hook": sig_hook},
			body,
			{C.HDR_TIMESTAMP: str(int(time.time() * 1000)), C.HDR_SIGNATURE: "é🎉"},
		)
		self.assertEqual(st_sig_na, 401)
		self.assertEqual(body_sig_na, body_std)

		st_br_na, body_br_na = self._call_receive_real(
			{"hook": br_hook},
			body,
			{"Authorization": "Bearer é🎉"},
		)
		self.assertEqual(st_br_na, 401)
		self.assertEqual(body_br_na, body_std)

	def test_rate_limit_applies_when_hook_query_missing(self):
		"""Per-IP rate limit still counts and blocks requests when ?hook= is omitted."""
		fake_cache = FakeCache()
		limit = 3
		with patch(
			"msuite_automation.msuite_automation.api.webhooks.get_int_conf",
			side_effect=lambda k, d, **kw: limit if k == C.WEBHOOK_INBOUND_RATE_PER_IP_KEY else d,
		):
			for _ in range(limit):
				st, _ = self._call_receive_real(None, b'{"x":1}', ip="198.51.100.77", cache=fake_cache)
				self.assertEqual(st, 404)
			with self.assertRaises(frappe.RateLimitExceededError):
				self._call_receive_real(None, b'{"x":1}', ip="198.51.100.77", cache=fake_cache)

	def test_dedupe_future_skewed_timestamp_across_five_minutes(self):
		"""A request signed +4m in the future and replayed +5m01s later deduplicates to the same event."""
		name, hook_id, secret = self._create_webhook_automation("dedupe-skew-future")
		body = b'{"skew":"future"}'
		t0_dt = now_datetime()
		t0_ms = int(t0_dt.timestamp() * 1000)
		signed_hdrs = self._sign_headers(secret, body, ts_ms=t0_ms + 240_000)

		with (
			patch("msuite_automation.msuite_automation.api.webhooks.time.time", return_value=t0_ms / 1000.0),
			patch("msuite_automation.msuite_automation.engine.webhook_inbound.now_datetime", return_value=t0_dt),
		):
			st1, out1 = self._call_receive(hook_id, body, signed_hdrs)
		self.assertEqual(st1, 202)

		t1_dt = add_to_date(t0_dt, seconds=301)
		t1_ms = int(t1_dt.timestamp() * 1000)
		with (
			patch("msuite_automation.msuite_automation.api.webhooks.time.time", return_value=t1_ms / 1000.0),
			patch("msuite_automation.msuite_automation.engine.webhook_inbound.now_datetime", return_value=t1_dt),
		):
			st2, out2 = self._call_receive(hook_id, body, signed_hdrs)
		self.assertEqual(st2, 202)
		self.assertEqual(out1["events"], out2["events"])
		self.assertEqual(frappe.db.count(C.WEBHOOK_EVENT_DOCTYPE, {"automation": name}), 1)
