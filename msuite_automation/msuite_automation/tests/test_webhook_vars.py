"""Tests for webhook variable path reader (Task 9)."""

from __future__ import annotations

import unittest

from msuite_automation.msuite_automation import constants as C
from msuite_automation.msuite_automation.engine.webhook_vars import (
	MISSING,
	VAR_PREFIX,
	apply_mappings,
	extract_response_vars,
	read_path,
)


class TestReadPath(unittest.TestCase):
	"""Verify dotted-key and integer-index path resolution in read_path."""

	def test_reads_nested_dict_and_list_index(self):
		"""Nested dicts and non-negative integer list indexes resolve cleanly."""
		data = {"user": {"name": "Ada", "tags": ["vip", {"code": 42}]}}
		self.assertEqual(read_path(data, "user.name"), "Ada")
		self.assertEqual(read_path(data, "user.tags.0"), "vip")
		self.assertEqual(read_path(data, "user.tags.1.code"), 42)

	def test_preserves_falsy_leaf_values(self):
		"""Zero, False, empty string, and None at the leaf are returned, not MISSING."""
		data = {"zero": 0, "flag": False, "empty": "", "nothing": None}
		self.assertEqual(read_path(data, "zero"), 0)
		self.assertIs(read_path(data, "flag"), False)
		self.assertEqual(read_path(data, "empty"), "")
		self.assertIsNone(read_path(data, "nothing"))

	def test_missing_keys_and_out_of_range_indexes(self):
		"""Missing keys, out-of-range indexes, and negative indexes return MISSING."""
		data = {"items": ["a", "b"]}
		self.assertIs(read_path(data, "missing"), MISSING)
		self.assertIs(read_path(data, "items.2"), MISSING)
		self.assertIs(read_path(data, "items.-1"), MISSING)
		self.assertIs(read_path(data, "items.foo"), MISSING)

	def test_scalar_or_none_in_middle_returns_missing(self):
		"""Traversing through None or a scalar returns MISSING."""
		data = {"a": None, "b": "text", "c": 123}
		self.assertIs(read_path(data, "a.x"), MISSING)
		self.assertIs(read_path(data, "b.0"), MISSING)
		self.assertIs(read_path(data, "c.x"), MISSING)

	def test_non_container_input_or_empty_path_returns_missing(self):
		"""Non-dict/list root or empty/malformed paths return MISSING."""
		self.assertIs(read_path(None, "a"), MISSING)
		self.assertIs(read_path("hello", "0"), MISSING)
		self.assertIs(read_path(123, "a"), MISSING)
		self.assertIs(read_path({"a": 1}, ""), MISSING)
		self.assertIs(read_path({"a": 1}, None), MISSING)
		self.assertIs(read_path({"a": {"b": 1}}, "a..b"), MISSING)
		self.assertIs(read_path({"a": 1}, ".a"), MISSING)
		self.assertIs(read_path({"a": 1}, "a."), MISSING)


class TestApplyMappings(unittest.TestCase):
	"""Verify apply_mappings value coercion, fallback, truncation, and extract_response_vars."""

	def test_var_prefix_constant(self):
		"""VAR_PREFIX is $var."""
		self.assertEqual(VAR_PREFIX, "$var.")

	def test_fallback_used_or_empty_string_when_missing(self):
		"""Missing paths use fallback_value when provided, else empty string."""
		mappings = [
			{"json_path": "data.missing", "variable_name": "a", "fallback_value": "default_val"},
			{"json_path": "data.also_missing", "variable_name": "b", "fallback_value": ""},
			{"json_path": "data.no_fb", "variable_name": "c"},
		]
		res = apply_mappings(mappings, {"data": {}})
		self.assertEqual(res, {"a": "default_val", "b": "", "c": ""})

	def test_scalar_types_bool_and_unicode(self):
		"""Strings, ints, floats, booleans, and unicode are preserved without stringifying scalars."""
		mappings = [
			{"json_path": "flag", "variable_name": "flag"},
			{"json_path": "count", "variable_name": "count"},
			{"json_path": "score", "variable_name": "score"},
			{"json_path": "greeting", "variable_name": "greeting"},
		]
		data = {"flag": False, "count": 42, "score": 3.5, "greeting": "Namaste 🙏"}
		res = apply_mappings(mappings, data)
		self.assertIs(res["flag"], False)
		self.assertEqual(res["count"], 42)
		self.assertNotIsInstance(res["count"], bool)
		self.assertEqual(res["score"], 3.5)
		self.assertEqual(res["greeting"], "Namaste 🙏")

	def test_dict_and_list_become_json_strings_and_strings_are_capped(self):
		"""Dicts and lists serialize to JSON strings; strings and fallbacks truncate to WEBHOOK_MAX_VAR_CHARS."""
		long_str = "x" * (C.WEBHOOK_MAX_VAR_CHARS + 250)
		long_fb = "y" * (C.WEBHOOK_MAX_VAR_CHARS + 50)
		mappings = [
			{"json_path": "obj", "variable_name": "obj_var"},
			{"json_path": "arr", "variable_name": "arr_var"},
			{"json_path": "big", "variable_name": "big_var"},
			{"json_path": "missing", "variable_name": "fb_var", "fallback_value": long_fb},
		]
		data = {"obj": {"k": "v", "u": "ü"}, "arr": [1, 2], "big": long_str}
		res = apply_mappings(mappings, data)
		self.assertEqual(res["obj_var"], '{"k":"v","u":"ü"}')
		self.assertEqual(res["arr_var"], "[1,2]")
		self.assertEqual(len(res["big_var"]), C.WEBHOOK_MAX_VAR_CHARS)
		self.assertEqual(len(res["fb_var"]), C.WEBHOOK_MAX_VAR_CHARS)

	def test_extract_response_vars_requires_2xx_and_json_content_type(self):
		"""Only 2xx responses with json Content-Type and valid JSON body yield variables."""
		mappings = [{"json_path": "data.risk", "variable_name": "risk"}]
		body = b'{"data":{"risk":12}}'
		self.assertEqual(
			extract_response_vars(mappings, 200, {"Content-Type": "application/json; charset=utf-8"}, body),
			{"risk": 12},
		)
		self.assertEqual(extract_response_vars(mappings, 200, {"content-type": "text/plain"}, body), {})
		self.assertEqual(extract_response_vars(mappings, 200, {"Content-Type": "application/json"}, b""), {})
		self.assertEqual(extract_response_vars(mappings, 200, {"Content-Type": "application/json"}, b"not-json"), {})
		self.assertEqual(extract_response_vars(mappings, 400, {"Content-Type": "application/json"}, body), {})
		self.assertEqual(extract_response_vars(mappings, 500, {"Content-Type": "application/json"}, body), {})


class TestGetAvailableVariables(unittest.TestCase):
	"""Verify get_available_variables handles malformed or non-object JSON safely."""

	def test_get_available_variables_non_object_json_returns_empty(self):
		"""Non-dict JSON inputs return [] without raising AttributeError."""
		from unittest.mock import patch
		from msuite_automation.msuite_automation.engine.webhook_vars import get_available_variables

		with patch("frappe.has_permission", return_value=True):
			for raw in ("[]", "123", '"x"', "null"):
				with self.subTest(raw=raw):
					self.assertEqual(get_available_variables(doc=raw, node_id="s1"), [])
