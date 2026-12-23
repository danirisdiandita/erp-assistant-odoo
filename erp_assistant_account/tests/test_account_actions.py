import json
from unittest.mock import patch

from odoo import fields
from odoo.tests import new_test_user, tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.erp_assistant.tests.common import chat_agent, run_tool
from odoo.addons.mail.tests.common import MockEmail


class ActionCase(AccountTestInvoicingCommon, MockEmail):
    """Proposes catalogue actions and decides them, as the chat does."""

    @classmethod
    def setUpClass(cls, chart_template_ref=None):
        super().setUpClass(chart_template_ref=chart_template_ref)
        cls.partner_a.email = "buyer@deco.example.com"
        cls.set_levels(account="act")

    def setUp(self):
        super().setUp()
        self.agent = chat_agent(self.env)

    @classmethod
    def set_levels(cls, **levels):
        cls.env["ir.config_parameter"].set_param("erp_assistant.app_access", json.dumps(levels))

    def run_action(self, name, record, params=None, **arguments):
        return run_tool(self.agent, "run_action", {
            "action": name, "model": record._name, "record_id": record.id, "params": params or {}, **arguments,
        })

    def propose(self, name, record, params=None, **arguments):
        result, is_error = self.run_action(name, record, params, **arguments)
        self.assertFalse(is_error, result)
        return self.env["erp.assistant.action"].browse(json.loads(result)["action_id"])

    def refused(self, name, record, params=None):
        result, is_error = self.run_action(name, record, params)
        self.assertTrue(is_error, result)
        return result

    def approve(self, action):
        card = action.decide_action(action.id, True)
        self.assertEqual(card["state"], "done", card["error"])
        return card

    def approved_result(self, action):
        """Approve and return the record the card links to."""
        url = self.approve(action)["result"]["url"]
        model = url.split("model=")[1].split("&")[0]
        return self.env[model].browse(action.result["id"])

    def undo(self, action):
        self.assertTrue(action._card()["can_undo"])
        self.assertEqual(action.undo_action(action.id)["state"], "undone")

    def rows(self, action):
        # Amounts are formatted with no-break spaces, which reads badly in a test.
        return {row["label"]: row["value"].replace("\xa0", " ") for row in action.preview}


