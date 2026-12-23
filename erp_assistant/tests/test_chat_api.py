from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, new_test_user, tagged

from odoo.addons.erp_assistant.providers.anthropic_provider import to_anthropic_messages
from odoo.addons.erp_assistant.providers.openai_provider import to_openai_messages

from .common import fake_provider, text_turn, tool_turn


@tagged("post_install", "-at_install")
class TestChatApi(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["ir.config_parameter"].set_param("erp_assistant.provider", "manual")
        cls.env["ir.config_parameter"].set_param("erp_assistant.audience", False)
        cls.user = new_test_user(cls.env, login="chat_user", groups="base.group_user")
        cls.other = new_test_user(cls.env, login="chat_other", groups="base.group_user")
        cls.env = cls.env(user=cls.user)
        cls.Conversation = cls.env["erp.assistant.conversation"]

    def test_send_without_id_creates_named_session(self):
        text = "  Create an invoice for Azure Interior with a name longer than sixty characters  "
        result = self.Conversation.send_chat_message(False, text)
        self.assertEqual(result["session"]["name"], text.strip()[:60])
        self.assertEqual([m["role"] for m in result["messages"]], ["user", "assistant"])
        self.assertEqual(result["messages"][0]["content"], text.strip())
        self.assertIn("mockup", result["messages"][1]["content"].lower())
        self.assertEqual(self.Conversation.browse(result["session"]["id"]).user_id, self.user)

    def test_second_send_appends_and_keeps_name(self):
        first = self.Conversation.send_chat_message(None, "Hello")
        second = self.Conversation.send_chat_message(first["session"]["id"], "Find customer Deco Addict")
        self.assertEqual(second["session"], first["session"])
        self.assertFalse(second["session"]["running"])
        self.assertEqual([m["role"] for m in second["messages"]], ["user", "assistant"] * 2)
        self.assertEqual(second["messages"][2]["content"], "Find customer Deco Addict")

    def test_sessions_most_recent_first_and_own_only(self):
        older = self.Conversation.create({"name": "Older"})
        newer = self.Conversation.create({"name": "Newer"})
        self.Conversation.with_user(self.other).create({"name": "Not mine"})
        self.env.cr.execute(
            "UPDATE erp_assistant_conversation SET write_date = now() - interval '1 hour' WHERE id = %s",
            [older.id],
        )
        self.env.invalidate_all()
        self.assertEqual(
            self.Conversation.get_chat_sessions()["sessions"],
            [
                {"id": newer.id, "name": "Newer", "running": False},
                {"id": older.id, "name": "Older", "running": False},
            ],
        )

    def test_sessions_load_in_pages_until_the_last(self):
        created = self.Conversation.create([{"name": f"Chat {i}"} for i in range(5)])
        seen, offset, pages = [], 0, 0
        while True:
            page = self.Conversation.get_chat_sessions(offset, 2)
            seen += [s["id"] for s in page["sessions"]]
            offset, pages = len(seen), pages + 1
            if not page["has_more"]:
                break
        self.assertEqual(sorted(seen), sorted(created.ids), "every chat once, none twice")
        self.assertEqual(pages, 3)

    def test_messages_omit_tool_rows_and_empty_assistant_turns(self):
        with fake_provider(self.env, [tool_turn("get_context", {}), text_turn("Done.")]):
            result = self.Conversation.send_chat_message(False, "What day is it?")
        conversation = self.Conversation.browse(result["session"]["id"])
        self.assertEqual(conversation.message_ids.mapped("role"), ["user", "assistant", "tool", "assistant"])
        messages = conversation.get_chat_messages()
        self.assertEqual(messages, result["messages"])
        self.assertEqual([(m["role"], m["content"]) for m in messages], [("user", "What day is it?"), ("assistant", "Done.")])

    def test_empty_text_rejected(self):
        for text in ("", "   ", None):
            with self.subTest(text=text), self.assertRaises(UserError):
                self.Conversation.send_chat_message(False, text)

    def test_empty_send_continues_only_after_a_decision(self):
        conversation = self.Conversation.create({})
        conversation._add_message("user", content="Make a draft")
        conversation._add_message("assistant", content="Approve it below.", provider="anthropic", raw=None)
        with self.assertRaises(UserError):
            self.Conversation.send_chat_message(conversation.id, "")

        note = "[Approval] The user approved: X. Result: X /web#id=1"
        conversation._add_message("action", content=note)
        with fake_provider(self.env, [text_turn("Next, the product.")]) as provider:
            messages = self.Conversation.send_chat_message(conversation.id, "")["messages"]
        self.assertEqual(
            [(m["role"], m["content"]) for m in messages],
            [("user", "Make a draft"), ("assistant", "Approve it below."), ("assistant", "Next, the product.")],
        )
        self.assertEqual(provider.calls[0][-1], {"role": "user", "content": note})
        with self.assertRaises(UserError):
            self.Conversation.send_chat_message(conversation.id, "")

        conversation._add_message("user", content="Thanks")
        history = conversation._history()
        self.assertEqual([m["role"] for m in history], ["user", "assistant", "user", "assistant", "user"])
        self.assertEqual((history[2]["content"], history[4]["content"]), (note, "Thanks"))
        self.assertEqual(
            [m["role"] for m in to_anthropic_messages(history)], ["user", "assistant", "user", "assistant", "user"]
        )

    def test_cannot_send_to_another_users_session(self):
        foreign = self.Conversation.with_user(self.other).create({})
        with self.assertRaises(AccessError):
            self.Conversation.send_chat_message(foreign.id, "Hi")

    def test_history_joins_approval_notes_into_the_next_user_turn(self):
        conversation = self.Conversation.create({})
        conversation._add_message("user", content="Make a draft")
        conversation._add_message("assistant", content="Approve it below.", provider="anthropic", raw=None)
        conversation._add_message("action", content="[Approval] The user cancelled: X. Nothing was changed.")
        conversation._add_message("user", content="Why not?")
        history = conversation._history()
        self.assertEqual([m["role"] for m in history], ["user", "assistant", "user"])
        self.assertEqual(
            history[-1]["content"], "[Approval] The user cancelled: X. Nothing was changed.\n\nWhy not?"
        )
        self.assertEqual(
            [m["role"] for m in to_anthropic_messages(history)], ["user", "assistant", "user"]
        )
        self.assertEqual(
            [m["role"] for m in to_openai_messages("sys", history)], ["system", "user", "assistant", "user"]
        )
        self.assertNotIn("action", [m["role"] for m in conversation.get_chat_messages()])

    def test_events_stream_text_and_tools_then_the_saved_chat(self):
        with fake_provider(self.env, [tool_turn("get_context", {}), text_turn("All done.")]):
            events = list(self.Conversation._chat_events(False, "What day is it?"))
        self.assertEqual([e["type"] for e in events], ["session", "tool", "text", "text", "done"])
        self.assertEqual("".join(e["text"] for e in events if e["type"] == "text"), "All done.")
        self.assertEqual(events[1]["name"], "get_context")
        self.assertEqual(events[0]["session"]["id"], events[-1]["session"]["id"])
        self.assertEqual([m["role"] for m in events[-1]["messages"]], ["user", "assistant"])
