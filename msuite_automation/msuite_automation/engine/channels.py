"""Channel senders for automation steps. Bodies moved from the legacy
notification_service / lead_status_automation with parameters re-pointed at
(automation, step, doc) — message building is unchanged."""

from __future__ import annotations

import datetime
import json
import re

import frappe
from frappe.desk.form.utils import get_pdf_link
from frappe.model.document import Document
from frappe.utils import cint, today

from msuite_core.utils.phone import format_number
from msuite_inbox.inbox.services.outbound import send_to_phone
from msuite_automation.msuite_automation.constants import (
	DEDUPE_LOCK_TTL_SECONDS,
	ONCE_PER_DAY,
	ONCE_PER_DOCUMENT,
)
from msuite_automation.msuite_automation.engine.filters import (
	ALIASES,
	_get,
	field_value,
	get_deal_primary_contact_mobile,
	get_linked_sales_order,
	resolve_virtual_phone,
)
from msuite_core.constants import LOGGER_NAME
from msuite_core.utils.phone import clean_mobile

PHONE_FALLBACK = ("contact_mobile", "mobile_no", "whatsapp_no", "cell_number", "contact_phone", "phone")
EMAIL_FALLBACK = ("email_id", "email", "contact_email")
BROADCAST_ENABLED_FLAG = "msuite_broadcast_enabled"


def channel_app(channel: str):
	"""The module a channel's app registers for automation sends, or None if it is not on this site."""
	paths = frappe.get_hooks("msuite_automation_steps", default={}).get(channel)
	return frappe.get_module(paths[-1]) if paths else None


def _require_channel_app(channel: str):
	module = channel_app(channel)
	if not module:
		raise RuntimeError(f"The {channel} app is not installed on this site")
	return module


def claim_for_account(account: str | None, recipient: str) -> bool:
	return _require_channel_app("WhatsApp").claim_send_slot(account, recipient)


def whatsapp_opted_out(phone: str) -> bool:
	"""The WhatsApp opt-out registry. A site without the app has nothing to send, so nothing to block."""
	module = channel_app("WhatsApp")
	return module.is_opted_out(phone) if module else False


def _sms_opted_out(phone: str) -> bool | None:
	"""Ask the SMS app's channel (registered in ``msuite_automation_steps``) for its canonical opt-out answer.

	Args:
		phone: Raw or formatted phone number string.

	Returns:
		bool | None: The SMS app's answer, or ``None`` when no SMS app is on the site so the caller
		can fall back to local store checks.

	Raises:
		None.

	Side effects:
		DB reads inside the SMS app.
	"""
	sms = channel_app("SMS")
	return None if sms is None else bool(sms.is_opted_out(phone))


def whatsapp_has_consent(phone: str) -> bool:
	"""The WhatsApp recorded opt-in registry. A site without the app has nothing to send, so nothing to block."""
	module = channel_app("WhatsApp")
	return module.has_marketing_consent(phone) if module else True


class RecipientOptedOut(Exception):
	"""Raised by send_* when the recipient unsubscribed from this channel."""


class RecipientNoConsent(Exception):
	"""Raised by send_whatsapp when a MARKETING template has no recorded opt-in for the recipient."""


class SendFailed(RuntimeError):
	"""A send the channel rejected. `channel_message` is the Failed Channel Message the channel recorded, if any."""

	def __init__(self, message: str, channel_message: str | None = None):
		super().__init__(message)
		self.channel_message = channel_message


class SendRetry(SendFailed):
	"""A send that failed in a way that is safe to repeat later (never accepted by Meta)."""

	def __init__(self, kind: str, message: str, channel_message: str | None = None):
		super().__init__(message, channel_message)
		self.kind = kind


_OPT_OUT_FIELD = {"WhatsApp": "unsubscribed_whatsapp", "SMS": "unsubscribed_sms"}


def is_opted_out(channel: str, address) -> bool:
	"""Check whether ``address`` has opted out of ``channel``.

	For ``SMS``, delegates to the SMS app's channel when one is registered and falls
	back to local store checks when none is. Email and WhatsApp use their existing channel registries and stores.

	Args:
		channel: Channel name (``"Email"``, ``"WhatsApp"``, or ``"SMS"``).
		address: Email address, phone number, or WhatsApp BSUID.

	Returns:
		bool: ``True`` if the recipient is opted out or suppressed on ``channel``,
		``False`` otherwise.

	Raises:
		KeyError: If ``channel`` is not a supported opt-out channel.

	Side effects:
		Database reads (for ``SMS``, inside the SMS app when it is installed).
	"""
	if not address:
		return False
	if channel == "Email":
		email_app = channel_app("Email")
		email = str(address).strip().lower()
		# A reply or unsubscribe from an address outside every Audience only flags the Contact.
		return (
			(email_app.is_suppressed(email) if email_app else False)
			or (frappe.db.exists("DocType", "Email Recipient") and bool(frappe.db.exists("Email Recipient", {"email_address": email, "unsubscribed": 1})))
			or (frappe.db.exists("DocType", "Recipient Contact") and bool(frappe.db.exists("Recipient Contact", {"email_normalized": email, "unsubscribed_email": 1})))
			or any(
				frappe.db.exists("Contact", {col: email, flag: 1})
				for col in ("email_normalized", "email_id")
				for flag in ("unsubscribed_email", "unsubscribed")
			)
		)
	if channel == "WhatsApp":
		from msuite_core.utils.phone import is_bsuid
		clean = str(address).strip()
		if is_bsuid(clean):
			import json
			handle = frappe.db.get_value(
				"Channel Handle",
				{"channel_type": "WhatsApp", "bsuid": clean},
				["name", "metadata"],
				as_dict=True,
			) or frappe.db.get_value(
				"Channel Handle",
				{"channel_type": "WhatsApp", "platform_handle": clean},
				["name", "metadata"],
				as_dict=True,
			)
			if handle and handle.metadata:
				meta = json.loads(handle.metadata) if isinstance(handle.metadata, str) else dict(handle.metadata or {})
				return bool(meta.get("opted_out"))
			return False
	if channel == "SMS":
		sms_opted_out = _sms_opted_out(str(address))
		if sms_opted_out is not None:
			return sms_opted_out

	digits = re.sub(r"\D", "", str(address))
	if not digits:
		return False
	variants = [f"+{digits}", digits]
	flag = _OPT_OUT_FIELD[channel]
	# STOP from a number outside every Audience only flags the Contact, so check both stores.
	return bool(
		(
			frappe.db.exists("DocType", "Audience Member")
			and frappe.db.exists("Audience Member", {"phone_e164": ["in", variants], flag: 1})
		)
		or (
			frappe.db.exists("DocType", "Recipient Contact")
			and frappe.db.exists("Recipient Contact", {"phone_e164": ["in", variants], flag: 1})
		)
	) or any(
		frappe.db.exists("Contact", {col: v, flag: 1})
		for col in ("phone_e164", "mobile_no")
		for v in variants
	)


def _first(doc, fields):
	for f in fields:
		v = field_value(doc, f) if f else None
		if v is not None and str(v).strip():
			return str(v).strip()
	return None


def _doc_data(doc) -> dict:
	if not doc:
		return {}
	if callable(getattr(doc, "as_dict", None)):
		return doc.as_dict()
	return dict(doc) if hasattr(doc, "items") or isinstance(doc, dict) else {}


def _formatted_doc_value(doc, fname: str):
	if not fname:
		return None
	target, f = (get_linked_sales_order(doc), fname[len("sales_order."):]) if fname.startswith("sales_order.") else (doc, fname)
	if target and isinstance(target, Document) and hasattr(target, "meta") and target.meta.has_field(f):
		val = target.get_formatted(f)
		if (val is None or str(val).strip() == "") and f in ALIASES and target.meta.has_field(ALIASES[f]):
			val = target.get_formatted(ALIASES[f])
		return val
	return field_value(doc, fname) if target or not fname.startswith("sales_order.") else None


