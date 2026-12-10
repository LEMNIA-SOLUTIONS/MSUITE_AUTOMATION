from frappe.model.document import Document


class AutomationWebhookDelivery(Document):
	"""Ledger row that claims one outbound delivery before the HTTP call, so one event makes at most one request."""

	pass
