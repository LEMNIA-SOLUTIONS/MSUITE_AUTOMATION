"""Tests for send_webhook: ledger-guarded delivery, result classification, retries, secrets (spec 5.5, 5.14)."""

import json
import socket
import unittest
from unittest.mock import MagicMock, patch

import frappe

from msuite_automation.msuite_automation import constants as C
from msuite_automation.msuite_automation.engine import channels, steps
from msuite_automation.msuite_automation.engine import webhook as W
from msuite_automation.msuite_automation.engine import webhook_ledger as L
from msuite_core.utils.safe_fetch import FetchTooLargeError, RequestSendError, UnsafeUrlError

AUTOMATION = "AUT-ZZ-SEND"
URL = "https://hooks.example.com/mention"
HEADER_SECRET = "Bearer header-secret-value"
SIGNING_SECRET = "signing-secret-value"


def _ctx(**overrides):
	"""Build a run context for a Social Mention with a fixed event version."""
	doc = frappe._dict(doctype="Social Mention", name="SM-ZZ-1", username="anna", text="hello")
	automation = frappe._dict(
		name=AUTOMATION, owner="Administrator",
		triggers=[frappe._dict(trigger_id="t1", trigger_type="Document Event", doc_event="After Insert")],
	)
	ctx = frappe._dict(automation=automation, doc=doc, run="RUN-ZZ-1", trigger_id="t1", vars={}, value="", discriminator="",
		event_version="2026-12-09 10:00:00.000001", entry={})
	ctx.update(overrides)
	return ctx


def _step(**overrides):
	"""Build a Send Webhook step."""
	values = dict(step_id="s1", webhook_method="POST", webhook_url=URL, webhook_headers=[], webhook_query="",
		webhook_body_mode="Record snapshot", webhook_body="", webhook_signing_secret=None, webhook_timeout=0,
		webhook_retry_ambiguous=0, step_type=C.SEND_WEBHOOK)
	values.update(overrides)
	return frappe._dict(**values)


def _reply(status=200, body=b"ok", headers=None):
	"""Return the tuple request_capped returns."""
	return (status, headers or {}, body)


def _row(ctx=None):
	"""Read the ledger row for a context."""
	ctx = ctx or _ctx()
	key = L.build_delivery_key(AUTOMATION, "s1", "Social Mention", "SM-ZZ-1", ctx.event_version)
	return frappe.db.get_value(C.WEBHOOK_DELIVERY_DOCTYPE, key, ["state", "attempts", "http_status"], as_dict=True)


class SendBase(unittest.TestCase):
	"""Patches the network and public-URL check. Cleans committed ledger rows."""

	def setUp(self):
		"""Mock request_capped and validate_public_url."""
		self.send = patch.object(W, "request_capped").start()
		self.send.return_value = _reply()
		self.validate = patch.object(W, "validate_public_url").start()
		self.validate.return_value = ("hooks.example.com", ["93.184.216.34"])
		self.addCleanup(patch.stopall)

	def tearDown(self):
		"""Delete committed ledger rows of this test automation."""
		frappe.db.rollback()
		frappe.db.delete(C.WEBHOOK_DELIVERY_DOCTYPE, {"automation": AUTOMATION})
		frappe.db.commit()

	def run_step(self, step=None, ctx=None):
		"""Call send_webhook and return (outcome, ctx)."""
		ctx = ctx or _ctx()
		return W.send_webhook(ctx, step or _step()), ctx


