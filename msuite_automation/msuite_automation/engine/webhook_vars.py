"""Safe path reader, variable mapping, and graph availability helpers for webhook variables."""

from __future__ import annotations

import json
import re

import frappe

from msuite_automation.msuite_automation.constants import (
	DOCTYPE,
	SEND_WEBHOOK,
	WEBHOOK_MAX_VAR_CHARS,
	WEBHOOK_TRIGGER,
)
from msuite_automation.msuite_automation.engine.graph import Graph, g

MISSING = object()
VAR_PREFIX = "$var."
WEBHOOK_VAR_NAME_RE = r"^[A-Za-z_][A-Za-z0-9_]{0,63}$"
_VAR_NAME_PATTERN = re.compile(WEBHOOK_VAR_NAME_RE)
_HTTP_OK_MIN = 200
_HTTP_OK_MAX = 299


def read_path(data, path: str | None):
	"""Read a dotted key / integer index path from a JSON-like dict/list structure.

	Args:
		data: Root dict or list to traverse.
		path: Dotted path string (e.g. ``"meta.id"`` or ``"items.0.name"``).

	Returns:
		Any: The resolved value (including falsy values like ``0``, ``False``, ``""``,
			or ``None``), or ``MISSING`` if the path is invalid or not found.

	Raises:
		None.

	Side Effects:
		None.
	"""
	if not path or not isinstance(path, str) or not isinstance(data, (dict, list)):
		return MISSING

	segments = path.split(".")
	if any(seg == "" for seg in segments):
		return MISSING

	cur = data
	for seg in segments:
		if isinstance(cur, dict):
			if seg not in cur:
				return MISSING
			cur = cur[seg]
		elif isinstance(cur, list):
			if not seg.isdigit():
				return MISSING
			idx = int(seg)
			if idx < 0 or idx >= len(cur):
				return MISSING
			cur = cur[idx]
		else:
			return MISSING
	return cur


def is_valid_var_name(name: str | None) -> bool:
	"""Return True when ``name`` matches ``WEBHOOK_VAR_NAME_RE``.

	Args:
		name: Candidate variable name string.

	Returns:
		bool: True if valid identifier within 64 characters.

	Raises:
		None.

	Side Effects:
		None.
	"""
	return isinstance(name, str) and bool(_VAR_NAME_PATTERN.fullmatch(name))


def is_valid_json_path(path: str | None) -> bool:
	"""Return True when ``path`` is a non-empty dotted path with no empty segments.

	Args:
		path: Candidate JSON path string.

	Returns:
		bool: True if valid, False otherwise.

	Raises:
		None.

	Side Effects:
		None.
	"""
	if not isinstance(path, str) or not path:
		return False
	return all(seg != "" for seg in path.split("."))


def parse_var_ref(field: str | None) -> str | None:
	"""Extract the variable name from a ``$var.<name>`` reference, or None if not a var ref.

	Args:
		field: Field or value string to inspect.

	Returns:
		str | None: Variable name without the ``$var.`` prefix, or None.

	Raises:
		None.

	Side Effects:
		None.
	"""
	if isinstance(field, str) and field.startswith(VAR_PREFIX):
		return field[len(VAR_PREFIX):]
	return None


def _coerce_mapped_value(val) -> str | int | float | bool:
	"""Coerce a resolved JSON value into a bounded scalar for ``run.context['vars']``."""
	if val is None:
		return ""
	if isinstance(val, bool):
		return val
	if isinstance(val, (int, float)):
		return val
	if isinstance(val, (list, dict)):
		return json.dumps(val, ensure_ascii=False, separators=(",", ":"))[:WEBHOOK_MAX_VAR_CHARS]
	return str(val)[:WEBHOOK_MAX_VAR_CHARS]


def apply_mappings(mappings, data: object) -> dict[str, str | int | float | bool]:
	"""Apply ``Automation Webhook Mapping`` rows to a JSON-like payload or response.

	Missing paths fall back to ``fallback_value`` (or ``""``). Lists and dicts are
	JSON-encoded; all string values are truncated to ``WEBHOOK_MAX_VAR_CHARS``.

	Args:
		mappings: Iterable of mapping rows/dicts with ``json_path``, ``variable_name``,
			and optional ``fallback_value``.
		data: Parsed JSON object or array.

	Returns:
		dict[str, str | int | float | bool]: Extracted variable values keyed by ``variable_name``.

	Raises:
		None.

	Side Effects:
		None.
	"""
	out: dict[str, str | int | float | bool] = {}
	for row in mappings or []:
		var_name = str(g(row, "variable_name") or "").strip()
		if not var_name:
			continue
		path = g(row, "json_path")
		val = read_path(data, path)
		if val is MISSING:
			fb = g(row, "fallback_value")
			out[var_name] = ("" if fb is None else str(fb))[:WEBHOOK_MAX_VAR_CHARS]
		else:
			out[var_name] = _coerce_mapped_value(val)
	return out


