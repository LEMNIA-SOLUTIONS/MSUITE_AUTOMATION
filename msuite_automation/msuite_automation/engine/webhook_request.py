"""Build one outbound webhook request: render templates, choose the body, add app headers, sign.

Pure of side effects: no HTTP call and no ledger write. Used by the real send, the test request
and the dry run. See spec sections 5.3 and 5.4.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import frappe

from msuite_automation.msuite_automation.constants import (
	HDR_IDEMPOTENCY,
	HDR_SIGNATURE,
	HDR_TEST,
	HDR_TIMESTAMP,
	WEBHOOK_BODY_MODE_CUSTOM,
	WEBHOOK_BODY_MODE_NONE,
	WEBHOOK_BODY_MODE_SNAPSHOT,
	WEBHOOK_MAX_REQUEST_BYTES,
	WEBHOOK_SNAPSHOT_EXCLUDED_BY_DOCTYPE,
	WEBHOOK_SNAPSHOT_EXCLUDED_FIELDS,
	WEBHOOK_USER_AGENT,
)
from msuite_automation.msuite_automation.engine.graph import g
from msuite_automation.msuite_automation.engine.notify import _readable_doc_snapshot, _render_template_field

BODY_MODE_SNAPSHOT = WEBHOOK_BODY_MODE_SNAPSHOT
BODY_MODE_CUSTOM = WEBHOOK_BODY_MODE_CUSTOM
BODY_MODE_NONE = WEBHOOK_BODY_MODE_NONE
DEFAULT_METHOD = "POST"
CONTENT_TYPE_JSON = "application/json"
MASK_CHAR = "*"
OCCURRED_AT_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
MS_PER_SECOND = 1000
REQUEST_TOO_LARGE = "request too large"


class WebhookRequestError(Exception):
	"""The request cannot be built. The message is readable by the user."""


@dataclass
class BuiltRequest:
	"""A fully rendered request. Secret-bearing fields are left out of repr()."""

	method: str
	url: str
	params: dict = field(default_factory=dict)
	headers: dict = field(default_factory=dict, repr=False)  # user headers, values may be secret
	app_headers: dict = field(default_factory=dict, repr=False)  # headers the app sets itself
	body: bytes | None = field(default=None, repr=False)
	header_names: list = field(default_factory=list)  # names only, never values


def sign(secret: str, timestamp_ms: int, body: bytes) -> str:
	"""Sign a request: hex HMAC-SHA256 of ``f"{timestamp_ms}."`` followed by the raw body.

	The source string has no method and no URL, so a reverse proxy cannot break it.

	Args:
		secret: Signing secret.
		timestamp_ms: Epoch milliseconds, sent in the timestamp header.
		body: Raw request body bytes (empty bytes when there is no body).

	Returns:
		str: 64-character hex digest.
	"""
	source = f"{timestamp_ms}.".encode() + (body or b"")
	return hmac.new(secret.encode("utf-8"), source, hashlib.sha256).hexdigest()


def build_request(
	ctx, step, *, delivery_key: str, is_test: bool = False, body_override: str | None = None
) -> BuiltRequest:
	"""Render a Send Webhook step into a request.

	Jinja runs only on the URL, query values, header values and string values of a Custom JSON body.
	Record data is inserted as data and is never rendered.

	Args:
		ctx: Run context with ``automation``, ``doc``, ``run`` and ``trigger_id``, and optional ``vars``.
		step: Automation Step document or dict.
		delivery_key: Idempotency key for the request (same for every attempt of one event).
		is_test: True for a test request. Adds the test header.
		body_override: JSON text typed by the user for a test request. Used as is, not rendered.

	Returns:
		BuiltRequest: The request, ready for ``request_capped``.

	Raises:
		WebhookRequestError: Empty URL, blocked or invalid template, bad JSON, bad header, or body too large.

	Side Effects:
		None.
	"""
	method = str(g(step, "webhook_method") or DEFAULT_METHOD).upper()
	snapshot = _readable_doc_snapshot(ctx.doc, owner=g(ctx.automation, "owner"))
	template_ctx = {
		"doc": snapshot,
		"vars": dict(ctx.get("vars") or {}),
		"automation": g(ctx.automation, "name"),
		"step": g(step, "step_id"),
	}
	url = _render(g(step, "webhook_url"), template_ctx, "URL").strip()
	if not url:
		raise WebhookRequestError("URL is empty")

	user_headers = _render_headers(g(step, "webhook_headers") or [], template_ctx)
	body = None if method == "GET" else _build_body(ctx, step, snapshot, template_ctx, body_override)
	app_headers = {"User-Agent": WEBHOOK_USER_AGENT, HDR_IDEMPOTENCY: delivery_key}
	if body is not None:
		app_headers["Content-Type"] = CONTENT_TYPE_JSON
	if is_test:
		app_headers[HDR_TEST] = "true"
	secret = _secret(step, "webhook_signing_secret")
	if secret:
		timestamp_ms = int(time.time() * MS_PER_SECOND)
		app_headers[HDR_TIMESTAMP] = str(timestamp_ms)
		app_headers[HDR_SIGNATURE] = sign(secret, timestamp_ms, body or b"")
	return BuiltRequest(
		method=method,
		url=url,
		params=_render_query(g(step, "webhook_query"), template_ctx),
		headers=user_headers,
		app_headers=app_headers,
		body=body,
		header_names=[*user_headers, *app_headers],
	)


def _build_body(ctx, step, snapshot: dict, template_ctx: dict, body_override: str | None) -> bytes | None:
	"""Return the serialized body for the step's body mode, or None."""
	if body_override is not None:
		payload = _parse_json(body_override, "Body")
	else:
		mode = g(step, "webhook_body_mode") or BODY_MODE_SNAPSHOT
		if mode == BODY_MODE_NONE:
			return None
		if mode == BODY_MODE_CUSTOM:
			payload = _render_json_values(_parse_json(g(step, "webhook_body"), "Body"), template_ctx)
		else:
			payload = _snapshot_envelope(ctx, step, snapshot)
	body = json.dumps(payload, default=str, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
	if len(body) > WEBHOOK_MAX_REQUEST_BYTES:
		raise WebhookRequestError(REQUEST_TOO_LARGE)
	return body


def _snapshot_envelope(ctx, step, snapshot: dict) -> dict:
	"""Return the default body: event, ids, time and the readable record fields (spec 5.3)."""
	doctype = snapshot.get("doctype") or ctx.doc.doctype
	skip = {"doctype", "name", *WEBHOOK_SNAPSHOT_EXCLUDED_FIELDS, *WEBHOOK_SNAPSHOT_EXCLUDED_BY_DOCTYPE.get(doctype, ())}
	return {
		"event": f"{doctype}.{_event_slug(ctx)}",
		"automation": g(ctx.automation, "name"),
		"run": ctx.get("run"),
		"step": g(step, "step_id"),
		"occurred_at": datetime.now(timezone.utc).strftime(OCCURRED_AT_FORMAT),
		"record": {
			"doctype": doctype,
			"name": snapshot.get("name"),
			"fields": {key: value for key, value in snapshot.items() if key not in skip},
		},
	}


def _event_slug(ctx) -> str:
	"""Name the event from the firing trigger: its doc event, else its trigger type, as snake_case."""
	trigger = next(
		(t for t in (g(ctx.automation, "triggers") or []) if g(t, "trigger_id") == ctx.get("trigger_id")), None
	)
	kind = g(trigger, "doc_event") or g(trigger, "trigger_type") or "event"
	return re.sub(r"[^a-z0-9]+", "_", str(kind).lower()).strip("_")


def _render(raw, template_ctx: dict, label: str) -> str:
	"""Render one template string. Blocked or invalid templates become a WebhookRequestError."""
	try:
		return _render_template_field(raw, template_ctx, label)
	except frappe.ValidationError as err:
		raise WebhookRequestError(str(err)) from err


def _parse_json(raw, label: str):
	"""Parse JSON text. Empty or invalid text is a WebhookRequestError."""
	if raw is None or not str(raw).strip():
		raise WebhookRequestError(f"{label} is empty")
	try:
		return json.loads(raw)
	except ValueError as err:
		raise WebhookRequestError(f"{label} is not valid JSON: {err}") from err


def _render_json_values(node, template_ctx: dict):
	"""Render string values of a JSON tree. Keys and non-string values are kept as they are."""
	if isinstance(node, str):
		return _render(node, template_ctx, "body value")
	if isinstance(node, dict):
		return {key: _render_json_values(value, template_ctx) for key, value in node.items()}
	if isinstance(node, list):
		return [_render_json_values(value, template_ctx) for value in node]
	return node


def _render_query(raw, template_ctx: dict) -> dict:
	"""Return query params from a JSON object. Strings render, other values become JSON text."""
	if raw is None or not str(raw).strip():
		return {}
	parsed = _parse_json(raw, "Query")
	if not isinstance(parsed, dict):
		raise WebhookRequestError("Query must be a JSON object")
	params = {}
	for key, value in parsed.items():
		if isinstance(value, str):
			params[key] = _render(value, template_ctx, f"query {key}")
		else:
			params[key] = "" if value is None else json.dumps(value)
	return params


def _render_headers(rows, template_ctx: dict) -> dict:
	"""Return user headers as name to rendered value. Blank names are skipped."""
	headers = {}
	for row in rows:
		name = str(g(row, "header_name") or "").strip()
		if not name:
			continue
		if name.lower().startswith("x-msuite-"):
			raise WebhookRequestError(f"Header {name} is reserved")
		secret = _secret(row, "header_value")
		if not secret:
			raise WebhookRequestError(f"Header {name} has no saved value")
		value = _render(secret, template_ctx, f"header {name}")
		if "\r" in value or "\n" in value:
			raise WebhookRequestError(f"Header {name} contains a line break")
		headers[name] = value
	return headers


def _secret(row, fieldname: str) -> str:
	"""Read a Password field: the stored value for a saved row, else the in-memory value.

	A value that is only mask characters is treated as missing, so a mask is never sent as a credential.
	"""
	value = None
	getter = getattr(row, "get_password", None)
	if callable(getter):
		try:
			value = getter(fieldname, raise_exception=False)
		except Exception:
			value = None
	if value is None:
		value = g(row, fieldname)
	text = str(value) if value else ""
	return "" if text and set(text) == {MASK_CHAR} else text