class TestSuccessAndStatusClasses(SendBase):
	"""2xx, 3xx, 4xx and 5xx handling."""

	def test_2xx_is_sent_and_logged(self):
		"""200 and 204: step sent, ledger Sent, one call, log entry filled with no header values."""
		for status in (200, 204):
			with self.subTest(status=status):
				self.tearDown()
				self.send.reset_mock()
				self.send.return_value = _reply(status, b'{"ok": true}')
				outcome, ctx = self.run_step()
				self.assertEqual(outcome.outcome_status, C.STEP_STATUS_SENT)
				self.assertEqual(self.send.call_count, 1)
				self.assertEqual((_row(ctx).state, _row(ctx).http_status), (C.WEBHOOK_STATE_SENT, status))
				self.assertEqual(ctx.entry["http_status"], status)
				self.assertIn("duration_ms", ctx.entry)
				self.assertEqual(ctx.entry["response"], '{"ok": true}')
				self.assertIn(C.HDR_IDEMPOTENCY, ctx.entry["header_names"])

	def test_definitive_4xx_is_an_error_and_never_retries(self):
		"""400, 401, 404: step error naming the status, ledger Failed, no SendRetry."""
		for status in (400, 401, 404, 422):
			with self.subTest(status=status):
				self.tearDown()
				self.send.return_value = _reply(status)
				outcome, ctx = self.run_step()
				self.assertEqual(outcome.outcome_status, C.STEP_STATUS_ERROR)
				self.assertIn(str(status), outcome.reason)
				self.assertEqual(_row(ctx).state, C.WEBHOOK_STATE_FAILED)

	def test_3xx_is_an_error_and_is_not_followed(self):
		"""A redirect is an error. Exactly one call was made."""
		self.send.return_value = _reply(302, b"", {"Location": "https://internal.example/"})
		outcome, ctx = self.run_step()
		self.assertEqual(outcome.outcome_status, C.STEP_STATUS_ERROR)
		self.assertIn("302", outcome.reason)
		self.assertEqual(self.send.call_count, 1)
		self.assertEqual(_row(ctx).state, C.WEBHOOK_STATE_FAILED)

	def test_safe_statuses_raise_send_retry_then_resend_with_same_key(self):
		"""429 and 503: SendRetry(kind webhook), ledger Failed. The next attempt calls again with attempts 2 and the same key."""
		for status in (429, 503):
			with self.subTest(status=status):
				self.tearDown()
				self.send.reset_mock()
				self.send.return_value = _reply(status)
				ctx = _ctx()
				with self.assertRaises(channels.SendRetry) as caught:
					W.send_webhook(ctx, _step())
				self.assertEqual(caught.exception.kind, "webhook")
				self.assertEqual(_row(ctx).state, C.WEBHOOK_STATE_FAILED)
				self.send.return_value = _reply(200)
				outcome = W.send_webhook(ctx, _step())
				self.assertEqual(outcome.outcome_status, C.STEP_STATUS_SENT)
				self.assertEqual((_row(ctx).state, _row(ctx).attempts), (C.WEBHOOK_STATE_SENT, 2))
				keys = {c.kwargs["app_headers"][C.HDR_IDEMPOTENCY] for c in self.send.call_args_list}
				self.assertEqual(len(keys), 1)

	def test_ambiguous_statuses_are_unknown_and_do_not_retry(self):
		"""500, 502, 504 and any other 5xx: ledger Unknown, 'delivery unknown', one call, no SendRetry."""
		for status in (500, 501, 502, 504):
			with self.subTest(status=status):
				self.tearDown()
				self.send.reset_mock()
				self.send.return_value = _reply(status)
				outcome, ctx = self.run_step()
				self.assertEqual(outcome.outcome_status, C.STEP_STATUS_ERROR)
				self.assertIn("delivery unknown", outcome.reason)
				self.assertEqual(self.send.call_count, 1)
				self.assertEqual(_row(ctx).state, C.WEBHOOK_STATE_UNKNOWN)

	def test_ambiguous_with_opt_in_retries(self):
		"""webhook_retry_ambiguous makes 500 a SendRetry. The ledger is Failed so the retry can reclaim it."""
		self.send.return_value = _reply(500)
		ctx = _ctx()
		with self.assertRaises(channels.SendRetry):
			W.send_webhook(ctx, _step(webhook_retry_ambiguous=1))
		self.assertEqual(_row(ctx).state, C.WEBHOOK_STATE_FAILED)