def _render_context(doc, doc_data: dict, vars: dict | None = None) -> dict:
	ctx = {"doc": doc, "vars": dict(vars or {})}
	if doc_data.get("doctype") == "Delivery Note":
		ctx["sales_order"] = get_linked_sales_order(doc)
	return ctx


def _lead_display_name(doc, fallback_to_name: bool = False) -> str:
	name = _get(doc, "lead_name")
	if not name:
		first = _get(doc, "first_name", "")
		last = _get(doc, "last_name", "")
		name = f"{first} {last}".strip()
	if not name and fallback_to_name:
		name = _get(doc, "name", "")
	return name or ""


def _lead_recipient_data(doc) -> dict:
	return {
		"lead_id": _get(doc, "name", ""),
		"email": _get(doc, "email", "") or "",
		"organization": _get(doc, "organization", "") or "",
	}


def resolve_phone(automation, doc):
	"""Resolve recipient phone number from automation settings, document fields, or fallbacks.

	Args:
		automation: Messaging Automation configuration (or effective settings dict).
		doc: Trigger document or payload dictionary.

	Returns:
		str | None: Cleaned and formatted phone number string without spaces, or None.

	Raises:
		None.

	Side Effects:
		May query database via virtual field resolvers or Contact records when applicable.
	"""
	raw = _first(doc, [_get(automation, "phone_field"), *PHONE_FALLBACK])
	if not raw:
		raw = resolve_virtual_phone(doc)
	if not raw:
		return None
	cleaned, error = clean_mobile(raw)
	return format_number(cleaned if cleaned and not error else raw).replace(" ", "")


def resolve_email(automation, doc):
	return _first(doc, [_get(automation, "email_field"), *EMAIL_FALLBACK])


def _template(name):
	return frappe.get_doc("WhatsApp Templates", name)


def _mappings_for(automation, step_id):
	return [m for m in (_get(automation, "variable_mappings") or []) if _get(m, "step_id") == step_id]


def already_sent(template, doctype, name, frequency, ignore_failed: bool = False) -> bool:
	if frequency not in (ONCE_PER_DAY, ONCE_PER_DOCUMENT) or not template:
		return False
	flt = {
		"reference_doctype": doctype,
		"reference_name": str(name) if name is not None else name,
		"template_name": template,
		"direction": "Outbound",
	}
	if frequency == ONCE_PER_DAY:
		flt["creation"] = (">=", today() + " 00:00:00")
	if frequency == ONCE_PER_DOCUMENT or ignore_failed:
		flt["status"] = ("in", ("queued", "sent", "delivered", "read"))
	return bool(frappe.db.exists("Channel Message", flt))


class LockUnavailable(RuntimeError):
	"""Redis could not be reached, so it is unknown whether the lock is free."""


def acquire_lock(key: str, ttl: int = DEDUPE_LOCK_TTL_SECONDS, expires_in_sec: int | None = None) -> bool:
	"""Atomic acquire BEFORE sending. True: acquired (send may proceed). False: already held.
	Raises LockUnavailable when Redis fails: the caller must not assume the lock is free.
	"""
	cache = frappe.cache()
	try:
		return bool(cache.set(cache.make_key(key), "1", nx=True, ex=expires_in_sec or ttl))
	except Exception as e:
		raise LockUnavailable(str(e)) from e


def release_lock(key: str) -> None:
	"""Release the lock when a send fails so the retry is not swallowed as a duplicate."""
	cache = frappe.cache()
	try:
		cache.delete(cache.make_key(key))
	except Exception as e:
		frappe.logger(LOGGER_NAME).warning(f"release_lock failed for {key}; a retry may be skipped as duplicate until the lock expires: {e}")


def build_whatsapp(automation, step, doc, phone=None) -> dict | None:
	phone_number = phone or resolve_phone(automation, doc)
	doc_data = _doc_data(doc)

	if not phone_number or str(phone_number).strip() == "":
		return None

	template_name = _get(step, "template")
	if not template_name:
		raise ValueError("WhatsApp template is required")

	template = _template(template_name)
	if not template:
		raise ValueError(f"WhatsApp template '{template_name}' not found")

	data = {
		"messaging_product": "whatsapp",
		"to": format_number(phone_number),
		"type": "template",
		"template": {
			"name": template_name,
			"language": {"code": getattr(template, "language_code", None) or "en"},
			"components": [],
		},
	}

	is_named = getattr(template, "parameter_format", None) == "NAMED"
	var_names = re.findall(r"\{\{(\w+)\}\}", getattr(template, "template", "") or "") if is_named else []
	step_id = _get(step, "step_id")
	mappings = _mappings_for(automation, step_id)

	if mappings:
		parameters = []
		for idx, m in enumerate(mappings):
			pname = var_names[idx] if is_named and idx < len(var_names) else ""
			vkey = _get(m, "variable_key")
			param_name = vkey if is_named and vkey and not str(vkey).isdigit() else pname
			fname = _get(m, "source_field", "")
			fallback = _get(m, "static_fallback", "")

			value = _formatted_doc_value(doc, fname)
			if value is None or str(value).strip() == "":
				value = fallback or (param_name.replace("_", " ").title() if param_name else "-")

			if isinstance(value, (datetime.date, datetime.datetime)):
				value = str(value)

			param_entry = {"type": "text", "text": str(value)}
			if is_named and param_name:
				param_entry["parameter_name"] = param_name
			parameters.append(param_entry)

		data["template"]["components"].append({"type": "body", "parameters": parameters})

	url = filename = None
	header_source = _get(step, "header_source")
	if header_source == "Document Print":
		key = doc.get_document_share_key() if callable(getattr(doc, "get_document_share_key", None)) else ""
		meta = frappe.get_meta(doc_data.get("doctype")) if doc_data.get("doctype") else None
		print_format = (
			_get(step, "print_format")
			or getattr(meta, "default_print_format", None)
			or "Standard"
		)
		link = get_pdf_link(doc_data.get("doctype"), doc_data.get("name"), print_format=print_format)
		filename = f"{doc_data.get('name')}.pdf"
		url = f"{frappe.utils.get_url()}{link}&key={key}"

	elif header_source in ("File", "Field"):
		file_url = _get(step, "header_file") if header_source == "File" else doc_data.get(_get(step, "header_field"))
		if file_url and isinstance(file_url, str):
			if header_source == "Field" and not file_url.startswith("http"):
				key = doc.get_document_share_key() if callable(getattr(doc, "get_document_share_key", None)) else ""
				file_url = f"{frappe.utils.get_url()}{file_url}&key={key}"
			url = file_url if file_url.startswith("http") else f"{frappe.utils.get_url()}{file_url}"
			filename = file_url.split("/")[-1].split("?")[0] or "document.pdf"

	tpl_header_type = getattr(template, "header_type", None)
	if tpl_header_type in ("DOCUMENT", "IMAGE"):
		if not url and getattr(template, "media_sample", None):
			sample_path = template.media_sample
			url = sample_path if sample_path.startswith("http") else f"{frappe.utils.get_url()}{sample_path}"
			if tpl_header_type == "DOCUMENT":
				filename = filename or f"{getattr(template, 'template_name', None) or getattr(template, 'name', 'document')}.pdf"

		if url:
			param = {"type": "document", "document": {"link": url, "filename": filename or "document.pdf"}} if tpl_header_type == "DOCUMENT" else {"type": "image", "image": {"link": url}}
			data["template"]["components"].append({"type": "header", "parameters": [param]})

	buttons = getattr(template, "buttons", None) or []
	if buttons:
		btn_flds = _get(step, "button_fields")
		button_fields = [f.strip() for f in btn_flds.split(",") if f.strip()] if isinstance(btn_flds, str) else list(btn_flds or [])
		for idx, btn in enumerate(buttons):
			if not button_fields:
				break
			btype = getattr(btn, "button_type", None) or (btn.get("button_type") if isinstance(btn, dict) else None)
			utype = getattr(btn, "url_type", None) or (btn.get("url_type") if isinstance(btn, dict) else None)
			sub_type, param = None, None
			if btype == "Visit Website" and utype == "Dynamic":
				bf = button_fields.pop(0)
				sub_type = "url"
				param = {"type": "text", "text": str(field_value(doc, bf) or "")}
			elif btype in ("Multi-Product Message", "Catalog"):
				bf = button_fields.pop(0)
				sub_type = "mpm" if btype == "Multi-Product Message" else "catalog"
				param = {"type": "action", "action": field_value(doc, bf)}
			if sub_type:
				data["template"]["components"].append(
					{
						"type": "button",
						"sub_type": sub_type,
						"index": str(idx),
						"parameters": [param],
					}
				)

	payload = {
		"type": "template",
		"template": template_name,
		"language": getattr(template, "language_code", None) or "en",
		"components": data["template"]["components"],
		"sender_type": "Bot",
	}

	if _get(automation, "whatsapp_phone"):
		payload["phone_number_id"] = _get(automation, "whatsapp_phone")

	return {"to": data.get("to"), "template": template_name, "payload": payload,
		"account": _get(automation, "whatsapp_account") or None}


