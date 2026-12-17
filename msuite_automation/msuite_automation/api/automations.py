"""Unified Automations API for the builder (Phase 2 frontend)."""

from __future__ import annotations

import json
import re
import secrets
import time
from uuid import uuid4

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import now_datetime

from msuite_core.constants import (
	API_LIST_RATE_LIMIT_PER_MINUTE_CONF,
	API_LIST_RATE_LIMIT_PER_MINUTE_DEFAULT,
	DEFAULT_PAGE_LENGTH,
	IG_CONSENT_IMAGE_SOURCE_POST,
	MESSENGER_BUTTON_TITLE_MAX,
	MESSENGER_TEMPLATE_SUBTITLE_MAX,
	MESSENGER_TEMPLATE_TITLE_MAX,
	WEBHOOK_ALLOWED_METHODS,
)
from msuite_core.utils.db import count_rows
from msuite_core.utils.pagination import clamp_page_length, clamp_start
from msuite_core.utils.safe_fetch import UnsafeUrlError
from msuite_core.utils.throttle import rate_limited
from msuite_automation.msuite_automation.constants import (
	IG_CONSENT_DEFAULT_EXPIRY_DAYS,
	IG_CONSENT_MIN_EXPIRY_DAYS,
)
from msuite_inbox.inbox.services.channels import messenger_templates
from msuite_automation.msuite_automation.constants import (
	CHANNEL_MESSAGE_DOCTYPE, CHANNEL_MESSAGE_SEND_SAFE_DOC_EVENT,
	DATE_BASED, DEAL_DOCTYPE, DEAL_PRIMARY_CONTACT_MOBILE, DELIVERY_FAILED_DEFAULT_ERROR, DOCTYPE, DOCUMENT_EVENT, FIELD_CHANGE, MESSAGE_STATUS_FAILED,
	NOTIFY_CHANNEL_LABEL, RESULT_SKIPPED_PREFIX, RUN_DOCTYPE, RUN_ERROR_MAX,
	RUN_LIST_DEFAULT_LIMIT, RUN_LIST_MAX_LIMIT, RUN_STATUS_FAILED, RUN_STATUS_SKIPPED, SCHEDULE,
	SEND_EMAIL, SEND_NOTIFICATION, SEND_SMS, SEND_WHATSAPP, SKIP_MAPPING_CHECK_FLAG,
	STATUS_TRIGGER_FORBIDDEN_SEND_STEPS, STATUS_TRIGGER_SEND_STEP_ERROR,
	STEP_OUTCOME_KEY, STEP_STATUS_SKIPPED, WEBHOOK_AUTH_BEARER, WEBHOOK_AUTH_SIGNATURE,
	WEBHOOK_BODY_MODE_CUSTOM, WEBHOOK_BODY_MODE_SNAPSHOT,
	WEBHOOK_BODY_MODES, WEBHOOK_DEFAULT_TIMEOUT_SECONDS, WEBHOOK_EVENT_DOCTYPE,
	WEBHOOK_EVENT_STATUS_RECEIVED, WEBHOOK_INBOUND_RECENT_EVENTS,
	WEBHOOK_MAX_HEADERS, WEBHOOK_MAX_RESPONSE_BYTES, WEBHOOK_SECRET_BYTES, WEBHOOK_SECRET_MASK,
	WEBHOOK_TEST_RATE_PER_MINUTE, WEBHOOK_TEST_RATE_WINDOW_SECONDS,
	WEBHOOK_TIMEOUT_MAX_SECONDS, WEBHOOK_TIMEOUT_MIN_SECONDS, WEBHOOK_TRIGGER,
	outcome_of, step_skipped,
)
from msuite_automation.msuite_automation.engine import preview, webhook, webhook_vars
from msuite_automation.msuite_automation.engine.filters import VIRTUAL_FIELD_RESOLVERS
from msuite_automation.msuite_automation.engine.webhook_request import WebhookRequestError, build_request
from msuite_core.services.permissions.checks import check_create, check_delete, check_read, check_write
from msuite_core.utils.config import get_int_conf

CHILD_TABLES = ("triggers", "filters", "steps", "variable_mappings", "edges", "recipients", "notes")
CHANNEL_LABEL = {SEND_WHATSAPP: "WA", SEND_EMAIL: "Email", SEND_SMS: "SMS", SEND_NOTIFICATION: NOTIFY_CHANNEL_LABEL}
NO_VALUE_TYPES = frappe.model.no_value_fields + frappe.model.table_fields
STANDARD_DOC_FIELDS = {"name", "owner", "creation", "modified", "modified_by", "docstatus", "doctype"}
SKIP_FIELDS = STANDARD_DOC_FIELDS | {"idx", *CHILD_TABLES}
CHILD_SKIP_FIELDS = STANDARD_DOC_FIELDS | {"parent", "parenttype", "parentfield"}


def _trigger_text(t) -> str:
	g = t.get
	kind, dt = g("trigger_type"), g("reference_doctype") or ""
	if kind == FIELD_CHANGE:
		if not g("field"):
			return dt
		text = f"{(g('field') or '').replace('_', ' ').title()} → {g('to_value') or 'any'}"
	elif kind == DOCUMENT_EVENT:
		text = g("doc_event") or ""
	elif kind == DATE_BASED:
		text = f"{g('offset_days') or 0} days {(g('offset_direction') or 'Before').lower()} {g('date_field') or ''}".strip() if g("date_field") else ""
	elif kind == SCHEDULE:
		return f"Every {(g('schedule_frequency') or '').lower()}" + (f" · {dt}" if dt else "")
	else:
		text = ""
	return f"{dt}: {text}" if dt and text else (text or dt)


def when_summary(doc) -> str:
	triggers = doc.get("triggers") or []
	if not triggers:
		return ""
	first = _trigger_text(triggers[0])
	return f"{first} + {len(triggers) - 1} more" if len(triggers) > 1 else first


def _dispatched() -> int:
	return frappe.utils.cint(frappe.db.sql(f"select coalesce(sum(sent_count), 0) from `tab{RUN_DOCTYPE}`")[0][0])


def _list_filters(search="", trigger_type="", enabled="", reference_doctype=""):
	filters = {}
	trig = {k: v for k, v in (("trigger_type", trigger_type), ("reference_doctype", reference_doctype)) if v}
	if trig:
		names = frappe.get_all("Automation Trigger", filters={"parenttype": DOCTYPE, **trig}, pluck="parent", distinct=True)
		filters["name"] = ("in", names or [""])
	if enabled != "" and enabled is not None:
		filters["disabled"] = 0 if frappe.utils.cint(enabled) else 1
	like = f"%{search.strip()}%" if search and search.strip() else None
	or_filters = {"title": ("like", like), "name": ("like", like)} if like else None
	return filters, or_filters


