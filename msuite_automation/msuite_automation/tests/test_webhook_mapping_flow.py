"""Integration tests for webhook response & payload mapping to run variables (Task 10)."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, now_datetime

from msuite_automation.msuite_automation import constants as C
from msuite_automation.msuite_automation.api import automations as api
from msuite_automation.msuite_automation.api import webhooks as inbound_api
from msuite_automation.msuite_automation.engine import channels, executor, notify, steps
from msuite_automation.msuite_automation.engine import webhook as W
from msuite_automation.msuite_automation.engine.webhook_vars import get_available_variables

TITLE_PREFIX = "ZZ-WMAP-"
WEBHOOK_URL = "https://hooks.example.com/score"


def _make_todo(description: str = "Task item") -> frappe.model.document.Document:
	"""Insert a minimal ToDo record for integration tests."""
	return frappe.get_doc({"doctype": "ToDo", "description": description}).insert(ignore_permissions=True)


def _save_auto(payload: dict) -> dict:
	"""Create or update a Messaging Automation through save_automation."""
	return api.save_automation(json.dumps(payload))


class TestWebhookMappingFlow(unittest.TestCase):
	"""End-to-end tests for variable mapping, persistence, Jinja safety, validation, and APIs."""

	def setUp(self):
		"""Mock outbound HTTP and public URL checks; track created test records for cleanup."""
		self.created_automations: list[str] = []
		self.created_todos: list[str] = []
		self.send = patch.object(W, "request_capped").start()
		self.send.return_value = (200, {"Content-Type": "application/json"}, b'{"data":{"risk":12,"tier":"gold"}}')
		self.validate = patch.object(W, "validate_public_url").start()
		self.validate.return_value = ("hooks.example.com", ["93.184.216.34"])
		self.addCleanup(patch.stopall)

	def tearDown(self):
		"""Remove test automations, runs, ledger rows, inbound events, and ToDos."""
		frappe.db.rollback()
		for auto_name in self.created_automations:
			frappe.db.delete(C.WEBHOOK_DELIVERY_DOCTYPE, {"automation": auto_name})
			frappe.db.delete(C.WEBHOOK_EVENT_DOCTYPE, {"automation": auto_name})
			frappe.db.delete(C.RUN_DOCTYPE, {"automation": auto_name})
			if frappe.db.exists(C.DOCTYPE, auto_name):
				frappe.delete_doc(C.DOCTYPE, auto_name, ignore_permissions=True, force=True)
		for todo_name in self.created_todos:
			if frappe.db.exists("ToDo", todo_name):
				frappe.delete_doc("ToDo", todo_name, ignore_permissions=True, force=True)
		frappe.db.commit()

	def _create_auto(self, payload: dict) -> str:
		"""Save an automation and register it for cleanup."""
		res = _save_auto(payload)
		self.created_automations.append(res["name"])
		return res["name"]

	def test_outbound_mapping_if_else_switch_update_notify_email_and_wait_resume(self):
		"""Outbound webhook maps JSON response into vars, drives If/Else, Switch, Update Field, Notify, Email, and survives Wait."""
		todo = _make_todo("Initial")
		self.created_todos.append(todo.name)

		auto_payload = {
			"doctype": C.DOCTYPE,
			"title": f"{TITLE_PREFIX}Outbound Flow",
			"disabled": 0,
			"send_frequency": C.EVERY_TIME,
			"triggers": [
				{
					"trigger_id": "t1",
					"trigger_type": C.DOCUMENT_EVENT,
					"reference_doctype": "ToDo",
					"doc_event": "After Save",
				}
			],
			"steps": [
				{
					"step_id": "s_wh",
					"step_type": C.SEND_WEBHOOK,
					"webhook_method": "POST",
					"webhook_url": WEBHOOK_URL,
					"webhook_body_mode": C.WEBHOOK_BODY_MODE_RECORD if hasattr(C, "WEBHOOK_BODY_MODE_RECORD") else C.WEBHOOK_BODY_MODE_SNAPSHOT,
					"webhook_mappings": [
						{"json_path": "data.risk", "variable_name": "risk", "fallback_value": "0"},
						{"json_path": "data.tier", "variable_name": "tier", "fallback_value": "bronze"},
					],
				},
				{
					"step_id": "s_wait",
					"step_type": C.WAIT,
					"wait_value": 1,
					"wait_unit": "Minutes",
				},
				{
					"step_id": "s_if",
					"step_type": C.IF_ELSE,
					"condition_logic": "All",
					"condition_rules": json.dumps([{"field": "$var.risk", "operator": ">", "value": "10"}]),
				},
				{
					"step_id": "s_sw",
					"step_type": C.SWITCH,
					"switch_field": "$var.tier",
					"switch_cases": json.dumps(["gold", "silver"]),
				},
				{
					"step_id": "s_upd",
					"step_type": C.UPDATE_FIELD,
					"update_field": "description",
					"update_value": "$var.risk",
				},
			],
			"edges": [
				{"source_id": "t1", "source_handle": "", "target_id": "s_wh"},
				{"source_id": "s_wh", "source_handle": "", "target_id": "s_wait"},
				{"source_id": "s_wait", "source_handle": "", "target_id": "s_if"},
				{"source_id": "s_if", "source_handle": "yes", "target_id": "s_sw"},
				{"source_id": "s_sw", "source_handle": "case_1", "target_id": "s_upd"},
			],
		}
		auto_name = self._create_auto(auto_payload)
		run_name = executor.run_automation(auto_name, "t1", "ToDo", todo.name, skip_checks=True)
		self.assertTrue(run_name)

		run_doc = frappe.get_doc(C.RUN_DOCTYPE, run_name)
		self.assertEqual(run_doc.status, C.RUN_STATUS_WAITING)
		ctx_saved = json.loads(run_doc.context)
		self.assertEqual(ctx_saved.get("vars"), {"risk": 12, "tier": "gold"})

		# Make the Wait path due and resume
		for p in run_doc.paths:
			if p.status == C.PATH_WAITING:
				frappe.db.set_value("Automation Run Path", p.name, "resume_at", add_to_date(now_datetime(), minutes=-5))
		frappe.db.commit()

		executor.resume_waiting_runs(run_names=[run_name])

		run_doc.reload()
		self.assertEqual(run_doc.status, C.RUN_STATUS_COMPLETED, run_doc.log)
		todo.reload()
		self.assertEqual(todo.description, "12")

		# Verify Notify & Email Jinja rendering with vars (and Jinja safety)
		todo.flags.automation_vars = {"risk": 12, "payload": "{{ 7*7 }}"}
		rendered_notify = notify.render_notify(
			frappe._dict(
				notify_title="Risk {{ vars.risk }}",
				notify_body="Raw: {{ vars.payload }}",
				notify_route="/",
			),
			todo,
		)
		self.assertEqual(rendered_notify["title"], "Risk 12")
		self.assertEqual(rendered_notify["body"], "Raw: {{ 7*7 }}")

		rendered_email = channels.render_email(
			frappe._dict(owner="Administrator", email_field="owner"),
			frappe._dict(email_subject="Risk {{ vars.risk }}", email_body="Raw: {{ vars.payload }}"),
			todo,
		)
		self.assertEqual(rendered_email["subject"], "Risk 12")
		self.assertEqual(rendered_email["message"], "Raw: {{ 7*7 }}")

	def test_update_value_int_field_normal_and_unknown_var(self):
		"""update_value replaces exact $var.<name> before type conversion and leaves normal text untouched."""
		doc = frappe._dict(doctype="User", flags=frappe._dict(automation_vars={"risk": 12}))
		self.assertEqual(steps.update_value(doc, frappe._dict(update_field="simultaneous_sessions", update_value="$var.risk")), 12)
		self.assertEqual(steps.update_value(doc, frappe._dict(update_field="simultaneous_sessions", update_value="$var.unknown")), 0)
		self.assertEqual(steps.update_value(doc, frappe._dict(update_field="first_name", update_value="plain $var.risk")), "plain $var.risk")
		self.assertEqual(steps.update_value(doc, frappe._dict(update_field="first_name", update_value="$var.unknown")), "")

	def test_outbound_non_json_or_4xx_sets_nothing_and_does_not_fail(self):
		"""Non-JSON 200 or empty 200 sets no variables without failing; 400 sets no variables."""
		todo = _make_todo("NonJSON")
		self.created_todos.append(todo.name)
		auto_name = self._create_auto(
			{
				"doctype": C.DOCTYPE,
				"title": f"{TITLE_PREFIX}NonJSON",
				"disabled": 0,
				"send_frequency": C.EVERY_TIME,
				"triggers": [{"trigger_id": "t1", "trigger_type": C.DOCUMENT_EVENT, "reference_doctype": "ToDo", "doc_event": "After Save"}],
				"steps": [
					{
						"step_id": "s1",
						"step_type": C.SEND_WEBHOOK,
						"webhook_method": "POST",
						"webhook_url": WEBHOOK_URL,
						"webhook_mappings": [{"json_path": "data.risk", "variable_name": "risk", "fallback_value": "99"}],
					}
				],
				"edges": [{"source_id": "t1", "source_handle": "", "target_id": "s1"}],
			}
		)

		self.send.return_value = (200, {"Content-Type": "text/plain"}, b'{"data":{"risk":12}}')
		run1 = executor.run_automation(auto_name, "t1", "ToDo", todo.name, skip_checks=True)
		doc1 = frappe.get_doc(C.RUN_DOCTYPE, run1)
		self.assertEqual(doc1.status, C.RUN_STATUS_COMPLETED)
		self.assertEqual(json.loads(doc1.context).get("vars"), {})

		self.send.return_value = (400, {"Content-Type": "application/json"}, b'{"data":{"risk":12}}')
		todo2 = _make_todo("NonJSON400")
		self.created_todos.append(todo2.name)
		run2 = executor.run_automation(auto_name, "t1", "ToDo", todo2.name, skip_checks=True)
		doc2 = frappe.get_doc(C.RUN_DOCTYPE, run2)
		self.assertEqual(doc2.status, C.RUN_STATUS_FAILED)
		self.assertEqual(json.loads(doc2.context).get("vars"), {})

	def test_inbound_mapping_and_batch_isolation(self):
		"""Inbound trigger mappings seed run.context['vars'] per event in a batch."""
		auto_name = self._create_auto(
			{
				"doctype": C.DOCTYPE,
				"title": f"{TITLE_PREFIX}InboundBatch",
				"disabled": 0,
				"send_frequency": C.EVERY_TIME,
				"triggers": [
					{
						"trigger_id": "t1",
						"trigger_type": C.WEBHOOK_TRIGGER,
						"webhook_auth": C.WEBHOOK_AUTH_BEARER,
						"webhook_mappings": [{"json_path": "order.id", "variable_name": "order_id", "fallback_value": "none"}],
					}
				],
				"steps": [
					{
						"step_id": "s_if",
						"step_type": C.IF_ELSE,
						"condition_logic": "All",
						"condition_rules": json.dumps([{"field": "$var.order_id", "operator": "=", "value": "ORD-2"}]),
					},
					{
						"step_id": "s_wh",
						"step_type": C.SEND_WEBHOOK,
						"webhook_method": "POST",
						"webhook_url": WEBHOOK_URL,
					},
				],
				"edges": [
					{"source_id": "t1", "source_handle": "", "target_id": "s_if"},
					{"source_id": "s_if", "source_handle": "yes", "target_id": "s_wh"},
				],
			}
		)
		auto_doc = frappe.get_doc(C.DOCTYPE, auto_name)
		trig = auto_doc.triggers[0]

		events = [{"order": {"id": "ORD-1"}}, {"order": {"id": "ORD-2"}}, {"order": {"id": "ORD-3"}}]
		run_vars = []
		branches = []
		for idx, item in enumerate(events):
			ev_name, created = inbound_api.webhook_inbound.store_event(trig, item, f"deliv-{idx}", {}, "127.0.0.1")
			self.assertTrue(created)
			run_name = executor.run_automation(auto_name, trig.trigger_id, C.WEBHOOK_EVENT_DOCTYPE, ev_name, skip_checks=True)
			run_doc = frappe.get_doc(C.RUN_DOCTYPE, run_name)
			run_vars.append(json.loads(run_doc.context).get("vars"))
			log = json.loads(run_doc.log)
			if_entry = next(e for e in log if e.get("node_id") == "s_if")
			branches.append(if_entry.get("result"))

		self.assertEqual(run_vars, [{"order_id": "ORD-1"}, {"order_id": "ORD-2"}, {"order_id": "ORD-3"}])
		self.assertEqual(branches, ["No", "Yes", "No"])

	def test_nested_mappings_survive_save_get_save_and_duplicate(self):
		"""Step and trigger webhook_mappings survive save_automation -> get_doc -> save_automation and duplicate_automation."""
		auto_name = self._create_auto(
			{
				"doctype": C.DOCTYPE,
				"title": f"{TITLE_PREFIX}Persist",
				"disabled": 1,
				"send_frequency": C.EVERY_TIME,
				"triggers": [
					{
						"trigger_id": "t1",
						"trigger_type": C.WEBHOOK_TRIGGER,
						"webhook_auth": C.WEBHOOK_AUTH_BEARER,
						"webhook_mappings": [{"json_path": "evt.id", "variable_name": "evt_id", "fallback_value": "0"}],
					}
				],
				"steps": [
					{
						"step_id": "s1",
						"step_type": C.SEND_WEBHOOK,
						"webhook_method": "POST",
						"webhook_url": WEBHOOK_URL,
						"webhook_headers": [{"header_name": "X-Api-Key", "header_value": "secret-123"}],
						"webhook_mappings": [{"json_path": "res.ok", "variable_name": "res_ok", "fallback_value": "false"}],
					}
				],
				"edges": [{"source_id": "t1", "source_handle": "", "target_id": "s1"}],
			}
		)

		doc = frappe.get_doc(C.DOCTYPE, auto_name)
		self.assertEqual(len(doc.triggers[0].webhook_mappings), 1)
		self.assertEqual(doc.triggers[0].webhook_mappings[0].variable_name, "evt_id")
		self.assertEqual(len(doc.steps[0].webhook_mappings), 1)
		self.assertEqual(doc.steps[0].webhook_mappings[0].variable_name, "res_ok")
		self.assertEqual(len(doc.steps[0].webhook_headers), 1)

		doc.title = f"{TITLE_PREFIX}Persist Updated"
		doc.save()
		doc.reload()
		self.assertEqual(doc.triggers[0].webhook_mappings[0].json_path, "evt.id")
		self.assertEqual(doc.steps[0].webhook_mappings[0].json_path, "res.ok")

		got = api.get_automation(auto_name)
		self.assertEqual(got["triggers"][0]["webhook_mappings"][0]["variable_name"], "evt_id")
		self.assertEqual(got["steps"][0]["webhook_mappings"][0]["variable_name"], "res_ok")

		dup_res = api.duplicate_automation(auto_name)
		self.created_automations.append(dup_res["name"])
		dup_doc = frappe.get_doc(C.DOCTYPE, dup_res["name"])
		self.assertEqual(dup_doc.triggers[0].webhook_mappings[0].variable_name, "evt_id")
		self.assertEqual(dup_doc.steps[0].webhook_mappings[0].variable_name, "res_ok")
		self.assertEqual(dup_doc.steps[0].webhook_headers[0].header_name, "X-Api-Key")

	def test_validation_rules_and_use_before_set(self):
		"""Rejects bad variable names, duplicates, bad json_path, and $var use before set; accepts use after set."""
		base = {
			"doctype": C.DOCTYPE,
			"title": f"{TITLE_PREFIX}Val",
			"disabled": 1,
			"send_frequency": C.EVERY_TIME,
			"triggers": [{"trigger_id": "t1", "trigger_type": C.DOCUMENT_EVENT, "reference_doctype": "ToDo", "doc_event": "After Save"}],
			"steps": [
				{
					"step_id": "s_wh",
					"step_type": C.SEND_WEBHOOK,
					"webhook_method": "POST",
					"webhook_url": WEBHOOK_URL,
					"webhook_mappings": [{"json_path": "a.b", "variable_name": "risk"}],
				}
			],
			"edges": [{"source_id": "t1", "source_handle": "", "target_id": "s_wh"}],
		}

		# Bad variable name
		bad_name = json.loads(json.dumps(base))
		bad_name["steps"][0]["webhook_mappings"][0]["variable_name"] = "1bad-name"
		with self.assertRaises(frappe.ValidationError):
			_save_auto(bad_name)

		# Empty / malformed json_path
		bad_path = json.loads(json.dumps(base))
		bad_path["steps"][0]["webhook_mappings"][0]["json_path"] = "a..b"
		with self.assertRaises(frappe.ValidationError):
			_save_auto(bad_path)

		# Duplicate variable name across step and trigger
		dup_name = json.loads(json.dumps(base))
		dup_name["triggers"][0] = {
			"trigger_id": "t1",
			"trigger_type": C.WEBHOOK_TRIGGER,
			"webhook_auth": C.WEBHOOK_AUTH_BEARER,
			"webhook_mappings": [{"json_path": "x", "variable_name": "risk"}],
		}
		with self.assertRaises(frappe.ValidationError):
			_save_auto(dup_name)

		# Use before set (If/Else before Send Webhook)
		use_before = json.loads(json.dumps(base))
		use_before["steps"].append(
			{
				"step_id": "s_if",
				"step_type": C.IF_ELSE,
				"condition_logic": "All",
				"condition_rules": json.dumps([{"field": "$var.risk", "operator": ">", "value": "5"}]),
			}
		)
		use_before["edges"] = [
			{"source_id": "t1", "source_handle": "", "target_id": "s_if"},
			{"source_id": "s_if", "source_handle": "yes", "target_id": "s_wh"},
		]
		with self.assertRaises(frappe.ValidationError):
			_save_auto(use_before)

		# Use after set (Send Webhook -> If/Else) accepted
		use_after = json.loads(json.dumps(use_before))
		use_after["edges"] = [
			{"source_id": "t1", "source_handle": "", "target_id": "s_wh"},
			{"source_id": "s_wh", "source_handle": "", "target_id": "s_if"},
		]
		self._create_auto(use_after)

	def test_get_available_variables_send_test_webhook_and_simulate_inbound(self):
		"""get_available_variables, send_test_webhook, and simulate_inbound return expected variable info."""
		auto_payload = {
			"doctype": C.DOCTYPE,
			"title": f"{TITLE_PREFIX}APIs",
			"disabled": 1,
			"send_frequency": C.EVERY_TIME,
			"triggers": [
				{
					"trigger_id": "t1",
					"trigger_type": C.WEBHOOK_TRIGGER,
					"webhook_auth": C.WEBHOOK_AUTH_BEARER,
					"webhook_mappings": [{"json_path": "order.id", "variable_name": "order_id"}],
				}
			],
			"steps": [
				{
					"step_id": "s_wh",
					"step_type": C.SEND_WEBHOOK,
					"webhook_method": "POST",
					"webhook_url": WEBHOOK_URL,
					"webhook_mappings": [{"json_path": "data.risk", "variable_name": "risk"}],
				},
				{
					"step_id": "s_after",
					"step_type": C.IF_ELSE,
					"condition_logic": "All",
					"condition_rules": json.dumps([{"field": "$var.risk", "operator": ">", "value": "5"}]),
				},
			],
			"edges": [
				{"source_id": "t1", "source_handle": "", "target_id": "s_wh"},
				{"source_id": "s_wh", "source_handle": "", "target_id": "s_after"},
			],
		}
		auto_name = self._create_auto(auto_payload)

		# Before s_wh: only trigger var
		self.assertEqual(get_available_variables(name=auto_name, doc=None, node_id="s_wh"), ["order_id"])
		# After s_wh: both trigger and s_wh vars
		self.assertEqual(get_available_variables(name=auto_name, doc=None, node_id="s_after"), ["order_id", "risk"])
		# Unreachable / orphan node: empty list
		self.assertEqual(get_available_variables(name=auto_name, doc=None, node_id="s_orphan"), [])

		# send_test_webhook returns mapped variables
		self.send.return_value = (200, {"Content-Type": "application/json"}, b'{"data":{"risk":77}}')
		test_res = api.send_test_webhook(json.dumps(api.get_automation(auto_name), default=str), "s_wh", body_override='{"ok":true}')
		self.assertEqual(test_res["verdict"], "sent")
		self.assertEqual(test_res["variables"], {"risk": 77})

		# simulate_inbound returns mapped variables for pasted payload
		sim_res = api.simulate_inbound(auto_name, "t1", json.dumps({"order": {"id": "ORD-99"}}))
		self.assertEqual(sim_res["variables"], {"order_id": "ORD-99"})

	def test_retry_run_carries_stored_vars(self):
		"""Retrying a failed run carries stored vars from the failed run's context."""
		todo = _make_todo("RetryVars")
		self.created_todos.append(todo.name)
		auto_name = self._create_auto(
			{
				"doctype": C.DOCTYPE,
				"title": f"{TITLE_PREFIX}RetryVars",
				"disabled": 0,
				"send_frequency": C.EVERY_TIME,
				"triggers": [{"trigger_id": "t1", "trigger_type": C.DOCUMENT_EVENT, "reference_doctype": "ToDo", "doc_event": "After Save"}],
				"steps": [
					{
						"step_id": "s1",
						"step_type": C.SEND_WEBHOOK,
						"webhook_method": "POST",
						"webhook_url": WEBHOOK_URL,
						"webhook_mappings": [{"json_path": "data.risk", "variable_name": "risk"}],
					},
					{
						"step_id": "s2",
						"step_type": C.SEND_WEBHOOK,
						"webhook_method": "POST",
						"webhook_url": WEBHOOK_URL,
					},
				],
				"edges": [
					{"source_id": "t1", "source_handle": "", "target_id": "s1"},
					{"source_id": "s1", "source_handle": "", "target_id": "s2"},
				],
			}
		)

		self.send.side_effect = [
			(200, {"Content-Type": "application/json"}, b'{"data":{"risk":55}}'),
			(400, {"Content-Type": "application/json"}, b'{"error":"bad"}'),
			(200, {"Content-Type": "application/json"}, b'{"ok":true}'),
		]
		failed_run = executor.run_automation(auto_name, "t1", "ToDo", todo.name, skip_checks=True)
		self.assertEqual(frappe.db.get_value(C.RUN_DOCTYPE, failed_run, "status"), C.RUN_STATUS_FAILED)

		outbox = api.retry_run(failed_run)["name"]
		executor.deliver_outbox(outbox)
		retried = frappe.get_all(
			C.RUN_DOCTYPE,
			filters={"automation": auto_name, "name": ("!=", failed_run)},
			fields=["name", "status", "context"],
		)[0]
		self.assertEqual(retried.status, C.RUN_STATUS_COMPLETED)
		self.assertEqual(json.loads(retried.context).get("vars"), {"risk": 55})

	def test_inbound_trigger_filter_on_var(self):
		"""Inbound Webhook trigger filters on $var.<name> evaluate extracted payload variables in run_automation and simulate_inbound."""
		auto_name = self._create_auto(
			{
				"doctype": C.DOCTYPE,
				"title": f"{TITLE_PREFIX}InboundVarFilter",
				"disabled": 0,
				"send_frequency": C.EVERY_TIME,
				"triggers": [
					{
						"trigger_id": "t1",
						"trigger_type": C.WEBHOOK_TRIGGER,
						"webhook_auth": C.WEBHOOK_AUTH_BEARER,
						"webhook_mappings": [{"json_path": "order.tier", "variable_name": "tier"}],
					}
				],
				"filters": [
					{
						"trigger_id": "t1",
						"field": "$var.tier",
						"operator": "=",
						"value": "gold",
					}
				],
				"steps": [
					{
						"step_id": "s_wh",
						"step_type": C.SEND_WEBHOOK,
						"webhook_method": "POST",
						"webhook_url": WEBHOOK_URL,
					}
				],
				"edges": [{"source_id": "t1", "source_handle": "", "target_id": "s_wh"}],
			}
		)
		auto_doc = frappe.get_doc(C.DOCTYPE, auto_name)
		trig = auto_doc.triggers[0]

		gold_ev, _ = inbound_api.webhook_inbound.store_event(trig, {"order": {"tier": "gold"}}, "gold-1", {}, "127.0.0.1")
		silver_ev, _ = inbound_api.webhook_inbound.store_event(trig, {"order": {"tier": "silver"}}, "silver-1", {}, "127.0.0.1")

		gold_run = executor.run_automation(auto_name, trig.trigger_id, C.WEBHOOK_EVENT_DOCTYPE, gold_ev)
		silver_run = executor.run_automation(auto_name, trig.trigger_id, C.WEBHOOK_EVENT_DOCTYPE, silver_ev)
		self.assertTrue(gold_run)
		self.assertIsNone(silver_run)

		sim_gold = api.simulate_inbound(auto_name, "t1", json.dumps({"order": {"tier": "gold"}}))
		sim_silver = api.simulate_inbound(auto_name, "t1", json.dumps({"order": {"tier": "silver"}}))
		self.assertTrue(sim_gold["filters"]["passed"])
		self.assertFalse(sim_silver["filters"]["passed"])

	def test_nested_rows_and_auth_not_orphaned_on_resave_step_delete_or_doc_delete(self):
		"""Re-saving via save_automation, deleting a step, and deleting the automation leave zero orphan nested rows or __Auth rows."""
		from frappe.utils.password import get_decrypted_password

		payload = {
			"doctype": C.DOCTYPE,
			"title": f"{TITLE_PREFIX}NoOrphans",
			"disabled": 1,
			"send_frequency": C.EVERY_TIME,
			"triggers": [
				{
					"trigger_id": "t1",
					"trigger_type": C.WEBHOOK_TRIGGER,
					"webhook_auth": C.WEBHOOK_AUTH_BEARER,
					"webhook_mappings": [{"json_path": "evt.id", "variable_name": "evt_id"}],
				}
			],
			"steps": [
				{
					"step_id": "s1",
					"step_type": C.SEND_WEBHOOK,
					"webhook_method": "POST",
					"webhook_url": WEBHOOK_URL,
					"webhook_headers": [{"header_name": "X-Api-Key", "header_value": "secret-xyz"}],
					"webhook_mappings": [{"json_path": "res.ok", "variable_name": "res_ok"}],
				}
			],
			"edges": [{"source_id": "t1", "source_handle": "", "target_id": "s1"}],
		}
		auto_name = self._create_auto(payload)

		def _counts_for(auto_doc):
			step_names = [s.name for s in auto_doc.steps]
			trig_names = [t.name for t in auto_doc.triggers]
			all_hdrs = frappe.get_all(
				"Automation Webhook Header",
				filters={"parenttype": "Automation Step"},
				fields=["name", "parent"],
			)
			all_maps = frappe.get_all(
				"Automation Webhook Mapping",
				fields=["name", "parent", "parenttype"],
			)
			return step_names, trig_names, all_hdrs, all_maps

		# Re-save 3 times using masked get_automation output
		for idx in range(3):
			loaded = api.get_automation(auto_name)
			loaded["title"] = f"{TITLE_PREFIX}NoOrphans-{idx}"
			api.save_automation(json.dumps(loaded, default=str))

		reloaded = frappe.get_doc(C.DOCTYPE, auto_name)
		step_names, trig_names, all_hdrs, all_maps = _counts_for(reloaded)
		# Every header row must belong to an existing step in DB (and exactly 1 for our step)
		our_hdrs = [h for h in all_hdrs if h.parent in step_names]
		self.assertEqual(len(our_hdrs), 1)
		orphan_hdrs = [h for h in all_hdrs if not frappe.db.exists("Automation Step", h.parent)]
		self.assertEqual(orphan_hdrs, [])
		orphan_maps = [
			m
			for m in all_maps
			if not frappe.db.exists(m.parenttype, m.parent)
		]
		self.assertEqual(orphan_maps, [])
		self.assertEqual(
			frappe.db.count("__Auth", {"doctype": "Automation Webhook Header", "name": our_hdrs[0].name}),
			1,
		)
		self.assertEqual(
			get_decrypted_password("Automation Webhook Header", our_hdrs[0].name, "header_value"),
			"secret-xyz",
		)

		# Delete the step in a save: its nested rows and __Auth must go
		hdr_name_before_step_del = our_hdrs[0].name
		loaded = api.get_automation(auto_name)
		loaded["steps"] = []
		loaded["edges"] = []
		api.save_automation(json.dumps(loaded, default=str))
		self.assertFalse(frappe.db.exists("Automation Webhook Header", hdr_name_before_step_del))
		self.assertEqual(
			frappe.db.count("__Auth", {"doctype": "Automation Webhook Header", "name": hdr_name_before_step_del}),
			0,
		)
		self.assertFalse(
			frappe.db.exists("Automation Webhook Mapping", {"parenttype": "Automation Step", "parent": step_names[0]})
		)

		# Delete the automation: trigger nested rows must go too
		reloaded_after_step_del = frappe.get_doc(C.DOCTYPE, auto_name)
		trig_names_after = [t.name for t in reloaded_after_step_del.triggers]
		trig_map_names = frappe.get_all(
			"Automation Webhook Mapping",
			filters={"parenttype": "Automation Trigger", "parent": ("in", trig_names_after)},
			pluck="name",
		)
		self.assertEqual(len(trig_map_names), 1)
		frappe.delete_doc(C.DOCTYPE, auto_name, ignore_permissions=True, force=True)
		self.created_automations.remove(auto_name)
		for mname in trig_map_names:
			self.assertFalse(frappe.db.exists("Automation Webhook Mapping", mname))

	def test_delete_orphan_webhook_rows_patch_idempotent(self):
		"""delete_orphan_webhook_rows patch removes orphan header/mapping rows and __Auth entries and is idempotent."""
		from frappe.utils.password import set_encrypted_password
		from msuite_automation.patches.delete_orphan_webhook_rows import execute

		orphan_hdr = frappe.get_doc(
			{
				"doctype": "Automation Webhook Header",
				"parent": "NON-EXISTENT-STEP-999",
				"parenttype": "Automation Step",
				"parentfield": "webhook_headers",
				"header_name": "X-Orphan",
				"header_value": "orphan-secret",
			}
		).insert(ignore_permissions=True)
		set_encrypted_password("Automation Webhook Header", orphan_hdr.name, "orphan-secret", fieldname="header_value")
		orphan_map = frappe.get_doc(
			{
				"doctype": "Automation Webhook Mapping",
				"parent": "NON-EXISTENT-TRIG-999",
				"parenttype": "Automation Trigger",
				"parentfield": "webhook_mappings",
				"json_path": "a.b",
				"variable_name": "v_orphan",
			}
		).insert(ignore_permissions=True)

		execute()
		self.assertFalse(frappe.db.exists("Automation Webhook Header", orphan_hdr.name))
		self.assertFalse(frappe.db.exists("Automation Webhook Mapping", orphan_map.name))
		self.assertEqual(
			frappe.db.count("__Auth", {"doctype": "Automation Webhook Header", "name": orphan_hdr.name}),
			0,
		)
		# Idempotent second run
		execute()
