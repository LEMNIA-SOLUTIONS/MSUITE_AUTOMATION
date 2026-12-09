"""Tests for webhook variable path reader (Task 9)."""

from __future__ import annotations

import unittest

from msuite_automation.msuite_automation.engine.webhook_vars import MISSING, read_path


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