def _is_json_content_type(headers) -> bool:
	"""Return True when ``Content-Type`` header contains ``json`` (case-insensitive)."""
	if not headers:
		return False
	for key, val in headers.items():
		if str(key).lower() == "content-type":
			return "json" in str(val or "").lower()
	return False


def extract_response_vars(
	mappings,
	status: int | None,
	response_headers,
	body: bytes | None,
) -> dict[str, str | int | float | bool]:
	"""Extract mapped variables from a 2xx JSON HTTP response.

	Non-2xx statuses, non-JSON Content-Type, empty bodies, or invalid JSON return ``{}``
	without raising.

	Args:
		mappings: Step ``webhook_mappings`` rows.
		status: HTTP status code, or None.
		response_headers: Response header mapping.
		body: Raw response body bytes.

	Returns:
		dict[str, str | int | float | bool]: Mapped variables, or ``{}``.

	Raises:
		None.

	Side Effects:
		None.
	"""
	if not mappings or status is None or not (_HTTP_OK_MIN <= status <= _HTTP_OK_MAX):
		return {}
	if not body or not _is_json_content_type(response_headers):
		return {}
	try:
		parsed = json.loads(body.decode("utf-8"))
	except (UnicodeDecodeError, ValueError, TypeError):
		return {}
	return apply_mappings(mappings, parsed)


def extract_inbound_vars(trigger, event_doc) -> dict[str, str | int | float | bool]:
	"""Apply an inbound Webhook trigger's mappings to an ``Automation Webhook Event`` payload.

	Args:
		trigger: Automation Trigger row or dict.
		event_doc: ``Automation Webhook Event`` doc or dict with ``payload``.

	Returns:
		dict[str, str | int | float | bool]: Mapped variables, or ``{}``.

	Raises:
		None.

	Side Effects:
		None.
	"""
	mappings = g(trigger, "webhook_mappings") or []
	if not mappings:
		return {}
	raw_payload = g(event_doc, "payload")
	if isinstance(raw_payload, (dict, list)):
		parsed = raw_payload
	elif isinstance(raw_payload, str) and raw_payload.strip():
		try:
			parsed = json.loads(raw_payload)
		except ValueError:
			return {}
	else:
		parsed = {}
	return apply_mappings(mappings, parsed)


def available_variables(triggers, steps, edges, node_id: str) -> list[str]:
	"""Return sorted variable names set by any trigger or Send Webhook step that can reach ``node_id``.

	Args:
		triggers: Automation Trigger rows/dicts.
		steps: Automation Step rows/dicts.
		edges: Automation Edge rows/dicts.
		node_id: Target node ID (step_id or trigger_id) to inspect.

	Returns:
		list[str]: Sorted unique variable names available before ``node_id``.

	Raises:
		None.

	Side Effects:
		None.
	"""
	if not node_id:
		return []
	graph = Graph(triggers, steps, edges)
	names: set[str] = set()
	for tid, trig in graph.triggers.items():
		if g(trig, "trigger_type") != WEBHOOK_TRIGGER:
			continue
		if node_id in graph.reachable(tid):
			for m in g(trig, "webhook_mappings") or []:
				vname = str(g(m, "variable_name") or "").strip()
				if vname:
					names.add(vname)
	for sid, step in graph.steps.items():
		if g(step, "step_type") != SEND_WEBHOOK:
			continue
		if node_id in graph.reachable(sid):
			for m in g(step, "webhook_mappings") or []:
				vname = str(g(m, "variable_name") or "").strip()
				if vname:
					names.add(vname)
	return sorted(names)


@frappe.whitelist()
def get_available_variables(name: str | None = None, doc: str | None = None, node_id: str = "") -> list[str]:
	"""Return sorted ``$var.`` variable names set upstream of ``node_id`` in an automation graph.

	Args:
		name: Optional saved Messaging Automation document name.
		doc: Optional unsaved automation JSON string or dict (overrides saved doc when provided).
		node_id: Target step_id or node_id in the graph.

	Returns:
		list[str]: Sorted variable names available to ``node_id``.

	Raises:
		frappe.PermissionError: If the caller lacks read permission on Messaging Automation.

	Side Effects:
		Reads Messaging Automation from the database when ``doc`` is not provided.
	"""
	frappe.has_permission(DOCTYPE, "read", throw=True)
	if doc:
		try:
			data = json.loads(doc) if isinstance(doc, str) else dict(doc)
		except (ValueError, TypeError):
			return []
		if not isinstance(data, dict):
			return []
		doc_name = name or data.get("name")
		if doc_name and frappe.db.exists(DOCTYPE, doc_name):
			frappe.has_permission(DOCTYPE, "read", doc=doc_name, throw=True)
		return available_variables(
			data.get("triggers") or [],
			data.get("steps") or [],
			data.get("edges") or [],
			node_id,
		)
	if name and frappe.db.exists(DOCTYPE, name):
		frappe.has_permission(DOCTYPE, "read", doc=name, throw=True)
		auto_doc = frappe.get_doc(DOCTYPE, name)
		return available_variables(auto_doc.triggers, auto_doc.steps, auto_doc.edges, node_id)
	return []
