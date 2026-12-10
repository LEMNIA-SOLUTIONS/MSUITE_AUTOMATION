"""Send Webhook step: one outbound HTTP request per event, guarded by the delivery ledger.

Order of work (spec 5.5): build the request, check the URL, claim the delivery in the ledger,
call, record the result in the ledger, then map the result to a step outcome. The claim and the
result are committed, so a crash cannot make the same event send twice (spec 5.14).
"""

from __future__ import annotations

import time
from typing import Literal

from frappe.utils import cint

from msuite_automation.msuite_automation.constants import (
	WEBHOOK_DEFAULT_TIMEOUT_SECONDS,
	WEBHOOK_LOG_RESPONSE_CHARS,
	WEBHOOK_MAX_RESPONSE_BYTES,
	WEBHOOK_RETRY_KIND,
	WEBHOOK_SAFE_RETRY_STATUSES,
	WEBHOOK_SERVER_ERROR_MIN_STATUS,
	WEBHOOK_STATE_FAILED,
	WEBHOOK_STATE_SENT,
	WEBHOOK_STATE_UNKNOWN,
	WEBHOOK_TIMEOUT_MAX_SECONDS,
	WEBHOOK_TIMEOUT_MIN_SECONDS,
	StepOutcome,
	step_error,
	step_sent,
	step_skipped,
)
from msuite_automation.msuite_automation.engine import webhook_ledger, webhook_vars
from msuite_automation.msuite_automation.engine.channels import SendRetry
from msuite_automation.msuite_automation.engine.graph import g
from msuite_automation.msuite_automation.engine.webhook_request import WebhookRequestError, build_request
from msuite_core.utils.safe_fetch import (
	FetchTooLargeError,
	RequestSendError,
	UnsafeUrlError,
	request_capped,
	validate_public_url,
)

ResultClass = Literal["sent", "safe_retry", "ambiguous", "failed"]
HTTP_OK_MIN, HTTP_OK_MAX = 200, 299
MS_PER_SECOND = 1000
UTF8_BYTES_PER_CHAR = 4  # decode at most this many bytes per logged character
REASON_DELIVERY_UNKNOWN = "delivery unknown"
REASON_RESPONSE_TOO_LARGE = "response too large"
REASON_NO_RESPONSE = "no complete response after the request was sent"
REASON_NOT_CONNECTED = "could not connect"


def send_webhook(ctx, step) -> StepOutcome:
	"""Run one Send Webhook step for the current record.

	Args:
		ctx: Step context. Uses ``automation``, ``doc``, ``run``, ``trigger_id``, ``value``,
			``discriminator``, ``event_version``, ``is_user_retry`` and the ``entry`` dict of the run log.
		step: Automation Step document or dict.

	Returns:
		StepOutcome: ``sent``, ``skipped`` (duplicate, in flight or delivery unknown) or ``error``.

	Raises:
		channels.SendRetry: When the receiver certainly did not process the request (connect error,
			429, 503), or an ambiguous failure on a step with ``webhook_retry_ambiguous``.

	Side Effects:
		Writes and commits Automation Webhook Delivery rows, makes one HTTP request, and fills
		``ctx.entry`` with the status, duration, truncated response and header names (never values).
	"""
	automation, doc = g(ctx, "automation"), ctx.doc
	step_id = g(step, "step_id")
	key = webhook_ledger.build_delivery_key(
		g(automation, "name"), step_id, doc.doctype, doc.name, _event_version(ctx),
		ctx.get("discriminator") or "", ctx.get("value") or "",
	)
	try:
		built = build_request(ctx, step, delivery_key=key)
		validate_public_url(built.url)
	except WebhookRequestError as err:
		return step_error(str(err))
	except UnsafeUrlError as err:
		return step_error(f"URL not allowed: {err}")

	claim = webhook_ledger.claim(
		key, automation=g(automation, "name"), step_id=step_id, reference_doctype=doc.doctype,
		reference_name=doc.name, run=ctx.get("run") or "", is_user_retry=bool(ctx.get("is_user_retry")),
	)
	if not claim.granted:
		# Known limitation: a step skipped as duplicate / in flight / delivery unknown makes
		# no HTTP request, so any response webhook_mappings on this step are not populated.
		return step_skipped(claim.reason)

	status, body, error = None, b"", None
	started = time.monotonic()
	_response_headers = {}
	try:
		status, _response_headers, body = request_capped(
			built.method, built.url, headers=built.headers, app_headers=built.app_headers,
			params=built.params or None, body=built.body, max_bytes=WEBHOOK_MAX_RESPONSE_BYTES,
			timeout=request_timeout(step),
		)
	except Exception as err:  # classify_result decides what each kind of failure means
		error = err
	_fill_entry(ctx, built.header_names, status, started, body)

	result = classify_result(status, error)
	retry_ambiguous = bool(cint(g(step, "webhook_retry_ambiguous")))
	webhook_ledger.finish(key, _ledger_state(result, retry_ambiguous), http_status=status, run=ctx.get("run") or "")
	reason = failure_reason(status, error)
	if result == "sent":
		mapped = webhook_vars.extract_response_vars(
			g(step, "webhook_mappings") or [], status, _response_headers, body
		)
		if mapped:
			if isinstance(ctx.get("vars"), dict):
				ctx["vars"].update(mapped)
			elif hasattr(ctx, "__setitem__"):
				ctx["vars"] = dict(mapped)
		return step_sent()
	if result == "safe_retry" or (result == "ambiguous" and retry_ambiguous):
		raise SendRetry(WEBHOOK_RETRY_KIND, f"webhook: {reason}")
	if result == "ambiguous":
		return step_error(f"{REASON_DELIVERY_UNKNOWN}: {reason}")
	return step_error(reason)