@frappe.whitelist()
@rate_limited(API_LIST_RATE_LIMIT_PER_MINUTE_CONF, API_LIST_RATE_LIMIT_PER_MINUTE_DEFAULT)
def get_automations(search: str = "", trigger_type: str = "", enabled: str = "", reference_doctype: str = "", start: int = 0, page_length: int = DEFAULT_PAGE_LENGTH) -> dict:
	"""List messaging automations with server-side filters and bounded pagination.

	Parameters:
		search (str, optional): Substring filter on title or name.
		trigger_type (str, optional): Filter by trigger type.
		enabled (str, optional): ``"1"`` for enabled, ``"0"`` for disabled, ``""`` for all.
		reference_doctype (str, optional): Filter by trigger reference DocType.
		start (int, optional): Pagination offset (clamped to ``>= 0``).
		page_length (int, optional): Page size (default 50, clamped to ``1..api_list_max_page_length``).

	Returns:
		dict: ``{"items": list[dict], "total_count": int}``.

	Raises:
		frappe.PermissionError: If the user lacks read permission on Messaging Automation.
		frappe.RateLimitExceededError: If the per-user list rate limit is exceeded.

	Side effects:
		Reads from the database and increments per-user rate limit counter in cache.
	"""
	check_read(DOCTYPE)
	filters, or_filters = _list_filters(search, trigger_type, enabled, reference_doctype)
	start = clamp_start(start)
	page_length = clamp_page_length(page_length)
	total_count = count_rows(DOCTYPE, filters=filters, or_filters=or_filters, ignore_permissions=True)
	rows = frappe.get_all(DOCTYPE, filters=filters, or_filters=or_filters, order_by="modified desc, name desc",
		limit_start=start, limit_page_length=page_length,
		fields=["name", "title", "disabled", "modified"])
	if not rows:
		return {"items": [], "total_count": total_count}
	names = [r.name for r in rows]
	trig = {}
	for t in frappe.get_all("Automation Trigger", filters={"parent": ("in", names), "parenttype": DOCTYPE},
			fields=["parent", "trigger_type", "reference_doctype", "doc_event", "field", "to_value", "date_field", "offset_days", "offset_direction", "schedule_frequency"], order_by="idx asc"):
		trig.setdefault(t.parent, []).append(t)
	chans = {}
	for s in frappe.get_all("Automation Step", filters={"parent": ("in", names), "parenttype": DOCTYPE,
			"step_type": ("in", list(CHANNEL_LABEL))}, fields=["parent", "step_type"]):
		chans.setdefault(s.parent, set()).add(CHANNEL_LABEL[s.step_type])
	last = {}
	for r in frappe.db.sql(f"""select automation, status, creation, log from `tab{RUN_DOCTYPE}` r
			where creation = (select max(creation) from `tab{RUN_DOCTYPE}` where automation = r.automation)
			and automation in %(names)s""", {"names": names}, as_dict=True):
		entry = {"status": r.status, "at": str(r.creation)}
		if r.status in (RUN_STATUS_FAILED, RUN_STATUS_SKIPPED):
			try:
				parsed_log = json.loads(r.log or "[]")
			except Exception:
				parsed_log = []
			key = "error" if r.status == RUN_STATUS_FAILED else "result"
			entry["error"] = _last_run_reason(parsed_log, key)
		last[r.automation] = entry
	items = []
	for r in rows:
		triggers = trig.get(r.name, [])
		first = triggers[0] if triggers else None
		items.append({
			"name": r.name,
			"title": r.title,
			"disabled": r.disabled,
			"trigger_type": first.trigger_type if first else None,
			"reference_doctype": first.reference_doctype if first else None,
			"trigger_types": sorted({t.trigger_type for t in triggers if t.trigger_type}),
			"doctypes": sorted({t.reference_doctype for t in triggers if t.reference_doctype}),
			"when_summary": when_summary({"triggers": triggers}),
			"channels": [c for c in CHANNEL_LABEL.values() if c in chans.get(r.name, ())],
			"last_run": last.get(r.name),
			"modified": str(r.modified),
		})
	return {"items": items, "total_count": total_count}


def _is_secret_mask(value) -> bool:
	"""Return True when value is the fixed mask or a non-empty string of asterisks.

	Args:
		value: Incoming Password field value from the client.

	Returns:
		bool: True if value represents a masked placeholder rather than a new secret.

	Raises:
		None.

	Side Effects:
		None.
	"""
	if not value:
		return False
	text = str(value)
	return text == WEBHOOK_SECRET_MASK or set(text) == {"*"}


def _mask_webhook_secrets(data: dict) -> dict:
	"""Replace set webhook Password values with WEBHOOK_SECRET_MASK in a serialized automation.

	Args:
		data: Serialized Messaging Automation dictionary from ``doc.as_dict()``.

	Returns:
		dict: The same dictionary with set webhook secrets masked.

	Raises:
		None.

	Side Effects:
		Mutates ``data`` in place.
	"""
	for st in data.get("steps") or []:
		if st.get("webhook_signing_secret"):
			st["webhook_signing_secret"] = WEBHOOK_SECRET_MASK
		for hdr in st.get("webhook_headers") or []:
			if hdr.get("header_value"):
				hdr["header_value"] = WEBHOOK_SECRET_MASK
	for trig in data.get("triggers") or []:
		if trig.get("webhook_secret"):
			trig["webhook_secret"] = WEBHOOK_SECRET_MASK
	return data


def _extract_stored_webhook_secrets(doc) -> tuple[dict[str, str], dict[tuple[str, str], str], dict[str, str]]:
	"""Read existing decrypted webhook secrets from a loaded Messaging Automation document.

	Args:
		doc: Existing Messaging Automation document loaded from the database.

	Returns:
		tuple[dict[str, str], dict[tuple[str, str], str], dict[str, str]]:
			``(step_secrets, header_secrets, trigger_secrets)`` keyed by ``step_id``,
			``(step_id, header_name.lower())``, and ``trigger_id``.

	Raises:
		None.

	Side Effects:
		Reads encrypted passwords from ``__Auth``.
	"""
	step_secrets: dict[str, str] = {}
	header_secrets: dict[tuple[str, str], str] = {}
	for st in doc.steps or []:
		sid = st.step_id
		if not sid:
			continue
		val = st.get_password("webhook_signing_secret", raise_exception=False)
		if val:
			step_secrets[sid] = val
		for hdr in st.get("webhook_headers") or []:
			hname = str(hdr.header_name or "").strip().lower()
			if not hname:
				continue
			hval = hdr.get_password("header_value", raise_exception=False)
			if hval:
				header_secrets[(sid, hname)] = hval

	trigger_secrets: dict[str, str] = {}
	for trig in doc.triggers or []:
		tid = trig.trigger_id
		if not tid:
			continue
		tval = trig.get_password("webhook_secret", raise_exception=False)
		if tval:
			trigger_secrets[tid] = tval

	return step_secrets, header_secrets, trigger_secrets


def _clean_nested_rows(rows: list | None, field: str = "table") -> list[dict]:
	"""Strip Frappe child metadata fields from nested table dicts.

	Args:
		rows: Incoming nested table value, a list of row dicts, or empty.
		field: Field name used in the error message.

	Returns:
		list[dict]: Rows without ``CHILD_SKIP_FIELDS``.

	Raises:
		frappe.ValidationError: If ``rows`` is set but is not a list of objects. A JSON string would
			otherwise lose every row without any error.
	"""
	if rows in (None, "", []):
		return []
	if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
		frappe.throw(_("{0} must be a list of rows").format(field), frappe.ValidationError)
	return [{k: v for k, v in row.items() if k not in CHILD_SKIP_FIELDS} for row in rows]


def _serialize_nested_rows(rows: list | None) -> list[dict]:
	"""Convert nested child Document/dict rows to plain dicts for API responses."""
	return [r.as_dict() if hasattr(r, "as_dict") else dict(r) for r in (rows or [])]