def send_whatsapp(automation, step, doc, phone=None) -> str | bool:
	"""Send a WhatsApp message via outbound service.

	Args:
		automation: The Automation document.
		step: Step definition dict or object.
		doc: Trigger document.
		phone: Optional override recipient phone number.

	Returns:
		str | bool: Channel Message name if available, otherwise True on success; False if no phone.

	Raises:
		RecipientOptedOut: If recipient opted out of marketing templates.
		SendRetry: If messaging limit reached or retryable error occurs.
		SendFailed: (a RuntimeError) If WhatsApp send fails permanently; carries the failed Channel Message name.

	Side Effects:
		Dispatches WhatsApp message via inbox outbound service.
	"""
	msg = build_whatsapp(automation, step, doc, phone)
	doc_data = _doc_data(doc)
	if not msg:
		frappe.logger(LOGGER_NAME).warning(
			f"Workflow {_get(automation, 'name', 'Automation')}: no phone number for WhatsApp send on {doc_data.get('doctype')} {doc_data.get('name')}, skipping"
		)
		return False
	from msuite_automation.msuite_automation.engine.steps import _is_marketing_opted_out, _lacks_marketing_consent

	ctx = frappe._dict(automation=automation, doc=doc, phone=phone or msg.get("to"))
	if _is_marketing_opted_out(ctx, step):
		raise RecipientOptedOut(msg["to"])
	if _lacks_marketing_consent(ctx, step):
		raise RecipientNoConsent(msg["to"])
	if not claim_for_account(msg["account"], msg["to"]):
		raise SendRetry("limit", "WhatsApp portfolio messaging limit reached; will retry")
	res = send_to_phone(
		phone=msg["to"],
		payload=msg["payload"],
		whatsapp_account=msg["account"],
		reference_doctype=doc_data.get("doctype"),
		reference_name=doc_data.get("name"),
	)
	if isinstance(res, dict) and not res.get("ok", True):
		if res.get("retry"):
			raise SendRetry(res["retry"], res.get("error") or "WhatsApp send failed", res.get("message"))
		raise SendFailed(res.get("error") or "WhatsApp send failed", res.get("message"))
	if isinstance(res, dict) and res.get("message"):
		return res["message"]
	return True


def _email_template_values(template_name: str | None) -> dict:
	if not template_name or not frappe.db.exists("Email Template", template_name):
		return {}
	return (
		frappe.db.get_value(
			"Email Template",
			template_name,
			["subject", "response_html", "response", "email_account", "from_name", "unsubscribe_link"],
			as_dict=True,
		)
		or {}
	)


def render_email(automation, step, doc, vars: dict | None = None) -> dict | None:
	"""Render email recipient, subject, and body using a permlevel-redacted document snapshot.

	Args:
		automation: Messaging Automation document or dict.
		step: Automation Step document or dict.
		doc: Trigger document or dict.
		vars: Optional run variables dict (defaults to ``doc.flags.automation_vars``).

	Returns:
		dict | None: Rendered ``{"to", "subject", "message", ...}`` dict, or None if no recipient email.
	"""
	from msuite_automation.msuite_automation.engine.notify import (
		_doc_automation_vars,
		_readable_doc_snapshot,
		_render_template_field,
	)

	snapshot = _readable_doc_snapshot(doc, owner=_get(automation, "owner"))
	recipient = resolve_email(automation, snapshot)
	if not recipient:
		return None
	tpl = _email_template_values(_get(step, "email_template"))
	context = _render_context(snapshot, snapshot, vars=_doc_automation_vars(doc, vars))
	for m in _mappings_for(automation, _get(step, "step_id")):
		key = (m.get("variable_key") or "").strip()
		if not key:
			continue
		val = field_value(snapshot, m.get("source_field")) if m.get("source_field") else ""
		if val in (None, ""):
			val = m.get("static_fallback") or ""
		context[key] = "" if val is None else val
	recipient_name = (
		snapshot.get("lead_name")
		or snapshot.get("first_name")
		or snapshot.get("customer_name")
		or snapshot.get("contact_display")
		or recipient
	)
	context.setdefault("recipient_name", recipient_name)
	context.setdefault(
		"first_name",
		snapshot.get("first_name") or (str(recipient_name).split()[0] if recipient_name else ""),
	)
	context.setdefault("email_address", recipient)
	raw_subject = _get(step, "email_subject", "") or tpl.get("subject") or ""
	raw_body = _get(step, "email_body", "") or tpl.get("response_html") or tpl.get("response") or ""
	raw_text = tpl.get("response") or ""
	return {
		"to": recipient,
		"subject": _render_template_field(raw_subject, context, "Email subject"),
		"message": _render_template_field(raw_body, context, "Email body"),
		"text_body": _render_template_field(raw_text, context, "Email text body") if raw_text else "",
		"account": _get(step, "email_account") or _get(automation, "email_account") or tpl.get("email_account") or None,
		"from_name": tpl.get("from_name") or None,
		"append_unsubscribe": bool(tpl.get("unsubscribe_link", 1)) if tpl else True,
	}


def _assert_email_template_active(template_name: str | None) -> None:
	"""Refuse sending an automation email from a Draft, Archived, or disabled Email Template."""
	if not template_name:
		return
	if not frappe.db.exists("Email Template", template_name):
		raise SendFailed(f"Email Template '{template_name}' was not found.")
	row = frappe.db.get_value("Email Template", template_name, ["status", "enabled"], as_dict=True) or {}
	status = str(row.get("status") or "").strip()
	enabled = row.get("enabled")
	if status in ("Draft", "Archived") or (enabled is not None and int(enabled) == 0):
		label = status if status in ("Draft", "Archived") else "disabled"
		raise SendFailed(
			f"Email Template '{template_name}' is {label}. Activate it before sending."
		)


