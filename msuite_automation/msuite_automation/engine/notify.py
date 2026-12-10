"""Execution engine for the Send Notification automation step (push & in-app bell)."""

from __future__ import annotations

import json
import re

import frappe
from frappe.utils import cint, escape_html, get_url

from msuite_automation.msuite_automation.constants import (
	NOTIFY_APP,
	NOTIFY_CHANNEL_KEY,
	NOTIFY_DEFAULT_CATEGORY,
	NOTIFY_DEFAULT_PRIORITY,
	NOTIFY_DEFAULT_ROUTE,
	NOTIFY_EMAIL_BODY_NO_BODY_TEMPLATE,
	NOTIFY_EMAIL_BODY_TEMPLATE,
	NOTIFY_EMAIL_ERROR_LOG_TITLE,
	NOTIFY_EMAIL_NO_ACCOUNT_LOG,
	NOTIFY_EMAIL_ROUTE_LINK_LABEL,
	NOTIFY_EMAIL_ROUTE_LINK_TEMPLATE,
	NOTIFY_ERROR_EMAIL_FAILED,
	NOTIFY_ERROR_EMPTY_TITLE,
	NOTIFY_ERROR_IN_APP_FAILED,
	NOTIFY_ERROR_INVALID_TEMPLATE,
	NOTIFY_ERROR_NO_CHANNEL,
	NOTIFY_ERROR_PUSH_FAILED,
	NOTIFY_GUEST_USER,
	NOTIFY_IN_APP_ERROR_LOG_TITLE,
	NOTIFY_MAX_RECIPIENTS,
	NOTIFY_MODE_ASSIGNEE,
	NOTIFY_MODE_FIELD,
	NOTIFY_MODE_RECORD_OWNER,
	NOTIFY_MODE_ROLE,
	NOTIFY_MODE_SPECIFIC_USERS,
	NOTIFY_PUSH_ERROR_LOG_TITLE,
	NOTIFY_TITLE_MAX,
	RESULT_SKIPPED_ALREADY_SENT,
	RESULT_SKIPPED_NO_RECIPIENT,
	RUN_ERROR_MAX,
	SKIP_REASON_EMAIL_UNAVAILABLE,
	SKIP_REASON_PUSH_UNAVAILABLE,
	StepOutcome,
	step_error,
	step_skipped,
)
from msuite_core.constants import LOGGER_NAME
from msuite_core.services.notifications import sanitize_route
from msuite_automation.msuite_automation.engine.filters import field_value
from msuite_automation.msuite_automation.engine.graph import g

_FIELD_SPLIT_RE = re.compile(r"[,;]")
_SAFE_FRAPPE_HELPERS = (
	"bold",
	"date_format",
	"format",
	"format_date",
	"format_value",
	"lang",
	"number_format",
	"sanitize_html",
	"time_format",
)
# Jinja built-ins plus the translation helpers; every other global Frappe or an installed app adds to the
# environment (web_blocks, get_toc, app hooks such as ERPNext batch helpers) is dropped from Notify templates.
_SAFE_JINJA_GLOBALS = frozenset({"_", "gettext", "ngettext", "pgettext", "npgettext"})


def _clean_dedupe(candidates: list) -> list[str]:
	"""Strip, drop blanks and Guest, and de-duplicate recipient IDs preserving order.

	Args:
		candidates: Raw recipient values (strings or None).

	Returns:
		list[str]: Ordered unique non-blank non-Guest identifiers.

	Raises:
		None.

	Side Effects:
		None.
	"""
	seen: set[str] = set()
	out: list[str] = []
	for item in candidates:
		if item is None:
			continue
		cleaned = str(item).strip()
		if not cleaned or cleaned == NOTIFY_GUEST_USER or cleaned in seen:
			continue
		seen.add(cleaned)
		out.append(cleaned)
	return out