def _copy_nested_mappings(rows: list | None) -> list[dict]:
	"""Copy Automation Webhook Mapping rows without Frappe parent/name metadata."""
	return [
		{
			"json_path": row.get("json_path") or "",
			"variable_name": row.get("variable_name") or "",
			"fallback_value": row.get("fallback_value") or "",
		}
		for row in (rows or [])
	]


def _keep_webhook_identity(data: dict, existing_triggers, trigger_secrets: dict[str, str]) -> None:
	"""Keep the saved hook ID and secret of a Webhook trigger when the client sends them blank.

	A client that has not reloaded after its first save does not know the server-assigned values and
	sends blank ones. Without this, the second save would silently replace the URL and the secret the
	user already copied. Rotation happens only through ``rotate_webhook_secret``.

	Args:
		data: Incoming automation payload dictionary.
		existing_triggers: Trigger rows of the saved automation (empty for a new automation).
		trigger_secrets: Stored trigger secrets keyed by ``trigger_id``.

	Returns:
		None.

	Raises:
		None.

	Side Effects:
		Mutates ``data`` in place: sets a blank ``webhook_hook_id`` to the saved one and a blank
		``webhook_secret`` to the secret mask, which ``_restore_masked_webhook_secrets`` then resolves.
	"""
	saved_hooks = {t.trigger_id: t.webhook_hook_id for t in existing_triggers or [] if t.trigger_id and t.webhook_hook_id}
	for trig in data.get("triggers") or []:
		if trig.get("trigger_type") != WEBHOOK_TRIGGER:
			continue
		tid = trig.get("trigger_id")
		if tid in saved_hooks and not str(trig.get("webhook_hook_id") or "").strip():
			trig["webhook_hook_id"] = saved_hooks[tid]
		if tid in trigger_secrets and not trig.get("webhook_secret"):
			trig["webhook_secret"] = WEBHOOK_SECRET_MASK


def _restore_masked_webhook_secrets(
	data: dict,
	step_secrets: dict[str, str],
	header_secrets: dict[tuple[str, str], str],
	trigger_secrets: dict[str, str],
) -> None:
	"""Carry stored webhook secrets across child-row recreation when incoming values are masked.

	Args:
		data: Incoming automation payload dictionary.
		step_secrets: Stored step signing secrets keyed by ``step_id``.
		header_secrets: Stored header values keyed by ``(step_id, header_name.lower())``.
		trigger_secrets: Stored trigger secrets keyed by ``trigger_id``.

	Returns:
		None.

	Raises:
		None.

	Side Effects:
		Mutates ``data`` in place and strips ``CHILD_SKIP_FIELDS`` from nested ``webhook_headers``
		and ``webhook_mappings`` rows.
	"""
	for st in data.get("steps") or []:
		sid = st.get("step_id")
		if _is_secret_mask(st.get("webhook_signing_secret")):
			st["webhook_signing_secret"] = step_secrets.get(sid, "") if sid else ""
		clean_headers = []
		for clean_hdr in _clean_nested_rows(st.get("webhook_headers"), "webhook_headers"):
			hname = str(clean_hdr.get("header_name") or "").strip().lower()
			if _is_secret_mask(clean_hdr.get("header_value")):
				clean_hdr["header_value"] = header_secrets.get((sid, hname), "") if (sid and hname) else ""
			clean_headers.append(clean_hdr)
		if "webhook_headers" in st:
			st["webhook_headers"] = clean_headers
		if "webhook_mappings" in st:
			st["webhook_mappings"] = _clean_nested_rows(st.get("webhook_mappings"), "webhook_mappings")

	for trig in data.get("triggers") or []:
		tid = trig.get("trigger_id")
		if _is_secret_mask(trig.get("webhook_secret")):
			trig["webhook_secret"] = trigger_secrets.get(tid, "") if tid else ""
		if "webhook_mappings" in trig:
			trig["webhook_mappings"] = _clean_nested_rows(trig.get("webhook_mappings"), "webhook_mappings")


@frappe.whitelist()
def get_automation(name: str) -> dict:
	check_read(DOCTYPE)
	doc = frappe.get_doc(DOCTYPE, name)
	doc.apply_fieldlevel_read_permissions()
	data = doc.as_dict()
	for st_doc, st_dict in zip(doc.steps or [], data.get("steps") or []):
		st_dict["webhook_headers"] = _serialize_nested_rows(st_doc.get("webhook_headers"))
		st_dict["webhook_mappings"] = _serialize_nested_rows(st_doc.get("webhook_mappings"))
	for trig_doc, trig_dict in zip(doc.triggers or [], data.get("triggers") or []):
		trig_dict["webhook_mappings"] = _serialize_nested_rows(trig_doc.get("webhook_mappings"))
	return _mask_webhook_secrets(data)


def _keep_saved_conditions(data: dict) -> bool:
	"""condition is permlevel 1: without write access, only the saved script may run or be kept.
	Returns True when the incoming conditions were replaced."""
	if 1 in frappe.get_meta(DOCTYPE).get_permlevel_access("write"):
		return False
	name = data.get("name")
	saved = {r.trigger_id: r.condition for r in frappe.get_all("Automation Trigger",
		filters={"parent": name, "parenttype": DOCTYPE}, fields=["trigger_id", "condition"])} if name else {}
	for t in data.get("triggers") or []:
		t["condition"] = saved.get(t.get("trigger_id")) or ""
	return True


def _is_channel_message_update_trigger(trigger) -> bool:
	"""Return True when ``trigger`` can fire on a Channel Message that one of our own sends writes.

	Every outbound send inserts a Channel Message and then saves it again (status, error, timestamps),
	and every status webhook saves it too. So a ``Field Change`` trigger, or a ``Document Event`` other
	than ``After Insert``, on ``Channel Message`` can be started by a send. ``After Insert`` is safe
	because outbound inserts never start automations.

	Parameters:
		trigger: Automation Trigger child Document or dictionary.

	Returns:
		bool: True for a ``Field Change`` trigger, or a ``Document Event`` trigger whose event is not
			``After Insert``, on ``Channel Message``.

	Raises:
		None.

	Side Effects:
		None.
	"""
	get = trigger.get if isinstance(trigger, dict) else lambda key: getattr(trigger, key, None)
	if get("reference_doctype") != CHANNEL_MESSAGE_DOCTYPE:
		return False
	trigger_type = get("trigger_type")
	if trigger_type == FIELD_CHANGE:
		return True
	return trigger_type == DOCUMENT_EVENT and (get("doc_event") or "").strip() != CHANNEL_MESSAGE_SEND_SAFE_DOC_EVENT


def _reject_send_steps_for_status_triggers(doc) -> None:
	"""Refuse automations that place channel send steps behind a Channel Message update trigger.

	Prevents feedback loops where a save or status change of a message triggers another outbound
	message. ``Send Webhook`` and ``Send Notification`` remain allowed.

	Parameters:
		doc: Messaging Automation Document or payload dictionary being saved.

	Returns:
		None.

	Raises:
		frappe.ValidationError: If any trigger is a Channel Message update trigger and any
			step has a type in ``STATUS_TRIGGER_FORBIDDEN_SEND_STEPS``.

	Side Effects:
		None.
	"""
	get = doc.get if isinstance(doc, dict) else lambda key: getattr(doc, key, None)
	if not any(_is_channel_message_update_trigger(t) for t in (get("triggers") or [])):
		return
	for step in get("steps") or []:
		step_type = step.get("step_type") if isinstance(step, dict) else getattr(step, "step_type", None)
		if step_type in STATUS_TRIGGER_FORBIDDEN_SEND_STEPS:
			frappe.throw(_(STATUS_TRIGGER_SEND_STEP_ERROR), frappe.ValidationError)


