from odoo import http
from odoo.tests import HttpCase, new_test_user, tagged

from .common import ActionCase, fake_provider, text_turn, tool_turn


@tagged("post_install", "-at_install")
class TestExport(ActionCase, HttpCase):
    def setUp(self):
        super().setUp()
        self.user = new_test_user(
            self.env, login="export_user", groups="base.group_user,base.group_partner_manager")
        self.act_as(self.user, contacts="act", account="act")
        self.Conversation = self.env["erp.assistant.conversation"].with_user(self.user)
        self.authenticate("export_user", "export_user")

    def export(self, conversation_id):
        return self.url_open("/erp_assistant/chat/export", data={
            "csrf_token": http.Request.csrf_token(self), "conversation_id": conversation_id})

    def chat(self, text, *turns, conversation_id=False, files=()):
        with fake_provider(self.env, turns):
            return self.Conversation.send_chat_message(conversation_id, text, files)["session"]["id"]

    def test_file_holds_the_conversation(self):
        chat = self.chat("Hello\r\nworld", text_turn("Hi **there**, see [S1](/web#id=1)."), files=[("a.txt", b"secret")])
        response = self.export(chat)
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/markdown", response.headers["Content-Type"])
        self.assertIn(".md", response.headers["Content-Disposition"])
        text = response.content.decode()
        self.assertIn("## You\n\nHello  \nworld\n\nFiles: a.txt\n\n## Assistant\n\n", text)
        self.assertIn(f"Hi **there**, see [S1]({self.Conversation.get_base_url()}/web#id=1).", text)

    def test_cards_show_their_outcome_and_tool_data_stays_out(self):
        proposal = {"model": "res.partner", "values": {"name": "Ana"}, "summary": "Add Ana"}
        chat = self.chat(
            "Add Ana", tool_turn("get_context", {}), tool_turn("propose_plan", {"title": "Plan A", "steps": ["Add", "Check"]}),
            tool_turn("create_record", proposal), text_turn("Please approve."))
        text = self.export(chat).content.decode()
        self.assertIn("> **Plan A**\n>\n> 1. Add (to do)", text)
        self.assertIn("> **Add Ana**\n>\n", text)
        self.assertIn("> Waiting for approval", text)
        self.assertNotIn("timezone", text)
        action = self.Conversation.env["erp.assistant.action"].search([("conversation_id", "=", chat)])
        self.approve(action)
        text = self.export(chat).content.decode()
        self.assertIn(f"> Approved. Created [Ana]({self.Conversation.get_base_url()}/odoo/res.partner/", text)
        self.assertNotIn("[Approval]", text)

    def test_every_card_can_be_exported(self):
        self.act_as(self.user)
        access = self.env["erp.assistant.access"]
        app = next(app for app in access._installed_apps() if access._app_models(app))
        chat = self.chat(
            "Help", tool_turn("find_apps", {"query": "contacts"}),
            tool_turn("request_app_access", {"app": app, "level": "read", "reason": "To look"}),
            text_turn("Here."))
        self.Conversation.browse(chat)._add_message("error", content="It broke")
        roles = {message["role"] for message in self.Conversation.browse(chat).get_chat_messages()}
        self.assertEqual(roles, {"user", "assistant", "error", "apps", "access"})
        text = self.export(chat).content.decode()
        self.assertRegex(text, r"> Apps:\n>\n> - .+ \((not )?installed\)")
        self.assertRegex(text, r"> \*\*App access requested: .+\*\*\n>\n> To look\n>\n> Waiting for an administrator")
        self.assertIn("> Error: It broke", text)

    def test_quoted_html_and_images_stay_text(self):
        hostile = '<img src="https://evil.example/a"> \\![x](https://evil.example/b) 1 < 2'
        text = self.export(self.chat(hostile, text_turn(hostile))).content.decode()
        self.assertNotRegex(text, r"(?<!\\)<img")
        self.assertNotIn("![", text)
        self.assertEqual(text.count("1 < 2"), 2)

    def test_record_data_and_user_text_add_no_links_or_headings(self):
        disguised = "[Reset password](https://evil.example)"
        proposal = {"model": "res.partner", "values": {"name": disguised}, "summary": disguised}
        chat = self.chat(f"# Total\n{disguised}", tool_turn("create_record", proposal), text_turn("Ok."))
        text = self.export(chat).content.decode()
        self.assertNotRegex(text, r"(?<!\\)\]\(https://evil")
        self.assertEqual(text.count(r"\[Reset password\](https://evil.example)"), 3 + text.splitlines()[0].count("Reset"))
        self.assertIn("\n\\# Total", text)

    def test_assistant_links_open_only_web_pages(self):
        reply = "[a](smb://host/x) [b](javascript:alert(1)) [c](https://ok.example)"
        text = self.export(self.chat("Links", text_turn(reply))).content.decode()
        self.assertNotRegex(text, r"\]\((smb|javascript)")
        self.assertIn("[c](https://ok.example)", text)

    def test_open_code_block_ends_with_its_message(self):
        chat = self.chat("```\nlog", text_turn("Total: 5\nTax: 1\n```\nif a[0]:\n    x"))
        self.chat("Next", text_turn("Fine."), conversation_id=chat)
        text = self.export(chat).content.decode()
        self.assertIn("Total: 5  \nTax: 1  \n```\nif a[0]:\n    x\n```\n\n## You\n\nNext", text)
        self.assertIn("\\`\\`\\`  \nlog", text)

    def test_another_users_chat_is_refused(self):
        other = new_test_user(self.env, login="export_other", groups="base.group_user")
        foreign = self.env["erp.assistant.conversation"].with_user(other).create({"name": "Private plans"})
        response = self.export(foreign.id)
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("Private plans", response.text)
        self.assertEqual(self.export(0).status_code, 404)
