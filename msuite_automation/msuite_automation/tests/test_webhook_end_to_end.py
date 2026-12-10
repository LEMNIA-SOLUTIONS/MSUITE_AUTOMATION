"""End-to-end proof through the public API: save, mask, round-trip, run, duplicate, delete (no frontend)."""

import inspect
import json
import os
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import frappe
import frappe.app
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from msuite_automation.msuite_automation import constants as C
from msuite_automation.msuite_automation.api import automations as api
from msuite_automation.msuite_automation.api import webhooks as webhook_api
from msuite_automation.msuite_automation.engine import executor, triggers
from msuite_automation.msuite_automation.engine import webhook as W
from msuite_automation.msuite_automation.engine import webhook_request as R

URL = "https://hooks.example.com/e2e"
HEADER_SECRET = "Bearer E2E-HEADER-SECRET"
SIGNING_SECRET = "E2E-SIGNING-SECRET"
TITLE = "ZZ-WH-E2E"
IDEMPOTENCY_HEX_LEN = 40
MS_PER_SECOND = 1000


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
		self.mentions: list[str] = []
		self.events: list[str] = []
		self.outbox_rows: list[str] = []
		self._prev_request = getattr(frappe.local, "request", None)
		self.send = patch.object(W, "request_capped", return_value=(200, {}, b"ok")).start()
		patch.object(W, "validate_public_url", return_value=("hooks.example.com", ["93.184.216.34"])).start()
		self.enqueue = patch.object(executor, "enqueue_safely").start()
		self.addCleanup(patch.stopall)

	def tearDown(self):
		"""Delete committed rows."""
		frappe.db.rollback()
		frappe.set_user("Administrator")
		frappe.local.request = self._prev_request
		for ob in self.outbox_rows:
			frappe.db.delete(C.OUTBOX_DOCTYPE, {"name": ob})
		for ev in self.events:
			frappe.db.delete(C.WEBHOOK_EVENT_DOCTYPE, {"name": ev})
		for name in self.names:
			frappe.db.delete(C.WEBHOOK_DELIVERY_DOCTYPE, {"automation": name})
			frappe.db.delete(C.WEBHOOK_EVENT_DOCTYPE, {"automation": name})
			for run in frappe.get_all(C.RUN_DOCTYPE, filters={"automation": name}, pluck="name"):
				frappe.db.delete("Automation Run Path", {"parent": run})
				frappe.db.delete(C.RUN_DOCTYPE, {"name": run})
			if frappe.db.exists(C.DOCTYPE, name):
				frappe.delete_doc(C.DOCTYPE, name, ignore_permissions=True, force=True)
		for todo in self.todos:
			frappe.delete_doc("ToDo", todo, ignore_permissions=True, force=True)
		for mention in self.mentions:
			if frappe.db.exists("Social Mention", mention):
				frappe.delete_doc("Social Mention", mention, ignore_permissions=True, force=True)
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

	def _outbox_names_for(self, automation_name: str) -> list[str]:
		"""Return outbox row names captured via enqueue_safely whose payload targets automation_name."""
		names = []
		for call in self.enqueue.call_args_list:
			ob = call.kwargs.get("outbox")
			if not ob or ob in names:
				continue
			raw = frappe.db.get_value(C.OUTBOX_DOCTYPE, ob, "payload")
			if raw and json.loads(raw).get("name") == automation_name:
				names.append(ob)
				self.outbox_rows.append(ob)
		return names

	def _post_inbound_real(self, hook_id: str, secret: str, body_bytes: bytes) -> tuple[int, dict]:
		"""POST a signed JSON body through real Werkzeug Request + frappe.app.make_form_dict."""
		ts = str(int(time.time() * MS_PER_SECOND))
		sig = R.sign(secret, int(ts), body_bytes)
		prev_user = frappe.session.user
		frappe.set_user("Guest")
		env = EnvironBuilder(
			method="POST",
			path="/api/method/msuite_automation.msuite_automation.api.webhooks.receive",
			query_string={"hook": hook_id},
			data=body_bytes,
			content_type="application/json",
			headers={C.HDR_TIMESTAMP: ts, C.HDR_SIGNATURE: sig},
		).get_environ()
		request = Request(env)
		frappe.local.request = request
		frappe.app.make_form_dict(request)
		frappe.local.response = frappe._dict()
		frappe.local.request_ip = "203.0.113.10"
		try:
			out = webhook_api.receive()
			status = frappe.local.response.get("http_status_code", 200)
			return status, out
		finally:
			frappe.set_user(prev_user)
			frappe.local.request = self._prev_request

	def test_social_mention_insert_sends_exactly_one_request(self):
		"""Inserting a Social Mention runs the automation via outbox and sends once, even on replay."""
		doc_json = json.dumps({
			"title": f"{TITLE}-SM-{uuid4().hex[:6]}",
			"disabled": 0,
			"send_frequency": "Every time",
			"triggers": [{
				"trigger_id": "t1",
				"trigger_type": C.DOCUMENT_EVENT,
				"reference_doctype": "Social Mention",
				"doc_event": "After Insert",
			}],
			"steps": [{
				"step_id": "s1",
				"step_type": C.SEND_WEBHOOK,
				"webhook_method": "POST",
				"webhook_url": URL,
				"webhook_body_mode": C.WEBHOOK_BODY_MODE_SNAPSHOT,
				"webhook_signing_secret": SIGNING_SECRET,
			}],
			"edges": [{"source_id": "t1", "source_handle": "", "target_id": "s1"}],
		})
		name = api.save_automation(doc_json)["name"]
		self.names.append(name)
		triggers.clear_cache()
		frappe.db.commit()

		dedupe = f"instagram:comment_mention:e2e_{uuid4().hex[:10]}"
		mention_text = "Hello from @e2e_user!"
		mention = frappe.get_doc({
			"doctype": "Social Mention",
			"platform": "Instagram",
			"interaction_type": "comment_mention",
			"comment_id": dedupe.split(":")[-1],
			"post_id": "post_e2e_1",
			"dedupe_key": dedupe,
			"text": mention_text,
			"raw_payload": json.dumps({"private": "must_not_leak"}),
		}).insert(ignore_permissions=True)
		self.mentions.append(mention.name)
		frappe.db.commit()

		outboxes = self._outbox_names_for(name)
		self.assertEqual(len(outboxes), 1)
		executor.deliver_outbox(outboxes[0])

		runs = frappe.get_all(C.RUN_DOCTYPE, filters={"automation": name}, fields=["name", "status"])
		self.assertEqual(len(runs), 1)
		self.assertEqual(runs[0].status, C.RUN_STATUS_COMPLETED)
		self.assertEqual(self.send.call_count, 1)

		kwargs = self.send.call_args.kwargs
		body_json = json.loads(kwargs["body"])
		self.assertEqual(body_json["record"]["name"], mention.name)
		self.assertEqual(body_json["record"]["fields"]["text"], mention_text)
		self.assertNotIn("raw_payload", body_json["record"]["fields"])

		idem = kwargs["app_headers"][C.HDR_IDEMPOTENCY]
		self.assertEqual(len(idem), IDEMPOTENCY_HEX_LEN)
		self.assertTrue(all(ch in "0123456789abcdef" for ch in idem))
		self.assertEqual(
			kwargs["app_headers"][C.HDR_SIGNATURE],
			R.sign(SIGNING_SECRET, int(kwargs["app_headers"][C.HDR_TIMESTAMP]), kwargs["body"]),
		)

		executor.deliver_outbox(outboxes[0])
		executor.run_automation(name, "t1", "Social Mention", mention.name)
		self.assertEqual(self.send.call_count, 1)

	def test_inbound_post_starts_one_run_and_repeat_does_not(self):
		"""Inbound signed POST starts one run via outbox; an identical repeat reuses the event with no new run."""
		doc_json = json.dumps({
			"title": f"{TITLE}-IN-{uuid4().hex[:6]}",
			"disabled": 0,
			"send_frequency": "Every time",
			"triggers": [{
				"trigger_id": "t1",
				"trigger_type": C.WEBHOOK_TRIGGER,
				"webhook_auth": C.WEBHOOK_AUTH_SIGNATURE,
			}],
			"steps": [{
				"step_id": "s1",
				"step_type": C.SEND_WEBHOOK,
				"webhook_method": "POST",
				"webhook_url": URL,
				"webhook_body_mode": C.WEBHOOK_BODY_MODE_SNAPSHOT,
			}],
			"edges": [{"source_id": "t1", "source_handle": "", "target_id": "s1"}],
		})
		res = api.save_automation(doc_json)
		name = res["name"]
		self.names.append(name)
		secret = res["webhook_secrets"]["t1"]
		hook_id = frappe.db.get_value(
			"Automation Trigger", {"parent": name, "trigger_id": "t1"}, "webhook_hook_id"
		)
		self.assertTrue(secret)
		self.assertTrue(hook_id)
		frappe.db.commit()

		payload = json.dumps({"order_id": f"ORD-{uuid4().hex[:8]}", "amount": 99}).encode("utf-8")
		status1, out1 = self._post_inbound_real(hook_id, secret, payload)
		self.assertEqual(status1, 202)
		self.assertEqual(len(out1["events"]), 1)
		event_name = out1["events"][0]
		self.events.append(event_name)

		outboxes = self._outbox_names_for(name)
		self.assertEqual(len(outboxes), 1)
		executor.deliver_outbox(outboxes[0])

		runs = frappe.get_all(
			C.RUN_DOCTYPE,
			filters={"automation": name},
			fields=["name", "status", "reference_doctype", "reference_name"],
		)
		self.assertEqual(len(runs), 1)
		self.assertEqual(runs[0].status, C.RUN_STATUS_COMPLETED)
		self.assertEqual(runs[0].reference_doctype, C.WEBHOOK_EVENT_DOCTYPE)
		self.assertEqual(runs[0].reference_name, event_name)
		self.assertEqual(self.send.call_count, 1)

		enqueue_count_after_first = self.enqueue.call_count
		status2, out2 = self._post_inbound_real(hook_id, secret, payload)
		self.assertEqual(status2, 202)
		self.assertEqual(out2["events"], [event_name])
		self.assertEqual(self.enqueue.call_count, enqueue_count_after_first)
		self.assertEqual(frappe.db.count(C.RUN_DOCTYPE, {"automation": name}), 1)
		self.assertEqual(self.send.call_count, 1)

	def test_backend_modules_do_not_import_the_frontend(self):
		"""Every webhook backend module imports cleanly without msuite_frontend and never references it."""
		modules = [
			"msuite_automation.msuite_automation.engine.webhook",
			"msuite_automation.msuite_automation.engine.webhook_request",
			"msuite_automation.msuite_automation.engine.webhook_ledger",
			"msuite_automation.msuite_automation.engine.webhook_inbound",
			"msuite_automation.msuite_automation.engine.webhook_vars",
			"msuite_automation.msuite_automation.api.webhooks",
			"msuite_automation.msuite_automation.api.automations",
			"msuite_core.utils.safe_fetch",
		]
		sites_path = os.path.abspath(frappe.local.sites_path)
		script = (
			"import importlib, sys; "
			f"mods = {modules!r}; "
			"[importlib.import_module(m) for m in mods]; "
			"assert 'msuite_frontend' not in sys.modules, 'msuite_frontend was imported'"
		)
		proc = subprocess.run(
			[sys.executable, "-c", script],
			cwd=sites_path,
			capture_output=True,
			text=True,
			check=False,
		)
		self.assertEqual(proc.returncode, 0, msg=f"Subprocess failed:\n{proc.stderr}\n{proc.stdout}")

		for mod_name in modules:
			mod = sys.modules[mod_name]
			path = inspect.getsourcefile(mod)
			self.assertTrue(path, f"Missing source file for {mod_name}")
			with open(path, encoding="utf-8") as fh:
				self.assertNotIn("msuite_frontend", fh.read(), f"{path} references msuite_frontend")
