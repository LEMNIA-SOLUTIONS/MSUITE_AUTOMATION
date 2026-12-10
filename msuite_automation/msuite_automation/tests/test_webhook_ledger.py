"""Tests for the webhook delivery ledger: atomic claim, states, and no Redis dependency."""

import inspect
import threading
import unittest
from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, now_datetime

from msuite_automation.msuite_automation import constants as C
from msuite_automation.msuite_automation.engine import channels, triggers
from msuite_automation.msuite_automation.engine import webhook_ledger as L

KEY_PREFIX = "zz_ledger_test_"
CLAIM_ARGS = {"automation": None, "step_id": "s1", "reference_doctype": "Social Mention", "reference_name": "SM-1"}
KEY_ARGS = ("AUT-1", "s1", "Social Mention", "SM-1", "2026-12-09 10:00:00.000001")
THREAD_TIMEOUT_SECONDS = 20


def _key(suffix: str) -> str:
	"""Return a test delivery key that tearDown deletes."""
	return f"{KEY_PREFIX}{suffix}"


def _row(key: str) -> dict | None:
	"""Read one ledger row as a dict, or None."""
	return frappe.db.get_value(C.WEBHOOK_DELIVERY_DOCTYPE, key, ["state", "attempts", "http_status", "first_run", "last_run"], as_dict=True)


def _set(key: str, **values) -> None:
	"""Write ledger columns directly and commit, to stage a state for a test."""
	frappe.db.set_value(C.WEBHOOK_DELIVERY_DOCTYPE, key, values, update_modified=False)
	frappe.db.commit()


def _claim_in_thread(site, sites_path, key, barrier, results, index):
	"""Claim from a separate DB connection after all threads reach the barrier."""
	frappe.init(site=site, sites_path=sites_path)
	frappe.connect()
	try:
		barrier.wait(timeout=THREAD_TIMEOUT_SECONDS)
		results[index] = L.claim(key, run=f"run-{index}", **CLAIM_ARGS)
	finally:
		frappe.destroy()