@frappe.whitelist(methods=["POST"])
def save_automation(doc) -> dict:
	"""Create or update a Messaging Automation, enforcing DocType, target, and SMS account permissions."""
	check_write(DOCTYPE)
	data = json.loads(doc) if isinstance(doc, str) else dict(doc)
	for t in data.get("triggers") or []:
		ref_dt = (t or {}).get("reference_doctype")
		if ref_dt:
			if not frappe.has_permission(ref_dt, "read"):
				frappe.throw(
					frappe._("You do not have read permission for {0}").format(ref_dt),
					frappe.PermissionError,
				)
			ref_name = (t or {}).get("reference_name")
			if ref_name and not frappe.has_permission(ref_dt, "read", doc=ref_name):
				frappe.throw(
					frappe._("You do not have read permission for {0}").format(ref_dt),
					frappe.PermissionError,
				)
	locked = _keep_saved_conditions(data)
	name = data.get("name")
	if name and frappe.db.exists(DOCTYPE, name):
		target = frappe.get_doc(DOCTYPE, name)
		target.check_permission("write")
		step_secrets, header_secrets, trigger_secrets = _extract_stored_webhook_secrets(target)
		_keep_webhook_identity(data, target.triggers, trigger_secrets)
	else:
		target = frappe.new_doc(DOCTYPE)
		step_secrets, header_secrets, trigger_secrets = {}, {}, {}
	_restore_masked_webhook_secrets(data, step_secrets, header_secrets, trigger_secrets)
	target.update({k: v for k, v in data.items() if k not in SKIP_FIELDS})
	for table in CHILD_TABLES:
		clean = [{k: v for k, v in row.items() if k not in CHILD_SKIP_FIELDS} for row in data.get(table) or []]
		target.set(table, clean)
	if locked:
		for r in target.triggers:
			r.flags.ignore_permlevel_for_fields = ["condition"]
	_reject_send_steps_for_status_triggers(target)
	target.save() if not target.is_new() else target.insert()
	result = {"name": target.name}
	new_secrets = target.flags.get("new_webhook_secrets")
	if new_secrets:
		result["webhook_secrets"] = dict(new_secrets)
	return result


@frappe.whitelist(methods=["POST"])
def toggle_automation(name: str, enabled) -> dict:
	check_write(DOCTYPE)
	doc = frappe.get_doc(DOCTYPE, name)
	doc.disabled = 0 if frappe.utils.cint(enabled) else 1
	if doc.disabled:  # pausing must work even if the template gained variables in Meta
		doc.flags[SKIP_MAPPING_CHECK_FLAG] = True
	doc.save()
	return {"name": name, "disabled": doc.disabled}


@frappe.whitelist(methods=["POST"])
def duplicate_automation(name: str) -> dict:
	check_write(DOCTYPE)
	src = frappe.get_doc(DOCTYPE, name)
	copy = frappe.copy_doc(src)
	copy.title = f"{src.title} (copy)"
	copy.disabled = 1
	copy.flags[SKIP_MAPPING_CHECK_FLAG] = True
	copy.flags.ignore_permlevel_for_fields = ["condition"]
	for src_trig, copy_trig in zip(src.triggers or [], copy.triggers or []):
		copy_trig.flags.ignore_permlevel_for_fields = ["condition"]
		if copy_trig.trigger_type == WEBHOOK_TRIGGER:
			copy_trig.webhook_hook_id = ""
			copy_trig.webhook_secret = ""
		copy_trig.webhook_mappings = _copy_nested_mappings(src_trig.get("webhook_mappings"))
	for src_step, copy_step in zip(src.steps or [], copy.steps or []):
		step_secret = src_step.get_password("webhook_signing_secret", raise_exception=False)
		if step_secret:
			copy_step.webhook_signing_secret = step_secret
		copied_headers = []
		for src_hdr in src_step.get("webhook_headers") or []:
			hdr_secret = src_hdr.get_password("header_value", raise_exception=False) if hasattr(src_hdr, "get_password") else src_hdr.get("header_value")
			copied_headers.append({
				"header_name": src_hdr.get("header_name"),
				"header_value": hdr_secret or "",
			})
		copy_step.webhook_headers = copied_headers
		copy_step.webhook_mappings = _copy_nested_mappings(src_step.get("webhook_mappings"))
	copy.insert()
	result = {"name": copy.name}
	new_secrets = copy.flags.get("new_webhook_secrets")
	if new_secrets:
		result["webhook_secrets"] = dict(new_secrets)
	return result


@frappe.whitelist(methods=["POST"])
def delete_automation(name: str) -> dict:
	check_delete(DOCTYPE)
	if not frappe.db.exists(DOCTYPE, name):
		raise frappe.DoesNotExistError
	frappe.delete_doc(DOCTYPE, name)
	return {"name": name}


@frappe.whitelist(methods=["POST"])
def bulk_delete_automations(names) -> dict:
	check_delete(DOCTYPE)
	names = json.loads(names) if isinstance(names, str) else names
	deleted, failed = [], []
	for n in names or []:
		if not frappe.db.exists(DOCTYPE, n):
			failed.append({"name": n, "error": "Not found"})
			continue
		try:
			frappe.delete_doc(DOCTYPE, n)
			deleted.append(n)
		except Exception as e:
			failed.append({"name": n, "error": str(e)})
	return {"deleted": deleted, "failed": failed}


def _fields(doctype: str, prefix: str = "", label_prefix: str = "") -> list[dict]:
	"""Retrieve fields of a DocType formatted for automation field pickers.

	Args:
		doctype: Name of the DocType to read fields from.
		prefix: Fieldname prefix to prepend (e.g. "sales_order.").
		label_prefix: Human-readable prefix for labels (e.g. "Sales Order › ").

	Returns:
		list[dict]: Field dictionaries with fieldname, label, fieldtype, options, and reqd.

	Raises:
		None.

	Side Effects:
		None.
	"""
	out = [{"fieldname": f"{prefix}name", "label": f"{label_prefix}ID", "fieldtype": "Data", "options": None, "reqd": 1}]
	for df in frappe.get_meta(doctype).fields:
		if df.fieldtype in NO_VALUE_TYPES or df.hidden:
			continue
		out.append({"fieldname": prefix + df.fieldname, "label": label_prefix + _(df.label or df.fieldname),
			"fieldtype": df.fieldtype, "options": df.options, "reqd": int(bool(df.reqd))})
	return out


@frappe.whitelist()
def get_doctype_fields(doctype: str) -> list[dict]:
	"""Return selectable field metadata for a given DocType.

	Reads standard and custom fields from meta, and appends virtual fields
	registered in VIRTUAL_FIELD_RESOLVERS for the given DocType.

	Args:
		doctype: Name of the DocType to inspect.

	Returns:
		list[dict]: List of field dictionaries with fieldname, label, fieldtype, options, reqd.
			Includes sales_order.* fields for Delivery Note, and primary_contact_mobile for CRM Deal.

	Raises:
		frappe.PermissionError: If caller lacks read permission on DOCTYPE or target doctype.

	Side Effects:
		None.
	"""
	check_read(DOCTYPE)
	if not frappe.has_permission(doctype, "read"):
		raise frappe.PermissionError
	out = _fields(doctype)
	for (dt, field), entry in VIRTUAL_FIELD_RESOLVERS.items():
		if dt == doctype:
			if entry.get("target_doctype") and entry.get("prefix"):
				out += _fields(entry["target_doctype"], entry["prefix"], entry.get("label_prefix", ""))
			elif entry.get("field_meta"):
				fm = dict(entry["field_meta"])
				if "label" in fm:
					fm["label"] = _(fm["label"])
				out.append(fm)
	return out