def _users_by_enabled(candidates: list[str], enabled: int) -> set[str]:
	"""Return the subset of candidate IDs present in User with the given enabled flag.

	Args:
		candidates: List of candidate user/recipient IDs.
		enabled: Expected ``User.enabled`` flag (1 for enabled, 0 for disabled).

	Returns:
		set[str]: Matching User document names, lower-cased (the database matches names case-insensitively,
			so callers compare ``recipient.lower()`` against this set).

	Raises:
		None.

	Side Effects:
		Queries the User table once when ``candidates`` is non-empty.
	"""
	if not candidates:
		return set()
	return {
		name.lower()
		for name in frappe.get_all(
			"User",
			filters={"name": ["in", candidates], "enabled": enabled},
			pluck="name",
		)
	}


def parse_notify_users(raw) -> list:
	"""Parse notify_users JSON string or list into candidate entries.

	Args:
		raw: JSON string or list of user IDs.

	Returns:
		list: Parsed list of raw entries, or empty list on invalid/empty input.

	Raises:
		None.

	Side Effects:
		None.
	"""
	if not raw:
		return []
	if isinstance(raw, list):
		return raw
	if isinstance(raw, str):
		try:
			parsed = json.loads(raw)
		except ValueError:
			return []
		return parsed if isinstance(parsed, list) else []
	return []


def resolve_notify_recipients(step, doc) -> list[str]:
	"""Resolve ordered, de-duplicated notification recipients for a Send Notification step.

	Supports Role, Specific Users, Record Owner, Assignee, and Field on Record modes.
	Drops blanks and Guest. Non-field modes keep only enabled Users; Field on Record
	splits on comma/semicolon, drops disabled Users (``enabled=0``), and preserves
	non-User email identifiers for push-only delivery.

	Args:
		step: Automation Step document or dict.
		doc: Trigger document or dict.

	Returns:
		list[str]: Ordered, de-duplicated recipient identifiers.

	Raises:
		None.

	Side Effects:
		Queries Has Role, ToDo, and User tables depending on the configured mode.
	"""
	mode = g(step, "notify_mode")
	candidates: list = []

	if mode == NOTIFY_MODE_ROLE:
		role = str(g(step, "notify_role") or "").strip()
		if role:
			candidates = frappe.get_all(
				"Has Role",
				filters={"role": role, "parenttype": "User"},
				pluck="parent",
				order_by="parent asc",
			)
	elif mode == NOTIFY_MODE_SPECIFIC_USERS:
		candidates = parse_notify_users(g(step, "notify_users"))
	elif mode == NOTIFY_MODE_RECORD_OWNER:
		owner = g(doc, "owner")
		if owner:
			candidates = [owner]
	elif mode == NOTIFY_MODE_ASSIGNEE:
		doctype = g(doc, "doctype")
		docname = g(doc, "name")
		if doctype and docname:
			candidates = frappe.get_all(
				"ToDo",
				filters={"reference_type": doctype, "reference_name": docname, "status": "Open"},
				pluck="allocated_to",
				order_by="creation asc",
			)
	elif mode == NOTIFY_MODE_FIELD:
		field_name = str(g(step, "notify_field") or "").strip()
		raw = field_value(doc, field_name) if field_name else None
		if isinstance(raw, (list, tuple)):
			candidates = list(raw)
		elif raw is not None:
			candidates = _FIELD_SPLIT_RE.split(str(raw))

	cleaned = _clean_dedupe(candidates)
	if not cleaned:
		return cleaned
	if mode == NOTIFY_MODE_FIELD:
		disabled = _users_by_enabled(cleaned, 0)
		return [recipient for recipient in cleaned if recipient.lower() not in disabled]

	enabled = _users_by_enabled(cleaned, 1)
	return [recipient for recipient in cleaned if recipient.lower() in enabled]


