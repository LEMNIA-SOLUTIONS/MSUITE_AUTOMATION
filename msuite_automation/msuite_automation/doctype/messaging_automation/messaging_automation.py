"""
Messaging Automation — one automation = trigger(s) + filters + a step tree.

Runtime lives in msuite_automation/engine/. The controller only validates and
keeps the trigger cache fresh.
"""

import json
import re
import secrets
from urllib.parse import urlparse

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils.password import get_decrypted_password

from msuite_core.constants import (
	WEBHOOK_ALLOWED_METHODS,
	WEBHOOK_HEADER_DENYLIST,
	WEBHOOK_HEADER_DENY_PREFIX,
)
from msuite_automation.msuite_automation.constants import (
	ADD_TO_LIST,
	CONTACT_DOCTYPE,
	DATE_BASED,
	DEAL_DOCTYPE,
	DEAL_PRIMARY_CONTACT_MOBILE,
	DOCUMENT_EVENT,
	EVERY_TIME,
	FIELD_CHANGE,
	FIELD_MOBILE_NO,
	IF_ELSE,
	NOTIFY_CATEGORIES,
	NOTIFY_ERROR_EMPTY_TITLE,
	NOTIFY_ERROR_NO_CHANNEL,
	NOTIFY_MODE_FIELD,
	NOTIFY_MODE_ROLE,
	NOTIFY_MODE_SPECIFIC_USERS,
	NOTIFY_MODES,
	NOTIFY_PRIORITIES,
	OFFSET_DAYS_MAX,
	OFFSET_DAYS_MIN,
	SKIP_MAPPING_CHECK_FLAG,
	SCHEDULE,
	SEND_EMAIL,
	SEND_NOTIFICATION,
	SEND_SMS,
	SEND_WEBHOOK,
	SEND_WHATSAPP,
	SWITCH,
	UPDATE_FIELD,
	WEBHOOK_AUTH_MODES,
	WEBHOOK_AUTH_SIGNATURE,
	WEBHOOK_EVENT_DOCTYPE,
	WEBHOOK_HEADER_NAME_RE,
	WEBHOOK_HOOK_ID_BYTES,
	WEBHOOK_MAX_HEADERS,
	WEBHOOK_SECRET_BYTES,
	WEBHOOK_SECRET_MASK,
	WEBHOOK_TIMEOUT_MAX_SECONDS,
	WEBHOOK_TIMEOUT_MIN_SECONDS,
	WEBHOOK_TRIGGER,
)
from msuite_automation.msuite_automation.engine.filters import get_virtual_field_resolver
from msuite_automation.msuite_automation.engine.notify import parse_notify_users
from msuite_automation.msuite_automation.engine.webhook_vars import (
	VAR_PREFIX,
	available_variables,
	is_valid_json_path,
	is_valid_var_name,
	parse_var_ref,
)
from msuite_automation.msuite_automation.engine.graph import (
	Graph,
	_to_int,
	validate_activation,
	validate_graph,
	validate_warnings,
)
from msuite_automation.msuite_automation.validators.notification_validator import PROTECTED_PROPERTY_FIELDS

STANDARD_DOC_FIELDS = {"name", "owner", "modified", "creation", "docstatus"}
PROTECTED_UPDATE_FIELDS = PROTECTED_PROPERTY_FIELDS | STANDARD_DOC_FIELDS

_NESTED_TABLES = (
	{
		"parent_attr": "steps",
		"parenttype": "Automation Step",
		"parentfield": "webhook_headers",
		"doctype": "Automation Webhook Header",
		"fields": ("header_name", "header_value"),
		"password_fields": ("header_value",),
	},
	{
		"parent_attr": "steps",
		"parenttype": "Automation Step",
		"parentfield": "webhook_mappings",
		"doctype": "Automation Webhook Mapping",
		"fields": ("json_path", "variable_name", "fallback_value"),
		"password_fields": (),
	},
	{
		"parent_attr": "triggers",
		"parenttype": "Automation Trigger",
		"parentfield": "webhook_mappings",
		"doctype": "Automation Webhook Mapping",
		"fields": ("json_path", "variable_name", "fallback_value"),
		"password_fields": (),
	},
)


def _json(raw, default):
	if not raw:
		return default
	try:
		return json.loads(raw) if isinstance(raw, str) else raw
	except ValueError:
		return default