@frappe.whitelist()
def get_ig_step_meta() -> dict:
	"""Limits and special values the builder needs for the Instagram mention steps.

	Returns:
		dict: title_max, subtitle_max, button_title_max, expiry_min, expiry_default,
			image_source_post, templates_enabled.

	Raises:
		frappe.PermissionError: Caller cannot read Messaging Automation.

	Side Effects:
		None.
	"""
	check_read(DOCTYPE)
	return {
		"title_max": MESSENGER_TEMPLATE_TITLE_MAX,
		"subtitle_max": MESSENGER_TEMPLATE_SUBTITLE_MAX,
		"button_title_max": MESSENGER_BUTTON_TITLE_MAX,
		"expiry_min": IG_CONSENT_MIN_EXPIRY_DAYS,
		"expiry_default": IG_CONSENT_DEFAULT_EXPIRY_DAYS,
		"image_source_post": IG_CONSENT_IMAGE_SOURCE_POST,
		"templates_enabled": messenger_templates.is_templates_enabled(),
	}


@frappe.whitelist()
def get_webhook_step_meta() -> dict:
	"""Return limits, allowed options, and mask placeholder for the Send Webhook step editor.

	Returns:
		dict: ``methods``, ``body_modes``, ``timeout`` (``default``, ``min``, ``max``),
			``max_headers``, and ``secret_mask``.

	Raises:
		frappe.PermissionError: If the caller lacks read permission on Messaging Automation.

	Side Effects:
		None.
	"""
	check_read(DOCTYPE)
	return {
		"methods": list(WEBHOOK_ALLOWED_METHODS),
		"body_modes": list(WEBHOOK_BODY_MODES),
		"timeout": {
			"default": WEBHOOK_DEFAULT_TIMEOUT_SECONDS,
			"min": WEBHOOK_TIMEOUT_MIN_SECONDS,
			"max": WEBHOOK_TIMEOUT_MAX_SECONDS,
		},
		"max_headers": WEBHOOK_MAX_HEADERS,
		"secret_mask": WEBHOOK_SECRET_MASK,
	}


@frappe.whitelist()
def get_condition_edit_access(name: str | None = None) -> bool:
	"""Check whether the current user has permission to edit automation conditions.

	Enforces read permission, role write access, document ownership (when name is
	provided), and permlevel 1 write access where condition fields reside.

	Args:
		name: Optional document name of a Messaging Automation record.

	Returns:
		bool: True if caller has write access and permlevel 1 access to edit conditions;
			False otherwise.

	Raises:
		frappe.PermissionError: Caller cannot read Messaging Automation or is a Guest.

	Side Effects:
		None.
	"""
	check_read(DOCTYPE, name)
	if name:
		if not frappe.has_permission(DOCTYPE, "write", doc=name):
			return False
	else:
		if not frappe.has_permission(DOCTYPE, "write"):
			return False
	return 1 in frappe.get_meta(DOCTYPE).get_permlevel_access("write")



@frappe.whitelist()
def get_reference_doctypes() -> list[str]:
	check_read(DOCTYPE)
	readable = set(frappe.get_user().get_can_read())
	return [
		d for d in frappe.get_all("DocType", filters={"istable": 0, "issingle": 0}, pluck="name", order_by="name asc")
		if d in readable
	]


@frappe.whitelist()
def test_automation(doc, docname: str, trigger_id: str = "") -> dict:
	"""Builder Test button: dry run of the current (possibly unsaved) automation
	against one record. Sends nothing, writes nothing."""
	check_read(DOCTYPE)
	data = frappe.parse_json(doc) if isinstance(doc, str) else dict(doc)
	_keep_saved_conditions(data)
	automation = frappe.get_doc({**data, "doctype": DOCTYPE})
	trig = next((t for t in automation.triggers if t.trigger_id == trigger_id), None) or (automation.triggers[0] if automation.triggers else None)
	dt = trig.reference_doctype if trig else None
	if not dt:
		frappe.throw(_("Choose a DocType first"))
	if not frappe.db.exists(dt, docname):
		frappe.throw(_("{0} {1} not found").format(_(dt), docname), frappe.DoesNotExistError)
	target = frappe.get_doc(dt, docname)
	target.check_permission("read")
	return preview.dry_run(automation, target, trig.trigger_id)


DOC_TEMPLATE_RE = re.compile(r"\{\{[^}]*\bdoc\b|\{%[^%]*\bdoc\b")


def _resolve_test_step_secrets(step: dict, step_id: str, automation_name: str | None) -> dict:
	"""Substitute stored webhook secrets when the unsaved step carries mask placeholders.

	Args:
		step: Plain step dictionary from the editor payload.
		step_id: Identifier of the step being tested.
		automation_name: Name of the saved Messaging Automation, or None if unsaved.

	Returns:
		dict: Copy of ``step`` with any masked signing secret or header values replaced.

	Raises:
		frappe.ValidationError: If a secret is masked and the automation has not been saved.

	Side Effects:
		Reads decrypted passwords from ``__Auth`` when masked values are present.
	"""
	resolved = dict(step)
	headers = [dict(h) for h in (resolved.get("webhook_headers") or []) if isinstance(h, dict)]
	resolved["webhook_headers"] = headers
	needs_stored = _is_secret_mask(resolved.get("webhook_signing_secret")) or any(
		_is_secret_mask(h.get("header_value")) for h in headers
	)
	if not needs_stored:
		return resolved
	if not automation_name or not frappe.db.exists(DOCTYPE, automation_name):
		frappe.throw(_("Save the automation before testing with a masked secret"))
	saved_doc = frappe.get_doc(DOCTYPE, automation_name)
	step_secrets, header_secrets, _trigger_secrets = _extract_stored_webhook_secrets(saved_doc)
	if _is_secret_mask(resolved.get("webhook_signing_secret")):
		resolved["webhook_signing_secret"] = step_secrets.get(step_id, "")
	for hdr in headers:
		if _is_secret_mask(hdr.get("header_value")):
			hname = str(hdr.get("header_name") or "").strip().lower()
			hdr["header_value"] = header_secrets.get((step_id, hname), "")
	return resolved


def _uses_doc_template(step: dict, include_body: bool) -> bool:
	"""Return True if any rendered webhook field in ``step`` references ``doc``."""
	candidates = [step.get("webhook_url"), step.get("webhook_query")]
	candidates.extend(h.get("header_value") for h in (step.get("webhook_headers") or []) if isinstance(h, dict))
	if include_body:
		candidates.append(step.get("webhook_body"))
	return any(DOC_TEMPLATE_RE.search(str(val)) for val in candidates if val)


