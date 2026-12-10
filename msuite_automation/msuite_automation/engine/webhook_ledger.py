"""Delivery ledger: one outbound webhook delivery is claimed in the database before the HTTP call.

The row name is the delivery key, so the primary key makes the claim atomic. No Redis is used:
a cache flush, a Redis restart or a rolled back run transaction cannot lose a claim.
See spec section 5.14.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

import frappe
from frappe.utils import add_to_date, get_datetime, now_datetime

from msuite_automation.msuite_automation.constants import (
	WEBHOOK_DELIVERY_DOCTYPE as DOCTYPE,
	WEBHOOK_FINISH_STATES,
	WEBHOOK_KEY_SEPARATOR,
	WEBHOOK_REASON_DUPLICATE,
	WEBHOOK_REASON_IN_FLIGHT,
	WEBHOOK_REASON_UNKNOWN,
	WEBHOOK_SENDING_STALE_SECONDS,
	WEBHOOK_STATE_FAILED,
	WEBHOOK_STATE_SENDING,
	WEBHOOK_STATE_SENT,
	WEBHOOK_STATE_UNKNOWN,
)

CLAIM_ATTEMPTS = 2  # one retry when log clearing removes the row between the insert error and the read


@dataclass(frozen=True)
class ClaimResult:
	"""Outcome of claim(): granted, or the reason it was not, and the attempt number."""

	granted: bool
	reason: str | None = None
	attempts: int = 0


def build_delivery_key(
	automation: str,
	step_id: str,
	reference_doctype: str,
	reference_name: str,
	event_version: str,
	discriminator: str = "",
	value: str = "",
) -> str:
	"""Build the delivery key of one event for one step.

	The key has no trigger id and no run name, so two triggers that match one save, and a new run
	for the same event, get the same key.

	Args:
		automation: Messaging Automation name.
		step_id: The Send Webhook step id.
		reference_doctype: DocType of the record the run is bound to.
		reference_name: Name of that record.
		event_version: Record version captured once at run start (see executor).
		discriminator: Trigger discriminator, if any.
		value: Trigger value, if any.

	Returns:
		str: 40-character SHA-1 hex digest.
	"""
	parts = (automation, step_id, reference_doctype, reference_name, event_version, discriminator, value)
	return hashlib.sha1(WEBHOOK_KEY_SEPARATOR.join(str(p or "") for p in parts).encode("utf-8")).hexdigest()


def claim(
	delivery_key: str,
	*,
	automation: str | None,
	step_id: str,
	reference_doctype: str,
	reference_name: str,
	run: str,
	is_user_retry: bool = False,
) -> ClaimResult:
	"""Claim a delivery before the HTTP call. Only a granted claim may send.

	Decision table (spec 5.14): new key is granted. Sent is a duplicate, always. A fresh Sending is
	in flight. A stale Sending becomes Unknown. Unknown is blocked unless is_user_retry, which
	reclaims it once. Failed is reclaimed.

	Args:
		delivery_key: Result of build_delivery_key().
		automation: Messaging Automation name (not validated as a link, the automation may be gone).
		step_id: The Send Webhook step id.
		reference_doctype: DocType of the bound record.
		reference_name: Name of the bound record.
		run: Name of the current Messaging Automation Run.
		is_user_retry: True when the run is a user retry (retry_run).

	Returns:
		ClaimResult: granted with the attempt number, or not granted with a reason constant.

	Raises:
		None. A lost race, including a database deadlock, is a result, not an error.

	Side Effects:
		Commits the caller's pending work first, then inserts or updates a ledger row and commits,
		so the claim outlives a later rollback of the run transaction.
	"""
	# Commit the caller's pending work first: a deadlock rolls back the whole transaction, and from here
	# on the transaction holds only ledger statements.
	frappe.db.commit()
	try:
		for _ in range(CLAIM_ATTEMPTS):
			if _insert_new(delivery_key, automation, step_id, reference_doctype, reference_name, run):
				frappe.db.commit()
				return ClaimResult(True, None, 1)
			row = frappe.db.get_value(DOCTYPE, delivery_key, ["state", "attempts", "claimed_at"], as_dict=True)
			if row is None:
				continue
			return _decide_existing(delivery_key, row, run, is_user_retry)
	except frappe.QueryDeadlockError:
		# Another connection holds the row and wins the race. This one is not granted.
		frappe.db.rollback()
	return ClaimResult(False, WEBHOOK_REASON_IN_FLIGHT, 0)


def finish(delivery_key: str, state: str, *, http_status: int | None = None, run: str) -> None:
	"""Record the end state of a delivery. A Sent row is never changed.

	Args:
		delivery_key: The ledger row name.
		state: One of Sent, Failed or Unknown.
		http_status: HTTP status of the response. None or 0 means there was no response (stored as 0, the Int column is NOT NULL).
		run: Name of the current run.

	Returns:
		None.

	Raises:
		ValueError: If state is not one of WEBHOOK_FINISH_STATES.

	Side Effects:
		Updates the ledger row and calls frappe.db.commit().
	"""
	if state not in WEBHOOK_FINISH_STATES:
		raise ValueError(f"Invalid delivery state: {state!r}")
	frappe.db.sql(
		f"update `tab{DOCTYPE}` set state=%s, http_status=%s, last_run=%s, finished_at=%s, modified=%s "
		"where name=%s and state != %s and last_run=%s",
		(state, int(http_status or 0), run, now_datetime(), now_datetime(), delivery_key, WEBHOOK_STATE_SENT, run),
	)
	frappe.db.commit()


def sent_step_ids(run_name: str) -> frozenset[str]:
	"""Return the step ids that have a Sent ledger row owned by a run.

	Args:
		run_name: A Messaging Automation Run name.

	Returns:
		frozenset[str]: Step ids whose first_run or last_run is run_name and whose state is Sent.
	"""
	if not run_name:
		return frozenset()
	return frozenset(
		frappe.db.sql_list(
			f"select distinct step_id from `tab{DOCTYPE}` where state=%s and (first_run=%s or last_run=%s)",
			(WEBHOOK_STATE_SENT, run_name, run_name),
		)
	)


def _insert_new(delivery_key, automation, step_id, reference_doctype, reference_name, run) -> bool:
	"""Insert a Sending row. Return False when the key already exists.

	A unique violation is a statement-level error, so it does not roll back the caller's transaction.
	"""
	doc = frappe.get_doc(
		{
			"doctype": DOCTYPE,
			"delivery_key": delivery_key,
			"automation": automation,
			"step_id": step_id,
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"state": WEBHOOK_STATE_SENDING,
			"attempts": 1,
			"first_run": run,
			"last_run": run,
			"claimed_at": now_datetime(),
		}
	)
	try:
		doc.insert(ignore_permissions=True, ignore_links=True)
	except frappe.DuplicateEntryError:
		return False
	return True


def _decide_existing(delivery_key: str, row, run: str, is_user_retry: bool) -> ClaimResult:
	"""Apply the decision table to an existing ledger row."""
	state = row.state
	if state == WEBHOOK_STATE_SENT:
		return ClaimResult(False, WEBHOOK_REASON_DUPLICATE, row.attempts)
	if state == WEBHOOK_STATE_FAILED:
		return _reclaim(delivery_key, WEBHOOK_STATE_FAILED, run)
	if state == WEBHOOK_STATE_SENDING:
		stale_before = add_to_date(now_datetime(), seconds=-WEBHOOK_SENDING_STALE_SECONDS)
		if row.claimed_at and get_datetime(row.claimed_at) > stale_before:
			return ClaimResult(False, WEBHOOK_REASON_IN_FLIGHT, row.attempts)
		_mark_unknown(delivery_key)
		state = WEBHOOK_STATE_UNKNOWN
	if state == WEBHOOK_STATE_UNKNOWN:
		if is_user_retry:
			return _reclaim(delivery_key, WEBHOOK_STATE_UNKNOWN, run)
		return ClaimResult(False, WEBHOOK_REASON_UNKNOWN, row.attempts)
	return ClaimResult(False, WEBHOOK_REASON_IN_FLIGHT, row.attempts)


def _mark_unknown(delivery_key: str) -> None:
	"""Turn a stale Sending row into Unknown (a worker died during the call)."""
	frappe.db.sql(
		f"update `tab{DOCTYPE}` set state=%s, modified=%s where name=%s and state=%s",
		(WEBHOOK_STATE_UNKNOWN, now_datetime(), delivery_key, WEBHOOK_STATE_SENDING),
	)
	frappe.db.commit()


def _reclaim(delivery_key: str, from_state: str, run: str) -> ClaimResult:
	"""Move a row from from_state to Sending in one UPDATE. Only the winner of a race is granted."""
	frappe.db.sql(
		f"update `tab{DOCTYPE}` set state=%s, attempts=attempts+1, last_run=%s, claimed_at=%s, "
		"finished_at=NULL, modified=%s where name=%s and state=%s",
		(WEBHOOK_STATE_SENDING, run, now_datetime(), now_datetime(), delivery_key, from_state),
	)
	if not frappe.db.sql("select row_count()")[0][0]:
		return ClaimResult(False, WEBHOOK_REASON_IN_FLIGHT, 0)
	frappe.db.commit()
	attempts = frappe.db.get_value(DOCTYPE, delivery_key, "attempts")
	return ClaimResult(True, None, int(attempts or 0))
