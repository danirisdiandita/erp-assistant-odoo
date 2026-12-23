from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import TransactionCase, new_test_user, tagged

from odoo.addons.mail.tests.common import MockEmail

from odoo.addons.erp_assistant.tests.common import ActionCase

HOSTILE = "Hi <b>there</b> {{ object.name }}\n\n<script>alert(1)</script> & bye"


@tagged("post_install", "-at_install")
class TestMailActions(ActionCase, MockEmail, TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = new_test_user(
            cls.env, login="mail_user", groups="base.group_user,base.group_partner_manager",
            email="user@example.com", signature="<p>SIGNATURE</p>",
        )
        cls.colleague = new_test_user(
            cls.env, login="mail_colleague", name="Colleague Jones", groups="base.group_user", email="col@example.com")
        cls.partner = cls.env["res.partner"].create({"name": "Customer", "email": "customer@example.com"})

    def setUp(self):
        super().setUp()
        self.act_as(self.user, calendar="act")

    def test_note_is_posted_as_the_approved_text(self):
        action = self.propose_action("mail.post_note", self.partner, body=HOSTILE)
        self.assertIn(("Note", "Hi <b>there</b> {{ object.name }}"), self.rows(action))
        before = self.partner.message_ids
        with self.mock_mail_gateway():
            self.approve(action)
        message = self.partner.message_ids - before
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt; &amp; bye", message.body)
        self.assertIn("{{ object.name }}", message.body)
        self.assertEqual((message.subtype_id, message.author_id),
                         (self.env.ref("mail.mt_note"), self.user.partner_id))
        self.assertFalse(self._mails)

    def test_email_sends_exactly_what_was_approved(self):
        long_line = "word " * 90 + "end"
        with self.mock_mail_gateway():
            action = self.propose_action(
                "mail.send_email", self.partner, subject="Your  order", body=f"{HOSTILE}\n{long_line}")
        self.assertFalse(self._new_mails)
        self.assertFalse(self.partner.message_ids.filtered("subject"))
        rows = self.rows(action)
        self.assertEqual(rows[2:4], [("To", '"Customer" <customer@example.com>'), ("Subject", "Your order")])
        shown = " ".join(value for _label, value in rows[4:] if value)
        self.assertIn(("", ""), rows[4:], "blank lines stay visible")
        self.assertEqual(shown, " ".join(f"{HOSTILE}\n{long_line}".split()))
        self.assertEqual(action.risk, "external")
        with self.mock_mail_gateway():
            self.approve(action)
        self.assertEqual([mail["email_to"] for mail in self._mails], [['"Customer" <customer@example.com>']])
        self.assertEqual(self._mails[0]["subject"], "Your order")
        self.assertIn("&lt;b&gt;there&lt;/b&gt; {{ object.name }}", self._mails[0]["body"])
        self.assertNotIn("SIGNATURE", self._mails[0]["body"])

    def test_email_preview_names_the_followers_who_also_get_it(self):
        self.partner.message_subscribe(self.colleague.partner_id.ids)
        action = self.propose_action("mail.send_email", self.partner, subject="Hi", body="Hello")
        self.assertIn(("Also to follower", '"Colleague Jones" <col@example.com>'), self.rows(action))
        with self.mock_mail_gateway():
            self.approve(action)
        self.assertEqual(len(self._mails), 2)

    def test_email_refusals(self):
        self.assertIn("subject must be", self.refuse_action("mail.send_email", self.partner, subject=" ", body="x"))
        self.assertIn("at most", self.refuse_action("mail.send_email", self.partner, subject="x", body="x" * 2001))
        self.partner.email = False
        self.assertIn("No email address for Customer", self.refuse_action(
            "mail.send_email", self.partner, subject="x", body="x"))

    def test_mixin_actions_need_an_open_model_and_a_visible_record(self):
        lead = self.env["crm.lead"].create({"name": "Lead"})
        self.assertIn("app crm", self.refuse_action("mail.post_note", lead, body="x"))
        company = self.env["res.company"].create({"name": "Other"})
        self.partner.company_id = company
        self.refuse_action("mail.post_note", self.partner, body="x")
        self.act_as(self.user, calendar="draft")
        self.assertIn("level act", self.refuse_action("mail.post_note", self.partner, body="x"))

    def test_posting_needs_write_access_to_the_record(self):
        self.act_as(self.user, calendar="act", crm="act")
        lead = self.env["crm.lead"].create({"name": "Lead", "partner_id": self.partner.id})
        for name, params in (
            ("mail.post_note", {"body": "x"}),
            ("mail.send_email", {"subject": "x", "body": "x"}),
            ("mail.schedule_activity", {"date_deadline": "2030-01-01", "summary": "x"}),
        ):
            self.refuse_action(name, lead, **params)
        self.assertFalse(lead.activity_ids)

    def test_schedule_then_complete_an_activity(self):
        due = fields.Date.to_string(fields.Date.today() + timedelta(days=3))
        action = self.propose_action(
            "mail.schedule_activity", self.partner, activity_type="call", date_deadline=due, summary="Ring them",
            note="<i>Ask</i> about the bill", assignee="colleague jones")
        self.assertFalse(self.partner.activity_ids)
        self.assertIn(("Assigned to", "Colleague Jones"), self.rows(action))
        with self.mock_mail_gateway():
            self.approve(action)
        self.assertIn("assigned", self._new_mails.mail_message_id.body)
        activity = self.partner.activity_ids
        self.assertEqual((activity.activity_type_id, activity.user_id, str(activity.date_deadline)),
                         (self.env.ref("mail.mail_activity_data_call"), self.colleague, due))
        self.assertIn("&lt;i&gt;Ask&lt;/i&gt;", activity.note)

        listed = self.call("list_activities", model="res.partner", record_id=self.partner.id)["activities"]
        self.assertEqual([(a["activity_id"], a["summary"]) for a in listed], [(activity.id, "Ring them")])
        self.assertFalse(self.call("list_activities")["activities"])

        self.assertIn("no open activity", self.refuse_action(
            "mail.complete_activity", self.user.partner_id, activity_id=activity.id))
        self.run_action("mail.complete_activity", self.partner, activity_id=activity.id, feedback="<u>Paid</u>")
        self.assertFalse(self.partner.activity_ids)
        self.assertIn("&lt;u&gt;Paid&lt;/u&gt;", self.partner.message_ids[0].body)
        self.refuse_action("mail.complete_activity", self.partner, activity_id=activity.id)

    def test_activity_refusals(self):
        for params, message in (
            ({"date_deadline": "tomorrow"}, "YYYY-MM-DD"),
            ({"date_deadline": ""}, "YYYY-MM-DD"),
            ({"assignee": "nobody at all"}, "assignee must be one of"),
            ({"activity_type": "Dance"}, "activity_type must be one of"),
        ):
            with self.subTest(params=params):
                self.assertIn(message, self.refuse_action(
                    "mail.schedule_activity", self.partner,
                    **{"date_deadline": "2030-01-01", "summary": "x", **params}))

    def test_dry_run_sends_no_web_push(self):
        self.colleague.notification_type = "inbox"
        self.env["mail.partner.device"].create({
            "partner_id": self.colleague.partner_id.id, "endpoint": "https://push.example.com/1", "keys": "{}"})
        for name in ("private", "public"):
            self.env["ir.config_parameter"].set_param(f"mail.web_push_vapid_{name}_key", "x")
        with self.mock_mail_gateway(), patch("odoo.addons.mail.models.mail_thread.push_to_end_point") as push:
            action = self.propose_action(
                "mail.schedule_activity", self.partner, date_deadline="2030-01-01", summary="x",
                assignee="mail_colleague")
            push.assert_not_called()
            self.approve(action)
            push.assert_called_once()
