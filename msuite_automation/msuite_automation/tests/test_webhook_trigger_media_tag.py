"""Backend proof: Social Mention with interaction_type='media_tag' triggers Send Webhook when allowed by filter and is skipped otherwise."""

import json
import unittest
from unittest.mock import patch

import frappe

from msuite_core.constants import SOCIAL_MENTION_DOCTYPE
from msuite_automation.msuite_automation import constants as C
from msuite_automation.msuite_automation.api import automations as api
from msuite_automation.msuite_automation.engine import executor, triggers
from msuite_automation.msuite_automation.engine import webhook as W

WEBHOOK_URL = "https://hooks.example.com/media-tag"


def _mention_webhook_payload(title: str, interaction_types: str) -> str:
	"""Return a save_automation JSON payload for Social Mention -> Send Webhook."""
	return json.dumps({
		"title": title,
		"disabled": 0,
		"send_frequency": "Every time",
		"triggers": [{
			"trigger_id": "t1",
			"trigger_type": C.DOCUMENT_EVENT,
			"reference_doctype": SOCIAL_MENTION_DOCTYPE,
			"doc_event": "After Insert",
		}],
		"filters": [{
			"trigger_id": "t1",
			"field": "interaction_type",
			"operator": "in",
			"value": interaction_types,
		}],
		"steps": [{
			"step_id": "s1",
			"step_type": C.SEND_WEBHOOK,
			"webhook_method": "POST",
			"webhook_url": WEBHOOK_URL,
			"webhook_body_mode": "Record snapshot",
		}],
		"edges": [{"source_id": "t1", "source_handle": "", "target_id": "s1"}],
	})


class TestWebhookTriggerMediaTag(unittest.TestCase):
	"""Verify media_tag Social Mention records trigger Send Webhook when selected."""

	def setUp(self):
		"""Mock HTTP and queueing; track created records for cleanup."""
		frappe.set_user("Administrator")
		self.names: list[str] = []
		self.mentions: list[str] = []
		self.send = patch.object(W, "request_capped", return_value=(200, {}, b"ok")).start()
		patch.object(W, "validate_public_url", return_value=("hooks.example.com", ["93.184.216.34"])).start()
		patch.object(executor, "enqueue_safely").start()
		self.addCleanup(patch.stopall)

	def tearDown(self):
		"""Clean up created automations, runs, deliveries, and mentions."""
		frappe.db.rollback()
		frappe.set_user("Administrator")
		for name in self.names:
			frappe.db.delete(C.WEBHOOK_DELIVERY_DOCTYPE, {"automation": name})
			for run in frappe.get_all(C.RUN_DOCTYPE, filters={"automation": name}, pluck="name"):
				frappe.db.delete("Automation Run Path", {"parent": run})
				frappe.db.delete(C.RUN_DOCTYPE, {"name": run})
			if frappe.db.exists(C.DOCTYPE, name):
				frappe.delete_doc(C.DOCTYPE, name, ignore_permissions=True, force=True)
		for mention in self.mentions:
			if frappe.db.exists(SOCIAL_MENTION_DOCTYPE, mention):
				frappe.delete_doc(SOCIAL_MENTION_DOCTYPE, mention, ignore_permissions=True, force=True)
		triggers.clear_cache()
		frappe.db.commit()

	def _save(self, title: str, interaction_types: str) -> str:
		name = api.save_automation(_mention_webhook_payload(title, interaction_types))["name"]
		self.names.append(name)
		frappe.db.commit()
		return name

	def _insert_media_tag_mention(self):
		doc = frappe.get_doc({
			"doctype": SOCIAL_MENTION_DOCTYPE,
			"platform": "Instagram",
			"interaction_type": "media_tag",
			"post_id": "post_media_tag_1",
			"dedupe_key": "ig:mention:post_media_tag_1:tag:alice",
			"username": "alice",
			"permalink": "https://instagram.com/p/post_media_tag_1",
			"text": "@brand tagged you in a photo",
		})
		doc.flags.ignore_permissions = True
		doc.flags.ignore_mandatory = True
		doc.flags.ignore_links = True
		doc.insert()
		self.mentions.append(doc.name)
		frappe.db.commit()
		return doc

	def test_media_tag_runs_webhook_when_allowed_and_skips_when_excluded(self):
		"""Automation with media_tag in filter sends once; automation without it skips."""
		auto_allow = self._save("ZZ-MediaTag-Allow", "caption_mention, media_tag")
		auto_exclude = self._save("ZZ-MediaTag-Exclude", "caption_mention, comment_mention")
		mention = self._insert_media_tag_mention()

		run_allow = executor.run_automation(auto_allow, "t1", SOCIAL_MENTION_DOCTYPE, mention.name)
		self.assertIsNotNone(run_allow)
		self.assertEqual(frappe.db.get_value(C.RUN_DOCTYPE, run_allow, "status"), "Completed")
		self.assertEqual(self.send.call_count, 1)

		run_exclude = executor.run_automation(auto_exclude, "t1", SOCIAL_MENTION_DOCTYPE, mention.name)
		self.assertIsNone(run_exclude)
		self.assertEqual(frappe.db.count(C.RUN_DOCTYPE, {"automation": auto_exclude}), 0)
		self.assertEqual(self.send.call_count, 1)