def send_email(automation, step, doc, vars: dict | None = None, run: str | None = None) -> str | bool:
	_assert_email_template_active(_get(step, "email_template"))
	doc_data = _doc_data(doc)
	msg = render_email(automation, step, doc, vars=vars)
	if not msg:
		frappe.logger(LOGGER_NAME).warning(
			f"Workflow {_get(automation, 'name', 'Automation')}: no email in field '{_get(automation, 'email_field')}' on {doc_data.get('doctype')} {doc_data.get('name')}, skipping email send"
		)
		return False
	if is_opted_out("Email", msg["to"]):
		raise RecipientOptedOut(msg["to"])

	email_app = channel_app("Email")
	if email_app and hasattr(email_app, "send_email_message"):
		attachments = None
		if _get(step, "attach_print"):
			import base64

			pdf_bytes = frappe.get_print(
				doc_data.get("doctype"),
				doc_data.get("name"),
				print_format=_get(step, "print_format") or None,
				as_pdf=True,
			)
			attachments = [{
				"file_name": f"{doc_data.get('name')}.pdf",
				"content": base64.b64encode(pdf_bytes).decode("ascii"),
			}]
		automation_id = _get(automation, "name") or None
		automation_label = _get(automation, "title") or automation_id
		return email_app.send_email_message(
			to_email=msg["to"],
			subject=msg["subject"],
			html_body=msg["message"],
			text_body=msg.get("text_body") or "",
			email_account=msg.get("account"),
			from_name=msg.get("from_name"),
			attachments=attachments,
			reference_doctype=doc_data.get("doctype"),
			reference_name=doc_data.get("name"),
			append_unsubscribe=msg.get("append_unsubscribe", True),
			sender_type="System",
			sender_name=f"Automation: {automation_label}" if automation_label else "Automation",
			automation=automation_id,
			automation_run=run or None,
		)

	kwargs = {
		"recipients": [msg["to"]],
		"subject": msg["subject"],
		"message": msg["message"],
		"reference_doctype": doc_data.get("doctype"),
		"reference_name": doc_data.get("name"),
		"now": False,
	}
	if _get(step, "attach_print"):
		kwargs["attachments"] = [frappe.attach_print(doc_data.get("doctype"), doc_data.get("name"), print_format=_get(step, "print_format") or None)]
	frappe.sendmail(**kwargs)
	return True


def _email_bulk_variables(automation, step, doc) -> dict[str, dict[str, str]]:
	"""Build Broadcast Channel template_variables mapping from Automation Variable Mappings."""
	doc_data = _doc_data(doc)
	out: dict[str, dict[str, str]] = {}
	for m in _mappings_for(automation, _get(step, "step_id")):
		key = (m.get("variable_key") or "").strip()
		if not key:
			continue
		if m.get("source_field"):
			out[key] = {"type": "field", "value": m["source_field"]}
		elif m.get("static_fallback") not in (None, ""):
			out[key] = {"type": "static", "value": str(m["static_fallback"])}
	return out


def _add_email_to_recipient_list(list_name: str, email: str, doc) -> None:
	"""Create or update Recipient List with an email contact row (idempotent)."""
	clean_email = (email or "").strip().lower()
	if not clean_email:
		return
	if frappe.db.exists("Recipient List", list_name):
		list_doc = frappe.get_doc("Recipient List", list_name)
	else:
		list_doc = frappe.get_doc({"doctype": "Recipient List", "list_name": list_name, "source": "Manual"})
		list_doc.insert(ignore_permissions=True, ignore_links=True)

	already = any((c.email or "").strip().lower() == clean_email for c in (list_doc.contacts or [])) or bool(
		frappe.db.exists(
			"Recipient Contact",
			{"parent": list_name, "parenttype": "Recipient List", "email": clean_email},
		)
	)
	if not already:
		list_doc.add_contacts(
			[
				{
					"email": clean_email,
					"recipient_name": _lead_display_name(doc),
					"source_doctype": _doc_data(doc).get("doctype"),
					"source_name": _doc_data(doc).get("name"),
					"custom_data": json.dumps(_lead_recipient_data(doc)),
				}
			]
		)


def dispatch_email_bulk(automation, step, doc, email: str) -> dict:
	"""Dispatch an Automation Send Email step through the unified Broadcast system."""
	clean_email = (email or "").strip().lower()
	if not clean_email or "@" not in clean_email:
		return {"status": "skipped", "reason": "invalid_email"}
	if is_opted_out("Email", clean_email):
		return {"status": "skipped", "reason": "opted_out"}

	auto_name = _get(automation, "name")
	auto_title = _get(automation, "title")
	rule_name = auto_title or auto_name
	trigger_label = _get(automation, "_trigger_label", "Status") or "Status"
	email_account = _get(step, "email_account") or _get(automation, "email_account")
	template_name = _get(step, "email_template")
	recipient_list_name = _get(step, "recipient_list")
	target_bc = _get(step, "target_broadcast") or _get(step, "target_bulk_message")
	campaign = _get(step, "bulk_campaign")
	schedule_type = _get(step, "bulk_schedule_type") or "Immediate"
	scheduled_time = _get(step, "bulk_scheduled_time")
	delay_mins = cint(_get(step, "bulk_delay_minutes", 0))
	use_batched = cint(_get(step, "use_batched_enqueue", 1))
	tpl_vars = _email_bulk_variables(automation, step, doc)
	display_name = _lead_display_name(doc, fallback_to_name=True)

	if target_bc and frappe.db.exists("Broadcast", target_bc):
		target_doc = frappe.get_doc("Broadcast", target_bc)
		if target_doc.status != "Draft":
			return {"status": "skipped", "reason": "target_broadcast_not_open"}
		target_list = target_doc.recipient_list or recipient_list_name or f"{rule_name} Email List"
		_add_email_to_recipient_list(target_list, clean_email, doc)
		rec_count = frappe.db.count("Recipient Contact", {"parent": target_list, "parenttype": "Recipient List"}) or 1
		for ch in (target_doc.channels or []):
			if ch.channel == "Email":
				frappe.db.set_value(
					"Broadcast Channel",
					ch.name,
					{"recipient_count": rec_count, "is_lead_automation_broadcast": 1, "lead_automation_rule": auto_name},
				)
		frappe.db.set_value("Broadcast", target_doc.name, "total_recipients", rec_count)
		return {"status": "success", "broadcast": target_doc.name, "bulk_message": target_doc.name, "mode": "target_attached"}

	from msuite_campaigns.broadcast import hub

	if schedule_type == "Immediate":
		broadcast_doc = frappe.get_doc(
			{
				"doctype": "Broadcast",
				"title": f"{rule_name} - {trigger_label} Email Broadcast",
				"campaign": campaign or None,
				"recipient_source": "Individual",
				"status": "Draft",
				"total_recipients": 1,
				"channels": [
					{
						"doctype": "Broadcast Channel",
						"channel": "Email",
						"email_account": email_account or None,
						"email_template": template_name,
						"subject_override": _get(step, "email_subject") or None,
						"status": "Draft",
						"use_batched_enqueue": use_batched,
						"recipient_count": 1,
						"is_lead_automation_broadcast": 1,
						"lead_automation_rule": auto_name,
						"template_variables": json.dumps(tpl_vars) if tpl_vars else "{}",
					}
				],
			}
		)
		broadcast_doc.insert(ignore_permissions=True, ignore_links=True)
		individual_rows = [{"address": clean_email, "recipient_name": display_name or "", "recipient_data": json.dumps(_lead_recipient_data(doc))}]
		launch_res = hub.launch(broadcast_doc.name, individual_rows=individual_rows)
		em_res = (launch_res or {}).get("Email", {})
		if em_res.get("error"):
			return {"status": "failed", "reason": f"launch_error: {em_res['error']}", "broadcast": broadcast_doc.name}
		return {"status": "success", "broadcast": broadcast_doc.name, "bulk_message": broadcast_doc.name, "mode": "created"}

	target_list = recipient_list_name or f"{rule_name} Email List"
	_add_email_to_recipient_list(target_list, clean_email, doc)
	rec_count = frappe.db.count("Recipient Contact", {"parent": target_list, "parenttype": "Recipient List"}) or 1
	sched_dt = scheduled_time if schedule_type == "Scheduled Time" and scheduled_time else (
		frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=delay_mins or 5)
	)
	broadcast_doc = frappe.get_doc(
		{
			"doctype": "Broadcast",
			"title": f"{rule_name} - {trigger_label} Email Broadcast",
			"campaign": campaign or None,
			"recipient_source": "Recipient List",
			"recipient_list": target_list,
			"schedule_type": "Scheduled",
			"scheduled_time": sched_dt,
			"status": "Draft",
			"total_recipients": rec_count,
			"channels": [
				{
					"doctype": "Broadcast Channel",
					"channel": "Email",
					"email_account": email_account or None,
					"email_template": template_name,
					"subject_override": _get(step, "email_subject") or None,
					"status": "Draft",
					"use_batched_enqueue": use_batched,
					"recipient_count": rec_count,
					"is_lead_automation_broadcast": 1,
					"lead_automation_rule": auto_name,
					"template_variables": json.dumps(tpl_vars) if tpl_vars else "{}",
				}
			],
		}
	)
	broadcast_doc.insert(ignore_permissions=True, ignore_links=True)
	hub.launch(broadcast_doc.name)
	return {"status": "success", "broadcast": broadcast_doc.name, "bulk_message": broadcast_doc.name, "mode": "scheduled"}


