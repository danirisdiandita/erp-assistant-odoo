import json

from odoo.tests import new_test_user, tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.erp_assistant.tests.common import ActionCase, fake_provider, text_turn, tool_turn


@tagged("post_install", "-at_install")
class TestInvoiceForm(ActionCase, AccountTestInvoicingCommon):
    @classmethod
    def setUpClass(cls, chart_template_ref=None):
        super().setUpClass(chart_template_ref=chart_template_ref)
        cls.biller = new_test_user(
            cls.env, login="form_biller", groups="base.group_user,account.group_account_invoice",
            company_id=cls.env.company.id, company_ids=[(6, 0, cls.env.company.ids)],
        )
        cls.init_invoice("out_invoice", partner=cls.partner_a, products=cls.product_a, post=True)

    def setUp(self):
        super().setUp()
        self.act_as(self.biller, account="draft")
        self.Chat = self.agent.env["erp.assistant.conversation"]
        self.chat = self.Chat.browse(self.agent.env.context["erp_assistant_conversation_id"])

    def invoice(self):
        return {"partner_id": self.partner_a.id, "summary": "Invoice",
                "lines": [{"product_id": self.product_a.id, "quantity": 2}]}

    def open_form(self, **known):
        form_id = self.call("ask_user", form="customer_invoice", known=known)["form_id"]
        form = self.agent.env["erp.assistant.form"].browse(form_id)
        return form, {question["key"]: question for question in form._card()["questions"]}

    def answer(self, form, questions, allow=False, **answers):
        prefilled = {key: question["answer"] for key, question in questions.items()}
        return form.submit_form(form.id, {**prefilled, **answers}, allow)

    def say(self, text, *turns):
        with fake_provider(self.env, turns or [text_turn("Ok.")]):
            return self.Chat.send_chat_message(self.chat.id, text)

    def test_no_invoice_is_proposed_before_its_form(self):
        by_record = {"model": "account.move", "summary": "Invoice", "values": {
            "move_type": "out_invoice", "partner_id": self.partner_a.id, "invoice_line_ids": []}}
        for tool, arguments in (("create_invoice", self.invoice()), ("create_record", by_record)):
            result, is_error = self.agent._run_tool(tool, arguments)
            self.assertTrue(is_error)
            self.assertIn("customer_invoice", result)
        form, questions = self.open_form(customer=self.partner_a.name, lines="2 x product_a")
        self.assertIn("still answering", self.agent._run_tool("create_invoice", self.invoice())[0])
        self.answer(form, questions)
        self.assertFalse(self.agent._run_tool("create_invoice", self.invoice())[1])

    def test_other_records_need_no_form(self):
        self.propose("create_record", model="account.move", values={
            "move_type": "in_invoice", "partner_id": self.partner_a.id})

    def test_the_next_invoice_gets_its_own_form(self):
        form, questions = self.open_form(customer=self.partner_a.name, lines="2 x product_a")
        self.answer(form, questions)
        self.approve(self.agent.env["erp.assistant.action"].browse(
            json.loads(self.agent._run_tool("create_invoice", self.invoice())[0])["action_id"]))
        # One job can hold several invoices.
        again, is_error = self.agent._run_tool("create_invoice", self.invoice())
        self.assertFalse(is_error, again)
        action = self.agent.env["erp.assistant.action"].browse(json.loads(again)["action_id"])
        self.say("Not that second one")
        self.assertEqual(action.state, "expired")
        self.assertIn("customer_invoice", self.agent._run_tool("create_invoice", self.invoice())[0])

    def test_a_new_request_after_a_cancel_gets_its_own_form(self):
        form, questions = self.open_form(customer=self.partner_a.name, lines="2 x product_a")
        self.answer(form, questions)
        action_id = json.loads(self.agent._run_tool("create_invoice", self.invoice())[0])["action_id"]
        self.agent.env["erp.assistant.action"].decide_action(action_id, False)
        self.say("Make an invoice for partner_b")
        self.assertIn("customer_invoice", self.agent._run_tool("create_invoice", self.invoice())[0])

    def test_a_skipped_form_counts_for_one_message(self):
        self.open_form()
        self.say("What is the weather?")
        self.say("Make an invoice")
        self.assertIn("customer_invoice", self.agent._run_tool("create_invoice", self.invoice())[0])

    def test_a_currency_the_user_named_is_shown(self):
        group = self.env.ref("base.group_multi_currency")
        self.env.ref("base.group_user").implied_ids -= group
        self.biller.groups_id -= group
        self.assertNotIn("currency", self.open_form()[1])
        self.say("In CHF")
        _form, questions = self.open_form(currency="CHF")
        self.assertIn("CHF", str(questions["currency"]))

    def test_a_correction_before_the_invoice_exists_needs_no_new_form(self):
        self.open_form()
        self.say("For partner_a, 2 of product_a")
        self.assertFalse(self.agent._run_tool("create_invoice", self.invoice())[1])

    def test_the_form_starts_from_what_is_known(self):
        _form, questions = self.open_form(customer="partner_a", lines="2 x product_a", invoice_date="2026-01-05")
        customer = questions["customer"]
        [picked] = customer["answer"]["selected"]
        self.assertEqual(customer["options"][picked]["id"], self.partner_a.id)
        self.assertEqual(questions["lines"]["answer"]["text"], "2 x product_a")
        self.assertEqual(questions["invoice_date"]["answer"], {"selected": [], "text": "2026-01-05"})
        self.assertTrue(questions["payment_terms"]["answer"]["selected"])

    def test_customers_with_the_same_name_are_left_to_the_user(self):
        twins = self.env["res.partner"].create([
            {"name": "Budi Santoso", "city": "Bandung"}, {"name": "Budi Santoso", "city": "Surabaya"}])
        _form, questions = self.open_form(customer="Budi Santoso")
        customer = questions["customer"]
        self.assertEqual({o["id"] for o in customer["options"] if o["label"] == "Budi Santoso"}, set(twins.ids))
        self.assertEqual(customer["answer"], {"selected": [], "text": ""})
        self.assertLessEqual({"Bandung", "Surabaya"}, {option["hint"] for option in customer["options"]})

    def test_the_note_gives_the_model_the_picked_records(self):
        form, questions = self.open_form(customer="partner_a", lines="1 x product_a")
        self.answer(form, questions)
        self.assertIn(f"partner_a (ID {self.partner_a.id})", self.chat.message_ids[-1].content)

    def test_only_what_the_user_may_allow_is_offered(self):
        _form, questions = self.open_form()
        self.assertEqual(len(questions["next_step"]["options"]), 1)
        self.act_as(self.env.user, account="draft")
        form, questions = self.open_form(customer="partner_a", lines="1 x product_a", next_step="confirm")
        self.assertEqual(len(questions["next_step"]["options"]), 3)
        self.assertEqual(questions["next_step"]["answer"]["selected"], [1])
        self.answer(form, questions, allow="act")
        self.assertEqual(self.env["erp.assistant.access"]._app_levels()["account"], "act")

    def test_a_user_who_may_not_invoice_is_told_first(self):
        self.act_as(new_test_user(self.env, login="form_no_biller", groups="base.group_user"), account="draft")
        self.assertIn("may not create invoices", self.refused("ask_user", form="customer_invoice"))

    def test_terms_and_note_reach_the_invoice(self):
        form, questions = self.open_form(customer="partner_a", lines="1 x product_a")
        self.answer(form, questions)
        term = self.env.ref("account.account_payment_term_30days")
        action = self.agent.env["erp.assistant.action"].browse(json.loads(self.agent._run_tool("create_invoice", {
            **self.invoice(), "payment_term_id": term.id, "note": "Thank you", "currency_id": self.env.company.currency_id.id,
        })[0])["action_id"])
        move = self.env["account.move"].browse(self.approve(action)["result"]["id"])
        self.assertEqual((move.invoice_payment_term_id, move.currency_id), (term, self.env.company.currency_id))
        self.assertIn("Thank you", str(move.narration))

    def test_a_chat_from_request_to_draft(self):
        reply = self.say("make invoice", tool_turn("ask_user", {"form": "customer_invoice"}))
        card = reply["messages"][-1]["form"]
        self.assertEqual((card["state"], card["title"]), ("pending", "New customer invoice"))
        questions = {question["key"]: question for question in card["questions"]}
        number = next(i for i, o in enumerate(questions["customer"]["options"]) if o["id"] == self.partner_a.id)
        self.answer(self.agent.env["erp.assistant.form"].browse(card["id"]), questions,
                    customer={"selected": [number], "text": ""}, lines={"selected": [], "text": "2 x product_a"})
        reply = self.say("", tool_turn("create_invoice", self.invoice()), text_turn("Approve it below."))
        self.assertEqual([m["role"] for m in reply["messages"]], ["user", "form", "assistant", "action"])