class TestTransportErrors(SendBase):
	"""Exceptions from request_capped."""

	def test_connect_error_before_send_is_a_safe_retry(self):
		"""request_sent False: SendRetry and ledger Failed."""
		self.send.side_effect = RequestSendError("Connection failed for https://x: boom", request_sent=False)
		ctx = _ctx()
		with self.assertRaises(channels.SendRetry):
			W.send_webhook(ctx, _step())
		self.assertEqual(_row(ctx).state, C.WEBHOOK_STATE_FAILED)

	def test_read_timeout_after_send_is_unknown(self):
		"""request_sent True: ledger Unknown, step error, no SendRetry."""
		self.send.side_effect = RequestSendError("Error reading stream from https://x: timed out", request_sent=True)
		outcome, ctx = self.run_step()
		self.assertEqual(outcome.outcome_status, C.STEP_STATUS_ERROR)
		self.assertIn("delivery unknown", outcome.reason)
		self.assertEqual(_row(ctx).state, C.WEBHOOK_STATE_UNKNOWN)

	def test_response_too_large_is_unknown_and_does_not_crash(self):
		"""Review focus 3: the request was sent, the status is lost. Unknown, readable error."""
		self.send.side_effect = FetchTooLargeError("Downloaded content exceeds limit")
		outcome, ctx = self.run_step()
		self.assertEqual(outcome.outcome_status, C.STEP_STATUS_ERROR)
		self.assertIn("response too large", outcome.reason)
		self.assertEqual(_row(ctx).state, C.WEBHOOK_STATE_UNKNOWN)

	def test_non_utf8_response_is_logged_safely(self):
		"""Review focus 3: binary bytes do not crash. The log text is cut to the limit."""
		self.send.return_value = _reply(200, b"\xff\xfe\x00binary" + b"x" * (C.WEBHOOK_LOG_RESPONSE_CHARS * 2))
		outcome, ctx = self.run_step()
		self.assertEqual(outcome.outcome_status, C.STEP_STATUS_SENT)
		self.assertLessEqual(len(ctx.entry["response"]), C.WEBHOOK_LOG_RESPONSE_CHARS)
		json.dumps(ctx.entry)  # must stay JSON-serializable for the run log

	def test_request_not_sent_errors_are_definitive_failures(self):
		"""ValueError (bad header) and UnsafeUrlError (policy) mean nothing was sent: Failed, step error, no retry."""
		for error in (ValueError("Invalid header name"), UnsafeUrlError("Refused port 8443")):
			with self.subTest(error=type(error).__name__):
				self.tearDown()
				self.send.side_effect = error
				outcome, ctx = self.run_step()
				self.assertEqual(outcome.outcome_status, C.STEP_STATUS_ERROR)
				self.assertEqual(_row(ctx).state, C.WEBHOOK_STATE_FAILED)

	def test_unexpected_exception_is_unknown(self):
		"""An unknown failure after the claim may have sent the request. Do not send again."""
		self.send.side_effect = RuntimeError("boom")
		outcome, ctx = self.run_step()
		self.assertIn("delivery unknown", outcome.reason)
		self.assertEqual(_row(ctx).state, C.WEBHOOK_STATE_UNKNOWN)

	def test_error_text_never_contains_the_url(self):
		"""A token in the URL must not reach the run log or the retry message."""
		url = "https://hooks.example.com/x?token=TOP-SECRET-TOKEN"
		self.send.side_effect = RequestSendError(f"Connection failed for {url}: boom", request_sent=False)
		with self.assertRaises(channels.SendRetry) as caught:
			W.send_webhook(_ctx(), _step(webhook_url=url))
		self.assertNotIn("TOP-SECRET-TOKEN", str(caught.exception))
		self.tearDown()
		self.send.side_effect = RequestSendError(f"Error reading stream from {url}: x", request_sent=True)
		outcome, _ = self.run_step(step=_step(webhook_url=url))
		self.assertNotIn("TOP-SECRET-TOKEN", outcome.reason)