def _load_test_record(triggers: list, step: dict, docname: str | None, has_override: bool):
	"""Validate trigger DocType, check record read permission, and load the test record if provided.

	Args:
		triggers: Trigger rows from the automation payload.
		step: Resolved Send Webhook step dictionary.
		docname: Optional record name to test against.
		has_override: True when ``body_override`` was supplied by the caller.

	Returns:
		Document | None: Loaded record document, or None when testing with ``body_override`` / no body.

	Raises:
		frappe.ValidationError: If no trigger has a DocType, or a record is required but omitted.
		frappe.DoesNotExistError: If ``docname`` does not exist.
		frappe.PermissionError: If the user lacks read permission on ``docname``.

	Side Effects:
		Reads the target document from the database when ``docname`` is given.
	"""
	# A Webhook trigger gets its DocType (the event record) only when the automation is saved.
	trig = next(
		(t for t in triggers if isinstance(t, dict) and (t.get("reference_doctype") or t.get("trigger_type") == WEBHOOK_TRIGGER)),
		None,
	)
	doctype = (trig.get("reference_doctype") or WEBHOOK_EVENT_DOCTYPE) if trig else None
	if not doctype:
		frappe.throw(_("Choose a DocType first"))
	if docname:
		if not frappe.db.exists(doctype, docname):
			frappe.throw(_("{0} {1} not found").format(_(doctype), docname), frappe.DoesNotExistError)
		if not frappe.has_permission(doctype, "read", doc=docname):
			frappe.throw(_("You do not have read permission for {0}").format(doctype), frappe.PermissionError)
		return trig, frappe.get_doc(doctype, docname)

	body_mode = step.get("webhook_body_mode") or WEBHOOK_BODY_MODE_SNAPSHOT
	method = str(step.get("webhook_method") or "POST").upper()
	if not has_override and method != "GET" and body_mode == WEBHOOK_BODY_MODE_SNAPSHOT:
		frappe.throw(_("Select a record or provide a body override to test this webhook"))
	include_custom_body = not has_override and body_mode == WEBHOOK_BODY_MODE_CUSTOM
	if _uses_doc_template(step, include_body=include_custom_body):
		frappe.throw(_("Select a record to render doc templates in this webhook"))
	return trig, None


@frappe.whitelist(methods=["POST"])
@rate_limit(limit=WEBHOOK_TEST_RATE_PER_MINUTE, seconds=WEBHOOK_TEST_RATE_WINDOW_SECONDS, user_based=True)
def send_test_webhook(doc: str, step_id: str, docname: str | None = None, body_override: str | None = None) -> dict:
	"""Send one test HTTP request for an unsaved Send Webhook step without touching the ledger or runs.

	Args:
		doc: Unsaved Messaging Automation JSON string or dictionary from the editor.
		step_id: ``step_id`` of the Send Webhook step to test.
		docname: Optional record name of the trigger's reference DocType.
		body_override: Optional JSON string to use as the request body instead of the step body.

	Returns:
		dict: ``{"request": {"method", "url", "header_names", "query", "body"},
			"response": {"status", "duration_ms", "body"} | None,
			"verdict": "sent" | "safe_retry" | "ambiguous" | "failed" | "blocked",
			"error": str | None}``.

	Raises:
		frappe.PermissionError: If user lacks write/create permission on Messaging Automation or
			read permission on ``docname``.
		frappe.ValidationError: If payload, step, secrets, record, or rendered request is invalid.
		frappe.RateLimitExceededError: If the per-user test request rate limit is exceeded.

	Side Effects:
		Makes at most one outbound HTTP request with ``X-MSuite-Test: true``. Never writes to
		the delivery ledger or creates a Messaging Automation Run.
	"""
	check_write(DOCTYPE)
	try:
		data = json.loads(doc) if isinstance(doc, str) else dict(doc or {})
	except ValueError as err:
		frappe.throw(_("Invalid automation JSON: {0}").format(err))

	name = data.get("name")
	if name and frappe.db.exists(DOCTYPE, name):
		check_write(DOCTYPE, name)
	else:
		check_create(DOCTYPE)

	raw_step = next(
		(s for s in (data.get("steps") or []) if isinstance(s, dict) and s.get("step_id") == step_id),
		None,
	)
	if not raw_step:
		frappe.throw(_("Step {0} not found").format(step_id))

	step = _resolve_test_step_secrets(raw_step, step_id, name)
	triggers = [t for t in (data.get("triggers") or []) if isinstance(t, dict)]
	has_override = body_override is not None and str(body_override) != ""
	trig, record = _load_test_record(triggers, step, docname, has_override)

	ctx = frappe._dict(
		automation=frappe._dict(
			name=name or "",
			owner=frappe.session.user,
			triggers=[frappe._dict(t) for t in triggers],
		),
		doc=record,
		run="",
		trigger_id=trig.get("trigger_id") if trig else "",
		vars={},
		value="",
		discriminator="",
	)
	try:
		built = build_request(
			ctx,
			step,
			delivery_key=f"test:{uuid4().hex}",
			is_test=True,
			body_override=body_override if has_override else None,
		)
	except WebhookRequestError as err:
		frappe.throw(str(err))

	request_info = {
		"method": built.method,
		"url": built.url,
		"header_names": list(built.header_names),
		"query": dict(built.params),
		"body": built.body.decode("utf-8", errors="replace") if built.body is not None else None,
	}
	try:
		webhook.validate_public_url(built.url)
	except UnsafeUrlError as err:
		return {
			"request": request_info,
			"response": None,
			"verdict": "blocked",
			"error": f"URL not allowed: {err}",
			"variables": {},
		}

	status, _response_headers, body, error = None, {}, b"", None
	started = time.monotonic()
	try:
		status, _response_headers, body = webhook.request_capped(
			built.method,
			built.url,
			headers=built.headers,
			app_headers=built.app_headers,
			params=built.params or None,
			body=built.body,
			max_bytes=WEBHOOK_MAX_RESPONSE_BYTES,
			timeout=webhook.request_timeout(step),
		)
	except Exception as err:  # classify_result maps exceptions to test verdicts
		error = err

	duration_ms = int((time.monotonic() - started) * webhook.MS_PER_SECOND)
	verdict = webhook.classify_result(status, error)
	variables = (
		webhook_vars.extract_response_vars(step.get("webhook_mappings") or [], status, _response_headers, body)
		if verdict == "sent"
		else {}
	)
	response_info = None
	if status is not None or body:
		response_info = {
			"status": status,
			"duration_ms": duration_ms,
			"body": webhook.response_log_text(body),
		}
	return {
		"request": request_info,
		"response": response_info,
		"verdict": verdict,
		"error": None if verdict == "sent" else webhook.failure_reason(status, error),
		"variables": variables,
	}


def _get_webhook_trigger_for_write(name: str, trigger_id: str):
	"""Load a Messaging Automation after write permission checks and return (doc, trigger_row)."""
	check_write(DOCTYPE)
	check_write(DOCTYPE, name)
	doc = frappe.get_doc(DOCTYPE, name)
	trig = next(
		(t for t in (doc.triggers or []) if t.trigger_id == trigger_id and t.trigger_type == WEBHOOK_TRIGGER),
		None,
	)
	if trig is None:
		frappe.throw(_("Webhook trigger {0} not found").format(trigger_id), frappe.DoesNotExistError)
	return doc, trig


