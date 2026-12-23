import json

from odoo.tests import tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.erp_assistant.tests.common import (
    CONVERSATION_KEY, chat_agent, fake_provider, run_tool, skip_form, text_turn, tool_turn,
)


@tagged("post_install", "-at_install")
class TestInvoiceTools(AccountTestInvoicingCommon):
    @classmethod
    def setUpClass(cls, chart_template_ref=None):
        super().setUpClass(chart_template_ref=chart_template_ref)
        cls.env["ir.config_parameter"].set_param("erp_assistant.app_access", '{"account": "draft"}')

    def setUp(self):
        super().setUp()
        self.agent = chat_agent(self.env)

    def run_tool(self, tool, **arguments):
        result, is_error = run_tool(self.agent, tool, arguments)
        self.assertFalse(is_error, result)
        return json.loads(result)

    def approve(self, proposal):
        card = self.env["erp.assistant.action"].decide_action(proposal["action_id"], True)
        self.assertEqual(card["state"], "done", card["error"])
        return card["result"]

    def test_search_partners_and_products(self):
        partners = self.run_tool("search_partners", query=self.partner_a.name)
        self.assertIn(self.partner_a.id, [p["id"] for p in partners])
        products = self.run_tool("search_products", query=self.product_a.name, limit=500)
        self.assertIn(self.product_a.id, [p["id"] for p in products])

    def test_create_invoice_is_draft_with_product_price(self):
        count = self.env["account.move"].search_count([])
        proposal = self.run_tool(
            "create_invoice",
            partner_id=self.partner_a.id,
            lines=[
                {"product_id": self.product_a.id, "quantity": 2},
                {"description": "Installation", "price_unit": 50},
            ],
            summary="Draft invoice for partner_a",
        )
        self.assertEqual(proposal["status"], "awaiting_approval")
        self.assertEqual(self.env["account.move"].search_count([]), count)
        move = self.env["account.move"].browse(self.approve(proposal)["id"])
        self.assertEqual(move.state, "draft")
        self.assertEqual(move.move_type, "out_invoice")
        self.assertEqual(move.partner_id, self.partner_a)
        self.assertEqual(len(move.invoice_line_ids), 2)
        self.assertEqual(move.invoice_line_ids[0].price_unit, self.product_a.lst_price)
        self.assertEqual(move.invoice_line_ids[1].price_unit, 50)

    def test_create_partner_goes_through_approval(self):
        proposal = self.run_tool("create_partner", name="Brand New Customer", email="new@example.com")
        self.assertFalse(self.env["res.partner"].search_count([("name", "=", "Brand New Customer")]))
        partner = self.env["res.partner"].browse(self.approve(proposal)["id"])
        self.assertEqual(
            (partner.name, partner.email, partner.is_company), ("Brand New Customer", "new@example.com", True)
        )

    def test_create_invoice_errors_leave_nothing_behind(self):
        count = self.env["account.move"].search_count([])
        for lines in ([], [{"description": "No price"}], [{"product_id": 999999}]):
            result, is_error = run_tool(
                self.agent, "create_invoice", {"partner_id": self.partner_a.id, "lines": lines}
            )
            self.assertTrue(is_error, lines)
        result, is_error = run_tool(self.agent, "create_invoice", {"partner_id": 999999, "lines": [{}]})
        self.assertTrue(is_error)
        self.assertEqual(self.env["account.move"].search_count([]), count)
        self.assertFalse(self.env["erp.assistant.action"].search_count([]))

    def test_chat_proposes_invoice(self):
        skip_form(self.agent, "customer_invoice")
        turns = [
            tool_turn(
                "create_invoice",
                {
                    "partner_id": self.partner_a.id,
                    "lines": [{"product_id": self.product_a.id, "quantity": 3}],
                    "summary": "Draft invoice: 3 x product_a for partner_a",
                },
            ),
            text_turn("I proposed a draft invoice. Approve or cancel it below."),
        ]
        with fake_provider(self.env, turns):
            session = self.env["erp.assistant.conversation"].send_chat_message(
                self.agent.env.context[CONVERSATION_KEY], "Invoice partner_a for 3 of product_a"
            )["session"]
        conversation = self.env["erp.assistant.conversation"].browse(session["id"])
        tool_msg = conversation.message_ids.filtered(lambda m: m.role == "tool")
        self.assertFalse(tool_msg.is_error, tool_msg.content)
        move = self.env["account.move"].browse(self.approve(json.loads(tool_msg.content))["id"])
        self.assertEqual(move.invoice_line_ids.quantity, 3)