class TestWebhookLedger(unittest.TestCase):
	"""Ledger behavior from spec section 5.14."""

	def tearDown(self):
		"""Delete committed test rows (claim commits, so rollback is not enough)."""
		frappe.db.rollback()
		frappe.db.delete(C.WEBHOOK_DELIVERY_DOCTYPE, {"name": ["like", f"{KEY_PREFIX}%"]})
		frappe.db.commit()

	# ── key ────────────────────────────────────────────────────────────────
	def test_key_is_stable_and_component_sensitive(self):
		"""Same inputs give the same 40-char key. Changing any one input changes it."""
		base = L.build_delivery_key(*KEY_ARGS)
		self.assertEqual(base, L.build_delivery_key(*KEY_ARGS))
		self.assertEqual(len(base), 40)
		for index in range(len(KEY_ARGS)):
			changed = list(KEY_ARGS)
			changed[index] = changed[index] + "x"
			self.assertNotEqual(base, L.build_delivery_key(*changed), f"component {index}")
		self.assertNotEqual(base, L.build_delivery_key(*KEY_ARGS, discriminator="d"))
		self.assertNotEqual(base, L.build_delivery_key(*KEY_ARGS, value="v"))

	def test_key_has_no_trigger_or_run_parameter(self):
		"""Two triggers or two runs for one event must share a key."""
		params = list(inspect.signature(L.build_delivery_key).parameters)
		self.assertEqual(params, ["automation", "step_id", "reference_doctype", "reference_name", "event_version", "discriminator", "value"])

	def test_key_joins_without_ambiguity(self):
		"""Moving text across a component boundary changes the key."""
		first = L.build_delivery_key("ab", "c", "D", "N", "v")
		second = L.build_delivery_key("a", "bc", "D", "N", "v")
		third = L.build_delivery_key("a|b", "c", "D", "N", "v")
		fourth = L.build_delivery_key("a", "b|c", "D", "N", "v")
		self.assertEqual(len({first, second, third, fourth}), 4)

	# ── claim ──────────────────────────────────────────────────────────────
	def test_claim_new_key_grants_and_commits(self):
		"""A new key is granted, stored as Sending, attempts 1, and survives a rollback."""
		key = _key("new")
		result = L.claim(key, run="RUN-1", **CLAIM_ARGS)
		self.assertTrue(result.granted)
		self.assertIsNone(result.reason)
		self.assertEqual(result.attempts, 1)
		frappe.db.rollback()
		row = _row(key)
		self.assertEqual((row.state, row.attempts, row.first_run, row.last_run), (C.WEBHOOK_STATE_SENDING, 1, "RUN-1", "RUN-1"))

	def test_claim_after_sent_is_duplicate(self):
		"""A Sent delivery is never granted again."""
		key = _key("sent")
		L.claim(key, run="RUN-1", **CLAIM_ARGS)
		L.finish(key, C.WEBHOOK_STATE_SENT, http_status=200, run="RUN-1")
		result = L.claim(key, run="RUN-2", **CLAIM_ARGS)
		self.assertFalse(result.granted)
		self.assertEqual(result.reason, C.WEBHOOK_REASON_DUPLICATE)

	def test_sent_is_never_reclaimed_even_on_user_retry(self):
		"""retry_run cannot resend a Sent delivery (spec 5.14 rule 3)."""
		key = _key("sent_retry")
		L.claim(key, run="RUN-1", **CLAIM_ARGS)
		L.finish(key, C.WEBHOOK_STATE_SENT, http_status=204, run="RUN-1")
		result = L.claim(key, run="RUN-2", is_user_retry=True, **CLAIM_ARGS)
		self.assertFalse(result.granted)
		self.assertEqual(result.reason, C.WEBHOOK_REASON_DUPLICATE)
		self.assertEqual(_row(key).attempts, 1)

	def test_claim_while_sending_is_in_flight(self):
		"""A fresh Sending row means a request is in flight."""
		key = _key("flight")
		L.claim(key, run="RUN-1", **CLAIM_ARGS)
		_set(key, claimed_at=add_to_date(now_datetime(), seconds=-(C.WEBHOOK_SENDING_STALE_SECONDS - 60)))
		result = L.claim(key, run="RUN-2", **CLAIM_ARGS)
		self.assertFalse(result.granted)
		self.assertEqual(result.reason, C.WEBHOOK_REASON_IN_FLIGHT)
		self.assertEqual(_row(key).state, C.WEBHOOK_STATE_SENDING)

	def test_stale_sending_becomes_unknown(self):
		"""A Sending row older than the stale limit means a worker died. It becomes Unknown."""
		key = _key("stale")
		L.claim(key, run="RUN-1", **CLAIM_ARGS)
		_set(key, claimed_at=add_to_date(now_datetime(), seconds=-(C.WEBHOOK_SENDING_STALE_SECONDS + 60)))
		result = L.claim(key, run="RUN-2", **CLAIM_ARGS)
		self.assertFalse(result.granted)
		self.assertEqual(result.reason, C.WEBHOOK_REASON_UNKNOWN)
		self.assertEqual(_row(key).state, C.WEBHOOK_STATE_UNKNOWN)

	def test_unknown_needs_user_retry_and_is_reclaimed_once(self):
		"""Unknown blocks automatic calls. A user retry reclaims it once with attempts + 1."""
		key = _key("unknown")
		L.claim(key, run="RUN-1", **CLAIM_ARGS)
		L.finish(key, C.WEBHOOK_STATE_UNKNOWN, run="RUN-1")
		plain = L.claim(key, run="RUN-2", **CLAIM_ARGS)
		self.assertFalse(plain.granted)
		self.assertEqual(plain.reason, C.WEBHOOK_REASON_UNKNOWN)
		retry = L.claim(key, run="RUN-3", is_user_retry=True, **CLAIM_ARGS)
		self.assertTrue(retry.granted)
		self.assertEqual(retry.attempts, 2)
		again = L.claim(key, run="RUN-4", is_user_retry=True, **CLAIM_ARGS)
		self.assertFalse(again.granted)
		self.assertEqual(again.reason, C.WEBHOOK_REASON_IN_FLIGHT)
		row = _row(key)
		self.assertEqual((row.state, row.attempts, row.first_run, row.last_run), (C.WEBHOOK_STATE_SENDING, 2, "RUN-1", "RUN-3"))

	def test_failed_is_reclaimed_with_attempts_plus_one(self):
		"""A Failed delivery (safe retry) is reclaimed by the same or a later run."""
		key = _key("failed")
		L.claim(key, run="RUN-1", **CLAIM_ARGS)
		L.finish(key, C.WEBHOOK_STATE_FAILED, http_status=429, run="RUN-1")
		result = L.claim(key, run="RUN-1", **CLAIM_ARGS)
		self.assertTrue(result.granted)
		self.assertEqual(result.attempts, 2)
		self.assertEqual(_row(key).state, C.WEBHOOK_STATE_SENDING)

	def test_claim_survives_row_deleted_between_insert_and_read(self):
		"""If log clearing removes the row after the duplicate error, claim inserts again."""
		key = _key("vanish")
		L.claim(key, run="RUN-1", **CLAIM_ARGS)
		real = frappe.db.get_value
		calls = {"n": 0}

		def vanishing(*args, **kwargs):
			"""Return None once for the ledger read, then act normally."""
			if args and args[0] == C.WEBHOOK_DELIVERY_DOCTYPE and calls["n"] == 0:
				calls["n"] += 1
				frappe.db.delete(C.WEBHOOK_DELIVERY_DOCTYPE, {"name": key})
				return None
			return real(*args, **kwargs)

		with patch.object(frappe.db, "get_value", side_effect=vanishing):
			result = L.claim(key, run="RUN-2", **CLAIM_ARGS)
		self.assertTrue(result.granted)

	def test_deadlock_is_a_lost_race_not_an_error(self):
		"""A DB deadlock on the reclaim UPDATE returns in-flight, never raises, and keeps the caller's earlier writes."""
		key = _key("deadlock")
		L.claim(key, run="RUN-1", **CLAIM_ARGS)
		L.finish(key, C.WEBHOOK_STATE_FAILED, http_status=503, run="RUN-1")
		pending = _key("pending_work")  # the caller's own uncommitted write, like the run row in a live run
		frappe.get_doc({"doctype": C.WEBHOOK_DELIVERY_DOCTYPE, "delivery_key": pending, "state": C.WEBHOOK_STATE_FAILED}).insert(ignore_permissions=True)
		real_sql = frappe.db.sql

		def deadlocking(query, *args, **kwargs):
			"""Raise a deadlock for the ledger UPDATE only."""
			if isinstance(query, str) and query.lstrip().lower().startswith("update") and "Automation Webhook Delivery" in query:
				raise frappe.QueryDeadlockError("simulated deadlock")
			return real_sql(query, *args, **kwargs)

		with patch.object(frappe.db, "sql", side_effect=deadlocking):
			result = L.claim(key, run="RUN-2", **CLAIM_ARGS)
		self.assertFalse(result.granted)
		self.assertEqual(result.reason, C.WEBHOOK_REASON_IN_FLIGHT)
		self.assertEqual(_row(key).state, C.WEBHOOK_STATE_FAILED)
		self.assertIsNotNone(_row(pending), "the deadlock rollback must not discard the caller's earlier writes")

	# ── concurrency ────────────────────────────────────────────────────────
	def _race(self, key: str, workers: int = 2) -> list:
		"""Run claim() from several DB connections at once and return the results."""
		site, sites_path = frappe.local.site, frappe.local.sites_path
		barrier = threading.Barrier(workers)
		results: list = [None] * workers
		threads = [threading.Thread(target=_claim_in_thread, args=(site, sites_path, key, barrier, results, i)) for i in range(workers)]
		for thread in threads:
			thread.start()
		for thread in threads:
			thread.join(timeout=THREAD_TIMEOUT_SECONDS)
		return results

	def test_concurrent_claims_on_new_key_have_one_winner(self):
		"""Two connections claiming the same new key: exactly one is granted."""
		results = self._race(_key("race_new"))
		self.assertTrue(all(r is not None for r in results), results)
		self.assertEqual(sum(1 for r in results if r.granted), 1)

	def test_concurrent_claims_on_failed_key_have_one_winner(self):
		"""Two connections reclaiming one Failed row: exactly one is granted, attempts is 2."""
		key = _key("race_failed")
		L.claim(key, run="RUN-0", **CLAIM_ARGS)
		L.finish(key, C.WEBHOOK_STATE_FAILED, http_status=503, run="RUN-0")
		results = self._race(key)
		self.assertTrue(all(r is not None for r in results), results)
		self.assertEqual(sum(1 for r in results if r.granted), 1)
		self.assertEqual(_row(key).attempts, 2)

	# ── finish ─────────────────────────────────────────────────────────────
	def test_finish_records_state_status_and_commits(self):
		"""finish stores the state, status and last run, and survives a rollback."""
		key = _key("finish")
		L.claim(key, run="RUN-1", **CLAIM_ARGS)
		L.finish(key, C.WEBHOOK_STATE_FAILED, http_status=404, run="RUN-1")
		frappe.db.rollback()
		row = _row(key)
		self.assertEqual((row.state, row.http_status, row.last_run), (C.WEBHOOK_STATE_FAILED, 404, "RUN-1"))
		self.assertIsNotNone(frappe.db.get_value(C.WEBHOOK_DELIVERY_DOCTYPE, key, "finished_at"))

	def test_finish_rejects_sending_and_unknown_states(self):
		"""Only Sent, Failed or Unknown are valid end states."""
		key = _key("finish_bad")
		L.claim(key, run="RUN-1", **CLAIM_ARGS)
		for bad in (C.WEBHOOK_STATE_SENDING, "Done", "", None):
			with self.assertRaises(ValueError, msg=repr(bad)):
				L.finish(key, bad, run="RUN-1")

	def test_finish_does_not_downgrade_sent(self):
		"""A late finish cannot turn Sent back into Failed or Unknown."""
		key = _key("finish_sent")
		L.claim(key, run="RUN-1", **CLAIM_ARGS)
		L.finish(key, C.WEBHOOK_STATE_SENT, http_status=200, run="RUN-1")
		L.finish(key, C.WEBHOOK_STATE_UNKNOWN, run="RUN-2")
		self.assertEqual(_row(key).state, C.WEBHOOK_STATE_SENT)

	def test_finish_can_resolve_a_row_marked_unknown_by_the_sweeper(self):
		"""A slow worker that finally gets a 2xx can still record Sent after Unknown."""
		key = _key("late")
		L.claim(key, run="RUN-1", **CLAIM_ARGS)
		_set(key, state=C.WEBHOOK_STATE_UNKNOWN)
		L.finish(key, C.WEBHOOK_STATE_SENT, http_status=200, run="RUN-1")
		self.assertEqual(_row(key).state, C.WEBHOOK_STATE_SENT)

	# ── sent_step_ids ──────────────────────────────────────────────────────
	def test_sent_step_ids_returns_only_sent_rows_of_that_run(self):
		"""Only Sent rows whose first or last run is the run, as a frozenset of step ids."""
		sent_first, sent_last, failed, other = _key("s_first"), _key("s_last"), _key("s_failed"), _key("s_other")
		for key, step, run in ((sent_first, "a", "RUN-1"), (sent_last, "b", "RUN-0"), (failed, "c", "RUN-1"), (other, "d", "RUN-9")):
			L.claim(key, run=run, **{**CLAIM_ARGS, "step_id": step})
		L.finish(sent_first, C.WEBHOOK_STATE_SENT, http_status=200, run="RUN-1")
		L.finish(sent_last, C.WEBHOOK_STATE_FAILED, http_status=503, run="RUN-0")
		L.claim(sent_last, run="RUN-1", **{**CLAIM_ARGS, "step_id": "b"})
		L.finish(sent_last, C.WEBHOOK_STATE_SENT, http_status=200, run="RUN-1")
		L.finish(failed, C.WEBHOOK_STATE_FAILED, http_status=400, run="RUN-1")
		L.finish(other, C.WEBHOOK_STATE_SENT, http_status=200, run="RUN-9")
		self.assertEqual(L.sent_step_ids("RUN-1"), frozenset({"a", "b"}))
		self.assertEqual(L.sent_step_ids("RUN-NONE"), frozenset())
		self.assertEqual(L.sent_step_ids(""), frozenset())

	def test_stale_worker_cannot_overwrite_reclaimed_row(self):
		"""A stale worker finishing after another run reclaimed the row cannot overwrite last_run or state."""
		key = _key("stale_owner")
		L.claim(key, run="RUN-1", **CLAIM_ARGS)
		_set(key, claimed_at=add_to_date(now_datetime(), seconds=-(C.WEBHOOK_SENDING_STALE_SECONDS + 60)))
		reclaim = L.claim(key, run="RUN-2", is_user_retry=True, **CLAIM_ARGS)
		self.assertTrue(reclaim.granted)
		L.finish(key, C.WEBHOOK_STATE_FAILED, http_status=500, run="RUN-1")
		row = _row(key)
		self.assertEqual((row.state, row.last_run), (C.WEBHOOK_STATE_SENDING, "RUN-2"))
		L.finish(key, C.WEBHOOK_STATE_SENT, http_status=200, run="RUN-2")
		row = _row(key)
		self.assertEqual((row.state, row.last_run), (C.WEBHOOK_STATE_SENT, "RUN-2"))

	# ── redis independence and registration ────────────────────────────────
	def test_ledger_does_not_depend_on_the_redis_lock(self):
		"""The Redis lock is never used, and a cache clear between claims changes nothing."""
		key = _key("no_redis")
		with patch.object(channels, "acquire_lock", side_effect=AssertionError("redis lock used")):
			L.claim(key, run="RUN-1", **CLAIM_ARGS)
			L.finish(key, C.WEBHOOK_STATE_SENT, http_status=200, run="RUN-1")
			frappe.clear_cache()
			result = L.claim(key, run="RUN-2", **CLAIM_ARGS)
		self.assertFalse(result.granted)
		self.assertEqual(result.reason, C.WEBHOOK_REASON_DUPLICATE)

	def test_delivery_doctype_is_skipped_by_doc_events(self):
		"""Ledger writes must never start automations."""
		self.assertIn(C.WEBHOOK_DELIVERY_DOCTYPE, triggers.SKIP_DOCTYPES)
		self.assertIn(C.WEBHOOK_DELIVERY_DOCTYPE, triggers.WATCH_SKIP_DOCTYPES)