def classify_result(status: int | None, error: BaseException | None) -> ResultClass:
	"""Say what a response or an exception means for delivery (spec 5.5).

	Args:
		status: HTTP status of the response, or None when there was none.
		error: Exception raised by the request, or None.

	Returns:
		str: ``sent`` (2xx), ``safe_retry`` (the receiver did not process the request: connect error
		before send, 429, 503), ``ambiguous`` (it may have: timeout after send, response too large,
		any other 5xx, unknown errors) or ``failed`` (a definitive refusal: other 4xx, 3xx, bad input).
	"""
	if error is not None:
		if isinstance(error, RequestSendError):
			return "ambiguous" if error.request_sent else "safe_retry"
		if isinstance(error, (ValueError, UnsafeUrlError)):
			return "failed"
		return "ambiguous"  # FetchTooLargeError and anything unknown: a response may exist
	if status is None:
		return "ambiguous"
	if HTTP_OK_MIN <= status <= HTTP_OK_MAX:
		return "sent"
	if status in WEBHOOK_SAFE_RETRY_STATUSES:
		return "safe_retry"
	if status >= WEBHOOK_SERVER_ERROR_MIN_STATUS:
		return "ambiguous"
	return "failed"


def _ledger_state(result: ResultClass, retry_ambiguous: bool) -> str:
	"""Pick the ledger end state. An ambiguous result that will retry stays reclaimable (Failed)."""
	if result == "sent":
		return WEBHOOK_STATE_SENT
	if result == "ambiguous" and not retry_ambiguous:
		return WEBHOOK_STATE_UNKNOWN
	return WEBHOOK_STATE_FAILED


def failure_reason(status: int | None, error: BaseException | None) -> str:
	"""Describe a failure without the URL, headers or secrets.

	Args:
		status: HTTP status code, or None if no response was received.
		error: Exception raised during the request, or None.

	Returns:
		str: Human-readable failure reason safe for logs and API responses.
	"""
	if error is None:
		return f"HTTP {status}"
	if isinstance(error, FetchTooLargeError):
		return REASON_RESPONSE_TOO_LARGE
	if isinstance(error, RequestSendError):
		return REASON_NO_RESPONSE if error.request_sent else REASON_NOT_CONNECTED
	if isinstance(error, UnsafeUrlError):
		return f"URL not allowed: {error}"
	if isinstance(error, ValueError):
		return str(error)
	return type(error).__name__


def request_timeout(step) -> int:
	"""Return the step timeout in seconds: the default when unset or below the minimum, cut to the maximum.

	Args:
		step: Automation Step document or dict.

	Returns:
		int: Clamped timeout in seconds.
	"""
	seconds = cint(g(step, "webhook_timeout"))
	if seconds < WEBHOOK_TIMEOUT_MIN_SECONDS:
		return WEBHOOK_DEFAULT_TIMEOUT_SECONDS
	return min(seconds, WEBHOOK_TIMEOUT_MAX_SECONDS)


def response_log_text(body: bytes | None) -> str:
	"""Decode a response body snippet for logging, capped to ``WEBHOOK_LOG_RESPONSE_CHARS``.

	Args:
		body: Raw response bytes, or None.

	Returns:
		str: UTF-8 decoded text (invalid sequences replaced), truncated to
			``WEBHOOK_LOG_RESPONSE_CHARS`` characters.
	"""
	raw = (body or b"")[: WEBHOOK_LOG_RESPONSE_CHARS * UTF8_BYTES_PER_CHAR]
	return raw.decode("utf-8", errors="replace")[:WEBHOOK_LOG_RESPONSE_CHARS]


def _event_version(ctx) -> str:
	"""Return the record version captured at run start, or the record's own version when the run has none."""
	version = ctx.get("event_version")
	if version:
		return str(version)
	doc = ctx.doc
	return str(getattr(doc, "modified", None) or getattr(doc, "creation", None) or "")


def _fill_entry(ctx, header_names: list, status: int | None, started: float, body: bytes) -> None:
	"""Write the run-log fields of this request into ``ctx.entry``. Header names only, never values."""
	entry = ctx.get("entry")
	if not isinstance(entry, dict):
		return
	entry.update(
		http_status=status,
		duration_ms=int((time.monotonic() - started) * MS_PER_SECOND),
		response=response_log_text(body),
		header_names=list(header_names),
	)
