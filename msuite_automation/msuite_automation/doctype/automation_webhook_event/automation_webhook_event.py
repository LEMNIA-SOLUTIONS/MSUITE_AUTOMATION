import frappe
from frappe.model.document import Document


class AutomationWebhookEvent(Document):
	"""One inbound webhook delivery stored as a record, so a run can bind to it."""

	pass


def on_doctype_update() -> None:
	"""Create the unique index on (hook_id, delivery_id).

	Rows with no explicit delivery id keep delivery_id NULL, and MariaDB allows many NULLs
	in a unique index, so only an explicit repeated delivery id is rejected.

	Raises:
		None.

	Side effects:
		Modifies the MariaDB schema of tabAutomation Webhook Event (idempotent).
	"""
	frappe.db.add_unique("Automation Webhook Event", ["hook_id", "delivery_id"])