@frappe.whitelist(methods=["POST"])
def rotate_webhook_secret(name: str, trigger_id: str) -> dict:
	"""Generate and save a new secret for an inbound Webhook trigger, returning it once.

	Args:
		name: Messaging Automation document name.
		trigger_id: ``trigger_id`` of the Webhook trigger row.

	Returns:
		dict: ``{"secret": <new plain secret>}``.

	Raises:
		frappe.PermissionError: If the user lacks write access on the automation.
		frappe.DoesNotExistError: If the automation or Webhook trigger does not exist.

	Side Effects:
		Updates ``webhook_secret`` in ``__Auth``; the previous secret stops working immediately.
	"""
	doc, trig = _get_webhook_trigger_for_write(name, trigger_id)
	new_secret = secrets.token_urlsafe(WEBHOOK_SECRET_BYTES)
	trig.webhook_secret = new_secret
	doc.save()
	return {"secret": new_secret}


@frappe.whitelist()
def get_inbound_webhook_info(name: str, trigger_id: str) -> dict:
	"""Return the inbound URL, auth mode, recent events, and a secret-free curl example.

	Args:
		name: Messaging Automation document name.
		trigger_id: ``trigger_id`` of the Webhook trigger row.

	Returns:
		dict: ``{"url", "auth", "recent_events", "curl"}`` with ``<SECRET>`` placeholder.

	Raises:
		frappe.PermissionError: If the user lacks write access on the automation.
		frappe.DoesNotExistError: If the automation or Webhook trigger does not exist.

	Side Effects:
		Reads recent ``Automation Webhook Event`` rows from the database.
	"""
	_doc, trig = _get_webhook_trigger_for_write(name, trigger_id)
	url = frappe.utils.get_url("/api/method/msuite_automation.msuite_automation.api.webhooks.receive") + f"?hook={trig.webhook_hook_id}"
	auth = trig.webhook_auth or WEBHOOK_AUTH_SIGNATURE
	recent_events = frappe.get_all(
		WEBHOOK_EVENT_DOCTYPE,
		filters={"hook_id": trig.webhook_hook_id},
		fields=["name", "status", "received_at", "source_ip"],
		order_by="received_at desc",
		limit=WEBHOOK_INBOUND_RECENT_EVENTS,
	)
	if auth == WEBHOOK_AUTH_BEARER:
		curl = (
			f"curl -X POST '{url}' "
			"-H 'Content-Type: application/json' "
			"-H 'Authorization: Bearer <SECRET>' "
			"-d '{}'"
		)
	else:
		curl = (
			"TS=$(date +%s000)\n"
			"BODY='{}'\n"
			"SIG=$(printf '%s.%s' \"$TS\" \"$BODY\" | openssl dgst -sha256 -hmac '<SECRET>' | awk '{print $NF}')\n"
			f"curl -X POST '{url}' "
			"-H 'Content-Type: application/json' "
			"-H \"X-MSuite-Timestamp: $TS\" "
			"-H \"X-MSuite-Signature: $SIG\" "
			"-d \"$BODY\""
		)
	return {
		"url": url,
		"auth": auth,
		"recent_events": recent_events,
		"curl": curl,
	}


@frappe.whitelist(methods=["POST"])
def simulate_inbound(name: str, trigger_id: str, payload: str) -> dict:
	"""Run a dry-run preview of an inbound Webhook trigger against a pasted JSON payload.

	Args:
		name: Messaging Automation document name.
		trigger_id: ``trigger_id`` of the Webhook trigger row.
		payload: JSON string representing the simulated inbound event payload.

	Returns:
		dict: Dry-run result from ``preview.dry_run``.

	Raises:
		frappe.PermissionError: If the user lacks write access on the automation.
		frappe.DoesNotExistError: If the automation or Webhook trigger does not exist.
		frappe.ValidationError: If ``payload`` is not valid JSON.

	Side Effects:
		None. Creates no event record and no run record.
	"""
	doc, trig = _get_webhook_trigger_for_write(name, trigger_id)
	try:
		parsed = json.loads(payload) if isinstance(payload, str) else payload
	except ValueError as err:
		frappe.throw(_("Invalid JSON payload: {0}").format(err), frappe.ValidationError)

	event_doc = frappe.new_doc(WEBHOOK_EVENT_DOCTYPE)
	event_doc.hook_id = trig.webhook_hook_id
	event_doc.automation = doc.name
	event_doc.trigger_id = trig.trigger_id
	event_doc.payload = json.dumps(parsed, default=str, ensure_ascii=False, separators=(",", ":"))
	event_doc.status = WEBHOOK_EVENT_STATUS_RECEIVED
	event_doc.received_at = now_datetime()
	return preview.dry_run(doc, event_doc, trig.trigger_id)


def _failure_text(entry) -> str:
	"""Extract error or failure reason from a log entry or message record.

	Checks failure_reason, then status_error, then error.

	Args:
		entry: Dictionary containing error / failure fields, or None.

	Returns:
		str: Extracted failure string, or empty string if none found.

	Raises:
		None.

	Side Effects:
		None.
	"""
	if not isinstance(entry, dict):
		return ""
	return str(entry.get("failure_reason") or entry.get("status_error") or entry.get("error") or "")


def _last_run_reason(log_entries: list, key: str = "error") -> str:
	"""Extract the most recent error or skip reason from a run log."""
	for entry in reversed(log_entries or []):
		if isinstance(entry, dict):
			if key == "result":
				status, reason = outcome_of(entry)
				if status == STEP_STATUS_SKIPPED:
					if reason:
						return step_skipped(reason)[:RUN_ERROR_MAX]
					res = str(entry.get("result") or "")
					if res.startswith(RESULT_SKIPPED_PREFIX):
						return res[:RUN_ERROR_MAX]
			else:
				reason = _failure_text(entry)
				if reason:
					return reason[:RUN_ERROR_MAX]
	return ""


def _last_run_error(log_entries: list) -> str:
	"""Extract the most recent step error message from a run log.

	Args:
		log_entries: List of log entry dictionaries from the run.

	Returns:
		str: Error message truncated to RUN_ERROR_MAX, or empty string.

	Raises:
		None.

	Side Effects:
		None.
	"""
	return _last_run_reason(log_entries, "error")


def _mark_delivery_failure(run) -> None:
	"""Show a run as Failed when WhatsApp reports one of its messages as failed after sending.

	Display only: the stored run status is unchanged, and `delivery_failed` tells the UI
	that Retry does not apply (retry_run accepts only runs stored as Failed).

	Args:
		run: Run dictionary or document to inspect and update in-place.

	Returns:
		None.

	Raises:
		None.

	Side Effects:
		Mutates run['status'], run['delivery_failed'], and run['error'] in-memory.
	"""
	failed = [e for e in run.log if isinstance(e, dict) and str(e.get("status") or "").lower() == MESSAGE_STATUS_FAILED]
	if not failed or run.status == RUN_STATUS_FAILED:
		return
	run.status = RUN_STATUS_FAILED
	run["delivery_failed"] = True
	failed_entry = failed[-1]
	reason = _failure_text(failed_entry) or DELIVERY_FAILED_DEFAULT_ERROR
	run["error"] = str(reason)[:RUN_ERROR_MAX]