def _render_template_field(raw: str | None, context: dict, field_label: str) -> str:
	"""Render one Jinja template string with restricted globals and readable ValidationError.

	Uses Frappe's sandboxed Jinja environment (``get_jenv(restrict_globals=True)``)
	overlaid so missing/None fields render as blank strings rather than literal
	'None' or DebugUndefined placeholders, and limits the exposed ``frappe`` namespace
	to safe formatting helpers (blocking DB/doc/network access).

	Args:
		raw: Template source string (empty/None returns empty string).
		context: Jinja rendering context dictionary.
		field_label: Human-readable field name included in validation errors.

	Returns:
		str: Rendered string.

	Raises:
		frappe.ValidationError: If Jinja rendering fails or contains unsafe attribute access.

	Side Effects:
		None.
	"""
	if not raw:
		return ""
	text = str(raw)
	if ".__" in text:
		raise frappe.ValidationError(NOTIFY_ERROR_INVALID_TEMPLATE.format(field_label, "Illegal template"))
	try:
		from jinja2 import Undefined
		from jinja2.defaults import DEFAULT_NAMESPACE
		from frappe.utils.jinja import get_jenv, safe_render_flags

		base_jenv = get_jenv(restrict_globals=True)
		jenv = base_jenv.overlay(undefined=Undefined, finalize=lambda v: "" if v is None else v)
		jenv.globals = {k: v for k, v in base_jenv.globals.items() if k in DEFAULT_NAMESPACE or k in _SAFE_JINJA_GLOBALS}
		frappe_ns = base_jenv.globals.get("frappe") or {}
		jenv.globals["frappe"] = {k: frappe_ns[k] for k in _SAFE_FRAPPE_HELPERS if k in frappe_ns}
		compiled = jenv.from_string(text)
		with safe_render_flags():
			return compiled.render(context)
	except Exception as err:
		raise frappe.ValidationError(NOTIFY_ERROR_INVALID_TEMPLATE.format(field_label, err)) from err


def _readable_doc_snapshot(doc, owner: str | None = None) -> dict:
	"""Return a plain dict of ``doc`` containing only fields ``owner`` has permlevel access to read."""
	raw = doc.as_dict() if callable(getattr(doc, "as_dict", None)) else dict(doc or {})
	doctype = raw.get("doctype") or getattr(doc, "doctype", None)
	if not doctype or not frappe.db.exists("DocType", doctype):
		return raw
	meta = frappe.get_meta(doctype)
	if owner:
		from msuite_core.services.permissions.roles import is_admin

		if is_admin(owner):
			return raw
		roles = set(frappe.get_roles(owner))
		allowed_levels = {p.permlevel or 0 for p in meta.permissions if p.role in roles and p.read}
		for df in meta.fields:
			if (df.permlevel or 0) not in allowed_levels and df.fieldname in raw:
				raw.pop(df.fieldname, None)
				frappe.logger(LOGGER_NAME).warning(
					f"render_notify: omitted restricted field '{df.fieldname}' on {doctype} for owner {owner}"
				)
	elif callable(getattr(doc, "has_permlevel_access_to", None)):
		for df in meta.fields:
			if df.fieldname in raw and not doc.has_permlevel_access_to(df.fieldname, df=df, permission_type="read"):
				raw.pop(df.fieldname, None)
				frappe.logger(LOGGER_NAME).warning(
					f"render_notify: omitted restricted field '{df.fieldname}' on {doctype}"
				)
	return raw


def _doc_automation_vars(doc, vars: dict | None = None) -> dict:
	"""Return a plain dict of run variables from ``vars`` or ``doc.flags.automation_vars``."""
	if vars is not None:
		return dict(vars)
	flags = getattr(doc, "flags", None)
	avars = getattr(flags, "automation_vars", None) if flags is not None else None
	return dict(avars) if isinstance(avars, dict) else {}


