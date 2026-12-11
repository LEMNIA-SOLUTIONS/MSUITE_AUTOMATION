"""Automations waiting on an Instagram consent reply. The Inbox tells this app when one changes."""

from __future__ import annotations

from msuite_core.constants import IG_CONSENT_DOCTYPE


def wake_document_waits(doctype: str, names: list[str]) -> None:
	"""Check the automations waiting on these documents."""
	from msuite_automation.msuite_automation.constants import QUEUE_SHORT
	from msuite_automation.msuite_automation.engine import executor, triggers

	if doctype not in triggers.get_watch_map():
		return

	for name in names:
		if not name:
			continue
		executor.enqueue_safely(
			triggers.CHECK_EVENT_WAITS_PATH,
			queue=QUEUE_SHORT,
			job_id=f"check_event_waits:{doctype}:{name}",
			deduplicate=True,
			doctype=doctype,
			name=name,
		)


def wake_waits(names: list[str]) -> None:
	"""Check the automations waiting on these Instagram Consent Response rows."""
	wake_document_waits(IG_CONSENT_DOCTYPE, names)