@tagged("post_install", "-at_install")
class TestAccountActions(ActionCase):
    @classmethod
    def setUpClass(cls, chart_template_ref=None):
        super().setUpClass(chart_template_ref=chart_template_ref)
        cls.invoice = cls.init_invoice("out_invoice", products=cls.product_a)
        cls.bank = cls.company_data["default_journal_bank"]

    def posted(self, move_type="out_invoice", partner=None):
        return self.init_invoice(move_type, products=self.product_a, partner=partner, post=True)

    def test_post_and_undo(self):
        action = self.propose("account.post_invoice", self.invoice)
        self.assertEqual((self.invoice.state, action.risk), ("draft", "commit"))
        self.assertEqual(self.rows(action)["Total"], "$ 1,150.00")
        self.approve(action)
        self.assertEqual(self.invoice.state, "posted")
        self.undo(action)
        self.assertEqual(self.invoice.state, "draft")

    def test_undo_post_is_refused_once_paid_or_sent(self):
        action = self.propose("account.post_invoice", self.invoice)
        self.approve(action)
        self.invoice.is_move_sent = True
        with self.assertRaisesRegex(Exception, "already sent"):
            action.undo_action(action.id)
        self.invoice.is_move_sent = False
        self.approve(self.propose("account.register_payment", self.invoice,
                                  {"journal_id": self.bank.id, "amount": 10}))
        with self.assertRaisesRegex(Exception, "payments or credit notes"):
            action.undo_action(action.id)
        self.assertEqual(self.invoice.state, "posted")

    def test_posting_in_a_locked_journal_is_external(self):
        self.invoice.journal_id.restrict_mode_hash_table = True
        action = self.propose("account.post_invoice", self.invoice)
        self.assertEqual(action.risk, "external")
        self.assertIn("locked", self.rows(action)["Can't be undone"])

    def test_posting_that_sends_an_e_invoice_is_external(self):
        if "edi_format_ids" not in self.env["account.journal"]._fields:
            self.skipTest("account_edi is not installed")
        edi_format = self.env["account.edi.format"].sudo().create({"name": "Tax office", "code": "tax_office_test"})
        self.invoice.journal_id.edi_format_ids = edi_format
        with (
            patch.object(type(edi_format), "_needs_web_services", lambda self: self.code == "tax_office_test"),
            patch.object(type(edi_format), "_get_move_applicability", lambda self, move: {"post": None}),
        ):
            action = self.propose("account.post_invoice", self.invoice)
        self.assertEqual(action.risk, "external")
        self.assertIn("Tax office", self.rows(action)["Can't be undone"])

    def test_wrong_states_are_refused(self):
        posted = self.posted()
        for name, move, params in (
            ("account.post_invoice", posted, None),
            ("account.cancel_draft", posted, None),
            ("account.reset_to_draft", self.invoice, None),
            ("account.send_invoice", self.invoice, None),
            ("account.create_credit_note", self.invoice, None),
            ("account.register_payment", self.invoice, {"journal_id": self.bank.id}),
        ):
            with self.subTest(action=name):
                self.assertIn(f"{name} needs", self.refused(name, move, params))

    def test_a_user_without_accounting_rights_is_refused(self):
        posted = self.posted()
        user = new_test_user(self.env, login="act_reader", groups="base.group_user,account.group_account_readonly",
                             company_id=self.env.company.id, company_ids=self.env.company.ids)
        self.agent = chat_agent(self.env(user=user))
        for name, move, params in (
            ("account.post_invoice", self.invoice, None),
            ("account.cancel_draft", self.invoice, None),
            ("account.reset_to_draft", posted, None),
            ("account.send_invoice", posted, None),
            ("account.create_credit_note", posted, None),
            ("account.register_payment", posted, {"journal_id": self.bank.id}),
        ):
            with self.subTest(action=name):
                self.refused(name, move, params)
        self.assertEqual((self.invoice.state, posted.state, posted.payment_state), ("draft", "posted", "not_paid"))

    def test_reset_to_draft_warns_about_the_payments_it_unlinks(self):
        posted = self.posted()
        self.approve(self.propose("account.register_payment", posted, {"journal_id": self.bank.id, "amount": 150}))
        action = self.propose("account.reset_to_draft", posted)
        self.assertEqual(self.rows(action)["Payments unlinked"], "$ 150.00")
        self.assertFalse(self.approve(action)["can_undo"])
        self.assertEqual(posted.state, "draft")

    def test_cancel_draft_and_undo(self):
        action = self.propose("account.cancel_draft", self.invoice)
        self.approve(action)
        self.assertEqual(self.invoice.state, "cancel")
        self.undo(action)
        self.assertEqual(self.invoice.state, "draft")

    def test_send_invoice(self):
        posted = self.posted()
        follower = self.env["res.partner"].create({"name": "Agent", "email": "agent@example.com"})
        posted.message_subscribe(follower.ids)
        with self.mock_mail_gateway():
            action = self.propose("account.send_invoice", posted)
            self.assertFalse(self._new_mails)
            rows = self.rows(action)
            self.assertEqual(action.risk, "external")
            self.assertIn("buyer@deco.example.com", rows["To"])
            self.assertIn("agent@example.com", rows["Also to followers"])
            self.assertIn(posted.name, rows["Subject"])
            self.assertIn(".pdf", rows["Attached"])
            self.assertEqual(rows["Amount"], "$ 1,150.00")
            card = self.approve(action)
        self.assertFalse(card["can_undo"])
        self.assertEqual(self._new_mails.recipient_ids, self.partner_a | follower)
        self.assertEqual(self._new_mails.mail_message_id.subject, rows["Subject"])
        self.assertEqual(self._new_mails.mail_message_id.attachment_ids.mapped("name"), rows["Attached"].split(", "))
        self.assertTrue(posted.is_move_sent)

    def test_send_invoice_needs_an_address(self):
        self.partner_a.email = False
        self.assertIn("no email address", self.refused("account.send_invoice", self.posted()))
        self.partner_a.email = "buyer@deco.example.com"
        posted = self.posted()
        action = self.propose("account.send_invoice", posted)
        self.partner_a.email = False
        with self.mock_mail_gateway():
            self.assertEqual(action.decide_action(action.id, True)["state"], "failed")
        self.assertFalse(self._new_mails)

    def test_full_payment_defaults_to_the_amount_due(self):
        posted = self.posted()
        action = self.propose("account.register_payment", posted, {"journal_id": self.bank.id})
        rows = self.rows(action)
        self.assertEqual((action.risk, rows["Amount"], rows["Still due after"]), ("external", "$ 1,150.00", "$ 0.00"))
        payment = self.approved_result(action)
        self.assertEqual((payment._name, payment.state, payment.amount), ("account.payment", "posted", 1150))
        self.assertIn(posted.payment_state, ("paid", "in_payment"))

    def test_partial_payment_of_a_bill(self):
        bill = self.posted("in_invoice")
        cash = self.company_data["default_journal_cash"]
        action = self.propose("account.register_payment", bill,
                              {"journal_id": cash.id, "amount": 300.5, "date": "2024-02-03"})
        due = bill.amount_total - 300.5
        self.assertEqual(self.rows(action)["Still due after"], f"$ {due:,.2f}")
        payment = self.approved_result(action)
        self.assertEqual((payment.journal_id, payment.date, payment.payment_type),
                         (cash, fields.Date.to_date("2024-02-03"), "outbound"))
        self.assertAlmostEqual(bill.amount_residual, due)
        self.assertEqual(bill.payment_state, "partial")

    def test_payment_values_are_checked(self):
        posted = self.posted()
        sales = self.company_data["default_journal_sale"]
        for params, message in (
            ({}, "journal_id"),
            ({"journal_id": 10**8}, "no account.journal"),
            ({"journal_id": sales.id}, "Use one of"),
            ({"journal_id": self.bank.id, "amount": 0}, "more than zero"),
            ({"journal_id": self.bank.id, "amount": 1150.01}, "still due"),
            ({"journal_id": self.bank.id, "date": "soon"}, "YYYY-MM-DD"),
        ):
            with self.subTest(params=params):
                self.assertIn(message, self.refused("account.register_payment", posted, params))

    def test_payment_never_uses_an_automatic_method(self):
        self.bank.inbound_payment_method_line_ids.payment_method_id.sudo().code = "charges_a_card"
        self.assertIn("manual", self.refused(
            "account.register_payment", self.posted(), {"journal_id": self.bank.id}))

    def test_credit_note_settles_the_invoice_and_can_be_undone(self):
        posted = self.posted()
        action = self.propose("account.create_credit_note", posted, {"reason": "Wrong price"})
        self.assertEqual(self.rows(action)["Reason"], "Wrong price")
        note = self.approved_result(action)
        self.assertEqual((note.move_type, note.state, note.amount_total), ("out_refund", "draft", 1150))
        self.assertIn("Wrong price", note.ref)
        self.undo(action)
        self.assertFalse(note.exists())

        note = self.approved_result(self.propose("account.create_credit_note", posted))
        self.approve(self.propose("account.post_invoice", note))
        self.assertEqual(posted.payment_state, "reversed")

    def test_undo_credit_note_is_refused_once_posted(self):
        action = self.propose("account.create_credit_note", self.posted())
        note = self.approved_result(action)
        note.action_post()
        with self.assertRaisesRegex(Exception, "changed since"):
            action.undo_action(action.id)
        self.assertTrue(note.exists())