@frappe.whitelist()
def get_runs(name: str, limit: int = RUN_LIST_DEFAULT_LIMIT) -> list[dict]:
	"""Retrieve execution runs for an automation with Channel Message delivery status merged.

	Args:
		name: Name of the Messaging Automation document.
		limit: Maximum number of run records to retrieve.

	Returns:
		list[dict]: List of run dictionaries with parsed logs and merged delivery statuses.

	Raises:
		frappe.PermissionError: If user lacks read permission on Messaging Automation.

	Side Effects:
		None. Live join on read; no database write-back.
	"""
	check_read(DOCTYPE)
	if not frappe.has_permission(DOCTYPE, "read", doc=name):
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	rows = frappe.get_all(RUN_DOCTYPE, filters={"automation": name}, order_by="creation desc",
		limit=max(1, min(frappe.utils.cint(limit) or RUN_LIST_DEFAULT_LIMIT, RUN_LIST_MAX_LIMIT)),
		fields=["name", "status", "trigger_id", "reference_doctype", "reference_name", "creation", "resume_at", "sent_count", "log"])
	msg_names = set()
	for r in rows:
		try:
			r.log = json.loads(r.log or "[]")
		except ValueError:
			r.log = []
		r.creation = str(r.creation)
		r.resume_at = str(r.resume_at) if r.resume_at else None
		r["error"] = ""
		r["delivery_failed"] = False
		for entry in r.log:
			if isinstance(entry, dict):
				if entry.get("message"):
					msg_names.add(entry["message"])
				status, reason = outcome_of(entry)
				if status is not None:
					entry[STEP_OUTCOME_KEY] = status
				if reason is not None:
					entry["reason"] = reason

	if msg_names:
		cm_rows = frappe.get_all(
			"Channel Message",
			filters={"name": ["in", list(msg_names)]},
			fields=["name", "status", "status_error", "failure_reason"],
		)
		cm_by_name = {cm["name"]: cm for cm in cm_rows}
		for r in rows:
			for entry in r.log:
				if isinstance(entry, dict) and entry.get("message") in cm_by_name:
					cm = cm_by_name[entry["message"]]
					if cm.get("status"):
						entry["status"] = cm["status"]
					if cm.get("failure_reason"):
						entry["failure_reason"] = cm["failure_reason"]
					elif cm.get("status_error"):
						entry["status_error"] = cm["status_error"]
		for r in rows:
			_mark_delivery_failure(r)

	for r in rows:
		if r.status == RUN_STATUS_FAILED:
			r["error"] = _last_run_reason(r.log, "error") or (DELIVERY_FAILED_DEFAULT_ERROR if r.get("delivery_failed") else "")
		elif r.status == RUN_STATUS_SKIPPED:
			r["error"] = _last_run_reason(r.log, "result")

	return rows


DEFAULT_MAX_MANUAL_RETRIES_PER_RUN = 3
MAX_MANUAL_RETRIES_CONF_KEY = "msuite_automation_max_manual_retries"


def _count_manual_retries(run_name: str, automation_name: str) -> int:
	"""Count existing manual retries (runs and queued outbox entries) for ``run_name``.

	Args:
		run_name: Name of the failed Messaging Automation Run.
		automation_name: Name of the parent Messaging Automation.

	Returns:
		int: Number of prior manual retries recorded for ``run_name``.

	Raises:
		None.

	Side Effects:
		Queries Messaging Automation Run and Automation Event Outbox.
	"""
	from msuite_automation.msuite_automation.constants import OUTBOX_DOCTYPE
	from msuite_automation.msuite_automation.engine.executor import _json

	count = 0
	for raw_ctx in frappe.get_all(
		RUN_DOCTYPE,
		filters={"automation": automation_name, "context": ("like", f"%{run_name}%")},
		pluck="context",
	):
		ctx = _json(raw_ctx, {})
		if isinstance(ctx, dict) and ctx.get("retry_of") == run_name:
			count += 1
	for raw_payload in frappe.get_all(
		OUTBOX_DOCTYPE,
		filters={"payload": ("like", f"%{run_name}%")},
		pluck="payload",
	):
		payload = _json(raw_payload, {})
		if isinstance(payload, dict) and payload.get("retry_of") == run_name:
			count += 1
	return count


@frappe.whitelist(methods=["POST"])
def retry_run(run_name: str) -> dict:
	"""Retry a failed automation execution run by queuing a new run.

	Note:
		Passes ``retry_of=run.name`` so every step already sent in the failed run
		is skipped. Enforces a per-run manual retry cap configured via
		``msuite_automation_max_manual_retries`` (default 3).
		A retry does not count toward the monthly run plan gate.

	Args:
		run_name: Name of the failed Messaging Automation Run document.

	Returns:
		dict: {"name": str} with the newly queued outbox/run identifier.

	Raises:
		frappe.PermissionError: If user lacks write permission on Messaging Automation.
		frappe.DoesNotExistError: If run_name does not exist.
		frappe.ValidationError: If run is not Failed, context is empty/invalid, the automation is
			paused, the record is gone and the run saved no copy of it, or the retry cap is reached.

	Side Effects:
		Inserts an Automation Outbox record and schedules delivery.
	"""
	check_write(DOCTYPE)
	if not run_name or not frappe.db.exists(RUN_DOCTYPE, run_name):
		frappe.throw(_("Automation run {0} not found").format(run_name), frappe.DoesNotExistError)
	run = frappe.get_doc(RUN_DOCTYPE, run_name)
	if not frappe.has_permission(DOCTYPE, "write", doc=run.automation):
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	if run.status != "Failed":
		frappe.throw(_("Only failed runs can be retried"))
	max_retries = get_int_conf(MAX_MANUAL_RETRIES_CONF_KEY, DEFAULT_MAX_MANUAL_RETRIES_PER_RUN, minimum=1)
	if _count_manual_retries(run.name, run.automation) >= max_retries:
		frappe.throw(_("This run has reached the maximum of {0} manual retries.").format(max_retries))
	from msuite_automation.msuite_automation.engine.executor import _json, enqueue_run
	ctx = _json(run.context, None)
	if not ctx or not isinstance(ctx, dict):
		frappe.throw(_("Cannot retry run with empty or invalid context"))
	# run_automation skips silently in these two cases, so refuse up front instead of queuing a no-op.
	if frappe.db.get_value(DOCTYPE, run.automation, "disabled"):
		frappe.throw(_("Turn the automation on before retrying this run."))
	if not ctx.get("doc_dict") and not frappe.db.exists(run.reference_doctype, run.reference_name):
		frappe.throw(_("The record for this run no longer exists, so it can't be retried."))
	new_name = enqueue_run(
		name=run.automation,
		trigger_id=run.trigger_id,
		doctype=run.reference_doctype,
		docname=run.reference_name,
		value=ctx.get("value", ""),
		discriminator=ctx.get("discriminator", ""),
		doc_dict=ctx.get("doc_dict"),
		skip_checks=True,
		phone=ctx.get("phone"),
		retry=True,
		retry_of=run.name,
		event_version=ctx.get("event_version"),
		vars=ctx.get("vars"),
	)
	return {"name": new_name}


@frappe.whitelist()
def get_stats() -> dict:
	"""Global list-page numbers (not affected by the list's filters or paging)."""
	check_read(DOCTYPE)
	rows = frappe.get_all(DOCTYPE, fields=["name", "disabled"])
	trig = frappe.get_all("Automation Trigger", filters={"parenttype": DOCTYPE}, fields=["parent", "trigger_type", "reference_doctype"])
	by_trigger: dict = {}
	for kind in {(t.parent, t.trigger_type) for t in trig if t.trigger_type}:
		by_trigger[kind[1]] = by_trigger.get(kind[1], 0) + 1
	return {"total": len(rows), "active": sum(1 for r in rows if not r.disabled), "dispatched": _dispatched(),
		"by_trigger": by_trigger, "doctypes": sorted({t.reference_doctype for t in trig if t.reference_doctype})}