class TestGuardsAndClaims(SendBase):
	"""URL policy before the claim, and ledger decisions."""

	def test_unsafe_urls_are_refused_before_any_call_or_ledger_write(self):
		"""Review focus 1: user-info, trailing-dot localhost and metadata hosts make 0 calls and no ledger row."""
		patch.stopall()  # use the real URL guard in this test
		self.send = patch.object(W, "request_capped").start()
		urls = ["https://good.example@10.0.0.5/x", "https://localhost./x", "https://good.example.:443@169.254.169.254/",
			"http://hooks.example.com/x", "https://hooks.example.com:8443/x"]
		with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]):
			for url in urls:
				with self.subTest(url=url):
					outcome, ctx = self.run_step(step=_step(webhook_url=url))
					self.assertEqual(outcome.outcome_status, C.STEP_STATUS_ERROR)
					self.assertEqual(self.send.call_count, 0)
					self.assertIsNone(_row(ctx))

	def test_builder_error_is_a_step_error_and_leaves_the_ledger_alone(self):
		"""An empty URL or bad template never claims a delivery."""
		for step in (_step(webhook_url=""), _step(webhook_body_mode="Custom JSON", webhook_body="{bad")):
			with self.subTest(step=step.webhook_body_mode):
				outcome, ctx = self.run_step(step=step)
				self.assertEqual(outcome.outcome_status, C.STEP_STATUS_ERROR)
				self.assertIsNone(_row(ctx))
		self.assertEqual(self.send.call_count, 0)

	def test_existing_claims_block_the_call(self):
		"""Sent: duplicate. Fresh Sending: in flight. Unknown: delivery unknown. All make 0 calls."""
		for state, reason in ((C.WEBHOOK_STATE_SENT, "duplicate"), (C.WEBHOOK_STATE_SENDING, "in flight"), (C.WEBHOOK_STATE_UNKNOWN, "delivery unknown")):
			with self.subTest(state=state):
				self.tearDown()
				ctx = _ctx()
				key = L.build_delivery_key(AUTOMATION, "s1", "Social Mention", "SM-ZZ-1", ctx.event_version)
				L.claim(key, automation=AUTOMATION, step_id="s1", reference_doctype="Social Mention", reference_name="SM-ZZ-1", run="RUN-0")
				if state != C.WEBHOOK_STATE_SENDING:
					L.finish(key, state, http_status=200, run="RUN-0")
				outcome = W.send_webhook(ctx, _step())
				self.assertEqual(outcome.outcome_status, C.STEP_STATUS_SKIPPED)
				self.assertEqual(outcome.reason, reason)
				self.assertEqual(self.send.call_count, 0)

	def test_user_retry_reclaims_unknown_once(self):
		"""retry_run (is_user_retry) sends once for an Unknown row and never for a Sent row."""
		ctx = _ctx(is_user_retry=True)
		key = L.build_delivery_key(AUTOMATION, "s1", "Social Mention", "SM-ZZ-1", ctx.event_version)
		L.claim(key, automation=AUTOMATION, step_id="s1", reference_doctype="Social Mention", reference_name="SM-ZZ-1", run="RUN-0")
		L.finish(key, C.WEBHOOK_STATE_UNKNOWN, run="RUN-0")
		self.assertEqual(W.send_webhook(ctx, _step()).outcome_status, C.STEP_STATUS_SENT)
		self.assertEqual(self.send.call_count, 1)
		self.assertEqual(W.send_webhook(ctx, _step()).reason, "duplicate")
		self.assertEqual(self.send.call_count, 1)

	def test_crash_after_the_call_never_sends_twice(self):
		"""The call succeeded and finish() died. A re-run sees a Sending row and does not call again."""
		ctx = _ctx()
		with patch.object(W.webhook_ledger, "finish", side_effect=RuntimeError("worker died")):
			with self.assertRaises(RuntimeError):
				W.send_webhook(ctx, _step())
		self.assertEqual(self.send.call_count, 1)
		self.assertEqual(_row(ctx).state, C.WEBHOOK_STATE_SENDING)
		again = W.send_webhook(ctx, _step())
		self.assertEqual(again.outcome_status, C.STEP_STATUS_SKIPPED)
		self.assertEqual(self.send.call_count, 1)

	def test_two_runs_for_one_event_send_once(self):
		"""A second run (another trigger, a re-queue) with the same event version is a duplicate."""
		self.run_step(ctx=_ctx(run="RUN-A"))
		outcome, _ = self.run_step(ctx=_ctx(run="RUN-B"))
		self.assertEqual(outcome.reason, "duplicate")
		self.assertEqual(self.send.call_count, 1)

	def test_different_event_versions_are_different_events(self):
		"""Two saves (different version) send twice."""
		self.run_step(ctx=_ctx(event_version="v1"))
		self.run_step(ctx=_ctx(event_version="v2"))
		self.assertEqual(self.send.call_count, 2)


