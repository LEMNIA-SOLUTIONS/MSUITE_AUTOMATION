"""End-to-end proof through the public API: save, mask, round-trip, run, duplicate, delete (no frontend)."""

import json
import unittest
from unittest.mock import patch

import frappe

from msuite_automation.msuite_automation import constants as C
from msuite_automation.msuite_automation.api import automations as api
from msuite_automation.msuite_automation.engine import executor, triggers
from msuite_automation.msuite_automation.engine import webhook as W
from msuite_automation.msuite_automation.engine import webhook_request as R

URL = "https://hooks.example.com/e2e"
HEADER_SECRET = "Bearer E2E-HEADER-SECRET"
SIGNING_SECRET = "E2E-SIGNING-SECRET"
TITLE = "ZZ-WH-E2E"


def _doc_json() -> str:
	"""Return the JSON a client sends to save_automation: ToDo After Insert -> Send Webhook."""
	return json.dumps({
		"title": TITLE, "disabled": 0, "send_frequency": "Every time",
		"triggers": [{"trigger_id": "t1", "trigger_type": C.DOCUMENT_EVENT, "reference_doctype": "ToDo", "doc_event": "After Insert"}],
		"steps": [{
			"step_id": "s1", "step_type": C.SEND_WEBHOOK, "webhook_method": "POST", "webhook_url": URL,
			"webhook_body_mode": "Record snapshot", "webhook_signing_secret": SIGNING_SECRET,
			"webhook_headers": [{"header_name": "Authorization", "header_value": HEADER_SECRET}],
		}],
		"edges": [{"source_id": "t1", "source_handle": "", "target_id": "s1"}],
	})


class TestWebhookEndToEnd(unittest.TestCase):
	"""Public-API path only. HTTP is mocked."""

	def setUp(self):
		"""Mock HTTP and queueing. Track records for cleanup."""
		frappe.set_user("Administrator")
		self.names: list[str] = []
		self.todos: list[str] = []
		self.send = patch.object(W, "request_capped", return_value=(200, {}, b"ok")).start()
		patch.object(W, "validate_public_url", return_value=("hooks.example.com", ["93.184.216.34"])).start()
		patch.object(executor, "enqueue_safely").start()
		self.addCleanup(patch.stopall)

	def tearDown(self):
		"""Delete committed rows."""
		frappe.db.rollback()
		for name in self.names:
			frappe.db.delete(C.WEBHOOK_DELIVERY_DOCTYPE, {"automation": name})
			for run in frappe.get_all(C.RUN_DOCTYPE, filters={"automation": name}, pluck="name"):
				frappe.db.delete("Automation Run Path", {"parent": run})
				frappe.db.delete(C.RUN_DOCTYPE, {"name": run})
			if frappe.db.exists(C.DOCTYPE, name):
				frappe.delete_doc(C.DOCTYPE, name, ignore_permissions=True, force=True)
		for todo in self.todos:
			frappe.delete_doc("ToDo", todo, ignore_permissions=True, force=True)
		triggers.clear_cache()
		frappe.db.commit()

	def _save(self) -> str:
		"""Save through the API and remember the name."""
		name = api.save_automation(_doc_json())["name"]
		self.names.append(name)
		frappe.db.commit()
		return name

	def test_headers_and_secrets_survive_masking_round_trip_run_duplicate_and_delete(self):
		"""The header and both secrets reach the HTTP call, never leave the API unmasked, and are cleaned up."""
		name = self._save()

		shown = api.get_automation(name)
		blob = json.dumps(shown, default=str)
		self.assertNotIn("E2E-HEADER-SECRET", blob)
		self.assertNotIn("E2E-SIGNING-SECRET", blob)
		self.assertIn(C.WEBHOOK_SECRET_MASK, blob)

		api.save_automation(json.dumps(shown, default=str))  # the editor sends the masked document back
		frappe.db.commit()
		step = frappe.get_doc(C.DOCTYPE, name).steps[0]
		self.assertEqual(step.get_password("webhook_signing_secret"), SIGNING_SECRET)
		self.assertEqual(len(step.webhook_headers), 1)
		self.assertEqual(step.webhook_headers[0].header_name, "Authorization")
		self.assertEqual(step.webhook_headers[0].get_password("header_value"), HEADER_SECRET)

		todo = frappe.get_doc({"doctype": "ToDo", "description": "e2e"}).insert(ignore_permissions=True)
		self.todos.append(todo.name)
		frappe.db.commit()
		executor.run_automation(name, "t1", "ToDo", todo.name)
		self.assertEqual(self.send.call_count, 1)
		kwargs = self.send.call_args.kwargs
		self.assertEqual(kwargs["headers"], {"Authorization": HEADER_SECRET})
		self.assertEqual(kwargs["app_headers"][C.HDR_SIGNATURE], R.sign(SIGNING_SECRET, int(kwargs["app_headers"][C.HDR_TIMESTAMP]), kwargs["body"]))
		self.assertEqual(json.loads(kwargs["body"])["record"]["name"], todo.name)

		copy = api.duplicate_automation(name)["name"]
		self.names.append(copy)
		frappe.db.commit()
		copied = frappe.get_doc(C.DOCTYPE, copy).steps[0]
		self.assertEqual(copied.get_password("webhook_signing_secret"), SIGNING_SECRET)
		self.assertEqual(copied.webhook_headers[0].get_password("header_value"), HEADER_SECRET)

		header_rows = [h.name for h in step.webhook_headers]
		frappe.delete_doc(C.DOCTYPE, name, ignore_permissions=True, force=True)
		frappe.db.commit()
		self.assertFalse(frappe.db.exists("Automation Webhook Header", {"name": ["in", header_rows]}))
