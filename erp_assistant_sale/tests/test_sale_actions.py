import json

from odoo import Command
from odoo.tests import new_test_user, tagged

from odoo.addons.erp_assistant.tests.common import chat_agent, run_tool
from odoo.addons.erp_assistant_account.tests.test_account_actions import ActionCase


@tagged("post_install", "-at_install")
class TestSaleActions(ActionCase):
    @classmethod
    def setUpClass(cls, chart_template_ref=None):
        super().setUpClass(chart_template_ref=chart_template_ref)
        cls.env.user.groups_id |= cls.env.ref("sales_team.group_sale_manager")
        cls.set_levels(sale_management="act", account="act")
        cls.order = cls.env["sale.order"].create({
            "partner_id": cls.partner_a.id,
            "order_line": [Command.create({"product_id": cls.product_a.id, "product_uom_qty": 2})],
        })

    def test_s1_accepted_quote_to_emailed_invoice_on_one_plan(self):
        steps = ["Confirm the order", "Create the invoice", "Post it", "Email it"]
        result, _error = run_tool(self.agent, "propose_plan", {"title": "Bill Deco Addict", "steps": steps})
        plan = self.env["erp.assistant.plan"].browse(json.loads(result)["plan_id"])

        with self.mock_mail_gateway():
            self.approve(self.propose("sale.confirm_order", self.order, plan_step=1))
            invoice = self.approved_result(self.propose("sale.create_invoice", self.order, plan_step=2))
            self.approve(self.propose("account.post_invoice", invoice, plan_step=3))
            self.assertFalse(self._new_mails)
            self.approve(self.propose("account.send_invoice", invoice, plan_step=4))

        self.assertEqual([step["state"] for step in plan._card()["steps"]], ["done"] * 4)
        self.assertEqual((self.order.state, self.order.invoice_status), ("sale", "invoiced"))
        self.assertEqual((invoice.state, invoice.amount_total), ("posted", self.order.amount_total))
        self.assertEqual(len(self._new_mails), 1)
        self.assertEqual(self._new_mails.recipient_ids, self.partner_a)

    def test_confirm(self):
        action = self.propose("sale.confirm_order", self.order)
        self.assertEqual((self.order.state, action.risk), ("draft", "commit"))
        self.assertEqual(self.rows(action)["Total"], "$ 2,300.00")
        self.assertFalse(self.approve(action)["can_undo"])
        self.assertEqual(self.order.state, "sale")

    def test_confirming_that_emails_the_customer_is_external(self):
        if "sale_order_template_id" not in self.order._fields:
            self.skipTest("sale_management is not installed")
        self.order.sale_order_template_id = self.env["sale.order.template"].create({
            "name": "Welcome", "mail_template_id": self.env.ref("sale.mail_template_sale_confirmation").id,
        })
        with self.mock_mail_gateway():
            action = self.propose("sale.confirm_order", self.order)
        self.assertEqual(action.risk, "external")
        self.assertIn("buyer@deco.example.com", self.rows(action)["To"])

    def test_wrong_states_are_refused(self):
        self.assertIn("needs sale", self.refused("sale.create_invoice", self.order))
        self.order.action_confirm()
        self.assertIn("needs draft or sent", self.refused("sale.confirm_order", self.order))
        self.order.with_context(disable_cancel_warning=True).action_cancel()
        for name in ("sale.confirm_order", "sale.create_invoice", "sale.send_quotation", "sale.cancel_order"):
            with self.subTest(action=name):
                self.assertIn(f"{name} needs", self.refused(name, self.order))

    def test_a_user_without_sales_rights_is_refused(self):
        user = new_test_user(self.env, login="act_nobody", groups="base.group_user,account.group_account_readonly",
                             company_id=self.env.company.id, company_ids=self.env.company.ids)
        confirmed = self.order.copy()
        confirmed.action_confirm()
        self.agent = chat_agent(self.env(user=user))
        for name, order in (
            ("sale.confirm_order", self.order),
            ("sale.create_invoice", confirmed),
            ("sale.send_quotation", self.order),
            ("sale.cancel_order", self.order),
        ):
            with self.subTest(action=name):
                self.refused(name, order)
        self.assertEqual((self.order.state, confirmed.invoice_count), ("draft", 0))

    def test_create_invoice_and_undo(self):
        self.order.action_confirm()
        action = self.propose("sale.create_invoice", self.order)
        self.assertEqual(self.rows(action)["Total"], "$ 2,300.00")
        self.assertFalse(self.order.invoice_ids)
        invoice = self.approved_result(action)
        self.assertEqual((invoice, invoice.state), (self.order.invoice_ids, "draft"))
        self.undo(action)
        self.assertFalse(invoice.exists())
        self.assertEqual(self.order.invoice_status, "to invoice")
        self.assertEqual(self.approved_result(self.propose("sale.create_invoice", self.order)).amount_total, 2300)

    def test_down_payments(self):
        self.order.action_confirm()
        lines = self.order.order_line
        for params, total in (({"down_payment_percent": 30}, 690), ({"down_payment_amount": 500}, 500)):
            with self.subTest(params=params):
                action = self.propose("sale.create_invoice", self.order, params)
                self.assertEqual(self.rows(action)["Total"], f"$ {total:,.2f}")
                invoice = self.approved_result(action)
                self.assertAlmostEqual(invoice.amount_total, total)
                self.undo(action)
                self.assertFalse(invoice.exists())
                self.assertEqual(self.order.order_line, lines)

        self.approved_result(self.propose("sale.create_invoice", self.order, {"down_payment_percent": 30})).action_post()
        final = self.approved_result(self.propose("sale.create_invoice", self.order))
        self.assertAlmostEqual(final.amount_total, 1610)

    def test_down_payment_values_are_checked(self):
        self.order.action_confirm()
        for params, message in (
            ({"down_payment_percent": 101}, "left to invoice"),
            ({"down_payment_amount": 2300.01}, "left to invoice"),
            ({"down_payment_percent": 0}, "more than zero"),
            ({"down_payment_percent": 10, "down_payment_amount": 10}, "not both"),
        ):
            with self.subTest(params=params):
                self.assertIn(message, self.refused("sale.create_invoice", self.order, params))

    def test_create_invoice_needs_the_invoicing_app(self):
        self.order.action_confirm()
        self.set_levels(sale_management="act")
        self.assertIn("request_app_access", self.refused("sale.create_invoice", self.order))

    def test_send_quotation(self):
        with self.mock_mail_gateway():
            action = self.propose("sale.send_quotation", self.order)
            self.assertFalse(self._new_mails)
            rows = self.rows(action)
            self.assertEqual((action.risk, self.order.state), ("external", "draft"))
            self.assertIn("buyer@deco.example.com", rows["To"])
            self.assertIn(self.order.name, rows["Subject"])
            self.assertIn(self.order.name, rows["Attached"])
            self.assertEqual(rows["Amount"], "$ 2,300.00")
            self.approve(action)
        self.assertEqual(self.order.state, "sent")
        self.assertEqual(self._new_mails.recipient_ids, self.partner_a)
        self.assertEqual(self._new_mails.mail_message_id.attachment_ids.mapped("name"), rows["Attached"].split(", "))

    def test_send_quotation_needs_an_address(self):
        self.partner_a.email = False
        self.assertIn("no email address", self.refused("sale.send_quotation", self.order))

    def test_cancel(self):
        self.order.action_confirm()
        invoice = self.order._create_invoices()
        with self.mock_mail_gateway():
            action = self.propose("sale.cancel_order", self.order)
            self.assertIn("Draft invoices cancelled", self.rows(action))
            self.assertFalse(self.approve(action)["can_undo"])
        self.assertEqual((self.order.state, invoice.state), ("cancel", "cancel"))
        self.assertFalse(self._new_mails)
