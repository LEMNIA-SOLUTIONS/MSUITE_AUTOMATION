"""Guest HTTP receiver for inbound Webhook triggers (spec section 5.12)."""

from __future__ import annotations

import time
from functools import wraps

import frappe
from frappe.rate_limiter import rate_limit
from frappe.utils.password import get_decrypted_password
from msuite_core.utils.config import get_int_conf

from msuite_automation.msuite_automation.constants import (
	DOCTYPE,
	HDR_SIGNATURE,
	HDR_TIMESTAMP,
	WEBHOOK_AUTH_BEARER,
	WEBHOOK_EVENT_DOCTYPE,
	WEBHOOK_EVENT_STATUS_QUEUED,
	WEBHOOK_INBOUND_MAX_BYTES,
	WEBHOOK_INBOUND_RATE_PER_HOOK,
	WEBHOOK_INBOUND_RATE_PER_HOOK_KEY,
	WEBHOOK_INBOUND_RATE_PER_IP,
	WEBHOOK_INBOUND_RATE_PER_IP_KEY,
	WEBHOOK_TRIGGER,
)
from msuite_automation.msuite_automation.engine import executor, webhook_inbound

MS_PER_SECOND = 1000
RATE_LIMIT_WINDOW_SECONDS = 60


def _ip_rate_limit() -> int:
	"""Return the configured per-IP inbound webhook requests-per-minute limit."""
	return get_int_conf(WEBHOOK_INBOUND_RATE_PER_IP_KEY, WEBHOOK_INBOUND_RATE_PER_IP, minimum=1)


def _hook_rate_limit() -> int:
	"""Return the configured per-hook inbound webhook requests-per-minute limit."""
	return get_int_conf(WEBHOOK_INBOUND_RATE_PER_HOOK_KEY, WEBHOOK_INBOUND_RATE_PER_HOOK, minimum=1)


def _error(status_code: int, message: str) -> dict:
	"""Set the HTTP response status code and return a uniform error body."""
	frappe.local.response["http_status_code"] = status_code
	return {"error": message}


def _find_enabled_trigger(hook_id: str):
	"""Return the enabled Webhook trigger row for ``hook_id``, or None."""
	if not hook_id:
		return None
	rows = frappe.db.sql(
		"""
		select t.name, t.parent, t.trigger_id, t.webhook_hook_id, t.webhook_auth, t.webhook_dedupe_path
		from `tabAutomation Trigger` t
		join `tabMessaging Automation` a on a.name = t.parent
		where t.parenttype = %s
			and t.webhook_hook_id = %s
			and t.trigger_type = %s
			and a.disabled = 0
		limit 1
		""",
		(DOCTYPE, hook_id, WEBHOOK_TRIGGER),
		as_dict=True,
	)
	return rows[0] if rows else None


def _hook_from_query(fn):
	"""Populate ``frappe.form_dict['hook']`` from the URL query string or return 404.

	Args:
		fn: Wrapped endpoint callable.

	Returns:
		Callable: Wrapper that enforces a non-empty ``hook`` query parameter before
			rate limiting or body handling.

	Raises:
		None.

	Side Effects:
		Mutates ``frappe.form_dict['hook']`` or sets ``frappe.local.response['http_status_code'] = 404``.
	"""

	@wraps(fn)
	def wrapper(*args, **kwargs):
		req = frappe.request
		query_args = getattr(req, "args", None) if req else None
		hook_id = str(query_args.get("hook") or "").strip() if query_args else ""
		if not hook_id:
			return _error(404, "Not found")
		frappe.form_dict["hook"] = hook_id
		return fn(*args, **kwargs)

	return wrapper


@frappe.whitelist(allow_guest=True, methods=["POST"])
@_hook_from_query
@rate_limit(
	limit=_ip_rate_limit,
	seconds=RATE_LIMIT_WINDOW_SECONDS,
	methods=["POST"],
	endpoint="msuite_automation.webhook_receive_ip",
)
@rate_limit(
	key="hook",
	ip_based=False,
	limit=_hook_rate_limit,
	seconds=RATE_LIMIT_WINDOW_SECONDS,
	methods=["POST"],
	endpoint="msuite_automation.webhook_receive_hook",
)
def receive() -> dict:
	"""Receive an inbound webhook POST, authenticate, deduplicate, store events, and enqueue runs.

	Args:
		None. Reads ``hook`` from ``frappe.form_dict`` and raw body/headers from ``frappe.request``.

	Returns:
		dict: ``{"events": [<event_name>, ...]}`` on ``202``, or ``{"error": <message>}`` on error.

	Raises:
		frappe.RateLimitExceededError: When per-IP or per-hook rate limits are exceeded.

	Side Effects:
		Inserts ``Automation Webhook Event`` records and enqueues automation runs via outbox.
	"""
	req = frappe.request
	headers = req.headers if req else {}
	content_length = getattr(req, "content_length", None) if req else None
	if content_length is not None and content_length > WEBHOOK_INBOUND_MAX_BYTES:
		return _error(413, "Payload too large")

	raw_body = req.get_data(cache=True) if req else b""
	if len(raw_body) > WEBHOOK_INBOUND_MAX_BYTES:
		return _error(413, "Payload too large")

	hook_id = str(frappe.form_dict.get("hook") or "").strip()
	trigger_row = _find_enabled_trigger(hook_id)
	if not trigger_row:
		return _error(404, "Not found")

	secret = (
		get_decrypted_password(
			"Automation Trigger",
			trigger_row.name,
			"webhook_secret",
			raise_exception=False,
		)
		or ""
	)
	if trigger_row.webhook_auth == WEBHOOK_AUTH_BEARER:
		authorized = webhook_inbound.verify_bearer(secret, headers.get("Authorization"))
	else:
		now_ms = int(time.time() * MS_PER_SECOND)
		authorized = webhook_inbound.verify_signature(
			secret,
			headers.get(HDR_TIMESTAMP) or "",
			headers.get(HDR_SIGNATURE) or "",
			raw_body,
			now_ms,
		)
	if not authorized:
		return _error(401, "Unauthorized")

	try:
		items = webhook_inbound.parse_events(raw_body)
	except ValueError:
		return _error(400, "Invalid payload")

	is_array = raw_body.lstrip().startswith(b"[")
	source_ip = getattr(frappe.local, "request_ip", None) or ""
	event_names: list[str] = []

	for item in items:
		delivery_id = webhook_inbound.get_delivery_id(
			headers,
			item,
			trigger_row.webhook_dedupe_path,
			is_batch=is_array,
		)
		try:
			event_name, created = webhook_inbound.store_event(
				trigger_row,
				item,
				delivery_id,
				headers,
				source_ip,
			)
		except webhook_inbound.LockTimeoutError:
			return _error(503, "Service unavailable")

		if created:
			executor.enqueue_run(
				name=trigger_row.parent,
				trigger_id=trigger_row.trigger_id,
				doctype=WEBHOOK_EVENT_DOCTYPE,
				docname=event_name,
			)
			frappe.db.set_value(
				WEBHOOK_EVENT_DOCTYPE,
				event_name,
				"status",
				WEBHOOK_EVENT_STATUS_QUEUED,
				update_modified=False,
			)
			frappe.db.commit()
		event_names.append(event_name)

	frappe.local.response["http_status_code"] = 202
	return {"events": event_names}
