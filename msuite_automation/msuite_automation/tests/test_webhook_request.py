"""Tests for the webhook request builder and HMAC signing (spec sections 5.3 and 5.4)."""

import json
import unittest
from unittest.mock import patch

import frappe

from msuite_automation.msuite_automation import constants as C
from msuite_automation.msuite_automation.engine import webhook_request as R

FIXED_TIME_SECONDS = 1700000000.0
FIXED_TIME_MS = 1700000000000
SIGNATURE_LITERAL = "5da47045c3fc92095eeeea8a5e990ff57325aa8b0434f8677960c6de158fe578"  # hmac_sha256("s", "1700000000000." + '{"a":1}')
URL = "https://hooks.example.com/mention"


def _ctx(doc_overrides: dict | None = None, **extra):
	"""Build a run context with a plain Social Mention snapshot."""
	doc = frappe._dict(doctype="Social Mention", name="SM-0001", username="anna", text="hello", raw_payload='{"secret": 1}')
	doc.update(doc_overrides or {})
	automation = frappe._dict(
		name="AUT-0001", owner="Administrator",
		triggers=[frappe._dict(trigger_id="t1", trigger_type="Document Event", doc_event="After Insert")],
	)
	return frappe._dict(automation=automation, doc=doc, run="RUN-0001", trigger_id="t1", vars={}, **extra)


def _step(**overrides):
	"""Build a Send Webhook step with the schema defaults."""
	values = dict(
		step_id="s1", webhook_method="POST", webhook_url=URL, webhook_headers=[], webhook_query="",
		webhook_body_mode="Record snapshot", webhook_body="", webhook_signing_secret=None,
	)
	values.update(overrides)
	return frappe._dict(**values)


def _build(step=None, ctx=None, **kwargs):
	"""Call build_request with a fixed delivery key."""
	kwargs.setdefault("delivery_key", "k" * 40)
	return R.build_request(ctx or _ctx(), step or _step(), **kwargs)


class TestSign(unittest.TestCase):
	"""sign() is hex HMAC-SHA256 over timestamp + '.' + raw body."""

	def test_known_value(self):
		"""A fixed input gives the literal computed independently with Python hmac."""
		self.assertEqual(R.sign("s", FIXED_TIME_MS, b'{"a":1}'), SIGNATURE_LITERAL)

	def test_one_changed_byte_changes_the_signature(self):
		"""Body, timestamp and secret all matter."""
		base = R.sign("s", FIXED_TIME_MS, b'{"a":1}')
		self.assertNotEqual(base, R.sign("s", FIXED_TIME_MS, b'{"a":2}'))
		self.assertNotEqual(base, R.sign("s", FIXED_TIME_MS + 1, b'{"a":1}'))
		self.assertNotEqual(base, R.sign("t", FIXED_TIME_MS, b'{"a":1}'))

	def test_empty_body(self):
		"""A request with no body signs the empty byte string."""
		self.assertEqual(len(R.sign("s", FIXED_TIME_MS, b"")), 64)