class MessagingAutomation(Document):
	def validate(self):
		"""Validate trigger configuration, graph structure, target permissions, and SMS accounts."""
		self._ensure_ids()
		self._validate_triggers()
		from msuite_automation.msuite_automation.api.automations import _reject_send_steps_for_status_triggers

		_reject_send_steps_for_status_triggers(self)
		self._validate_access_permissions()
		errors = validate_graph(self.triggers, self.steps, self.edges)
		if errors:
			frappe.throw("<br>".join(errors), title=_("Automation is not valid"))
		self._validate_fields_exist()
		# Unmapped template variables block every save (draft too), matching the builder's draft checklist.
		# Only drafts may skip it (pause / duplicate); an enabled automation always passes the check.
		errors = [] if (self.flags.get(SKIP_MAPPING_CHECK_FLAG) and self.disabled) else self._mapping_issues()
		if errors:
			frappe.throw("<br>".join(errors), title=_("Automation is not valid"))
		if not self.disabled:
			errors = validate_activation(self.triggers, self.steps, self.edges) + self._number_issues() + self._header_issues() + self._schedule_issues()
			if errors:
				frappe.throw("<br>".join(errors), title=_("Automation can't be activated"))
		for warning in validate_warnings(self.triggers, self.steps, self.edges):
			frappe.msgprint(warning, alert=True, indicator="orange")

	def _ensure_ids(self):
		for row, key in [*((t, "trigger_id") for t in self.triggers), *((s, "step_id") for s in self.steps), *((n, "note_id") for n in self.notes)]:
			if not row.get(key):
				row.set(key, frappe.generate_hash(length=8))

	def _validate_triggers(self):
		"""Validate trigger fields and provision Webhook trigger hook IDs and secrets."""
		self.flags.new_webhook_secrets = {}
		for t in self.triggers:
			label = t.label or t.trigger_id
			kind = t.trigger_type
			if kind == WEBHOOK_TRIGGER:
				self._prepare_webhook_trigger(t, label)
				continue
			if kind in (DOCUMENT_EVENT, FIELD_CHANGE, DATE_BASED) and not t.reference_doctype:
				frappe.throw(_("Trigger {0}: DocType is required").format(label))
			if kind == DOCUMENT_EVENT and not t.doc_event:
				frappe.throw(_("Trigger {0}: Event is required").format(label))
			if kind == FIELD_CHANGE:
				if not t.field:
					frappe.throw(_("Trigger {0}: field to watch is required").format(label))
				if t.from_value and t.to_value and t.from_value == t.to_value:
					frappe.throw(_("Trigger {0}: From and To cannot be the same").format(label))
			if kind == DATE_BASED:
				if not t.date_field:
					frappe.throw(_("Trigger {0}: Date field is required").format(label))
				offset = _to_int(t.offset_days)
				if offset is None or offset < OFFSET_DAYS_MIN or offset > OFFSET_DAYS_MAX:
					frappe.throw(_("Trigger {0}: offset days must be a whole number from {1} to {2}").format(label, OFFSET_DAYS_MIN, OFFSET_DAYS_MAX))
			if kind == SCHEDULE and not t.schedule_frequency:
				frappe.throw(_("Trigger {0}: Frequency is required").format(label))

	def _prepare_webhook_trigger(self, t, label: str) -> None:
		"""Force event DocType, check owner read permission, and generate hook ID / secret."""
		t.reference_doctype = WEBHOOK_EVENT_DOCTYPE
		if not t.webhook_auth:
			t.webhook_auth = WEBHOOK_AUTH_SIGNATURE
		if t.webhook_auth not in WEBHOOK_AUTH_MODES:
			frappe.throw(_("Trigger {0}: Webhook Auth must be one of {1}").format(label, ", ".join(WEBHOOK_AUTH_MODES)))

		owner = self.owner or frappe.session.user
		if not frappe.has_permission(WEBHOOK_EVENT_DOCTYPE, "read", user=owner):
			frappe.throw(
				_("Automation owner {0} does not have read permission for {1}").format(owner, WEBHOOK_EVENT_DOCTYPE),
				frappe.ValidationError,
			)

		if not str(t.get("webhook_hook_id") or "").strip():
			t.webhook_hook_id = self._generate_unique_hook_id(t.name)

		raw_secret = t.get("webhook_secret")
		is_masked = bool(raw_secret) and (str(raw_secret) == WEBHOOK_SECRET_MASK or set(str(raw_secret)) == {"*"})
		stored_secret = (
			get_decrypted_password("Automation Trigger", t.name, "webhook_secret", raise_exception=False)
			if t.name
			else None
		)
		if is_masked and stored_secret:
			t.webhook_secret = stored_secret
		elif not raw_secret or is_masked:
			new_secret = secrets.token_urlsafe(WEBHOOK_SECRET_BYTES)
			t.webhook_secret = new_secret
			self.flags.new_webhook_secrets[t.trigger_id] = new_secret

	@staticmethod
	def _generate_unique_hook_id(exclude_row_name: str | None = None) -> str:
		"""Generate a URL-safe random hook ID unique across Automation Trigger rows."""
		while True:
			candidate = secrets.token_urlsafe(WEBHOOK_HOOK_ID_BYTES)
			filters = {"webhook_hook_id": candidate}
			if exclude_row_name:
				filters["name"] = ("!=", exclude_row_name)
			if not frappe.db.exists("Automation Trigger", filters):
				return candidate

	def _validate_access_permissions(self):
		"""Ensure the active user can read every referenced DocType/record and configured or default SMS Account."""
		for t in self.triggers:
			ref_dt = getattr(t, "reference_doctype", None)
			if ref_dt:
				if not frappe.has_permission(ref_dt, "read"):
					frappe.throw(
						_("You do not have read permission for {0}").format(ref_dt),
						frappe.PermissionError,
					)
				ref_name = t.get("reference_name")
				if ref_name and not frappe.has_permission(ref_dt, "read", doc=ref_name):
					frappe.throw(
						_("You do not have read permission for {0}").format(ref_dt),
						frappe.PermissionError,
					)

		accounts = [self.sms_account] if getattr(self, "sms_account", None) else []
		accounts.extend(s.sms_account for s in (self.steps or []) if getattr(s, "sms_account", None))
		has_unnamed_sms_step = any(
			getattr(s, "step_type", None) == "Send SMS"
			and not getattr(s, "sms_account", None)
			and not getattr(self, "sms_account", None)
			for s in (self.steps or [])
		)
		from msuite_automation.msuite_automation.engine.channels import channel_app

		sms = channel_app("SMS") if (accounts or has_unnamed_sms_step) else None
		if (accounts or has_unnamed_sms_step) and not sms and frappe.db.exists("DocType", "SMS Account"):
			# The SMS channel is not registered but its accounts exist: do not skip the check, require plain read access.
			if not frappe.has_permission("SMS Account", "read", user=frappe.session.user):
				frappe.throw(_("You do not have permission to access this SMS Account."), frappe.PermissionError)
		elif sms:
			if has_unnamed_sms_step:
				default_account = sms.get_default_account()
				if default_account:
					accounts.append(default_account)

			for acc in dict.fromkeys(accounts):
				sms.authorize_account(acc, user=frappe.session.user)

	def _schedule_issues(self) -> list[str]:
		"""A Schedule trigger without a condition enqueues a run for EVERY
		document of its DocType on each tick (audit H7). Refuse the risky
		shapes before the automation can be activated."""
		issues = []
		for t in self.triggers:
			if t.trigger_type != SCHEDULE:
				continue
			label = t.label or t.trigger_id
			if t.schedule_frequency == "All":
				issues.append(_("Trigger {0}: frequency 'All' runs every few minutes — pick Hourly or slower").format(label))
			if t.condition:
				continue  # script mode decides its own recipients
			has_filter = any(f.trigger_id in ("", None, t.trigger_id) for f in (self.filters or []))
			if not has_filter:
				issues.append(_("Trigger {0}: add a filter or condition — otherwise every {1} record is messaged on each run").format(label, t.reference_doctype or _("matching")))
			if self.send_frequency == EVERY_TIME:
				issues.append(_("Trigger {0}: use 'Once per day' or 'Once per document' — 'Every time' re-sends to the same records on each run").format(label))
		return issues

	@staticmethod
	def _resolve_doctype_field(fieldname, doctype):
		"""Resolve fieldname and DocType using the virtual field resolver table.

		Args:
			fieldname: Name of the field, possibly prefixed or virtual.
			doctype: Name of the DocType.

		Returns:
			tuple[str, str]: Resolved (fieldname, doctype).

		Raises:
			None.

		Side Effects:
			None.
		"""
		if not fieldname or not doctype:
			return fieldname, doctype
		resolver_entry = get_virtual_field_resolver(doctype, fieldname)
		if resolver_entry:
			if resolver_entry.get("target"):
				target_dt, target_field = resolver_entry["target"]
				return target_field, target_dt
			if resolver_entry.get("prefix") and resolver_entry.get("target_doctype"):
				prefix = resolver_entry["prefix"]
				if fieldname.startswith(prefix):
					return fieldname[len(prefix):], resolver_entry["target_doctype"]
		return fieldname, doctype

	@classmethod
	def _check(cls, fieldname, doctype, what):
		"""Validate that a field exists on the target DocType.

		Args:
			fieldname: Name of the field to check.
			doctype: Target DocType name.
			what: Human-readable context descriptor for error messages.

		Raises:
			frappe.ValidationError: If the field does not exist.

		Side Effects:
			None.
		"""
		if not fieldname or not doctype:
			return
		if isinstance(fieldname, str) and fieldname.startswith(VAR_PREFIX):
			return
		fieldname, doctype = cls._resolve_doctype_field(fieldname, doctype)
		if fieldname not in STANDARD_DOC_FIELDS and not frappe.get_meta(doctype).has_field(fieldname):
			frappe.throw(_("{0}: field {1} does not exist on {2}").format(what, fieldname, doctype))

	def _validate_notify_step(self, st, graph, check, what):
		"""Validate Send Notification step channels, recipient mode, title, category, and priority.

		Args:
			st: Automation Step child row.
			graph: Compiled automation Graph for reaching-DocType resolution.
			check: Field-existence validator callable ``(fieldname, doctype, what)``.
			what: Human-readable step label (``Step <step_id>``).

		Returns:
			None.

		Raises:
			frappe.ValidationError: If any channel, recipient configuration, field,
				title, category, or priority check fails.

		Side Effects:
			None.
		"""
		if (
			not frappe.utils.cint(st.notify_push)
			and not frappe.utils.cint(st.notify_in_app)
			and not frappe.utils.cint(st.notify_email)
		):
			frappe.throw(_("{0}: {1}").format(what, NOTIFY_ERROR_NO_CHANNEL))
		mode = st.notify_mode
		if mode not in NOTIFY_MODES:
			frappe.throw(_("{0}: recipient mode must be one of {1}").format(what, ", ".join(NOTIFY_MODES)))
		if mode == NOTIFY_MODE_ROLE and not str(st.notify_role or "").strip():
			frappe.throw(_("{0}: role is required when recipient mode is {1}").format(what, NOTIFY_MODE_ROLE))
		if mode == NOTIFY_MODE_SPECIFIC_USERS:
			parsed = parse_notify_users(st.notify_users)
			if not any(str(u or "").strip() for u in parsed):
				frappe.throw(_("{0}: select at least one user in {1} mode").format(what, NOTIFY_MODE_SPECIFIC_USERS))
		if mode == NOTIFY_MODE_FIELD:
			field_name = str(st.notify_field or "").strip()
			if not field_name:
				frappe.throw(_("{0}: recipient field is required when recipient mode is {1}").format(what, NOTIFY_MODE_FIELD))
			for dt in graph.reaching_doctypes(st.step_id):
				check(field_name, dt, what)
		if not str(st.notify_title or "").strip():
			frappe.throw(_("{0}: {1}").format(what, NOTIFY_ERROR_EMPTY_TITLE))
		if st.notify_category not in NOTIFY_CATEGORIES:
			frappe.throw(_("{0}: category must be one of {1}").format(what, ", ".join(NOTIFY_CATEGORIES)))
		if st.notify_priority not in NOTIFY_PRIORITIES:
			frappe.throw(_("{0}: priority must be one of {1}").format(what, ", ".join(NOTIFY_PRIORITIES)))

	def _validate_webhook_step(self, st, graph, check, what):
		"""Validate Send Webhook step method, URL, query/body JSON, headers, and timeout.

		Args:
			st: Automation Step child row.
			graph: Compiled automation Graph (unused, kept for signature parity).
			check: Field-existence validator callable (unused, kept for signature parity).
			what: Human-readable step label (``Step <step_id>``).

		Returns:
			None.

		Raises:
			frappe.ValidationError: If method, URL, query, body, headers, or timeout is invalid.

		Side Effects:
			None.
		"""
		method = str(st.webhook_method or "").strip().upper()
		if method not in WEBHOOK_ALLOWED_METHODS:
			frappe.throw(_("{0}: HTTP method must be one of {1}").format(what, ", ".join(WEBHOOK_ALLOWED_METHODS)))

		url = str(st.webhook_url or "").strip()
		if not url:
			frappe.throw(_("{0}: webhook URL cannot be empty").format(what))
		if "{{" not in url and "{%" not in url:
			parsed = urlparse(url)
			if parsed.scheme.lower() != "https" or not parsed.netloc or not parsed.hostname:
				frappe.throw(_("{0}: webhook URL must use https:// with a valid host").format(what))

		query_raw = str(st.webhook_query or "").strip()
		if query_raw:
			try:
				query_obj = json.loads(query_raw)
			except ValueError:
				query_obj = None
			if not isinstance(query_obj, dict):
				frappe.throw(_("{0}: query params must be a valid JSON object").format(what))

		body_mode = str(st.webhook_body_mode or "Record snapshot").strip()
		if method == "GET" and body_mode != "None":
			frappe.throw(_("{0}: GET requests must use body mode None").format(what))

		if body_mode == "Custom JSON":
			body_raw = str(st.webhook_body or "").strip()
			if not body_raw:
				frappe.throw(_("{0}: body is required when body mode is Custom JSON").format(what))
			try:
				body_obj = json.loads(body_raw)
			except ValueError:
				body_obj = None
			if not isinstance(body_obj, dict):
				frappe.throw(_("{0}: body must be a valid JSON object").format(what))

		headers = st.get("webhook_headers") or []
		if len(headers) > WEBHOOK_MAX_HEADERS:
			frappe.throw(_("{0}: at most {1} headers are allowed").format(what, WEBHOOK_MAX_HEADERS))
		seen_headers = set()
		for hdr in headers:
			hname = str(hdr.get("header_name") or "").strip()
			if not hname or not re.fullmatch(WEBHOOK_HEADER_NAME_RE, hname):
				frappe.throw(_("{0}: invalid header name {1}").format(what, hname or _("(blank)")))
			lower = hname.lower()
			if lower in WEBHOOK_HEADER_DENYLIST or lower.startswith(WEBHOOK_HEADER_DENY_PREFIX):
				frappe.throw(_("{0}: header {1} is not allowed").format(what, hname))
			if lower in seen_headers:
				frappe.throw(_("{0}: duplicate header {1}").format(what, hname))
			seen_headers.add(lower)

		raw_timeout = st.get("webhook_timeout")
		if raw_timeout is not None and raw_timeout != "":
			timeout = _to_int(raw_timeout)
			if timeout is None or (timeout != 0 and (timeout < WEBHOOK_TIMEOUT_MIN_SECONDS or timeout > WEBHOOK_TIMEOUT_MAX_SECONDS)):
				frappe.throw(
					_("{0}: timeout must be between {1} and {2} seconds").format(
						what, WEBHOOK_TIMEOUT_MIN_SECONDS, WEBHOOK_TIMEOUT_MAX_SECONDS
					)
				)

	def _validate_fields_exist(self):
		check = self._check
		trigger_by_id = {t.trigger_id: t for t in self.triggers if t.trigger_id}
		for t in self.triggers:
			if t.trigger_type == WEBHOOK_TRIGGER:
				continue
			check(t.field, t.reference_doctype, _("Trigger {0}").format(t.label or t.trigger_id))
			check(t.date_field, t.reference_doctype, _("Trigger {0}").format(t.label or t.trigger_id))
		for f in self.filters:
			if f.trigger_id:
				t = trigger_by_id.get(f.trigger_id)
				if not t:
					frappe.throw(_("Filter references unknown trigger {0}").format(f.trigger_id))
				check(f.field, t.reference_doctype, _("Trigger {0} filter").format(t.label or t.trigger_id))
			else:
				for t in self.triggers:
					check(f.field, t.reference_doctype, _("Trigger {0} filter").format(t.label or t.trigger_id))
		for r in self.recipients:
			check(r.phone_field, r.reference_doctype, _("Default recipient"))
			check(r.email_field, r.reference_doctype, _("Default recipient"))
		graph = Graph(self.triggers, self.steps, self.edges)
		for st in self.steps:
			what = _("Step {0}").format(st.step_id)
			if st.step_type == SEND_NOTIFICATION:
				self._validate_notify_step(st, graph, check, what)
			if st.step_type == SEND_WEBHOOK:
				self._validate_webhook_step(st, graph, check, what)
			if st.step_type == UPDATE_FIELD:
				if st.update_field in PROTECTED_UPDATE_FIELDS:
					frappe.throw(_("Step {0}: field {1} cannot be updated").format(st.step_id, st.update_field))
				for dt in graph.reaching_doctypes(st.step_id):
					fld_name, target_dt = self._resolve_doctype_field(st.update_field, dt)
					if fld_name and fld_name not in STANDARD_DOC_FIELDS and frappe.get_meta(target_dt).has_field(fld_name):
						df = frappe.get_meta(target_dt).get_field(fld_name)
						if df and df.reqd:
							val = st.update_value
							if val is None or str(val).strip() == "":
								frappe.throw(_("Step {0}: {1} is required and cannot be blank").format(st.step_id, df.label or fld_name))
			rules = _json(st.condition_rules, []) if st.step_type == IF_ELSE else []
			for rule in rules if isinstance(rules, list) else []:
				if not isinstance(rule, dict):
					frappe.throw(_("Step {0}: condition rule must be a dict").format(st.step_id))
			send_to = _json(st.send_to, {})
			send_to = send_to if isinstance(send_to, dict) else {}
			for dt in graph.reaching_doctypes(st.step_id):
				check(st.update_field, dt, what)
				check(st.switch_field if st.step_type == SWITCH else None, dt, what)
				for rule in rules if isinstance(rules, list) else []:
					check(rule.get("field"), dt, what)
				send_to_field = send_to.get(dt)
				check(send_to_field, dt, what)
				if send_to_field:
					fld_name, target_dt = self._resolve_doctype_field(send_to_field, dt)
					if fld_name and fld_name not in STANDARD_DOC_FIELDS and frappe.get_meta(target_dt).has_field(fld_name):
						df = frappe.get_meta(target_dt).get_field(fld_name)
						opts = (df.options or "").strip().lower()
						if st.step_type in (SEND_WHATSAPP, SEND_SMS, ADD_TO_LIST):
							is_phone = df.fieldtype == "Phone" or (df.fieldtype in ("Data", "Small Text") and opts == "phone")
							if not is_phone:
								frappe.throw(_("Step {0}: {1} on {2} is not a valid phone field").format(st.step_id, send_to_field, dt))
						elif st.step_type == SEND_EMAIL:
							is_email = df.fieldtype == "Email" or (df.fieldtype in ("Data", "Small Text") and opts == "email")
							if not is_email:
								frappe.throw(_("Step {0}: {1} on {2} is not a valid email field").format(st.step_id, send_to_field, dt))
		for m in self.variable_mappings:
			what = _("Step {0} variable").format(m.step_id)
			if m.reference_doctype:
				check(m.source_field, m.reference_doctype, what)
			else:
				for dt in graph.reaching_doctypes(m.step_id):
					check(m.source_field, dt, what)
		self._validate_webhook_mappings()
		self._validate_var_references()

	def _validate_webhook_mappings(self):
		"""Validate webhook_mappings on all triggers and steps for name format, uniqueness, and path syntax."""
		seen_names: set[str] = set()
		sources = [
			*((_("Trigger {0}").format(t.label or t.trigger_id), t.get("webhook_mappings") or []) for t in (self.triggers or [])),
			*((_("Step {0}").format(s.step_id), s.get("webhook_mappings") or []) for s in (self.steps or [])),
		]
		for what, rows in sources:
			for row in rows:
				vname = str(row.get("variable_name") or "").strip()
				if not is_valid_var_name(vname):
					frappe.throw(
						_("{0}: variable name {1} must match ^[A-Za-z_][A-Za-z0-9_]{{0,63}}$").format(
							what, vname or _("(blank)")
						)
					)
				if vname in seen_names:
					frappe.throw(_("{0}: duplicate variable name {1}").format(what, vname))
				seen_names.add(vname)
				jpath = str(row.get("json_path") or "").strip()
				if not is_valid_json_path(jpath):
					frappe.throw(_("{0}: invalid JSON path {1}").format(what, jpath or _("(blank)")))

	def _validate_var_references(self):
		"""Reject $var.<name> in If/Else rules or Switch fields unless an upstream trigger/step sets it."""
		for st in self.steps or []:
			what = _("Step {0}").format(st.step_id)
			avail = None
			refs: list[str] = []
			if st.step_type == IF_ELSE:
				rules = _json(st.condition_rules, [])
				for rule in rules if isinstance(rules, list) else []:
					if isinstance(rule, dict):
						var_name = parse_var_ref(rule.get("field"))
						if var_name is not None:
							refs.append(var_name)
			elif st.step_type == SWITCH:
				var_name = parse_var_ref(st.switch_field)
				if var_name is not None:
					refs.append(var_name)
			if not refs:
				continue
			if avail is None:
				avail = set(available_variables(self.triggers, self.steps, self.edges, st.step_id))
			for var_name in refs:
				if not is_valid_var_name(var_name):
					frappe.throw(_("{0}: invalid variable reference $var.{1}").format(what, var_name))
				if var_name not in avail:
					frappe.throw(
						_("{0}: variable $var.{1} is used before any upstream webhook trigger or step sets it").format(
							what, var_name
						)
					)

	def _mapping_issues(self) -> list[str]:
		graph = Graph(self.triggers, self.steps, self.edges)
		issues = []
		for st in self.steps:
			if st.step_type != SEND_WHATSAPP or not st.template or st.delivery_mode == "Bulk campaign":
				continue
			tpl = frappe.db.get_value("WhatsApp Templates", st.template, ["template"], as_dict=True) or {}
			keys = list(dict.fromkeys(re.findall(r"\{\{(\w+)\}\}", tpl.get("template") or "")))
			for dt in sorted(graph.reaching_doctypes(st.step_id)):
				have = {
					m.variable_key
					for m in self.variable_mappings
					if m.step_id == st.step_id
					and m.reference_doctype in ("", None, dt)
					and (m.source_field or m.static_fallback)
				}
				issues += [_("WhatsApp step {0}: map {{{{{1}}}}} for {2}").format(st.step_id, k, dt) for k in keys if k not in have]
		return issues

	def _number_issues(self) -> list[str]:
		issues = []
		for st in self.steps:
			if st.step_type != SEND_WHATSAPP or not st.whatsapp_phone or st.delivery_mode == "Bulk campaign":
				continue
			acc = st.whatsapp_account or self.whatsapp_account
			if not acc or not frappe.db.exists("WhatsApp Phone Number", {"parenttype": "WhatsApp Account", "parent": acc, "phone_number_id": st.whatsapp_phone}):
				issues.append(_("WhatsApp step {0}: sending number {1} is not on account {2}").format(st.step_id, st.whatsapp_phone, acc or _("(none chosen)")))
		return issues

	def _header_issues(self) -> list[str]:
		issues = []
		for st in self.steps:
			if st.step_type != SEND_WHATSAPP or not st.template or (st.header_source or "None") != "None":
				continue
			tpl = frappe.db.get_value("WhatsApp Templates", st.template, ["header_type", "media_sample"], as_dict=True) or {}
			if tpl.get("header_type") in ("DOCUMENT", "IMAGE") and not tpl.get("media_sample"):
				issues.append(_("WhatsApp step {0}: template {1} needs a header document but has none on file — re-sync it under WhatsApp → Templates").format(st.step_id, st.template))
		return issues

	def _clear(self):
		from msuite_automation.msuite_automation.engine.triggers import clear_cache

		clear_cache()

	def load_children_from_db(self):
		"""Load child tables and nested webhook headers/mappings for each trigger and step.

		Args:
			None.

		Returns:
			None.

		Raises:
			None.

		Side Effects:
			Reads nested child records from the database onto each trigger/step's
			configured nested table attribute.
		"""
		super().load_children_from_db()
		for spec in _NESTED_TABLES:
			parent_rows = getattr(self, spec["parent_attr"], None) or []
			parent_names = [r.name for r in parent_rows if r.name]
			by_parent: dict[str, list] = {name: [] for name in parent_names}
			if parent_names:
				rows = frappe.get_all(
					spec["doctype"],
					filters={
						"parent": ("in", parent_names),
						"parenttype": spec["parenttype"],
						"parentfield": spec["parentfield"],
					},
					fields=["name", "parent"],
					order_by="idx asc",
				)
				for row in rows:
					by_parent.setdefault(row.parent, []).append(
						frappe.get_doc(spec["doctype"], row.name)
					)
			for parent_row in parent_rows:
				setattr(parent_row, spec["parentfield"], by_parent.get(parent_row.name, []))

	def before_save(self):
		"""Capture existing step and trigger row names before Frappe replaces child rows.

		Args:
			None.

		Returns:
			None.

		Raises:
			None.

		Side Effects:
			Stores existing parent row names on ``self.flags._prev_nested_parents``.
		"""
		if self.is_new():
			self.flags._prev_nested_parents = {}
			return
		prev: dict[str, set[str]] = {}
		for parenttype in {spec["parenttype"] for spec in _NESTED_TABLES}:
			prev[parenttype] = set(
				frappe.get_all(
					parenttype,
					filters={"parent": self.name, "parenttype": self.doctype},
					pluck="name",
				)
			)
		self.flags._prev_nested_parents = prev

	def _sync_nested_tables(self):
		"""Persist nested child tables (webhook headers and mappings) for triggers and steps.

		Args:
			None.

		Returns:
			None.

		Raises:
			None.

		Side Effects:
			Replaces nested child rows in the database (and ``__Auth`` for password fields)
			for every parent row in ``_NESTED_TABLES``.
		"""
		for spec in _NESTED_TABLES:
			pw_fields = set(spec["password_fields"])
			for parent_row in getattr(self, spec["parent_attr"], None) or []:
				if not parent_row.name:
					continue
				incoming = parent_row.get(spec["parentfield"]) or []
				resolved = []
				for item in incoming:
					row_data = {}
					for fname in spec["fields"]:
						if fname in pw_fields and hasattr(item, "get_password"):
							val = item.get_password(fname, raise_exception=False)
							row_data[fname] = val or ""
						else:
							val = item.get(fname)
							row_data[fname] = "" if val is None else val
					resolved.append(row_data)
				old_names = frappe.get_all(
					spec["doctype"],
					filters={
						"parent": parent_row.name,
						"parenttype": spec["parenttype"],
						"parentfield": spec["parentfield"],
					},
					pluck="name",
				)
				for old_name in old_names:
					frappe.delete_doc(spec["doctype"], old_name, ignore_permissions=True, force=True)
				if old_names and pw_fields:
					frappe.db.delete("__Auth", {"doctype": spec["doctype"], "name": ("in", old_names)})
				saved_rows = []
				for idx, row_data in enumerate(resolved, start=1):
					cdoc = frappe.get_doc(
						{
							"doctype": spec["doctype"],
							"parent": parent_row.name,
							"parenttype": spec["parenttype"],
							"parentfield": spec["parentfield"],
							"idx": idx,
							**row_data,
						}
					)
					cdoc.insert(ignore_permissions=True)
					saved_rows.append(cdoc)
				setattr(parent_row, spec["parentfield"], saved_rows)

			# Remove nested rows belonging to step/trigger rows replaced or deleted during this save.
			prev_names = (self.flags.get("_prev_nested_parents") or {}).get(spec["parenttype"], set())
			current_names = {r.name for r in (getattr(self, spec["parent_attr"], None) or []) if r.name}
			removed_names = list(prev_names - current_names)
			if removed_names:
				stale_rows = frappe.get_all(
					spec["doctype"],
					filters={
						"parent": ("in", removed_names),
						"parenttype": spec["parenttype"],
						"parentfield": spec["parentfield"],
					},
					pluck="name",
				)
				for stale_name in stale_rows:
					frappe.delete_doc(spec["doctype"], stale_name, ignore_permissions=True, force=True)
				if stale_rows and pw_fields:
					frappe.db.delete("__Auth", {"doctype": spec["doctype"], "name": ("in", stale_rows)})

	def _delete_nested_tables(self):
		"""Delete nested child rows (webhook headers and mappings) when the automation is trashed.

		Args:
			None.

		Returns:
			None.

		Raises:
			None.

		Side Effects:
			Deletes nested child records and any associated ``__Auth`` entries.
		"""
		for spec in _NESTED_TABLES:
			parent_names = [r.name for r in (getattr(self, spec["parent_attr"], None) or []) if r.name]
			if not parent_names:
				continue
			old_names = frappe.get_all(
				spec["doctype"],
				filters={
					"parent": ("in", parent_names),
					"parenttype": spec["parenttype"],
					"parentfield": spec["parentfield"],
				},
				pluck="name",
			)
			for old_name in old_names:
				frappe.delete_doc(spec["doctype"], old_name, ignore_permissions=True, force=True)
			if old_names and spec["password_fields"]:
				frappe.db.delete("__Auth", {"doctype": spec["doctype"], "name": ("in", old_names)})

	def on_update(self):
		self._sync_nested_tables()
		self._clear()

	def on_trash(self):
		self._delete_nested_tables()
		self._clear()

	def after_rename(self, old_name, new_name, merge=False):
		self._clear()