def render_sms(automation, step, doc, vars: dict | None = None) -> dict | None:
	"""Render SMS recipient and body using a permlevel-redacted document snapshot.

	Args:
		automation: Messaging Automation document or dict.
		step: Automation Step document or dict.
		doc: Trigger document or dict.
		vars: Optional run variables dict (defaults to ``doc.flags.automation_vars``).

	Returns:
		dict | None: Rendered ``{"to", "message"}`` dict, or None if no recipient phone.
	"""
	from msuite_automation.msuite_automation.engine.notify import _doc_automation_vars, _readable_doc_snapshot

	snapshot = _readable_doc_snapshot(doc, owner=_get(automation, "owner"))
	phone_number = resolve_phone(automation, snapshot)
	if not phone_number:
		return None
	context = _render_context(snapshot, snapshot, vars=_doc_automation_vars(doc, vars))
	return {"to": format_number(phone_number), "message": frappe.render_template(_get(step, "sms_message", "") or "", context)}


def send_sms(automation, step, doc, vars: dict | None = None) -> bool:
	"""Send an SMS step after authorizing the named or default SMS Account for the automation owner.

	Args:
		automation: Messaging Automation document or dict.
		step: Automation Step document or dict (may override ``sms_account``).
		doc: Trigger document or dict.

	Returns:
		bool: True when the SMS provider reports success, False otherwise.

	Raises:
		RecipientOptedOut: When the resolved recipient has opted out of SMS.
		frappe.PermissionError: When the automation owner lacks read permission on the SMS Account.
	"""
	auto_name = _get(automation, "name", "Automation")
	owner = _get(automation, "owner")
	account_name = _get(step, "sms_account") or _get(automation, "sms_account")
	# Without the SMS app there is nothing to send with: fail now, before rendering or checking opt-outs.
	sms = _require_channel_app("SMS")
	account_name = account_name or sms.get_default_account()
	if account_name:
		sms.authorize_account(account_name, user=owner)
	elif not frappe.has_permission("SMS Account", "read", user=owner):
		frappe.throw(
			frappe._("You do not have permission to access this SMS Account."),
			frappe.PermissionError,
		)

	msg = render_sms(automation, step, doc, vars=vars)
	if not msg:
		frappe.logger(LOGGER_NAME).warning(f"Workflow {auto_name}: no phone number for SMS send, skipping")
		return False
	if is_opted_out("SMS", msg["to"]):
		raise RecipientOptedOut(msg["to"])
	result = _require_channel_app("SMS").send_single(account_name, msg["to"], msg["message"], user=owner)
	if not getattr(result, "ok", False):
		frappe.log_error(
			title=f"Workflow {auto_name}: SMS send failed",
			message=getattr(result, "error", "") or "SMS provider reported failure",
		)
		return False
	return True


def is_broadcast_enabled() -> bool:
	"""Check if unified Recipient List and Broadcast flow is enabled in site config.

	Returns:
		bool: True if msuite_broadcast_enabled flag is truthy.
	"""
	return bool(frappe.conf.get(BROADCAST_ENABLED_FLAG))


def add_to_list(list_name: str, phone: str, doc) -> bool:
	"""Add recipient to list if not already present.

	Delegates to _add_to_recipient_list when msuite_broadcast_enabled is truthy,
	otherwise executes legacy _add_to_legacy_list.

	Args:
		list_name: Name of target recipient list.
		phone: Recipient phone number.
		doc: Trigger document (e.g. CRM Lead).

	Returns:
		bool: True if newly added, False if existed, opted out, invalid, or error.

	Side Effects:
		Appends recipient child row and saves recipient list.
	"""
	if is_broadcast_enabled():
		return _add_to_recipient_list(list_name, phone, doc)
	return _add_to_legacy_list(list_name, phone, doc)


def _add_to_legacy_list(list_name: str, phone: str, doc) -> bool:
	"""Legacy add to WhatsApp Recipient List."""
	if not frappe.db.exists("DocType", "WhatsApp Recipient List") or not frappe.db.exists("DocType", "WhatsApp Recipient"):
		return False
	if frappe.db.exists("WhatsApp Recipient", {"parent": list_name, "mobile_number": phone}):
		return False

	display_name = _lead_display_name(doc)
	try:
		list_doc = frappe.get_doc("WhatsApp Recipient List", list_name)
		list_doc.append(
			"recipients",
			{
				"mobile_number": phone,
				"recipient_name": display_name or "",
				"recipient_data": json.dumps(_lead_recipient_data(doc)),
			},
		)
		list_doc.save(ignore_permissions=True)
		return True
	except Exception as e:
		frappe.logger(LOGGER_NAME).warning(
			f"[Lead Status Automation] Could not append recipient {phone} to list {list_name}: {e}"
		)
		return False


def _add_to_recipient_list(list_name: str, phone: str, doc) -> bool:
	"""Add recipient to unified Recipient List.

	Validates phone (E.164), checks consent, deduplicates, and appends to
	Recipient Contact child table.

	Args:
		list_name: Name of target Recipient List document.
		phone: Recipient phone number.
		doc: Trigger document (e.g. CRM Lead).

	Returns:
		bool: True if newly added, False if existed, opted out, invalid, or error.

	Side Effects:
		Appends Recipient Contact child row and saves Recipient List.
	"""
	if not phone:
		return False

	from msuite_core.services.validation import phone as phone_validator

	region = phone_validator.get_system_default_region()
	parsed = phone_validator.normalize(phone, region)
	if parsed.get("status") != phone_validator.VALID or not parsed.get("e164"):
		frappe.logger(LOGGER_NAME).warning(
			f"[Lead Status Automation] Could not append recipient {phone} to list {list_name}: invalid phone ({parsed.get('reason')})"
		)
		return False

	phone_e164 = parsed["e164"]

	if is_opted_out("WhatsApp", phone_e164) or is_opted_out("WhatsApp", phone):
		frappe.logger(LOGGER_NAME).info(
			f"[Lead Status Automation] Recipient {phone_e164} opted out of WhatsApp, skipping add to list {list_name}."
		)
		return False

	try:
		if not frappe.db.exists("Recipient List", list_name):
			list_doc = frappe.get_doc(
				{
					"doctype": "Recipient List",
					"list_name": list_name,
					"source": "Manual",
				}
			)
			list_doc.insert(ignore_permissions=True, ignore_links=True)
		else:
			list_doc = frappe.get_doc("Recipient List", list_name)

		already_exists = any(c.phone_e164 == phone_e164 for c in (list_doc.contacts or [])) or bool(
			frappe.db.exists(
				"Recipient Contact",
				{
					"parent": list_name,
					"parenttype": "Recipient List",
					"phone_e164": phone_e164,
				},
			)
		)
		if already_exists:
			return False

		display_name = _lead_display_name(doc, fallback_to_name=True)
		list_doc.add_contacts(
			[
				{
					"full_name": display_name,
					"raw_phone": phone_e164,
					"recipient_data": _lead_recipient_data(doc),
				}
			]
		)
		list_doc.save(ignore_permissions=True)
		return True
	except Exception as e:
		frappe.logger(LOGGER_NAME).warning(
			f"[Lead Status Automation] Could not append recipient {phone_e164} to list {list_name}: {e}"
		)
		return False