def render_notify(step, doc, owner: str | None = None, vars: dict | None = None) -> dict:
	"""Render notification title, body, and sanitized route against ``{"doc": doc, "vars": vars}``.

	Truncates the rendered title to NOTIFY_TITLE_MAX characters and sanitizes the
	rendered route via ``sanitize_route`` (falling back to NOTIFY_DEFAULT_ROUTE).
	Only fields the automation ``owner`` (or active session user) can read are exposed.

	Args:
		step: Automation Step document or dict.
		doc: Trigger document or dict.
		owner: Optional automation owner user email for permlevel field filtering.
		vars: Optional run variables dict (defaults to ``doc.flags.automation_vars``).

	Returns:
		dict: ``{"title": str, "body": str, "route": str}``.

	Raises:
		frappe.ValidationError: If any notification template has invalid or blocked Jinja.

	Side Effects:
		Logs a warning when restricted permlevel fields are omitted.
	"""
	# A plain snapshot, not the live Document: templates cannot call methods that re-read the database.
	context = {
		"doc": _readable_doc_snapshot(doc, owner=owner),
		"vars": _doc_automation_vars(doc, vars),
	}  # frappe._dict answers None for unknown attrs
	title = _render_template_field(g(step, "notify_title"), context, "title")[:NOTIFY_TITLE_MAX]
	body = _render_template_field(g(step, "notify_body"), context, "body")
	route = sanitize_route(
		_render_template_field(g(step, "notify_route"), context, "route"),
		default=NOTIFY_DEFAULT_ROUTE,
	)
	return {"title": title, "body": body, "route": route}


def _has_outgoing_email_account(doctype: str | None = None) -> bool:
	"""Check whether an outgoing Email Account or site mail configuration is available.

	Args:
		doctype: Optional reference DocType used to match an ``Append To`` account.

	Returns:
		bool: True when an outgoing email account is configured, else False.

	Raises:
		None.

	Side Effects:
		Queries Frappe's cached Email Account lookup.
	"""
	from frappe.email.doctype.email_account.email_account import EmailAccount

	return bool(EmailAccount.find_outgoing(match_by_doctype=doctype, _raise_error=False))


def _build_email_message(title: str, body: str, route: str) -> str:
	"""Build an HTML-escaped email message body with a link to the notification route.

	Args:
		title: Rendered notification title.
		body: Rendered notification body.
		route: Sanitized relative app route.

	Returns:
		str: HTML email message string with escaped title, body, and full route URL.

	Raises:
		None.

	Side Effects:
		None.
	"""
	escaped_title = escape_html(title or "")
	escaped_body = escape_html(body or "")
	escaped_url = escape_html(get_url(route or NOTIFY_DEFAULT_ROUTE))
	link_html = NOTIFY_EMAIL_ROUTE_LINK_TEMPLATE.format(escaped_url, escape_html(NOTIFY_EMAIL_ROUTE_LINK_LABEL))
	if escaped_body:
		return NOTIFY_EMAIL_BODY_TEMPLATE.format(escaped_title, escaped_body, link_html)
	return NOTIFY_EMAIL_BODY_NO_BODY_TEMPLATE.format(escaped_title, link_html)


