from odoo import http
from odoo.exceptions import AccessError, UserError
from odoo.tests import HttpCase, new_test_user, tagged

from .common import ActionCase, chat_agent, fake_provider, text_turn, tool_turn

QUESTIONS = [
    {"label": "Which Budi?", "type": "choice", "options": ["Bandung", "Surabaya"], "required": True},
    {"label": "Send by", "type": "choices", "options": ["Email", "WhatsApp"], "allow_other": True},
    {"label": "Subject", "type": "text", "answer": "March"},
    {"label": "Message", "type": "long_text"},
]


@tagged("post_install", "-at_install")
class TestForm(ActionCase, HttpCase):
    def setUp(self):
        super().setUp()
        self.user = new_test_user(self.env, login="form_user", groups="base.group_user")
        self.act_as(self.user)
        self.Chat = self.env(user=self.user)["erp.assistant.conversation"]
        self.Form = self.env(user=self.user)["erp.assistant.form"]

    def ask(self, turns=(), **arguments):
        """Send a message the assistant answers with a form; returns ``(chat, form card)``."""
        with fake_provider(self.env, [tool_turn("ask_user", {"title": "Write to Budi", **arguments}), *turns]):
            reply = self.Chat.send_chat_message(False, "Write to Budi")
        self.assertEqual(reply["messages"][-1]["role"], "form", reply["messages"])
        return self.Chat.browse(reply["session"]["id"]), reply["messages"][-1]["form"]

    def submit(self, card, allow=False, **answers):
        return self.Form.submit_form(card["id"], {
            key: {"selected": [], "text": "", **answer} for key, answer in answers.items()
        }, allow)

    def test_the_form_ends_the_reply_and_its_answers_continue_it(self):
        chat, card = self.ask(questions=QUESTIONS)
        self.assertFalse(chat.running)
        self.assertEqual([q["type"] for q in card["questions"]], ["choice", "choices", "text", "long_text"])
        self.assertEqual(card["questions"][2]["answer"], {"selected": [], "text": "March"})
        self.submit(card, **{
            "Which Budi?": {"selected": [1]},
            "Send by": {"selected": [0, 1], "text": "Fax"},
            "Message": {"text": "Hello,\nBudi"},
        })
        with fake_provider(self.env, [text_turn("On it.")]) as provider:
            reply = self.Chat.send_chat_message(chat.id, "")
        note = provider.calls[0][-1]
        self.assertEqual(note["role"], "user")
        self.assertEqual(note["content"], (
            '[Form] The user answered the form "Write to Budi":\n- Which Budi?: Surabaya\n'
            "- Send by: Email, WhatsApp, Fax\n- Subject: (left empty)\n- Message: Hello,\n  Budi"
        ))
        self.assertEqual([m["role"] for m in reply["messages"]], ["user", "form", "assistant"])
        self.assertEqual(reply["messages"][1]["form"]["rows"][0], {"label": "Which Budi?", "value": "Surabaya"})

    def test_bad_answers_are_refused_and_the_form_stays_open(self):
        _chat, card = self.ask(questions=QUESTIONS)
        good = {"selected": [0]}
        for answers in (
            {},
            {"Which Budi?": {"selected": [2]}},
            {"Which Budi?": {"selected": [0, 1]}},
            {"Which Budi?": {"selected": [True]}},
            {"Which Budi?": {"text": "Jakarta"}},
            {"Which Budi?": good, "Subject": {"text": "x" * 501}},
        ):
            with self.subTest(answers=answers), self.assertRaises(UserError):
                self.submit(card, **answers)
        self.assertEqual(self.submit(card, **{"Which Budi?": good})["state"], "answered")
        with self.assertRaises(UserError):
            self.submit(card, **{"Which Budi?": good})

    def test_typing_instead_skips_the_form(self):
        chat, card = self.ask(questions=QUESTIONS)
        with fake_provider(self.env, [text_turn("Surabaya it is.")]):
            reply = self.Chat.send_chat_message(chat.id, "The one in Surabaya")
        self.assertEqual([m["role"] for m in reply["messages"]], ["user", "form", "user", "assistant"])
        self.assertEqual(reply["messages"][1]["form"]["state"], "skipped")
        with self.assertRaises(UserError):
            self.submit(card, **{"Which Budi?": {"selected": [0]}})

    def test_another_card_does_not_close_the_form(self):
        chat, card = self.ask(questions=QUESTIONS)
        chat._add_message("action", content="[App access] Allowed.")
        with fake_provider(self.env, []), self.assertRaises(UserError):
            self.Chat.send_chat_message(chat.id, "")
        self.assertEqual(self.submit(card, **{"Which Budi?": {"selected": [0]}})["state"], "answered")

    def test_forms_the_model_gets_wrong_are_refused(self):
        for questions in (
            [], "x", ["x"], [{"label": "A", "type": "date"}], [{"label": "", "type": "text"}],
            [{"label": "A", "type": "choice"}],
            [{"label": "A", "type": "choice", "options": [{"label": "x", "level": "high", "id": 1}]}], [{"label": "A", "type": "text", "options": ["x"]}],
            [{"label": "A", "type": "text"}] * 2, [{"label": str(i), "type": "text"} for i in range(13)],
        ):
            with self.subTest(questions=questions):
                self.refused("ask_user", title="T", questions=questions)
        self.assertFalse(self.Form.search([]))

    def test_an_answer_that_fits_several_options_is_left_to_the_user(self):
        questions = [
            {"label": "A", "type": "choice", "options": ["Budi", "Budi", "Ana"], "answer": "Budi"},
            {"label": "B", "type": "choice", "options": ["Budi Santoso", "Ana"], "answer": "budi"},
            {"label": "C", "type": "choice", "options": ["Ana"], "allow_other": True, "answer": "Citra"},
        ]
        _chat, card = self.ask(questions=questions)
        self.assertEqual([q["answer"] for q in card["questions"]], [
            {"selected": [], "text": ""}, {"selected": [0], "text": ""}, {"selected": [], "text": "Citra"},
        ])

    def test_another_user_cannot_answer_or_edit(self):
        _chat, card = self.ask(questions=QUESTIONS)
        other = new_test_user(self.env, login="form_other", groups="base.group_user")
        answers = {"Which Budi?": {"selected": [0], "text": ""}}
        with self.assertRaises(AccessError):
            self.Form.with_user(other).submit_form(card["id"], answers)
        with self.assertRaises(AccessError):
            self.Form.browse(card["id"]).write({"state": "answered"})

    def test_only_an_admin_allows_an_app_in_the_form(self):
        access = self.env["erp.assistant.access"]
        app = next(app for app in access._installed_apps() if access._app_models(app))
        asked = {"title": "T", "questions": QUESTIONS[:1], "access": {"app": app, "level": "draft"}}
        self.assertIn("request_app_access", self.refused("ask_user", **asked))

        self.agent = chat_agent(self.env(user=self.env.ref("base.user_admin")))
        form = self.agent.env["erp.assistant.form"].browse(self.call("ask_user", **asked)["form_id"])
        answers = {"Which Budi?": {"selected": [0], "text": ""}}
        for allow in (False, "read", "act"):
            with self.subTest(allow=allow), self.assertRaises(UserError):
                form.submit_form(form.id, answers, allow)
        self.assertEqual(access._app_levels().get(app, "off"), "off")
        form.submit_form(form.id, answers, "draft")
        self.assertEqual(access._app_levels()[app], "draft")
        self.assertIn(f"allowed the app {app} at level draft", form.conversation_id.message_ids[-1].content)

    def test_only_one_form_is_open_at_a_time(self):
        self.call("ask_user", title="T", questions=QUESTIONS)
        self.refused("ask_user", title="T", questions=QUESTIONS)

    def test_export_shows_the_answers(self):
        chat, card = self.ask(questions=QUESTIONS)
        self.submit(card, **{"Which Budi?": {"selected": [0]}, "Message": {"text": "[x](https://evil.example)"}})
        self.authenticate("form_user", "form_user")
        text = self.url_open("/erp_assistant/chat/export", data={
            "csrf_token": http.Request.csrf_token(self), "conversation_id": chat.id}).text
        self.assertIn("> **Write to Budi**\n>\n> - Which Budi?: Bandung", text)
        self.assertIn(r"- Message: \[x\](https://evil.example)", text)
