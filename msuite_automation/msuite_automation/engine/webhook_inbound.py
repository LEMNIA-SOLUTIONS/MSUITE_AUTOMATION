"""Inbound Webhook trigger authentication, payload parsing, deduplication, and event storage."""

from __future__ import annotations

import hashlib
import hmac
import json

import frappe
from frappe.utils import add_to_date, now_datetime

from msuite_automation.msuite_automation.constants import (
	HDR_DELIVERY_ID,
	WEBHOOK_DELIVERY_ID_MAX_LEN,
	WEBHOOK_EVENT_DOCTYPE,
	WEBHOOK_EVENT_STATUS_RECEIVED,
	WEBHOOK_INBOUND_DEDUPE_WINDOW_SECONDS,
	WEBHOOK_INBOUND_LOCK_TIMEOUT,
	WEBHOOK_INBOUND_MAX_BATCH,
	WEBHOOK_INBOUND_MAX_SKEW_MS,
	WEBHOOK_INBOUND_STORED_HEADERS,
)
from msuite_automation.msuite_automation.engine.webhook_request import sign
from msuite_automation.msuite_automation.engine.webhook_vars import MISSING, extract_inbound_vars, read_path


class LockTimeoutError(Exception):
	"""Raised when the MariaDB advisory lock for hash-based deduplication times out."""


def verify_signature(secret: str, timestamp: str, signature: str, raw_body: bytes, now_ms: int) -> bool:
	"""Verify an MSuite HMAC-SHA256 webhook signature and timestamp skew.

	Args:
		secret: Plain signing secret configured on the trigger.
		timestamp: Value of ``X-MSuite-Timestamp`` header (epoch milliseconds string).
		signature: Value of ``X-MSuite-Signature`` header (hex digest).
		raw_body: Exact raw request body bytes.
		now_ms: Current server time in epoch milliseconds.

	Returns:
		bool: True if timestamp is within ``WEBHOOK_INBOUND_MAX_SKEW_MS`` and signature matches.

	Raises:
		None.

	Side Effects:
		None.
	"""
	if not secret or not timestamp or not signature:
		return False
	try:
		ts_ms = int(str(timestamp).strip())
	except (TypeError, ValueError):
		return False
	if abs(now_ms - ts_ms) > WEBHOOK_INBOUND_MAX_SKEW_MS:
		return False
	expected = sign(secret, ts_ms, raw_body or b"")
	return hmac.compare_digest(expected.encode("utf-8"), str(signature).strip().encode("utf-8"))


def verify_bearer(secret: str, header: str | None) -> bool:
	"""Verify an ``Authorization: Bearer <secret>`` header in constant time.

	Args:
		secret: Plain bearer secret configured on the trigger.
		header: Raw ``Authorization`` HTTP header value, or None.

	Returns:
		bool: True if the header has a ``Bearer `` prefix and the token matches ``secret``.

	Raises:
		None.

	Side Effects:
		None.
	"""
	if not secret or not header:
		return False
	parts = str(header).split(" ", 1)
	if len(parts) != 2 or parts[0] != "Bearer":
		return False
	return hmac.compare_digest(parts[1].encode("utf-8"), str(secret).encode("utf-8"))


def parse_events(raw_body: bytes) -> list[dict]:
	"""Decode and validate an inbound JSON webhook body into a list of event objects.

	Args:
		raw_body: Raw request body bytes.

	Returns:
		list[dict]: One dict for a JSON object body, or 1..``WEBHOOK_INBOUND_MAX_BATCH``
			dicts for a JSON array body.

	Raises:
		ValueError: If body is not valid UTF-8, not valid JSON, not an object or non-empty
			array of objects, or exceeds ``WEBHOOK_INBOUND_MAX_BATCH``.

	Side Effects:
		None.
	"""
	try:
		text = (raw_body or b"").decode("utf-8")
	except UnicodeDecodeError as err:
		raise ValueError("Invalid UTF-8 body") from err
	try:
		parsed = json.loads(text)
	except ValueError as err:
		raise ValueError("Invalid JSON body") from err

	if isinstance(parsed, dict):
		return [parsed]
	if isinstance(parsed, list):
		if not parsed or len(parsed) > WEBHOOK_INBOUND_MAX_BATCH:
			raise ValueError(f"Batch must contain 1 to {WEBHOOK_INBOUND_MAX_BATCH} objects")
		if not all(isinstance(item, dict) for item in parsed):
			raise ValueError("Batch items must all be JSON objects")
		return parsed
	raise ValueError("Body must be a JSON object or an array of JSON objects")


