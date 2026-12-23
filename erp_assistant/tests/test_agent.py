import json

from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, new_test_user, tagged

from odoo.addons.erp_assistant.providers import ProviderError, ProviderTurn

from .common import fake_provider, text_turn, tool_turn


@tagged("post_install", "-at_install")
class TestAgent(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = new_test_user(cls.env, login="assistant_user", groups="base.group_user")
        cls.env = cls.env(user=cls.user)
        cls.agent = cls.env["erp.assistant.agent"]
        cls.conversation = cls.env["erp.assistant.conversation"].create({})

    def send(self, text):
        return self.conversation.send_chat_message(self.conversation.id, text)

    def test_get_context_tool(self):
        result, is_error = self.agent._run_tool("get_context", {})
        self.assertFalse(is_error)
        self.assertEqual(json.loads(result)["user"], self.user.name)

    def find_apps(self, query, agent=None):
        result, is_error = (self.agent if agent is None else agent)._run_tool("find_apps", {"query": query})
        self.assertFalse(is_error, result)
        return json.loads(result)

    def test_find_apps_links_an_installed_app_to_its_menu(self):
        found = self.find_apps("ERP Assistant")
        app = next(a for a in found["apps"] if a["name"] == "ERP Assistant")
        self.assertTrue(app["installed"])
        self.assertEqual(app["url"], f"/odoo?menu_id={self.env.ref('erp_assistant.erp_assistant_menu_root').id}")
        self.assertFalse(found["can_install"])

    def test_find_apps_links_a_missing_app_to_its_page_in_apps(self):
        missing = self.env["ir.module.module"].search(
            [("application", "=", True), ("state", "=", "uninstalled")], limit=1
        )
        found = self.find_apps(missing.shortdesc)
        app = next(a for a in found["apps"] if a["name"] == missing.shortdesc)
        self.assertFalse(app["installed"])
        self.assertTrue(app["url"].startswith(f"/odoo/action-{self.env.ref('base.open_module_tree').id}/{missing.id}"))
        admin_agent = self.agent.with_user(self.env.ref("base.user_admin"))
        self.assertTrue(self.find_apps(missing.shortdesc, admin_agent)["can_install"])

    def test_found_apps_show_as_a_card_under_the_reply(self):
        turns = [tool_turn("find_apps", {"query": "ERP Assistant"}), text_turn("It is the card below.")]
        with fake_provider(self.env, turns):
            messages = self.send("Where is ERP Assistant?")["messages"]
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "apps"])
        app = next(a for a in messages[2]["apps"] if a["module"] == "erp_assistant")
        self.assertTrue(app["installed"])
        self.assertEqual(app["url"], f"/odoo?menu_id={self.env.ref('erp_assistant.erp_assistant_menu_root').id}")
        self.assertEqual(app["icon"], "/erp_assistant/static/description/icon.png")
        self.assertFalse(messages[2]["can_install"])

    def test_find_apps_needs_a_name(self):
        self.assertTrue(self.agent._run_tool("find_apps", {"query": " "})[1])

    def test_unknown_tool_and_bad_arguments(self):
        self.assertEqual(self.agent._run_tool("nope", {}), ("Unknown tool: nope", True))
        self.assertTrue(self.agent._run_tool("get_context", {"x": 1})[1])
        self.assertTrue(self.agent._run_tool("get_context", None)[1])

    def test_tool_definitions_sorted_without_method(self):
        defs = self.agent._get_tool_definitions()
        self.assertEqual([d["name"] for d in defs], sorted(d["name"] for d in defs))
        self.assertNotIn("method", defs[0])

    def test_tool_loop(self):
        with fake_provider(self.env, [tool_turn("get_context", {}), text_turn("Today is a fine day.")]) as p:
            result = self.send("What day is it?")
        roles = self.conversation.message_ids.mapped("role")
        self.assertEqual(roles, ["user", "assistant", "tool", "assistant"])
        self.assertEqual(self.conversation.name, "What day is it?")
        # The second call carries the tool result back to the model.
        self.assertEqual(p.calls[1][-1]["role"], "tool")
        self.assertFalse(p.calls[1][-1]["is_error"])
        self.assertEqual(result["messages"][-1]["content"], "Today is a fine day.")

    def test_provider_error_is_shown(self):
        def fail(history):
            raise ProviderError("No key configured")

        with fake_provider(self.env, [fail]):
            self.send("Hi")
        last = self.conversation.message_ids[-1]
        self.assertEqual((last.role, last.content), ("error", "No key configured"))

    def test_refusal_and_error_messages_not_sent_to_model(self):
        with fake_provider(self.env, [ProviderTurn(text="", stop="refusal")]):
            self.send("Hi")
        with fake_provider(self.env, [text_turn("Hello!")]) as p:
            self.send("Hello again")
        self.assertNotIn("error", [m["role"] for m in p.calls[0]])

    def test_other_users_cannot_read_conversation(self):
        other = new_test_user(self.env(su=True), login="other_user", groups="base.group_user")
        with self.assertRaises(AccessError):
            self.conversation.with_user(other).read(["name"])
        with self.assertRaises(UserError):
            self.conversation.user_id = other
