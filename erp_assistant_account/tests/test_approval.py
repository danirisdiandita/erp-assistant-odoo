import json

from odoo.exceptions import AccessError
from odoo.tests import new_test_user, tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.erp_assistant.providers.anthropic_provider import to_anthropic_messages
from odoo.addons.erp_assistant.providers.openai_provider import to_openai_messages
from odoo.addons.erp_assistant.tests.common import CONVERSATION_KEY, fake_provider, run_tool, skip_form, text_turn, tool_turn


@tagged("post_install", "-at_install")
class TestApproval(AccountTestInvoicingCommon):
    @classmethod
    def setUpClass(cls, chart_template_ref=None):
        super().setUpClass(chart_template_ref=chart_template_ref)
        cls.env["ir.config_parameter"].set_param("erp_assistant.app_access", '{"account": "draft"}')
        cls.Action = cls.env["erp.assistant.action"]
        cls.Move = cls.env["account.move"]
        cls.draft = cls.init_invoice("out_invoice", products=cls.product_a)

    def setUp(self):
        super().setUp()
        self.conversation = self.env["erp.assistant.conversation"].create({})
        self.agent = self.env["erp.assistant.agent"].with_context(**{CONVERSATION_KEY: self.conversation.id})

    def propose(self, tool="create_invoice", **arguments):
        if tool == "create_invoice":
            arguments = {
                "partner_id": self.partner_a.id,
                "lines": [{"product_id": self.product_a.id, "quantity": 2}],
                **arguments,
            }
        result, is_error = run_tool(self.agent, tool, arguments)
        self.assertFalse(is_error, result)
        return self.Action.browse(json.loads(result)["action_id"])

    def decide(self, action, approved):
        # As in the chat, where approving is a later request that reads the change back from the database.
        self.env.flush_all()
        self.env.invalidate_all()
        return self.Action.decide_action(action.id, approved)

    def test_proposal_writes_nothing_and_previews_names(self):
        count = self.Move.search_count([])
        action = self.propose(summary="Invoice partner_a")
        self.assertEqual(self.Move.search_count([]), count)
        self.assertEqual((action.state, action.operation, action.model), ("pending", "create", "account.move"))
        preview = {row["label"]: row["value"] for row in action.preview}
        values = " ".join(preview.values())
        self.assertIn(self.partner_a.display_name, values)
        self.assertIn(self.product_a.display_name, values)
        self.assertNotIn(f": {self.product_a.id},", values)
        self.assertEqual(preview["Type"], "Customer Invoice")
        self.assertIn("Total", preview)

    def test_records_whose_state_follows_their_parent_can_be_drafted(self):
        action = self.propose("create_record", model="account.payment", summary="Payment from partner_a", values={
            "payment_type": "inbound", "partner_type": "customer", "partner_id": self.partner_a.id, "amount": 10,
        })
        card = self.decide(action, True)
        self.assertEqual(card["state"], "done", card["error"])
        payment = self.env["account.payment"].browse(card["result"]["id"])
        self.assertEqual((payment.state, payment.amount, payment.partner_id), ("draft", 10, self.partner_a))

    def test_approve_creates_one_draft_and_is_idempotent(self):
        count = self.Move.search_count([])
        action = self.propose(summary="Invoice partner_a")
        card = self.decide(action, True)
        self.assertEqual(card["state"], "done")
        move = self.Move.browse(card["result"]["id"])
        self.assertEqual((move.state, move.partner_id), ("draft", self.partner_a))
        self.assertEqual(card["result"]["url"], f"/web#id={move.id}&model=account.move&view_type=form")
        self.assertEqual(self.decide(action, True), card)
        self.assertEqual(self.decide(action, False)["state"], "done")
        self.assertEqual(self.Move.search_count([]), count + 1)
        self.assertEqual(self.conversation.message_ids.filtered(lambda m: m.role == "action").action_id, action)

    def test_cancel_writes_nothing(self):
        count = self.Move.search_count([])
        action = self.propose(summary="Invoice partner_a")
        self.assertEqual(self.decide(action, False)["state"], "cancelled")
        self.assertEqual(self.decide(action, True)["state"], "cancelled")
        self.assertEqual(self.Move.search_count([]), count)
        note = self.conversation.message_ids[-1]
        self.assertEqual(note.role, "action")
        self.assertEqual(note.content, "[Approval] The user cancelled: Invoice partner_a. Nothing was changed.")

    def test_new_user_message_expires_pending(self):
        action = self.propose(summary="Invoice partner_a")
        with fake_provider(self.env, [text_turn("OK.")]):
            self.conversation.send_chat_message(self.conversation.id, "Actually, never mind")
        self.assertEqual(action.state, "expired")
        roles = self.conversation.message_ids.mapped("role")
        self.assertEqual(roles[:2], ["action", "user"])
        count = self.Move.search_count([])
        self.assertEqual(self.decide(action, True)["state"], "expired")
        self.assertEqual(self.Move.search_count([]), count)

    def test_one_pending_proposal_per_chat(self):
        first = self.propose(summary="First")
        result, is_error = run_tool(self.agent, "create_partner", {"name": "Second"})
        self.assertTrue(is_error)
        self.assertIn("waiting for the user's decision", result)
        self.decide(first, False)
        self.propose("create_partner", name="Second")

    def test_pending_expires_after_24_hours(self):
        count = self.Move.search_count([])
        action = self.propose(summary="Invoice partner_a")
        self.env.cr.execute(
            "UPDATE erp_assistant_action SET create_date = now() - interval '25 hours' WHERE id = %s",
            [action.id],
        )
        self.env.invalidate_all()
        self.assertEqual(self.decide(action, True)["state"], "expired")
        self.assertEqual(self.Move.search_count([]), count)

    def test_access_revoked_before_approval_fails(self):
        count = self.Move.search_count([])
        action = self.propose(summary="Invoice partner_a")
        self.env["ir.config_parameter"].set_param("erp_assistant.app_access", '{"account": "read"}')
        card = self.decide(action, True)
        self.assertEqual(card["state"], "failed")
        self.assertIn("may only read", card["error"])
        self.assertEqual(self.Move.search_count([]), count)
        self.assertIn("It failed, nothing was changed", self.conversation.message_ids[-1].content)

    def test_record_posted_before_approval_fails(self):
        action = self.propose(
            "update_record", model="account.move", record_id=self.draft.id, values={"ref": "Changed"}
        )
        self.assertEqual(action.preview[0]["value"], self.draft.display_name)
        self.draft.action_post()
        card = self.decide(action, True)
        self.assertEqual(card["state"], "failed")
        self.assertIn("not a draft", card["error"])
        self.assertNotEqual(self.draft.ref, "Changed")

    def test_other_user_cannot_read_or_decide(self):
        action = self.propose(summary="Invoice partner_a")
        other = new_test_user(self.env, login="approval_other", groups="base.group_user,account.group_account_invoice")
        with self.assertRaises(AccessError):
            action.with_user(other).read(["summary"])
        with self.assertRaises(AccessError):
            self.Action.with_user(other).decide_action(action.id, True)
        self.assertEqual(action.state, "pending")

    def test_actions_cannot_be_created_or_edited_directly(self):
        action = self.propose(summary="Invoice partner_a")
        with self.assertRaises(AccessError):
            self.Action.create({
                "conversation_id": self.conversation.id,
                "operation": "create",
                "model": "account.move",
                "values": {"move_type": "out_invoice"},
            })
        for vals in ({"state": "done"}, {"values": {"ref": "x"}}, {"model": "res.partner"}):
            with self.subTest(vals=vals), self.assertRaises(AccessError):
                action.with_context(erp_assistant_action="deciding").write(vals)
        self.assertEqual(action.state, "pending")

    def test_labels_are_cleaned_with_defaults(self):
        action = self.propose(
            summary="Invoice\npartner_a\x07",
            approve_label="Create\n draft\u202e invoice " + "x" * 60,
            cancel_label="  \n ",
        )
        card = action._card()
        self.assertEqual(card["summary"], "Invoice partner_a")
        self.assertEqual(len(card["approve_label"]), 40)
        self.assertTrue(card["approve_label"].startswith("Create draft invoice x"))
        self.assertEqual(card["cancel_label"], "Cancel")
        self.decide(action, False)
        self.assertEqual(self.propose(summary="Again")._card()["approve_label"], "Approve and execute")

    def test_chat_flow_reports_approval_to_the_model(self):
        proposal = {
            "partner_id": self.partner_a.id,
            "lines": [{"product_id": self.product_a.id}],
            "summary": "Draft invoice for partner_a",
            "approve_label": "Create draft invoice",
        }
        turn = tool_turn("create_invoice", proposal)
        turn.model = "test-model"
        skip_form(self.agent, "customer_invoice")
        with fake_provider(self.env, [turn, text_turn("Approve it below.")]):
            self.conversation.send_chat_message(self.conversation.id, "Invoice partner_a")
        messages = self.conversation.get_chat_messages()
        pending = messages[-1]
        self.assertEqual((pending["role"], pending["action"]["state"]), ("action", "pending"))
        self.assertEqual(pending["action"]["approve_label"], "Create draft invoice")
        self.assertEqual(self.Action.browse(pending["action"]["id"]).ai_model, "test-model")

        card = self.decide(self.Action.browse(pending["action"]["id"]), True)
        messages = self.conversation.get_chat_messages()
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "action"])
        self.assertEqual(messages[-1]["action"], card)

        with fake_provider(self.env, [text_turn("Done.")]) as provider:
            self.conversation.send_chat_message(self.conversation.id, "Thanks")
        history = provider.calls[0]
        self.assertEqual(
            history[-1]["content"],
            f"[Approval] The user approved: Draft invoice for partner_a. Result: "
            f"{card['result']['display_name']} {card['result']['url']}\n\nThanks",
        )
        anthropic = to_anthropic_messages(history)
        roles = [m["role"] for m in anthropic]
        self.assertTrue(all(a != b for a, b in zip(roles, roles[1:])), roles)
        self.assertEqual(anthropic[-1], {"role": "user", "content": history[-1]["content"]})
        openai = to_openai_messages("sys", history)
        self.assertEqual(openai[-1], {"role": "user", "content": history[-1]["content"]})

    def test_deleting_the_chat_keeps_its_changes_as_audit_log(self):
        done = self.propose(summary="Invoice partner_a")
        self.decide(done, True)
        pending = self.propose(summary="Another")
        self.conversation.unlink()
        self.assertEqual((done.state, pending.state), ("done", "expired"))
        self.assertFalse(done.conversation_id)
        self.assertEqual(self.Action.undo_action(done.id)["state"], "undone")