class TestSnapshotBody(unittest.TestCase):
	"""Default body (spec 5.3)."""

	def test_envelope_keys_and_excluded_field(self):
		"""The envelope has the spec keys and record.fields drops raw_payload."""
		payload = json.loads(_build().body)
		self.assertEqual(set(payload), {"event", "automation", "run", "step", "occurred_at", "record"})
		self.assertEqual(payload["event"], "Social Mention.after_insert")
		self.assertEqual((payload["automation"], payload["run"], payload["step"]), ("AUT-0001", "RUN-0001", "s1"))
		self.assertEqual(payload["record"]["doctype"], "Social Mention")
		self.assertEqual(payload["record"]["name"], "SM-0001")
		self.assertEqual(payload["record"]["fields"]["text"], "hello")
		self.assertNotIn("raw_payload", payload["record"]["fields"])
		self.assertRegex(payload["occurred_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

	def test_non_document_event_uses_trigger_type(self):
		"""A trigger without doc_event names the event by trigger type."""
		ctx = _ctx()
		ctx.automation.triggers = [frappe._dict(trigger_id="t1", trigger_type="Schedule", doc_event=None)]
		self.assertEqual(json.loads(_build(ctx=ctx).body)["event"], "Social Mention.schedule")

	def test_jinja_in_record_data_is_never_rendered(self):
		"""Review focus 2: template syntax inside record data reaches the receiver unchanged."""
		for text in ("{{ 7*7 }}", "{% if 1 %}x{% endif %}", "{{ frappe.db }}"):
			with self.subTest(text=text):
				built = _build(ctx=_ctx({"text": text}))
				self.assertEqual(json.loads(built.body)["record"]["fields"]["text"], text)

	def test_unicode_and_emoji_round_trip_as_utf8(self):
		"""Non-ASCII text is sent as UTF-8, not as \\u escapes."""
		text = "héllo 😀 ñ 日本語"
		built = _build(ctx=_ctx({"text": text}))
		self.assertIn(text.encode("utf-8"), built.body)
		self.assertEqual(json.loads(built.body)["record"]["fields"]["text"], text)

	def test_body_over_the_limit_is_an_error_and_exact_limit_passes(self):
		"""Review focus 5: too large is refused. No truncation."""
		overhead = len(_build(ctx=_ctx({"text": ""})).body)
		fits = _ctx({"text": "x" * (C.WEBHOOK_MAX_REQUEST_BYTES - overhead)})
		self.assertLessEqual(len(_build(ctx=fits).body), C.WEBHOOK_MAX_REQUEST_BYTES)
		too_big = _ctx({"text": "x" * (C.WEBHOOK_MAX_REQUEST_BYTES - overhead + 1)})
		with self.assertRaisesRegex(R.WebhookRequestError, "request too large"):
			_build(ctx=too_big)

	def test_body_mode_none_and_get_send_no_body(self):
		"""Mode None and every GET have no body and no Content-Type."""
		for step in (_step(webhook_body_mode="None"), _step(webhook_method="GET")):
			with self.subTest(method=step.webhook_method, mode=step.webhook_body_mode):
				built = _build(step=step)
				self.assertIsNone(built.body)
				self.assertNotIn("Content-Type", built.app_headers)


class TestCustomBody(unittest.TestCase):
	"""Custom JSON body renders string values only."""

	def test_renders_string_values_and_keeps_other_types(self):
		"""Jinja runs on string values. Keys, numbers, booleans and null stay as they are."""
		body = '{"user": "{{ doc.username }}", "n": 5, "ok": true, "x": null, "list": ["{{ doc.text }}", 1], "{{ k }}": "v"}'
		parsed = json.loads(_build(step=_step(webhook_body_mode="Custom JSON", webhook_body=body)).body)
		self.assertEqual(parsed, {"user": "anna", "n": 5, "ok": True, "x": None, "list": ["hello", 1], "{{ k }}": "v"})

	def test_rendered_output_is_not_rendered_again(self):
		"""A value that renders to template syntax stays text."""
		ctx = _ctx({"text": "{{ 7*7 }}"})
		parsed = json.loads(_build(step=_step(webhook_body_mode="Custom JSON", webhook_body='{"t": "{{ doc.text }}"}'), ctx=ctx).body)
		self.assertEqual(parsed["t"], "{{ 7*7 }}")

	def test_blocked_template_is_an_error(self):
		"""Database access from a template is refused."""
		body = '{"e": "{{ frappe.db.get_value(\'User\', \'Administrator\', \'email\') }}"}'
		with self.assertRaises(R.WebhookRequestError):
			_build(step=_step(webhook_body_mode="Custom JSON", webhook_body=body))

	def test_empty_or_invalid_custom_json_is_an_error(self):
		"""Custom JSON needs a body that parses."""
		for body in ("", "   ", "{not json", "not json"):
			with self.subTest(body=body):
				with self.assertRaises(R.WebhookRequestError):
					_build(step=_step(webhook_body_mode="Custom JSON", webhook_body=body))

	def test_body_override_is_used_literally(self):
		"""A test request body typed by the user is JSON text and is not rendered."""
		built = _build(body_override='{"typed": "{{ doc.username }}"}')
		self.assertEqual(json.loads(built.body), {"typed": "{{ doc.username }}"})
		with self.assertRaises(R.WebhookRequestError):
			_build(body_override="{broken")

	def test_vars_are_available_to_templates(self):
		"""Run variables (v2) render through {{ vars.name }}."""
		ctx = _ctx()
		ctx["vars"] = {"risk": 12}
		parsed = json.loads(_build(step=_step(webhook_body_mode="Custom JSON", webhook_body='{"r": "{{ vars.risk }}"}'), ctx=ctx).body)
		self.assertEqual(parsed["r"], "12")


class TestUrlQueryAndHeaders(unittest.TestCase):
	"""URL, query and header rendering and the headers the app adds."""

	def test_url_is_rendered_and_empty_is_an_error(self):
		"""The URL renders with Jinja. A blank result is an error."""
		built = _build(step=_step(webhook_url="https://hooks.example.com/{{ doc.username }}"))
		self.assertEqual(built.url, "https://hooks.example.com/anna")
		for url in ("", "   ", "{{ doc.nothing }}"):
			with self.subTest(url=url):
				with self.assertRaisesRegex(R.WebhookRequestError, "URL is empty"):
					_build(step=_step(webhook_url=url))

	def test_query_values_are_rendered_to_strings(self):
		"""Query values render. Non-string values become JSON text. null becomes an empty string."""
		query = '{"u": "{{ doc.username }}", "n": 5, "b": true, "z": null}'
		self.assertEqual(_build(step=_step(webhook_query=query)).params, {"u": "anna", "n": "5", "b": "true", "z": ""})
		for bad in ("[1]", "{bad", '"x"'):
			with self.subTest(query=bad):
				with self.assertRaises(R.WebhookRequestError):
					_build(step=_step(webhook_query=bad))

	def test_user_headers_are_rendered_and_names_listed_without_values(self):
		"""Header values render. header_names has names only. The secret value is not in repr()."""
		rows = [frappe._dict(header_name="Authorization", header_value="Bearer abc-{{ doc.username }}")]
		built = _build(step=_step(webhook_headers=rows))
		self.assertEqual(built.headers, {"Authorization": "Bearer abc-anna"})
		self.assertIn("Authorization", built.header_names)
		self.assertNotIn("abc", " ".join(built.header_names))
		self.assertNotIn("abc", repr(built))

	def test_header_problems_are_errors(self):
		"""CR or LF in a rendered value, an X-MSuite- name and a missing saved value are refused."""
		cases = {
			"newline": frappe._dict(header_name="X-A", header_value="a\nb"),
			"carriage return": frappe._dict(header_name="X-A", header_value="a\rb"),
			"msuite prefix": frappe._dict(header_name="x-msuite-signature", header_value="v"),
			"masked": frappe._dict(header_name="X-A", header_value="********"),
		}
		for label, row in cases.items():
			with self.subTest(case=label):
				with self.assertRaises(R.WebhookRequestError):
					_build(step=_step(webhook_headers=[row]))

	def test_blank_header_rows_are_skipped(self):
		"""A row with no name is ignored."""
		built = _build(step=_step(webhook_headers=[frappe._dict(header_name="  ", header_value="v")]))
		self.assertEqual(built.headers, {})

	def test_app_headers_without_secret(self):
		"""Idempotency key equals the delivery key. No signature headers without a secret. No test header."""
		built = _build(delivery_key="d" * 40)
		self.assertEqual(built.app_headers[C.HDR_IDEMPOTENCY], "d" * 40)
		self.assertEqual(built.app_headers["User-Agent"], C.WEBHOOK_USER_AGENT)
		self.assertEqual(built.app_headers["Content-Type"], "application/json")
		for name in (C.HDR_SIGNATURE, C.HDR_TIMESTAMP, C.HDR_TEST):
			self.assertNotIn(name, built.app_headers)

	def test_idempotency_key_is_stable_across_builds(self):
		"""The same delivery key gives the same header on a retry."""
		first = _build(delivery_key="e" * 40).app_headers[C.HDR_IDEMPOTENCY]
		second = _build(delivery_key="e" * 40).app_headers[C.HDR_IDEMPOTENCY]
		self.assertEqual(first, second)

	def test_signature_headers_verify_with_the_secret(self):
		"""Timestamp and signature are added with a secret and verify over timestamp + '.' + body."""
		with patch.object(R.time, "time", return_value=FIXED_TIME_SECONDS):
			built = _build(step=_step(webhook_signing_secret="s"))
		self.assertEqual(built.app_headers[C.HDR_TIMESTAMP], str(FIXED_TIME_MS))
		self.assertEqual(built.app_headers[C.HDR_SIGNATURE], R.sign("s", FIXED_TIME_MS, built.body))

	def test_get_with_secret_signs_the_empty_body(self):
		"""A GET is signed over an empty body."""
		with patch.object(R.time, "time", return_value=FIXED_TIME_SECONDS):
			built = _build(step=_step(webhook_method="GET", webhook_signing_secret="s"))
		self.assertEqual(built.app_headers[C.HDR_SIGNATURE], R.sign("s", FIXED_TIME_MS, b""))

	def test_test_header_only_for_test_requests(self):
		"""X-MSuite-Test is set when is_test is true."""
		self.assertEqual(_build(is_test=True).app_headers[C.HDR_TEST], "true")

	def test_secrets_never_appear_in_the_built_request_text(self):
		"""Neither the signing secret nor a header value is in repr() or header_names."""
		rows = [frappe._dict(header_name="Authorization", header_value="Bearer top-secret-token")]
		built = _build(step=_step(webhook_headers=rows, webhook_signing_secret="signing-secret-value"))
		text = repr(built) + " ".join(built.header_names)
		self.assertNotIn("top-secret-token", text)
		self.assertNotIn("signing-secret-value", text)

	def test_password_values_are_read_with_get_password(self):
		"""A saved Document row hands its Password value over through get_password()."""
		class Row(frappe._dict):
			def get_password(self, fieldname, raise_exception=True):
				return "decrypted-value"

		row = Row(header_name="X-Key", header_value="*****")
		self.assertEqual(_build(step=_step(webhook_headers=[row])).headers, {"X-Key": "decrypted-value"})
		step = _step(webhook_signing_secret="*****")
		step.get_password = lambda fieldname, raise_exception=True: "stored-secret"
		with patch.object(R.time, "time", return_value=FIXED_TIME_SECONDS):
			built = _build(step=step)
		self.assertEqual(built.app_headers[C.HDR_SIGNATURE], R.sign("stored-secret", FIXED_TIME_MS, built.body))
