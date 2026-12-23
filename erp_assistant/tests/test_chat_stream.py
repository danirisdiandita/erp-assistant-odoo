import json

from odoo.tests import HttpCase, new_test_user, tagged

from odoo import http

from .common import fake_provider, text_turn, tool_turn

URL = "/erp_assistant/chat/stream"


@tagged("post_install", "-at_install")
class TestChatStream(HttpCase):
    def setUp(self):
        super().setUp()
        self.user = new_test_user(self.env, login="stream_user", groups="base.group_user")
        self.authenticate("stream_user", "stream_user")
        self.Conversation = self.env["erp.assistant.conversation"].with_user(self.user)

    def post(self, files=None, **data):
        response = self.url_open(URL, data={"csrf_token": http.Request.csrf_token(self), **data}, files=files)
        self.assertEqual(response.status_code, 200)
        self.assertIn("application/x-ndjson", response.headers["Content-Type"])
        return [json.loads(line) for line in response.text.splitlines()]

    def test_reply_streams_as_events_and_is_saved(self):
        with fake_provider(self.env, [tool_turn("get_context", {}), text_turn("Today is Monday.")]):
            events = self.post(text="What day is it?", conversation_id="")
        self.assertEqual([e["type"] for e in events], ["session", "tool", "text", "text", "done"])
        self.assertEqual("".join(e["text"] for e in events if e["type"] == "text"), "Today is Monday.")
        conversation = self.Conversation.browse(events[0]["session"]["id"])
        self.assertEqual(conversation.user_id, self.user)
        self.assertEqual(
            [m["content"] for m in conversation.get_chat_messages()], ["What day is it?", "Today is Monday."]
        )

    def test_errors_come_back_as_an_event_and_save_nothing(self):
        with fake_provider(self.env, []):
            events = self.post(text="   ")
        self.assertEqual(events, [{"type": "error", "message": "Type a message first.", "saved": False}])
        self.assertFalse(self.Conversation.search([("user_id", "=", self.user.id)]))

    def test_another_users_chat_is_refused(self):
        other = new_test_user(self.env, login="stream_other", groups="base.group_user")
        foreign = self.env["erp.assistant.conversation"].with_user(other).create({})
        with fake_provider(self.env, [text_turn("Hi")]):
            events = self.post(text="Hi", conversation_id=str(foreign.id))
        self.assertEqual([e["type"] for e in events], ["error"])
        self.assertFalse(foreign.message_ids)

    def test_companies_outside_the_users_are_refused(self):
        with fake_provider(self.env, [text_turn("Hi")]):
            events = self.post(text="Hi", allowed_company_ids="[999999]")
        self.assertEqual([e["type"] for e in events], ["error"])

    def test_uploaded_files_are_stored_with_the_message(self):
        files = [("files", ("prices.csv", b"product,price\nDesk,150\n")), ("files", ("notes.txt", b"Due Friday"))]
        with fake_provider(self.env, [text_turn("Two files.")]) as provider:
            events = self.post(files=files, text="Read these", conversation_id="")
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual([f["name"] for f in events[-1]["messages"][0]["files"]], ["prices.csv", "notes.txt"])
        self.assertEqual(provider.calls[0][-1]["files"][1]["text"], "Due Friday")