def bulk_body_params(automation, step, doc) -> dict:
	step_id = _get(step, "step_id")
	params = {}
	for m in _mappings_for(automation, step_id):
		vkey = _get(m, "variable_key", "")
		sfield = _get(m, "source_field", "")
		fallback = _get(m, "static_fallback", "")
		params[vkey] = str(field_value(doc, sfield) or fallback or "")
	return params


def dispatch_bulk(automation, step, doc, phone: str, body_params: dict) -> dict:
	"""Aggregate or trigger Bulk WhatsApp Message / Broadcast for automation rule.

	When msuite_broadcast_enabled site config flag is truthy, delegates to
	_dispatch_bulk_broadcast against Recipient List and Broadcast doctypes.
	Otherwise, executes legacy _dispatch_bulk_legacy.

	Args:
		automation: Messaging Automation document or dict.
		step: Automation Step document or dict.
		doc: Trigger document (e.g. CRM Lead).
		phone: Recipient phone number.
		body_params: Template variable mapping dict.

	Returns:
		dict: Result dict with status, broadcast/bulk_message, and mode.

	Side Effects:
		Inserts or updates Recipient List and Broadcast / Bulk WhatsApp Message.
	"""
	if is_broadcast_enabled():
		return _dispatch_bulk_broadcast(automation, step, doc, phone, body_params)
	return _dispatch_bulk_legacy(automation, step, doc, phone, body_params)


def _dispatch_bulk_legacy(automation, step, doc, phone: str, body_params: dict) -> dict:
	"""Aggregate or trigger Bulk WhatsApp Message broadcast for automation rule."""
	if not frappe.db.exists("DocType", "Bulk WhatsApp Message"):
		return {"status": "error", "error": "Bulk WhatsApp Message DocType does not exist"}

	auto_name = _get(automation, "name")
	auto_title = _get(automation, "title")
	wa_account = _get(automation, "whatsapp_account")
	trigger_label = _get(automation, "_trigger_label", "Status") or "Status"

	recipient_list_name = _get(step, "recipient_list")
	target_bulk = _get(step, "target_bulk_message")
	campaign = _get(step, "bulk_campaign")
	schedule_type = _get(step, "bulk_schedule_type") or "Immediate"
	scheduled_time = _get(step, "bulk_scheduled_time")
	delay_mins = cint(_get(step, "bulk_delay_minutes", 0))
	use_batched = cint(_get(step, "use_batched_enqueue", 1))
	template_name = _get(step, "template")
	rule_name = auto_title or auto_name

	# 1. If explicit target broadcast is selected, route to that broadcast
	if target_bulk and frappe.db.exists("Bulk WhatsApp Message", target_bulk):
		target_doc = frappe.get_doc("Bulk WhatsApp Message", target_bulk)
		target_list = target_doc.recipient_list or recipient_list_name
		display_name = _lead_display_name(doc, fallback_to_name=True)

		if target_doc.recipient_type == "Recipient List" and target_list:
			rec_count = frappe.db.count("WhatsApp Recipient", {"parent": target_list, "parenttype": "WhatsApp Recipient List"})
			target_doc.db_set("recipient_count", rec_count)
		elif target_doc.recipient_type == "Individual":
			# Ensure recipient is present in target_doc's inline recipients table
			exists = any(r.mobile_number == phone for r in (target_doc.recipients or []))
			if not exists:
				target_doc.append(
					"recipients",
					{
						"mobile_number": phone,
						"recipient_name": display_name,
						"recipient_data": json.dumps(_lead_recipient_data(doc)),
					},
				)
				target_doc.recipient_count = len(target_doc.recipients)
				target_doc.save(ignore_permissions=True)
			else:
				target_doc.db_set("recipient_count", len(target_doc.recipients or []))

		target_doc.db_set("is_lead_automation_broadcast", 1)
		target_doc.db_set("lead_automation_rule", auto_name)

		if schedule_type == "Immediate":
			whatsapp_app = _require_channel_app("WhatsApp")

			recipient_info = {
				"mobile_number": phone,
				"recipient_name": display_name,
				"recipient_data": _doc_data(doc),
				"body_param": body_params,
			}

			if target_doc.status in ("Draft", "Scheduled"):
				target_doc.status = "In Progress"
				target_doc.db_set("status", "In Progress")
				whatsapp_app.queue_bulk(target_doc)
			else:
				# Target broadcast was already launched or completed: immediately dispatch to this incoming lead
				whatsapp_app.send_one_bulk(target_doc, recipient_info)

		frappe.logger(LOGGER_NAME).info(f"[Lead Status Automation] Attached lead to target Bulk WhatsApp Message '{target_doc.name}'.")
		return {"status": "success", "bulk_message": target_doc.name, "mode": "target_attached"}

	# 2. Check for existing open broadcast for this recipient list & template
	existing_bulk = frappe.db.get_value(
		"Bulk WhatsApp Message",
		{
			"recipient_list": recipient_list_name,
			"template": template_name,
			"status": ["in", ["Draft", "Scheduled"]],
		},
		["name", "status", "scheduled_time"],
		as_dict=True,
	)

	if existing_bulk and schedule_type != "Immediate":
		count = frappe.db.count("WhatsApp Recipient", {"parent": recipient_list_name, "parenttype": "WhatsApp Recipient List"}) if recipient_list_name else 1
		frappe.db.set_value("Bulk WhatsApp Message", existing_bulk.name, {
			"recipient_count": count,
			"is_lead_automation_broadcast": 1,
			"lead_automation_rule": auto_name,
		})
		return {"status": "success", "bulk_message": existing_bulk.name, "mode": "aggregated"}

	# Calculate scheduled time if applicable
	exec_scheduled_time = None
	initial_status = "Draft"
	if schedule_type == "Scheduled Time" and scheduled_time:
		exec_scheduled_time = scheduled_time
		initial_status = "Scheduled"
	elif schedule_type == "Delay Buffer" and delay_mins > 0:
		from frappe.utils import add_to_date, now_datetime

		exec_scheduled_time = add_to_date(now_datetime(), minutes=delay_mins)
		initial_status = "Scheduled"

	# Build bulk message doc
	bulk_title = f"{rule_name} - {trigger_label} Broadcast"
	rec_count = frappe.db.count("WhatsApp Recipient", {"parent": recipient_list_name, "parenttype": "WhatsApp Recipient List"}) if recipient_list_name else 1

	try:
		bulk_doc = frappe.get_doc(
			{
				"doctype": "Bulk WhatsApp Message",
				"title": bulk_title,
				"campaign": campaign or None,
				"recipient_type": "Recipient List",
				"recipient_list": recipient_list_name,
				"template": template_name,
				"whatsapp_account": wa_account or None,
				"use_batched_enqueue": use_batched,
				"recipient_count": rec_count,
				"status": initial_status,
				"scheduled_time": exec_scheduled_time,
				"is_lead_automation_broadcast": 1,
				"lead_automation_rule": auto_name,
				"template_variables": json.dumps(body_params) if body_params else "{}",
			}
		)
		bulk_doc.insert(ignore_permissions=True)

		if schedule_type == "Immediate":
			bulk_doc.status = "In Progress"
			bulk_doc.db_set("status", "In Progress")
			_require_channel_app("WhatsApp").queue_bulk(bulk_doc)

		frappe.logger(LOGGER_NAME).info(f"[Lead Status Automation] Created Bulk WhatsApp Message '{bulk_doc.name}' for rule '{rule_name}'.")
		return {"status": "success", "bulk_message": bulk_doc.name, "mode": "created"}

	except Exception as e:
		frappe.logger(LOGGER_NAME).error(f"[Lead Status Automation] Failed to create Bulk WhatsApp Message for rule '{rule_name}': {e}", exc_info=True)
		return {"status": "failed", "reason": f"bulk_create_error: {str(e)}"}


