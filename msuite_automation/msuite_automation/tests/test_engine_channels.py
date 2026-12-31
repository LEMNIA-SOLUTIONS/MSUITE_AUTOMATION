import unittest
from unittest.mock import MagicMock, patch

import frappe

from msuite_automation.msuite_automation.engine import channels, filters

CH = "msuite_automation.msuite_automation.engine.channels"


class TestFilters(unittest.TestCase):
	def test_rule_ok(self):
		self.assertTrue(filters.rule_ok("600", ">", "500"))
		self.assertTrue(filters.rule_ok("Paid", "in", "paid, cod"))
		self.assertTrue(filters.rule_ok("", "is not set", None))
		self.assertFalse(filters.rule_ok("x", "contains", ""))

	def test_rules_pass_logic_and_awb_alias(self):
		doc = frappe._dict(doctype="Sales Order", grand_total=100, lr_no="LR1")
		rules = [{"field": "grand_total", "operator": ">", "value": "500"}, {"field": "awb_number", "operator": "is set"}]
		self.assertFalse(filters.rules_pass(rules, "All", doc))
		self.assertTrue(filters.rules_pass(rules, "Any", doc))
		self.assertTrue(filters.rules_pass([], "All", doc))


class TestChannels(unittest.TestCase):
	def test_resolve_phone_field_then_fallback(self):
		a = frappe._dict(phone_field="custom_phone")
		self.assertEqual(channels.resolve_phone(a, frappe._dict(custom_phone="", mobile_no="+91 98765 43210")), "919876543210")

	@patch(f"{CH}.send_to_phone", return_value={"ok": True})
	@patch(f"{CH}._template")
	def test_send_whatsapp_builds_components(self, tpl, send):
		tpl.return_value = frappe._dict(name="t", language_code="en", parameter_format="POSITIONAL", template="Hi {{1}}",
			header_type=None, buttons=[])
		a = frappe._dict(name="MA-1", whatsapp_account="acc", phone_field=None,
			variable_mappings=[frappe._dict(step_id="wa", variable_key="1", source_field="first_name", static_fallback="there")])
		step = frappe._dict(step_id="wa", template="t", header_source="None", button_fields=None)
		doc = frappe._dict(doctype="CRM Lead", name="L1", first_name="", mobile_no="9876543210")
		self.assertTrue(channels.send_whatsapp(a, step, doc))
		payload = send.call_args.kwargs["payload"]
		self.assertEqual(payload["components"][0]["parameters"][0]["text"], "there")
		self.assertEqual(send.call_args.kwargs["whatsapp_account"], "acc")
		self.assertEqual(send.call_args.kwargs["reference_name"], "L1")

	@patch(f"{CH}.send_to_phone", return_value={"ok": True, "message": "CM-TEST-1"})
	@patch(f"{CH}._template")
	def test_send_whatsapp_returns_channel_message_name(self, tpl, send):
		tpl.return_value = frappe._dict(name="t", language_code="en", parameter_format="POSITIONAL", template="Hi",
			header_type=None, buttons=[])
		a = frappe._dict(name="MA-1", whatsapp_account="acc", phone_field=None, variable_mappings=[])
		step = frappe._dict(step_id="wa", template="t", header_source="None", button_fields=None)
		doc = frappe._dict(doctype="CRM Lead", name="L1", mobile_no="9876543210")
		res = channels.send_whatsapp(a, step, doc)
		self.assertEqual(res, "CM-TEST-1")

	def _wa_fixture(self, tpl):
		tpl.return_value = frappe._dict(name="t", language_code="en", parameter_format="POSITIONAL", template="Hi",
			header_type=None, buttons=[])
		a = frappe._dict(name="MA-1", whatsapp_account="acc", phone_field=None, variable_mappings=[])
		step = frappe._dict(step_id="wa", template="t", header_source="None", button_fields=None)
		return a, step, frappe._dict(doctype="CRM Lead", name="L1", mobile_no="9876543210")

	@patch(f"{CH}.send_to_phone", return_value={"ok": False, "error": "Recipient blocked", "message": "CM-FAIL-1"})
	@patch(f"{CH}._template")
	def test_aut120_rejected_send_keeps_failed_channel_message(self, tpl, send):
		with self.assertRaises(RuntimeError) as ctx:
			channels.send_whatsapp(*self._wa_fixture(tpl))
		self.assertEqual(str(ctx.exception), "Recipient blocked")
		self.assertEqual(ctx.exception.channel_message, "CM-FAIL-1")

	@patch(f"{CH}.send_to_phone", return_value={"ok": False, "error": "rate", "retry": "transient", "message": "CM-FAIL-2"})
	@patch(f"{CH}._template")
	def test_aut120_retryable_failure_keeps_channel_message(self, tpl, send):
		with self.assertRaises(channels.SendRetry) as ctx:
			channels.send_whatsapp(*self._wa_fixture(tpl))
		self.assertEqual(ctx.exception.channel_message, "CM-FAIL-2")

	@patch(f"{CH}.send_to_phone", return_value={"ok": False, "error": "boom"})
	@patch(f"{CH}._template")
	def test_aut120_rejected_send_without_message_has_no_link(self, tpl, send):
		with self.assertRaises(RuntimeError) as ctx:
			channels.send_whatsapp(*self._wa_fixture(tpl))
		self.assertIsNone(ctx.exception.channel_message)

	@patch(f"{CH}.channel_app", return_value=None)
	@patch(f"{CH}.frappe.sendmail")
	def test_send_email(self, sendmail, _ch_app):
		a = frappe._dict(name="MA-1", email_field="email_id")
		step = frappe._dict(step_id="e", email_subject="Hi {{ doc.name }}", email_body="B", attach_print=0)
		self.assertTrue(channels.send_email(a, step, frappe._dict(doctype="ToDo", name="T1", email_id="a@b.c")))
		self.assertEqual(sendmail.call_args.kwargs["subject"], "Hi T1")

	@patch(f"{CH}._assert_email_template_active", new=MagicMock())
	@patch(f"{CH}._email_template_values")
	@patch(f"{CH}.channel_app")
	def test_send_email_via_channel_app_with_template(self, ch_app, tpl_values):
		email_mod = MagicMock()
		email_mod.is_suppressed.return_value = False
		email_mod.send_email_message.return_value = "CM-EMAIL-1"
		ch_app.return_value = email_mod
		tpl_values.return_value = {
			"subject": "Welcome {{ first_name }}",
			"response_html": "<p>Hello {{ recipient_name }}</p>",
			"response": "Hello {{ recipient_name }}",
			"email_account": "sales@example.com",
			"from_name": "Sales",
			"unsubscribe_link": 1,
		}
		a = frappe._dict(name="MA-1", email_field="email_id", email_account="override@example.com")
		step = frappe._dict(step_id="e", email_template="TPL-1", email_subject="", email_body="", attach_print=0)
		doc = frappe._dict(doctype="CRM Lead", name="L1", email_id="lead@example.com", first_name="Asha")
		self.assertEqual(channels.send_email(a, step, doc, run="RUN-1"), "CM-EMAIL-1")
		kwargs = email_mod.send_email_message.call_args.kwargs
		self.assertEqual(kwargs["to_email"], "lead@example.com")
		self.assertEqual(kwargs["subject"], "Welcome Asha")
		self.assertEqual(kwargs["html_body"], "<p>Hello Asha</p>")
		self.assertEqual(kwargs["email_account"], "override@example.com")
		self.assertEqual(kwargs["from_name"], "Sales")
		self.assertEqual(kwargs["sender_type"], "System")
		self.assertEqual(kwargs["sender_name"], "Automation: MA-1")
		self.assertEqual((kwargs["automation"], kwargs["automation_run"]), ("MA-1", "RUN-1"))

	@patch(f"{CH}.frappe.db.get_value")
	@patch(f"{CH}.frappe.db.exists", return_value=True)
	def test_inactive_email_template_is_refused(self, exists, get_value):
		"""Only an active, enabled template passes; a missing one is refused too, and a step without one is fine."""
		for status, enabled, word in (("Draft", 1, "Draft"), ("Archived", 1, "Archived"), ("Active", 0, "disabled")):
			with self.subTest(status=status, enabled=enabled):
				get_value.return_value = frappe._dict(status=status, enabled=enabled)
				with self.assertRaisesRegex(channels.SendFailed, f"is {word}"):
					channels._assert_email_template_active("TPL-1")
		for status, enabled in (("Active", 1), ("", None)):
			get_value.return_value = frappe._dict(status=status, enabled=enabled)
			channels._assert_email_template_active("TPL-1")
		channels._assert_email_template_active(None)
		exists.return_value = False
		with self.assertRaisesRegex(channels.SendFailed, "was not found"):
			channels._assert_email_template_active("TPL-1")

	@patch(f"{CH}._assert_email_template_active", new=MagicMock())
	@patch(f"{CH}._email_template_values")
	@patch(f"{CH}.channel_app")
	def test_send_email_resolves_variable_mappings(self, ch_app, tpl_values):
		email_mod = MagicMock()
		email_mod.is_suppressed.return_value = False
		email_mod.send_email_message.return_value = "CM-EMAIL-2"
		ch_app.return_value = email_mod
		tpl_values.return_value = {
			"subject": "Code {{ offer_code }}",
			"response_html": "<p>City: {{ city }}</p>",
			"response": "",
			"email_account": "sales@example.com",
			"from_name": "",
			"unsubscribe_link": 1,
		}
		a = frappe._dict(
			name="MA-1",
			email_field="email_id",
			variable_mappings=[
				frappe._dict(step_id="e", reference_doctype="CRM Lead", variable_key="offer_code", source_field="name", static_fallback=""),
				frappe._dict(step_id="e", reference_doctype="CRM Lead", variable_key="city", source_field="", static_fallback="Mumbai"),
			],
		)
		step = frappe._dict(step_id="e", email_template="TPL-2", email_subject="", email_body="", attach_print=0)
		doc = frappe._dict(doctype="CRM Lead", name="L-99", email_id="lead@example.com")
		self.assertEqual(channels.send_email(a, step, doc), "CM-EMAIL-2")
		kwargs = email_mod.send_email_message.call_args.kwargs
		self.assertEqual(kwargs["subject"], "Code L-99")
		self.assertEqual(kwargs["html_body"], "<p>City: Mumbai</p>")

	@patch("msuite_campaigns.broadcast.hub.launch", return_value={"Email": {"queued": 1}})
	@patch(f"{CH}.frappe.get_doc")
	@patch(f"{CH}.is_opted_out", return_value=False)
	def test_dispatch_email_bulk_immediate(self, _opted_out, mock_get_doc, mock_launch):
		bc_doc = MagicMock()
		bc_doc.name = "BC-EM-1"
		mock_get_doc.return_value = bc_doc
		a = frappe._dict(name="MA-1", title="Welcome Flow", email_account="acc@example.com", variable_mappings=[])
		step = frappe._dict(step_id="e", email_template="TPL-1", bulk_schedule_type="Immediate", use_batched_enqueue=1)
		doc = frappe._dict(doctype="CRM Lead", name="L1", first_name="Asha")
		res = channels.dispatch_email_bulk(a, step, doc, "asha@example.com")
		self.assertEqual(res["status"], "success")
		self.assertEqual(res["broadcast"], "BC-EM-1")
		mock_launch.assert_called_once()
		self.assertEqual(mock_launch.call_args.args[0], "BC-EM-1")

	def test_email_missing_recipient(self):
		a = frappe._dict(name="MA-1", email_field=None)
		self.assertFalse(channels.send_email(a, frappe._dict(step_id="e"), frappe._dict(doctype="ToDo", name="T1")))

	@patch(f"{CH}.frappe.db.exists", return_value=True)
	def test_already_sent(self, exists):
		self.assertTrue(channels.already_sent("t", "CRM Lead", "L1", "Once per document"))
		self.assertFalse(channels.already_sent("t", "CRM Lead", "L1", "Every time"))
		filters_used = exists.call_args.args[1]
		self.assertEqual(filters_used["template_name"], "t")

	@patch(f"{CH}.frappe.db.commit")
	@patch(f"{CH}.frappe.get_doc")
	def test_add_to_list_does_not_commit(self, get_doc, mock_commit):
		mock_list = MagicMock()
		get_doc.return_value = mock_list
		res = channels.add_to_list("RL-1", "919999999999", frappe._dict(doctype="ToDo", name="T1"))
		self.assertTrue(res)
		mock_commit.assert_not_called()

	@patch(f"{CH}.already_sent", return_value=True)
	def test_bulk_campaign_checks_already_sent(self, mock_already_sent):
		from msuite_automation.msuite_automation.engine import steps as S
		a = frappe._dict(name="MA-1", send_frequency="Once per document")
		doc = frappe._dict(doctype="CRM Lead", name="L1", mobile_no="919999999999")
		step = frappe._dict(step_id="wa", step_type="Send WhatsApp", delivery_mode="Bulk campaign", template="tpl")
		ctx = frappe._dict(automation=a, doc=doc)
		result = S.execute(ctx, step)
		self.assertEqual(result, "skipped: already sent")
		mock_already_sent.assert_called_once_with("tpl", "CRM Lead", "L1", "Once per document", ignore_failed=False)

	@patch(f"{CH}.send_to_phone")
	@patch(f"{CH}._template")
	def test_build_whatsapp_does_not_send(self, tpl, send):
		tpl.return_value = frappe._dict(name="t", language_code="en", parameter_format="POSITIONAL", template="Hi {{1}}",
			header_type=None, buttons=[])
		a = frappe._dict(name="MA-1", whatsapp_account="acc", phone_field=None,
			variable_mappings=[frappe._dict(step_id="wa", variable_key="1", source_field="first_name", static_fallback="there")])
		step = frappe._dict(step_id="wa", template="t", header_source="None", button_fields=None)
		doc = frappe._dict(doctype="CRM Lead", name="L1", first_name="Asha", mobile_no="9876543210")
		msg = channels.build_whatsapp(a, step, doc)
		send.assert_not_called()
		self.assertEqual(msg["template"], "t")
		self.assertEqual(msg["account"], "acc")
		self.assertEqual(msg["payload"]["components"][0]["parameters"][0]["text"], "Asha")
		self.assertTrue(msg["to"])

	def test_build_whatsapp_no_phone(self):
		a = frappe._dict(name="MA-1", phone_field=None, variable_mappings=[])
		self.assertIsNone(channels.build_whatsapp(a, frappe._dict(step_id="wa", template="t"), frappe._dict(doctype="ToDo", name="X")))

	def test_render_email_and_sms(self):
		a = frappe._dict(name="MA-1", email_field="email_id", phone_field="mobile_no")
		doc = frappe._dict(doctype="ToDo", name="X", description="Order 42", email_id="a@example.com", mobile_no="9876543210")
		email = channels.render_email(a, frappe._dict(email_subject="About {{ doc.description }}", email_body="Body {{ doc.name }}"), doc)
		self.assertEqual((email["to"], email["subject"], email["message"]), ("a@example.com", "About Order 42", "Body X"))
		sms = channels.render_sms(a, frappe._dict(sms_message="Hi {{ doc.description }}"), doc)
		self.assertEqual(sms["message"], "Hi Order 42")
		self.assertTrue(sms["to"])
		self.assertIsNone(channels.render_email(frappe._dict(name="MA-1"), frappe._dict(), frappe._dict(doctype="ToDo", name="X")))

	@patch(f"{CH}.send_to_phone", return_value={"ok": True})
	@patch(f"{CH}._template")
	def test_send_whatsapp_carries_chosen_number(self, tpl, send):
		tpl.return_value = frappe._dict(name="t", language_code="en", parameter_format="POSITIONAL", template="Hi", header_type=None, buttons=[])
		step = frappe._dict(step_id="wa", template="t", header_source="None", button_fields=None)
		doc = frappe._dict(doctype="CRM Lead", name="L1", mobile_no="9876543210")
		a = frappe._dict(name="MA-1", whatsapp_account="acc", whatsapp_phone="P2", phone_field=None, variable_mappings=[])
		channels.send_whatsapp(a, step, doc)
		self.assertEqual(send.call_args.kwargs["payload"]["phone_number_id"], "P2")
		a.whatsapp_phone = ""
		channels.send_whatsapp(a, step, doc)
		self.assertNotIn("phone_number_id", send.call_args.kwargs["payload"])

	def test_aut124_resolve_phone_deal_primary_contact_child_row(self):
		deal = frappe._dict(
			doctype="CRM Deal",
			name="CRM-DEAL-0001",
			mobile_no="",
			phone="",
			contacts=[
				frappe._dict(is_primary=0, mobile_no="919111111111", contact="C1"),
				frappe._dict(is_primary=1, mobile_no="919876543210", contact="C2"),
			],
		)
		a = frappe._dict(name="MA-1", phone_field="primary_contact_mobile")
		self.assertEqual(channels.resolve_phone(a, deal), "919876543210")
		# Also works when phone_field is default/empty
		a_default = frappe._dict(name="MA-1", phone_field=None)
		self.assertEqual(channels.resolve_phone(a_default, deal), "919876543210")

	def test_aut124_resolve_phone_deal_primary_contact_linked_contact(self):
		deal = frappe._dict(
			doctype="CRM Deal",
			name="CRM-DEAL-0002",
			mobile_no="",
			phone="",
			contacts=[
				frappe._dict(is_primary=1, mobile_no="", contact="C_PRIMARY"),
			],
		)
		a = frappe._dict(name="MA-1", phone_field="primary_contact_mobile")
		with patch("frappe.db.get_value", return_value="919999888877") as mock_gv:
			res = channels.resolve_phone(a, deal)
			mock_gv.assert_called_with("Contact", "C_PRIMARY", "mobile_no")
			self.assertEqual(res, "919999888877")

	def test_aut124_resolve_phone_deal_no_contacts_returns_none(self):
		deal = frappe._dict(
			doctype="CRM Deal",
			name="CRM-DEAL-0003",
			mobile_no="",
			phone="",
			contacts=[],
		)
		a = frappe._dict(name="MA-1", phone_field="primary_contact_mobile")
		self.assertIsNone(channels.resolve_phone(a, deal))

	def test_aut124_field_value_deal_primary_contact_mobile(self):
		from msuite_automation.msuite_automation.engine.filters import field_value
		deal = frappe._dict(
			doctype="CRM Deal",
			name="CRM-DEAL-0004",
			mobile_no="",
			contacts=[
				frappe._dict(is_primary=1, mobile_no="919876543210", contact="C2"),
			],
		)
		self.assertEqual(field_value(deal, "primary_contact_mobile"), "919876543210")

	def test_aut124_get_deal_primary_contact_mobile_unloaded_contacts_queries_db(self):
		from msuite_automation.msuite_automation.engine.filters import get_deal_primary_contact_mobile
		deal = frappe._dict(
			doctype="CRM Deal",
			name="CRM-DEAL-0005",
			mobile_no="",
		)
		with patch("frappe.get_all", return_value=[{"mobile_no": "919123456789", "contact": "C_DB"}]) as mock_ga:
			res = get_deal_primary_contact_mobile(deal)
			mock_ga.assert_called_once_with(
				"CRM Contacts",
				filters={"parent": "CRM-DEAL-0005", "parenttype": "CRM Deal", "is_primary": 1},
				fields=["mobile_no", "contact"],
				order_by="idx asc",
				limit=1,
			)
			self.assertEqual(res, "919123456789")

	def test_deal_db_only_non_primary_contacts_returns_none(self):
		"""Verify that unloaded Deal contacts with only non-primary DB rows returns None."""
		from msuite_automation.msuite_automation.engine.filters import get_deal_primary_contact_mobile
		deal = frappe._dict(
			doctype="CRM Deal",
			name="CRM-DEAL-0006",
			mobile_no="",
		)
		with patch("frappe.get_all", return_value=[]) as mock_ga:
			res = get_deal_primary_contact_mobile(deal)
			mock_ga.assert_called_once_with(
				"CRM Contacts",
				filters={"parent": "CRM-DEAL-0006", "parenttype": "CRM Deal", "is_primary": 1},
				fields=["mobile_no", "contact"],
				order_by="idx asc",
				limit=1,
			)
			self.assertIsNone(res)

	def test_deal_db_two_primary_contacts_picks_lowest_idx(self):
		"""Verify that unloaded Deal contacts query orders by idx asc to pick lowest idx."""
		from msuite_automation.msuite_automation.engine.filters import get_deal_primary_contact_mobile
		deal = frappe._dict(
			doctype="CRM Deal",
			name="CRM-DEAL-0007",
			mobile_no="",
		)
		with patch("frappe.get_all", return_value=[{"mobile_no": "919876543211", "contact": "C1"}]) as mock_ga:
			res = get_deal_primary_contact_mobile(deal)
			mock_ga.assert_called_once_with(
				"CRM Contacts",
				filters={"parent": "CRM-DEAL-0007", "parenttype": "CRM Deal", "is_primary": 1},
				fields=["mobile_no", "contact"],
				order_by="idx asc",
				limit=1,
			)
			self.assertEqual(res, "919876543211")

	def test_deal_two_primary_contacts_picks_lowest_idx(self):
		"""Verify that a Deal with two is_primary child rows picks the one with the lowest idx."""
		from msuite_automation.msuite_automation.engine.filters import field_value
		deal = frappe._dict(
			doctype="CRM Deal",
			name="CRM-DEAL-0010",
			contacts=[
				frappe._dict(is_primary=1, idx=3, mobile_no="919876543213", contact="C3"),
				frappe._dict(is_primary=1, idx=1, mobile_no="919876543211", contact="C1"),
				frappe._dict(is_primary=0, idx=2, mobile_no="919876543212", contact="C2"),
			],
		)
		self.assertEqual(field_value(deal, "primary_contact_mobile"), "919876543211")
		a = frappe._dict(name="MA-1", phone_field=None)
		self.assertEqual(channels.resolve_phone(a, deal), "919876543211")

	def test_deal_no_primary_contacts_returns_none(self):
		"""Verify that a Deal with no is_primary child rows returns None and does not fall back to Deal.contact."""
		from msuite_automation.msuite_automation.engine.filters import field_value
		deal = frappe._dict(
			doctype="CRM Deal",
			name="CRM-DEAL-0011",
			contact="C_DEAL_FALLBACK",
			contacts=[
				frappe._dict(is_primary=0, idx=1, mobile_no="919876543210", contact="C_NON_PRIMARY"),
			],
		)
		self.assertIsNone(field_value(deal, "primary_contact_mobile"))
		a = frappe._dict(name="MA-1", phone_field="primary_contact_mobile")
		self.assertIsNone(channels.resolve_phone(a, deal))

	def test_virtual_field_resolvers_table_defined(self):
		"""Verify that VIRTUAL_FIELD_RESOLVERS is defined at module level in engine.filters."""
		from msuite_automation.msuite_automation.engine.filters import VIRTUAL_FIELD_RESOLVERS
		self.assertIn(("CRM Deal", "primary_contact_mobile"), VIRTUAL_FIELD_RESOLVERS)
		self.assertIn(("Delivery Note", "sales_order.*"), VIRTUAL_FIELD_RESOLVERS)

	def test_resolve_phone_has_no_deal_specific_branch(self):
		"""Verify that channels.resolve_phone has no hardcoded Deal branch and reads the table."""
		import inspect
		source = inspect.getsource(channels.resolve_phone)
		self.assertNotIn("DEAL_DOCTYPE", source)
		self.assertNotIn("CRM Deal", source)