def send_notification(ctx, step) -> StepOutcome:
	"""Execute a Send Notification step across push, in-app bell and/or email channels.

	Skips immediately with ``RESULT_SKIPPED_ALREADY_SENT`` when ``step.step_id``
	is in ``ctx.already_sent_nodes`` (from a retried run). Acquires the standard
	step deduplication lock via ``steps._send`` so duplicate runs and retries do
	not double-send, and scopes push idempotency keys by ``ctx.run``
	(``f"{dedupe_base}:{run_id}:{recipient}"``) so separate runs on the same record
	do not collide. Serves at most ``NOTIFY_MAX_RECIPIENTS`` de-duplicated recipients,
	recording any truncated count in ``ctx.entry["over_cap"]`` and logging a warning.
	Missing ``msuite_notification`` app or disabled Push Notification Config
	(``enqueue_push`` returning ``[]`` without raising) skips push-only steps with
	``SKIP_REASON_PUSH_UNAVAILABLE``. Per-recipient push enqueue exceptions are
	logged via ``frappe.log_error`` without stopping delivery to remaining recipients;
	if any channel delivers (e.g. an in-app bell row or another push), the step is
	``sent``, whereas if push raised and nothing was delivered on any channel, the
	step returns ``step_error(NOTIFY_ERROR_PUSH_FAILED.format(...))`` and releases the
	lock so the failed run can be retried.

	Args:
		ctx: Automation execution context containing automation, doc, value,
			discriminator, run, entry, and optional ``already_sent_nodes``.
		step: Automation Step document or dict.

	Returns:
		StepOutcome: ``sent``, ``skipped: already sent``, ``skipped: no recipient``,
			``skipped: push unavailable``, ``skipped: email unavailable``, ``skipped: duplicate``, or ``error: ...``.

	Raises:
		channels.SendRetry: Propagated from ``steps._send`` when lock guard is unavailable.

	Side Effects:
		Acquires/releases deduplication cache locks, mutates ``ctx.entry["over_cap"]``
		when recipients exceed ``NOTIFY_MAX_RECIPIENTS``, inserts Notification Log rows
		and publishes realtime events (in-app), logs warnings/errors, and enqueues
		Push Notification Log jobs (push), and queues one Email Queue row per recipient
		through ``frappe.sendmail(now=False)`` (email).
	"""
	if g(step, "step_id") in (ctx.get("already_sent_nodes") or ()):
		return RESULT_SKIPPED_ALREADY_SENT

	from msuite_core.services.notifications import create_notification_log
	from msuite_automation.msuite_automation.engine.steps import _dedupe_key, _send

	use_push = bool(cint(g(step, "notify_push", 0)))
	use_in_app = bool(cint(g(step, "notify_in_app", 0)))
	use_email = bool(cint(g(step, "notify_email", 0)))
	if not use_push and not use_in_app and not use_email:
		return step_error(NOTIFY_ERROR_NO_CHANNEL)

	doc = ctx.doc
	owner = getattr(getattr(ctx, "automation", None), "owner", None)
	try:
		rendered = render_notify(step, doc, owner=owner, vars=ctx.get("vars"))
	except frappe.ValidationError as err:
		return step_error(str(err))

	title = rendered["title"]
	if not title.strip():
		return step_error(NOTIFY_ERROR_EMPTY_TITLE)

	body = rendered["body"]
	route = rendered["route"]
	category = g(step, "notify_category") or NOTIFY_DEFAULT_CATEGORY
	priority = g(step, "notify_priority") or NOTIFY_DEFAULT_PRIORITY
	doctype = g(doc, "doctype")
	docname = g(doc, "name")
	dedupe_base = _dedupe_key(ctx, step, NOTIFY_CHANNEL_KEY)
	run_id = ctx.get("run") or ""
	skip_reason: str | None = None
	first_push_error: str | None = None
	first_in_app_error: str | None = None
	first_email_error: str | None = None

	def _deliver() -> bool:
		"""Deliver across enabled channels for up to NOTIFY_MAX_RECIPIENTS, isolating failures per channel."""
		nonlocal skip_reason, first_push_error, first_in_app_error, first_email_error
		recipients = resolve_notify_recipients(step, doc)
		if not recipients:
			return False

		# ponytail: real batching when Role mode returns to the UI
		if len(recipients) > NOTIFY_MAX_RECIPIENTS:
			over_cap = len(recipients) - NOTIFY_MAX_RECIPIENTS
			recipients = recipients[:NOTIFY_MAX_RECIPIENTS]
			entry = getattr(ctx, "entry", None)
			if isinstance(entry, dict):
				entry["over_cap"] = over_cap
			frappe.logger(LOGGER_NAME).warning(
				f"Notify step {g(step, 'step_id')}: {over_cap} recipient(s) over cap ({NOTIFY_MAX_RECIPIENTS}) skipped"
			)

		# Every mode except Field on Record already returned enabled Users only, so skip the second lookup.
		if not use_in_app:
			enabled_users = set()
		elif g(step, "notify_mode") == NOTIFY_MODE_FIELD:
			enabled_users = _users_by_enabled(recipients, 1)
		else:
			enabled_users = {recipient.lower() for recipient in recipients}

		user_emails: dict[str, str] = {}
		if use_email:
			for row in frappe.get_all(
				"User",
				filters={"name": ["in", recipients], "enabled": 1},
				fields=["name", "email"],
			):
				user_emails[row.name.lower()] = (row.email or "").strip()

		email_enabled = use_email
		if email_enabled and not _has_outgoing_email_account(doctype):
			frappe.logger(LOGGER_NAME).warning(
				NOTIFY_EMAIL_NO_ACCOUNT_LOG.format(g(step, "step_id"))
			)
			email_enabled = False
			if not use_in_app and not use_push:
				skip_reason = SKIP_REASON_EMAIL_UNAVAILABLE

		email_message = _build_email_message(title, body, route) if email_enabled else ""
		seen_emails: set[str] = set()

		push_fn = None
		if use_push and NOTIFY_APP in (frappe.get_installed_apps() or []):
			from msuite_notification.services.queue import enqueue_push

			push_fn = enqueue_push

		delivered = False
		for recipient in recipients:
			if use_in_app and recipient.lower() in enabled_users:
				try:
					create_notification_log(
						recipient=recipient,
						subject=title,
						doc_type=doctype,
						doc_name=docname,
						status=body,
						route=None,
						is_unread=True,
						msuite_route=route,
					)
					delivered = True
				except Exception as err:
					if first_in_app_error is None:
						first_in_app_error = (str(err) or err.__class__.__name__)[:RUN_ERROR_MAX]
					frappe.log_error(title=NOTIFY_IN_APP_ERROR_LOG_TITLE, message=frappe.get_traceback())

			if use_push and push_fn is not None:
				try:
					log_names = push_fn(
						recipient=recipient,
						title=title,
						body=body,
						data={"screen": route, "entity_type": doctype, "entity_name": docname},
						priority=priority,
						category=category,
						idempotency_key=f"{dedupe_base}:{run_id}:{recipient}",
						source_doctype=doctype,
						source_name=docname,
						enqueue_after_commit=True,
					)
				except Exception as err:
					if first_push_error is None:
						first_push_error = (str(err) or err.__class__.__name__)[:RUN_ERROR_MAX]
					frappe.log_error(title=NOTIFY_PUSH_ERROR_LOG_TITLE, message=frappe.get_traceback())
				else:
					delivered = delivered or bool(log_names)

			if email_enabled:
				user_email = user_emails.get(recipient.lower(), "")
				if user_email and user_email.lower() not in seen_emails:
					seen_emails.add(user_email.lower())
					try:
						frappe.sendmail(
							recipients=[user_email],
							subject=title,
							message=email_message,
							reference_doctype=doctype,
							reference_name=docname,
							now=False,
						)
						delivered = True
					except frappe.OutgoingEmailError:
						frappe.logger(LOGGER_NAME).warning(
							NOTIFY_EMAIL_NO_ACCOUNT_LOG.format(g(step, "step_id"))
						)
						email_enabled = False
						if not use_in_app and not use_push:
							skip_reason = SKIP_REASON_EMAIL_UNAVAILABLE
					except Exception as err:
						if first_email_error is None:
							first_email_error = (str(err) or err.__class__.__name__)[:RUN_ERROR_MAX]
						frappe.log_error(title=NOTIFY_EMAIL_ERROR_LOG_TITLE, message=frappe.get_traceback())

		if delivered:
			return True
		if not use_in_app and use_push and not skip_reason:
			skip_reason = SKIP_REASON_PUSH_UNAVAILABLE
		return False

	outcome = _send(ctx, step, NOTIFY_CHANNEL_KEY, _deliver)
	if outcome == RESULT_SKIPPED_NO_RECIPIENT:
		if first_push_error is not None:
			return step_error(NOTIFY_ERROR_PUSH_FAILED.format(first_push_error))
		if first_email_error is not None:
			return step_error(NOTIFY_ERROR_EMAIL_FAILED.format(first_email_error))
		if first_in_app_error is not None:
			return step_error(NOTIFY_ERROR_IN_APP_FAILED.format(first_in_app_error))
		if skip_reason:
			return step_skipped(skip_reason)
	return outcome
