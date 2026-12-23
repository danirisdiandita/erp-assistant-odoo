from odoo import Command
from odoo.exceptions import UserError
from odoo.tests import new_test_user, tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.erp_assistant.tests.common import ActionCase
from odoo.addons.mail.tests.common import MockEmail


@tagged("post_install", "-at_install")
class TestPurchaseActions(ActionCase, AccountTestInvoicingCommon, MockEmail):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = new_test_user(
            cls.env, login="purchase_user", groups="purchase.group_purchase_user", email="buyer@example.com",
            company_id=cls.env.company.id, company_ids=[Command.set(cls.env.company.ids)],
        )
        cls.partner_a.email = "vendor@example.com"
        cls.product_a.purchase_method = "purchase"
        cls.order = cls.env["purchase.order"].create({
            "partner_id": cls.partner_a.id,
            "order_line": [Command.create({
                "product_id": cls.product_a.id, "product_qty": 10, "price_unit": 5, "taxes_id": [],
            })],
        })

    def setUp(self):
        super().setUp()
        self.act_as(self.user, purchase="act", account="draft")

    def test_confirm(self):
        action = self.propose_action("purchase.confirm_order", self.order)
        self.assertEqual(self.order.state, "draft")
        rows = dict(self.rows(action))
        self.assertEqual((rows["Vendor"], rows["Becomes"]), ("partner_a", "Purchase order"))
        self.assertRegex(rows["product_a"], r"10\.00 Units x \$\s5\.00")
        self.assertRegex(rows["Total"], r"\$\s50\.00")
        self.assertEqual(self.approve(action)["result"]["state"], "purchase")
        self.assertNotIn("not confirmed", action._note())
        self.assertIn("needs draft or sent", self.refuse_action("purchase.confirm_order", self.order))

    def test_confirm_above_the_approval_amount_says_so(self):
        self.order.company_id.write({"po_double_validation": "two_step", "po_double_validation_amount": 20})
        action = self.propose_action("purchase.confirm_order", self.order)
        self.assertEqual(dict(self.rows(action))["Becomes"], "Waits for a purchase manager's approval")
        self.assertEqual(self.approve(action)["result"]["state"], "to approve")
        self.assertEqual(self.order.state, "to approve")
        self.assertIn("not confirmed yet", action.conversation_id.message_ids[-1].content)

    def test_email_to_the_vendor(self):
        with self.mock_mail_gateway():
            action = self.propose_action("purchase.email_order", self.order)
        self.assertFalse(self._new_mails)
        rows = self.rows(action)
        self.assertIn(("To", '"partner_a" <vendor@example.com>'), rows)
        self.assertIn(("Subject", f"{self.order.company_id.name} Order (Ref {self.order.name})"), rows)
        self.assertIn("Dear partner_a", dict(rows)["Message"])
        self.assertIn(("Attachment", "Request for Quotation (PDF)"), rows)
        with self.mock_mail_gateway():
            self.approve(action)
        self.assertEqual(self.order.state, "sent")
        # Everyone emailed was on the card, the order's followers included.
        shown = [value for label, value in rows if label in ("To", "Also to follower")]
        self.assertCountEqual([mail["email_to"] for mail in self._mails], [[value] for value in shown])
        self.assertIn("a request for quotation", self._mails[0]["body"])
        self.assertEqual(len(self._mails[0]["attachments"]), 1)

    def test_email_refusals(self):
        self.partner_a.email = False
        self.assertIn("no email address", self.refuse_action("purchase.email_order", self.order))
        self.order.button_cancel()
        self.assertIn("is in state cancel", self.refuse_action("purchase.email_order", self.order))

    def test_bill_and_undo(self):
        self.assertIn("needs purchase", self.refuse_action("purchase.create_bill", self.order))
        self.order.button_confirm()
        action = self.propose_action("purchase.create_bill", self.order)
        self.assertFalse(self.order.invoice_ids)
        card = self.approve(action)
        bill = self.order.invoice_ids
        self.assertEqual((card["result"]["id"], bill.move_type, bill.state, bill.amount_untaxed),
                         (bill.id, "in_invoice", "draft", 50))
        self.assertIn("/odoo/account.move/%d" % bill.id, card["result"]["url"])
        self.refuse_action("purchase.create_bill", self.order)
        with self.assertRaisesRegex(UserError, "Invoicing rights"):
            action.undo_action(action.id)
        self.user.groups_id += self.env.ref("account.group_account_invoice")
        action.undo_action(action.id)
        self.assertEqual(bill.state, "cancel")
        self.assertEqual(self.order.order_line.qty_to_invoice, 10)

    def test_a_posted_bill_is_not_undone(self):
        self.order.button_confirm()
        action = self.propose_action("purchase.create_bill", self.order)
        self.approve(action)
        self.order.invoice_ids.write({"invoice_date": "2026-01-01"})
        self.order.invoice_ids.action_post()
        with self.assertRaisesRegex(UserError, "changed or removed"):
            action.undo_action(action.id)

    def test_bill_needs_the_invoicing_app(self):
        self.order.button_confirm()
        self.act_as(self.user, purchase="act")
        self.assertIn("app account", self.refuse_action("purchase.create_bill", self.order))

    def test_cancel(self):
        self.order.button_confirm()
        self.run_action("purchase.cancel_order", self.order)
        self.assertEqual(self.order.state, "cancel")
        self.assertIn("is in state cancel", self.refuse_action("purchase.cancel_order", self.order))

    def test_needs_purchase_rights(self):
        plain = new_test_user(self.env, login="purchase_none", groups="base.group_user")
        self.act_as(plain, purchase="act", account="draft")
        for name in ("purchase.confirm_order", "purchase.email_order", "purchase.cancel_order"):
            self.refuse_action(name, self.order)
        self.assertEqual(self.order.state, "draft")