class TestAcquireLock(unittest.TestCase):
	def _cache(self, result=None, error=None):
		cache = MagicMock()
		cache.make_key.side_effect = lambda k: f"site|{k}"
		if error:
			cache.set.side_effect = error
		else:
			cache.set.return_value = result
		return cache

	def test_acquired(self):
		cache = self._cache(result=True)
		with patch(f"{CH}.frappe.cache", return_value=cache):
			self.assertTrue(channels.acquire_lock("k", ttl=60))
		cache.set.assert_called_once_with("site|k", "1", nx=True, ex=60)

	def test_already_held(self):
		with patch(f"{CH}.frappe.cache", return_value=self._cache(result=None)):
			self.assertFalse(channels.acquire_lock("k"))

	def test_redis_error_raises_lock_unavailable(self):
		with patch(f"{CH}.frappe.cache", return_value=self._cache(error=ConnectionError("down"))):
			with self.assertRaises(channels.LockUnavailable):
				channels.acquire_lock("k")

	def test_release_lock_logs_warning_on_error(self):
		cache = MagicMock()
		cache.make_key.side_effect = lambda k: f"site|{k}"
		cache.delete.side_effect = ConnectionError("down")
		with patch(f"{CH}.frappe.cache", return_value=cache), patch(f"{CH}.frappe.logger") as mock_logger:
			channels.release_lock("k")
			mock_logger.assert_called_with(channels.LOGGER_NAME)
			mock_logger.return_value.warning.assert_called_once()
			self.assertIn("release_lock failed for k", mock_logger.return_value.warning.call_args[0][0])

	def test_release_lock_success(self):
		cache = MagicMock()
		cache.make_key.side_effect = lambda k: f"site|{k}"
		with patch(f"{CH}.frappe.cache", return_value=cache):
			channels.release_lock("k")
			cache.delete.assert_called_once_with("site|k")
