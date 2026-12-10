"""One-time idempotent patch to remove orphaned webhook nested rows and __Auth entries."""

from __future__ import annotations

import frappe


def execute() -> None:
	"""Delete orphaned Automation Webhook Header and Mapping rows and their __Auth entries.

	Args:
		None.

	Returns:
		None.

	Raises:
		None.

	Side Effects:
		Deletes orphan rows from ``tabAutomation Webhook Header``, ``tabAutomation Webhook Mapping``,
		and corresponding ``__Auth`` rows.
	"""
	for doctype, has_auth in (
		("Automation Webhook Header", True),
		("Automation Webhook Mapping", False),
	):
		orphans = frappe.db.sql(
			f"""
			select c.name
			from `tab{doctype}` c
			where not (
				(c.parenttype = 'Automation Step' and exists (select 1 from `tabAutomation Step` s where s.name = c.parent))
				or (c.parenttype = 'Automation Trigger' and exists (select 1 from `tabAutomation Trigger` t where t.name = c.parent))
			)
			""",
			pluck=True,
		)
		if not orphans:
			continue
		for name in orphans:
			frappe.delete_doc(doctype, name, ignore_permissions=True, force=True)
		if has_auth:
			frappe.db.delete("__Auth", {"doctype": doctype, "name": ("in", orphans)})