class TestCallArguments(SendBase):
	"""What request_capped receives, and secrets."""

	def test_request_capped_gets_the_built_request_and_limits(self):
		"""Method, URL, params, headers, app headers, body, timeout and response cap come from the step and constants."""
		rows = [frappe._dict(header_name="Authorization", header_value=HEADER_SECRET)]
		self.run_step(step=_step(webhook_headers=rows, webhook_query='{"a": "1"}', webhook_signing_secret=SIGNING_SECRET))
		kwargs = self.send.call_args.kwargs
		self.assertEqual(self.send.call_args.args, ("POST", URL))
		self.assertEqual(kwargs["params"], {"a": "1"})
		self.assertEqual(kwargs["headers"], {"Authorization": HEADER_SECRET})
		self.assertIn(C.HDR_SIGNATURE, kwargs["app_headers"])
		self.assertIsInstance(kwargs["body"], bytes)
		self.assertEqual(kwargs["max_bytes"], C.WEBHOOK_MAX_RESPONSE_BYTES)
		self.assertEqual(kwargs["timeout"], C.WEBHOOK_DEFAULT_TIMEOUT_SECONDS)

	def test_timeout_is_defaulted_and_clamped(self):
		"""0, empty and negative use the default. Values above the maximum are cut. Valid values pass."""
		cases = {0: C.WEBHOOK_DEFAULT_TIMEOUT_SECONDS, None: C.WEBHOOK_DEFAULT_TIMEOUT_SECONDS, -5: C.WEBHOOK_DEFAULT_TIMEOUT_SECONDS,
			1: 1, 15: 15, C.WEBHOOK_TIMEOUT_MAX_SECONDS: C.WEBHOOK_TIMEOUT_MAX_SECONDS, 999: C.WEBHOOK_TIMEOUT_MAX_SECONDS}
		for configured, expected in cases.items():
			with self.subTest(configured=configured):
				self.tearDown()
				self.run_step(step=_step(webhook_timeout=configured))
				self.assertEqual(self.send.call_args.kwargs["timeout"], expected)

	def test_secrets_never_reach_the_log_entry_or_error_log(self):
		"""Header value and signing secret are absent from the entry, the outcome text and frappe.log_error."""
		rows = [frappe._dict(header_name="Authorization", header_value=HEADER_SECRET)]
		step = _step(webhook_headers=rows, webhook_signing_secret=SIGNING_SECRET)
		with patch.object(frappe, "log_error") as log_error:
			for status in (200, 404, 500):
				self.tearDown()
				self.send.return_value = _reply(status, b"response text")
				outcome, ctx = self.run_step(step=step)
				blob = json.dumps(ctx.entry) + str(outcome) + str(getattr(outcome, "reason", ""))
				self.assertNotIn("header-secret-value", blob)
				self.assertNotIn(SIGNING_SECRET, blob)
		log_error.assert_not_called()

	def test_execute_dispatches_send_webhook_steps(self):
		"""steps.execute routes the Send Webhook step type to send_webhook."""
		node_ctx = _ctx()
		with patch.object(W, "send_webhook", return_value=C.step_sent()) as mocked:
			outcome = steps.execute(node_ctx, _step())
		mocked.assert_called_once()
		self.assertEqual(outcome.outcome_status, C.STEP_STATUS_SENT)


class TestClassify(unittest.TestCase):
	"""classify_result maps a status or an exception to a class."""

	def test_classes(self):
		"""Spec 5.5 table plus the 5xx ruling."""
		cases = [
			(200, None, "sent"), (299, None, "sent"), (429, None, "safe_retry"), (503, None, "safe_retry"),
			(500, None, "ambiguous"), (502, None, "ambiguous"), (504, None, "ambiguous"), (501, None, "ambiguous"),
			(400, None, "failed"), (404, None, "failed"), (302, None, "failed"), (100, None, "failed"),
			(None, RequestSendError("x", request_sent=False), "safe_retry"),
			(None, RequestSendError("x", request_sent=True), "ambiguous"),
			(None, FetchTooLargeError("x"), "ambiguous"),
			(None, ValueError("x"), "failed"), (None, UnsafeUrlError("x"), "failed"),
			(None, RuntimeError("x"), "ambiguous"),
		]
		for status, error, expected in cases:
			with self.subTest(status=status, error=type(error).__name__ if error else None):
				self.assertEqual(W.classify_result(status, error), expected)
