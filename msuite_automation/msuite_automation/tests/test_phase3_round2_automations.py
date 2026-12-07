# Copyright (c) 2026, MSuite and contributors
# For license information, please see license.txt

"""Phase 3 Round 2 tests for msuite_automation (M45 bounded get_automations + rate limit)."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

import frappe

from msuite_automation.msuite_automation.api import automations as api


class TestPhase3Round2Automations(unittest.TestCase):
	"""Tests for M45: get_automations pagination bounds, COUNT total_count, and rate limit."""

	def setUp(self):
		frappe.set_user("Administrator")

	def tearDown(self):
		frappe.db.rollback()
		frappe.local.request = None
		frappe.set_user("Administrator")

	def _create_automation(self, title: str):
		return frappe.get_doc(
			{
				"doctype": "Messaging Automation",
				"title": title,
				"disabled": 1,
				"triggers": [
					{
						"trigger_id": "t1",
						"trigger_type": "Field Change",
						"reference_doctype": "ToDo",
						"field": "status",
						"to_value": "Closed",
					}
				],
				"steps": [
					{
						"step_id": "s1",
						"step_type": "Send SMS",
						"sms_message": "hi",
					}
				],
				"edges": [{"source_id": "t1", "source_handle": "", "target_id": "s1"}],
			}
		).insert(ignore_permissions=True)

	def test_default_page_length_50_when_60_exist_and_zero_returns_50(self):
		for i in range(60):
			self._create_automation(f"ZZ R2 Auto {i:02d}")

		res_default = api.get_automations(search="ZZ R2 Auto")
		self.assertEqual(len(res_default["items"]), 50)
		self.assertEqual(res_default["total_count"], 60)

		res_zero = api.get_automations(search="ZZ R2 Auto", page_length=0)
		self.assertEqual(len(res_zero["items"]), 50)
		self.assertEqual(res_zero["total_count"], 60)

		res_filtered = api.get_automations(search="ZZ R2 Auto 0")
		self.assertEqual(res_filtered["total_count"], 10)
		self.assertEqual(len(res_filtered["items"]), 10)

	def test_page_length_clamp_matrix(self):
		cases = [
			(None, 50),
			("", 50),
			("abc", 50),
			(-5, 50),
			(0, 50),
			(1.9, 50),
			("30", 30),
			(200, 200),
			(201, 200),
			(10**12, 200),
		]
		real_get_all = frappe.get_all

		def fake_get_all(doctype, *args, **kwargs):
			if doctype != "Messaging Automation":
				return real_get_all(doctype, *args, **kwargs)
			fields = kwargs.get("fields") or []
			if fields and isinstance(fields[0], dict) and "COUNT" in fields[0]:
				return [{"n": 0}]
			return []

		for raw_limit, expected in cases:
			with self.subTest(raw_limit=raw_limit):
				with (
					patch("msuite_automation.msuite_automation.api.automations.check_read"),
					patch("frappe.get_all", side_effect=fake_get_all) as mock_get_all,
				):
					api.get_automations(page_length=raw_limit)
				ma_calls = [c for c in mock_get_all.call_args_list if c.args and c.args[0] == "Messaging Automation"]
				rows_kwargs = ma_calls[1].kwargs
				self.assertEqual(rows_kwargs["limit_page_length"], expected)

	def test_total_count_uses_sql_count_query(self):
		real_get_all = frappe.get_all

		def fake_get_all(doctype, *args, **kwargs):
			if doctype != "Messaging Automation":
				return real_get_all(doctype, *args, **kwargs)
			fields = kwargs.get("fields") or []
			if fields and isinstance(fields[0], dict) and "COUNT" in fields[0]:
				return [{"n": 42}]
			return []

		with (
			patch("msuite_automation.msuite_automation.api.automations.check_read"),
			patch("frappe.get_all", side_effect=fake_get_all) as mock_get_all,
		):
			res = api.get_automations()
		self.assertEqual(res["total_count"], 42)
		ma_calls = [c for c in mock_get_all.call_args_list if c.args and c.args[0] == "Messaging Automation"]
		count_kwargs = ma_calls[0].kwargs
		self.assertEqual(count_kwargs["fields"], [{"COUNT": "name", "as": "n"}])
		self.assertNotIn("pluck", count_kwargs)

	def test_rate_limited_per_user_and_fail_open_on_cache_error(self):
		frappe.local.request = MagicMock()
		counters: dict[str, int] = {}

		class FakeCache:
			def make_key(self, key, *args, **kwargs):
				return key.encode()

			def set(self, key, val, ex=None, nx=False):
				if nx and key in counters:
					return False
				counters[key] = val
				return True

			def incrby(self, key, amount=1):
				counters[key] = counters.get(key, 0) + amount
				return counters[key]

			def ttl(self, key):
				return 60

			def expire(self, key, ttl):
				return True

			def get_value(self, key, *args, **kwargs):
				return counters.get(key)

			def set_value(self, key, val, expires_in_sec=None, *args, **kwargs):
				counters[key] = val

			def pipeline(self):
				raise AttributeError("no pipeline")

		real_get_all = frappe.get_all

		def fake_get_all(doctype, *args, **kwargs):
			if doctype != "Messaging Automation":
				return real_get_all(doctype, *args, **kwargs)
			fields = kwargs.get("fields") or []
			if fields and isinstance(fields[0], dict) and "COUNT" in fields[0]:
				return [{"n": 0}]
			return []

		with (
			patch("msuite_automation.msuite_automation.api.automations.check_read"),
			patch("frappe.get_all", side_effect=fake_get_all),
			patch("frappe.rate_limiter.frappe.cache", FakeCache()),
			patch("msuite_core.utils.throttle.get_int_conf", return_value=60),
		):
			frappe.set_user("Administrator")
			for _ in range(60):
				api.get_automations()
			with self.assertRaises(frappe.RateLimitExceededError):
				api.get_automations()

			# Second user has an independent counter
			frappe.set_user("Guest")
			res = api.get_automations()
			self.assertEqual(res["items"], [])

		# Cache outage must fail open and not break the endpoint
		with (
			patch("msuite_automation.msuite_automation.api.automations.check_read"),
			patch("frappe.get_all", side_effect=fake_get_all),
			patch.object(frappe.cache, "expire", side_effect=ConnectionError("redis down")),
			patch.object(frappe.cache, "incrby", side_effect=ConnectionError("redis down")),
		):
			res_fail_open = api.get_automations()
			self.assertEqual(res_fail_open, {"items": [], "total_count": 0})