def _dispatch_bulk_broadcast(automation, step, doc, phone: str, body_params: dict) -> dict:
	"""Unified Broadcast implementation for lead status automation.

	Dispatches lead-status automation triggers via the unified Broadcast system.
	- For Immediate schedule: creates a single-recipient Individual Broadcast,
	  materializes and launches it via msuite_campaigns.broadcast.hub.launch.
	- For Scheduled Time / Delay Buffer: maintains a Recipient List, adds contacts,
	  aggregates onto existing open Broadcast or creates a new one reaching Scheduled status,
	  materializing recipients and launching via msuite_campaigns.broadcast.hub.launch.
	- For target_broadcast: attaches to open Draft broadcast; skips non-Draft broadcasts with a warning.

	Args:
		automation: Messaging Automation document or dict.
		step: Automation Step document or dict.
		doc: Trigger document (e.g. CRM Lead).
		phone: Recipient phone number.
		body_params: Template variable mapping dict.

	Returns:
		dict: Result dict containing status, broadcast, bulk_message, and mode.

	Side Effects:
		Creates or updates Recipient List, Recipient Contact, Broadcast, Broadcast Channel,
		and Channel Message rows in the database.
	"""
	auto_name = _get(automation, "name")
	auto_title = _get(automation, "title")
	wa_account = _get(automation, "whatsapp_account") or _get(step, "whatsapp_account")
	trigger_label = _get(automation, "_trigger_label", "Status") or "Status"

	recipient_list_name = _get(step, "recipient_list")
	target_bc = _get(step, "target_broadcast") or _get(step, "target_bulk_message")
	campaign = _get(step, "bulk_campaign")
	schedule_type = _get(step, "bulk_schedule_type") or "Immediate"
	scheduled_time = _get(step, "bulk_scheduled_time")
	delay_mins = cint(_get(step, "bulk_delay_minutes", 0))
	use_batched = cint(_get(step, "use_batched_enqueue", 1))
	template_name = _get(step, "template") or _get(step, "whatsapp_template")
	rule_name = auto_title or auto_name

	# 1. Consent check: Honour consent (opted-out leads are not added)
	if is_opted_out("WhatsApp", phone):
		frappe.logger(LOGGER_NAME).info(
			f"[Lead Status Automation] Lead {phone} opted out of WhatsApp, skipping broadcast dispatch."
		)
		return {"status": "skipped", "reason": "opted_out"}

	# 2. Invalid phone check: skipped with a log, no exception
	from msuite_core.services.validation import phone as phone_validator

	region = phone_validator.get_system_default_region()
	parsed = phone_validator.normalize(phone, region)
	if parsed.get("status") != phone_validator.VALID or not parsed.get("e164"):
		frappe.logger(LOGGER_NAME).warning(
			f"[Lead Status Automation] Invalid phone number '{phone}' for rule '{rule_name}': {parsed.get('reason')}"
		)
		return {"status": "skipped", "reason": "invalid_phone"}
	phone_e164 = parsed["e164"]

	if is_opted_out("WhatsApp", phone_e164):
		frappe.logger(LOGGER_NAME).info(
			f"[Lead Status Automation] Lead {phone_e164} opted out of WhatsApp, skipping broadcast dispatch."
		)
		return {"status": "skipped", "reason": "opted_out"}

	# 3. Target broadcast check (M-01)
	if target_bc and frappe.db.exists("Broadcast", target_bc):
		target_doc = frappe.get_doc("Broadcast", target_bc)
		if target_doc.status != "Draft":
			frappe.logger(LOGGER_NAME).warning(
				f"[Lead Status Automation] Target broadcast '{target_doc.name}' is in status '{target_doc.status}' (non-Draft), skipping."
			)
			return {"status": "skipped", "reason": "target_broadcast_not_open"}

		target_list_name = target_doc.recipient_list or recipient_list_name or f"{rule_name} Recipient List"
		_add_to_recipient_list(target_list_name, phone_e164, doc)
		rec_count = (
			frappe.db.count(
				"Recipient Contact",
				{"parent": target_list_name, "parenttype": "Recipient List"},
			)
			or 1
		)

		for ch in (target_doc.channels or []):
			if ch.channel == "WhatsApp":
				ch.recipient_count = rec_count
				ch.is_lead_automation_broadcast = 1
				ch.lead_automation_rule = auto_name
				frappe.db.set_value(
					"Broadcast Channel",
					ch.name,
					{
						"recipient_count": rec_count,
						"is_lead_automation_broadcast": 1,
						"lead_automation_rule": auto_name,
					},
				)
		target_doc.total_recipients = rec_count
		frappe.db.set_value("Broadcast", target_doc.name, "total_recipients", rec_count)

		frappe.logger(LOGGER_NAME).info(
			f"[Lead Status Automation] Attached lead to target Broadcast '{target_doc.name}'."
		)
		return {
			"status": "success",
			"broadcast": target_doc.name,
			"bulk_message": target_doc.name,
			"mode": "target_attached",
		}

	display_name = _lead_display_name(doc, fallback_to_name=True)

	# 4. Immediate delivery mode (C-03)
	if schedule_type == "Immediate":
		bulk_title = f"{rule_name} - {trigger_label} Broadcast"
		try:
			broadcast_doc = frappe.get_doc(
				{
					"doctype": "Broadcast",
					"title": bulk_title,
					"campaign": campaign or None,
					"recipient_source": "Individual",
					"status": "Draft",
					"total_recipients": 1,
					"channels": [
						{
							"doctype": "Broadcast Channel",
							"channel": "WhatsApp",
							"whatsapp_account": wa_account or None,
							"whatsapp_template": template_name,
							"status": "Draft",
							"use_batched_enqueue": use_batched,
							"recipient_count": 1,
							"is_lead_automation_broadcast": 1,
							"lead_automation_rule": auto_name,
							"template_variables": json.dumps(body_params) if body_params else "{}",
						}
					],
				}
			)
			broadcast_doc.insert(ignore_permissions=True, ignore_links=True)

			from msuite_campaigns.broadcast import hub

			individual_rows = [
				{
					"address": phone_e164,
					"recipient_name": display_name or "",
					"recipient_data": json.dumps(_lead_recipient_data(doc)),
				}
			]
			launch_res = hub.launch(broadcast_doc.name, individual_rows=individual_rows)
			wa_res = (launch_res or {}).get("WhatsApp", {})
			if wa_res.get("error"):
				frappe.logger(LOGGER_NAME).error(
					f"[Lead Status Automation] Failed to launch Broadcast '{broadcast_doc.name}' for rule '{rule_name}': {wa_res['error']}"
				)
				return {
					"status": "failed",
					"reason": f"launch_error: {wa_res['error']}",
					"broadcast": broadcast_doc.name,
					"bulk_message": broadcast_doc.name,
				}

			frappe.logger(LOGGER_NAME).info(
				f"[Lead Status Automation] Created and launched Broadcast '{broadcast_doc.name}' for rule '{rule_name}'."
			)
			return {
				"status": "success",
				"broadcast": broadcast_doc.name,
				"bulk_message": broadcast_doc.name,
				"mode": "created",
			}
		except Exception as e:
			frappe.logger(LOGGER_NAME).error(
				f"[Lead Status Automation] Failed to create Broadcast for rule '{rule_name}': {e}",
				exc_info=True,
			)
			return {"status": "failed", "reason": f"broadcast_create_error: {str(e)}"}

	# 5. Scheduled Time / Delay Buffer delivery mode: aggregate into Recipient List + Broadcast
	target_list_name = recipient_list_name or f"{rule_name} Recipient List"
	try:
		if frappe.db.exists("Recipient List", target_list_name):
			list_doc = frappe.get_doc("Recipient List", target_list_name)
		else:
			list_doc = frappe.get_doc(
				{
					"doctype": "Recipient List",
					"list_name": target_list_name,
					"source": "Manual",
				}
			)
			list_doc.insert(ignore_permissions=True, ignore_links=True)

		# Append lead's number as contact (deduped, E.164)
		already_in_list = any(c.phone_e164 == phone_e164 for c in (list_doc.contacts or [])) or bool(
			frappe.db.exists(
				"Recipient Contact",
				{
					"parent": target_list_name,
					"parenttype": "Recipient List",
					"phone_e164": phone_e164,
				},
			)
		)
		if not already_in_list:
			list_doc.add_contacts(
				[
					{
						"full_name": display_name,
						"raw_phone": phone_e164,
						"recipient_data": _lead_recipient_data(doc),
					}
				]
			)
			list_doc.save(ignore_permissions=True)
			# Note: list_doc.recompute_rollups() removed per M-02
	except Exception as e:
		frappe.logger(LOGGER_NAME).warning(
			f"[Lead Status Automation] Could not manage recipient list {target_list_name}: {e}"
		)
		return {"status": "failed", "reason": f"recipient_list_error: {str(e)}"}

	rec_count = len(list_doc.contacts or [])
	if rec_count == 0:
		rec_count = 1

	# Check for existing open Draft/Scheduled Broadcast for this rule
	existing_bc_rows = frappe.db.sql(
		"""
		SELECT b.name
		FROM `tabBroadcast` b
		JOIN `tabBroadcast Channel` c ON c.parent = b.name
		WHERE b.status IN ('Draft', 'Scheduled')
		  AND b.recipient_list = %(list_name)s
		  AND c.channel = 'WhatsApp'
		  AND c.is_lead_automation_broadcast = 1
		  AND c.lead_automation_rule = %(rule)s
		ORDER BY b.creation DESC
		LIMIT 1
		""",
		{"list_name": target_list_name, "rule": auto_name},
		as_dict=True,
	)

	if existing_bc_rows:
		existing_name = existing_bc_rows[0].name
		existing_doc = frappe.get_doc("Broadcast", existing_name)
		for ch in (existing_doc.channels or []):
			if ch.channel == "WhatsApp":
				ch.recipient_count = rec_count
				ch.is_lead_automation_broadcast = 1
				ch.lead_automation_rule = auto_name
				frappe.db.set_value(
					"Broadcast Channel",
					ch.name,
					{
						"recipient_count": rec_count,
						"is_lead_automation_broadcast": 1,
						"lead_automation_rule": auto_name,
					},
				)
		existing_doc.total_recipients = rec_count
		frappe.db.set_value("Broadcast", existing_doc.name, "total_recipients", rec_count)

		from msuite_campaigns.broadcast import hub

		launch_res = hub.launch(existing_name)
		wa_res = (launch_res or {}).get("WhatsApp", {})
		if wa_res.get("error"):
			frappe.logger(LOGGER_NAME).error(
				f"[Lead Status Automation] Failed to launch Broadcast '{existing_name}' for rule '{rule_name}': {wa_res['error']}"
			)
			return {
				"status": "error",
				"reason": f"launch_error: {wa_res['error']}",
				"broadcast": existing_name,
				"bulk_message": existing_name,
			}
		if wa_res.get("queued", 0) == 0:
			frappe.logger(LOGGER_NAME).warning(
				f"[Lead Status Automation] No recipients queued for Broadcast '{existing_name}' on rule '{rule_name}'."
			)

		frappe.logger(LOGGER_NAME).info(
			f"[Lead Status Automation] Aggregated lead to existing Broadcast '{existing_name}'."
		)
		return {
			"status": "success",
			"broadcast": existing_name,
			"bulk_message": existing_name,
			"mode": "aggregated",
		}

	# Calculate scheduled time if applicable
	exec_scheduled_time = None
	if schedule_type == "Scheduled Time" and scheduled_time:
		exec_scheduled_time = scheduled_time
	elif schedule_type == "Delay Buffer" and delay_mins > 0:
		from frappe.utils import add_to_date, now_datetime

		exec_scheduled_time = add_to_date(now_datetime(), minutes=delay_mins)

	bulk_title = f"{rule_name} - {trigger_label} Broadcast"

	try:
		broadcast_doc = frappe.get_doc(
			{
				"doctype": "Broadcast",
				"title": bulk_title,
				"campaign": campaign or None,
				"recipient_source": "Recipient List",
				"recipient_list": target_list_name,
				"status": "Draft",
				"scheduled_time": exec_scheduled_time,
				"total_recipients": rec_count,
				"channels": [
					{
						"doctype": "Broadcast Channel",
						"channel": "WhatsApp",
						"whatsapp_account": wa_account or None,
						"whatsapp_template": template_name,
						"status": "Draft",
						"use_batched_enqueue": use_batched,
						"recipient_count": rec_count,
						"is_lead_automation_broadcast": 1,
						"lead_automation_rule": auto_name,
						"template_variables": json.dumps(body_params) if body_params else "{}",
					}
				],
			}
		)
		broadcast_doc.insert(ignore_permissions=True, ignore_links=True)

		if exec_scheduled_time:
			from msuite_campaigns.broadcast import hub

			launch_res = hub.launch(broadcast_doc.name)
			wa_res = (launch_res or {}).get("WhatsApp", {})
			if wa_res.get("error"):
				frappe.logger(LOGGER_NAME).error(
					f"[Lead Status Automation] Failed to launch Broadcast '{broadcast_doc.name}' for rule '{rule_name}': {wa_res['error']}"
				)
				return {
					"status": "error",
					"reason": f"launch_error: {wa_res['error']}",
					"broadcast": broadcast_doc.name,
					"bulk_message": broadcast_doc.name,
				}
			if wa_res.get("queued", 0) == 0:
				frappe.logger(LOGGER_NAME).warning(
					f"[Lead Status Automation] No recipients queued for Broadcast '{broadcast_doc.name}' on rule '{rule_name}'."
				)

		frappe.logger(LOGGER_NAME).info(
			f"[Lead Status Automation] Created Broadcast '{broadcast_doc.name}' for rule '{rule_name}'."
		)
		return {
			"status": "success",
			"broadcast": broadcast_doc.name,
			"bulk_message": broadcast_doc.name,
			"mode": "created",
		}

	except Exception as e:
		frappe.logger(LOGGER_NAME).error(
			f"[Lead Status Automation] Failed to create Broadcast for rule '{rule_name}': {e}",
			exc_info=True,
		)
		return {"status": "failed", "reason": f"broadcast_create_error: {str(e)}"}