def get_delivery_id(headers, item: dict, dedupe_path: str | None, *, is_batch: bool = False) -> str | None:
	"""Resolve the explicit delivery ID for one inbound event item.

	Args:
		headers: Request headers mapping (case-insensitive or dict).
		item: Parsed JSON event object.
		dedupe_path: Optional dotted path to extract an ID from ``item``.
		is_batch: True when the request body was a JSON array (disables header ID).

	Returns:
		str | None: Explicit delivery ID truncated to ``WEBHOOK_DELIVERY_ID_MAX_LEN``,
			or None when hash-based deduplication should be used.

	Raises:
		None.

	Side Effects:
		None.
	"""
	if not is_batch and headers:
		hdr_val = headers.get(HDR_DELIVERY_ID)
		if hdr_val is not None and str(hdr_val).strip():
			return str(hdr_val).strip()[:WEBHOOK_DELIVERY_ID_MAX_LEN]
	if dedupe_path:
		val = read_path(item, dedupe_path)
		if val is not MISSING and val is not None and not isinstance(val, (dict, list)):
			text = str(val).strip()
			if text:
				return text[:WEBHOOK_DELIVERY_ID_MAX_LEN]
	return None


def _filter_headers(headers) -> dict[str, str]:
	"""Extract only allow-listed headers, never storing Authorization or signature headers."""
	if not headers:
		return {}
	out: dict[str, str] = {}
	for name in WEBHOOK_INBOUND_STORED_HEADERS:
		val = headers.get(name)
		if val is not None and str(val).strip():
			out[name] = str(val)
	return out


def _find_recent_by_hash(hook_id: str, payload_hash: str) -> str | None:
	"""Return an existing event name for ``(hook_id, payload_hash)`` within the dedupe window."""
	cutoff = add_to_date(now_datetime(), seconds=-WEBHOOK_INBOUND_DEDUPE_WINDOW_SECONDS)
	rows = frappe.db.sql(
		"""
		select name
		from `tabAutomation Webhook Event`
		where hook_id = %s and payload_hash = %s and received_at >= %s
		order by received_at desc
		limit 1
		""",
		(hook_id, payload_hash, cutoff),
	)
	return rows[0][0] if rows else None


def _insert_event(
	trigger_row,
	delivery_id: str | None,
	payload_hash: str,
	payload_json: str,
	headers_json: str,
	source_ip: str | None,
) -> str:
	"""Insert an Automation Webhook Event record with controlled ignore_permissions."""
	doc = frappe.get_doc(
		{
			"doctype": WEBHOOK_EVENT_DOCTYPE,
			"hook_id": trigger_row.webhook_hook_id,
			"automation": trigger_row.parent,
			"trigger_id": trigger_row.trigger_id,
			"delivery_id": delivery_id,
			"payload_hash": payload_hash,
			"status": WEBHOOK_EVENT_STATUS_RECEIVED,
			"received_at": now_datetime(),
			"source_ip": source_ip or "",
			"payload": payload_json,
			"headers": headers_json,
		}
	)
	doc.insert(ignore_permissions=True)
	return doc.name


def store_event(trigger_row, item: dict, delivery_id: str | None, headers, source_ip: str | None) -> tuple[str, bool]:
	"""Deduplicate and store one inbound webhook event record.

	Args:
		trigger_row: Enabled Automation Trigger row matching the hook.
		item: Parsed JSON object payload for this event.
		delivery_id: Explicit delivery ID, or None to deduplicate by payload hash.
		headers: Request headers mapping.
		source_ip: Client IP address.

	Returns:
		tuple[str, bool]: ``(event_name, created)`` where ``created`` is False on duplicate.

	Raises:
		LockTimeoutError: If the advisory lock for hash-based dedupe cannot be acquired
			and no existing event is found.

	Side Effects:
		Inserts into ``tabAutomation Webhook Event``; for hash-based dedupe, acquires a
		MariaDB advisory lock and commits before releasing it.
	"""
	hook_id = trigger_row.webhook_hook_id
	payload_json = json.dumps(item, default=str, ensure_ascii=False, separators=(",", ":"))
	payload_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
	headers_json = json.dumps(_filter_headers(headers), ensure_ascii=False, separators=(",", ":"))

	if delivery_id:
		existing = frappe.db.get_value(
			WEBHOOK_EVENT_DOCTYPE,
			{"hook_id": hook_id, "delivery_id": delivery_id},
			"name",
		)
		if existing:
			return existing, False
		try:
			name = _insert_event(trigger_row, delivery_id, payload_hash, payload_json, headers_json, source_ip)
			return name, True
		except frappe.DuplicateEntryError:
			frappe.db.rollback()
			existing = frappe.db.get_value(
				WEBHOOK_EVENT_DOCTYPE,
				{"hook_id": hook_id, "delivery_id": delivery_id},
				"name",
			)
			if existing:
				return existing, False
			raise

	lock_name = f"awe:{hook_id}:{payload_hash}"
	got_lock = frappe.db.sql("select get_lock(%s, %s)", (lock_name, WEBHOOK_INBOUND_LOCK_TIMEOUT))[0][0]
	if not got_lock:
		existing = _find_recent_by_hash(hook_id, payload_hash)
		if existing:
			return existing, False
		raise LockTimeoutError("Could not acquire inbound dedupe lock")

	try:
		frappe.db.commit()  # Start a fresh snapshot after acquiring the lock to see prior commits.
		existing = _find_recent_by_hash(hook_id, payload_hash)
		if existing:
			return existing, False
		name = _insert_event(trigger_row, None, payload_hash, payload_json, headers_json, source_ip)
		frappe.db.commit()
		return name, True
	finally:
		frappe.db.sql("select release_lock(%s)", (lock_name,))
