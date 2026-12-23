import os
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, new_test_user, tagged

KEY = "sk-test-secret-key-123"
CLEAN_ENV = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}


@tagged("post_install", "-at_install")
@patch.dict(os.environ, CLEAN_ENV, clear=True)
class TestConnection(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.params = cls.env["ir.config_parameter"].sudo()
        for name in ("provider", "model", "anthropic_api_key", "openai_api_key", "openrouter_api_key", "audience"):
            cls.params.set_param(f"erp_assistant.{name}", False)
        cls.admin = cls.env.ref("base.user_admin")
        cls.user = new_test_user(cls.env, login="connection_user", groups="base.group_user")
        cls.as_admin = cls.env["erp.assistant.connection"].with_user(cls.admin)
        cls.as_user = cls.env["erp.assistant.connection"].with_user(cls.user)

    def test_unset_provider_is_not_connected(self):
        status = self.as_user.get_status()
        self.assertEqual(status, {"connected": False, "can_use": False, "paused": False, "provider": False, "provider_label": False, "can_configure": False})

    def test_provider_without_key_is_not_connected(self):
        self.params.set_param("erp_assistant.provider", "anthropic")
        self.assertFalse(self.as_user.get_status()["connected"])

    def test_stored_key_connects(self):
        self.params.set_param("erp_assistant.provider", "openrouter")
        self.params.set_param("erp_assistant.openrouter_api_key", KEY)
        status = self.as_user.get_status()
        self.assertTrue(status["connected"])
        self.assertEqual((status["provider"], status["provider_label"]), ("openrouter", "OpenRouter"))
        self.assertNotIn(KEY[:6], repr(status))

    def test_env_var_key_connects(self):
        self.params.set_param("erp_assistant.provider", "openai")
        with patch.dict(os.environ, {"OPENAI_API_KEY": KEY}):
            status = self.as_user.get_status()
        self.assertTrue(status["connected"])
        self.assertNotIn(KEY[:6], repr(status))

    def test_manual_is_connected(self):
        self.params.set_param("erp_assistant.provider", "manual")
        self.assertTrue(self.as_user.get_status()["connected"])

    def test_can_configure_only_for_admin(self):
        self.assertTrue(self.as_admin.get_status()["can_configure"])
        self.assertFalse(self.as_user.get_status()["can_configure"])

    def test_admin_saves_openrouter_key(self):
        status = self.as_admin.save_api_key("openrouter", f"  {KEY}  ", "openai/gpt-5")
        self.assertTrue(status["connected"])
        self.assertEqual(status["provider"], "openrouter")
        self.assertNotIn(KEY[:6], repr(status))
        self.assertEqual(self.params.get_param("erp_assistant.openrouter_api_key"), KEY)
        self.assertEqual(self.params.get_param("erp_assistant.model"), "openai/gpt-5")

    def test_model_required_for_openrouter_and_openai(self):
        for provider in ("openrouter", "openai"):
            with self.subTest(provider=provider), self.assertRaises(UserError):
                self.as_admin.save_api_key(provider, KEY, "  ")
        self.assertFalse(self.as_user.get_status()["connected"])

    def test_anthropic_without_model_clears_model(self):
        self.params.set_param("erp_assistant.model", "old-model")
        status = self.as_admin.save_api_key("anthropic", KEY)
        self.assertTrue(status["connected"])
        self.assertEqual(status["provider"], "anthropic")
        self.assertFalse(self.params.get_param("erp_assistant.model"))

    def test_empty_key_rejected(self):
        for key in ("", "   ", None):
            with self.subTest(key=key), self.assertRaises(UserError):
                self.as_admin.save_api_key("anthropic", key)

    def test_unknown_provider_rejected(self):
        for provider in ("manual", "nope"):
            with self.subTest(provider=provider), self.assertRaises(UserError):
                self.as_admin.save_api_key(provider, KEY, "m")

    def test_non_admin_cannot_save(self):
        with self.assertRaises(AccessError):
            self.as_user.save_api_key("openrouter", KEY, "openai/gpt-5")
        self.assertFalse(self.params.get_param("erp_assistant.openrouter_api_key"))

    def test_settings_report_saved_keys_without_revealing_them(self):
        self.as_admin.save_api_key("openrouter", KEY, "openai/gpt-5")
        with patch.dict(os.environ, {"OPENAI_API_KEY": KEY}):
            settings = self.as_admin.get_settings()
        self.assertEqual(settings, {
            "provider": "openrouter",
            "model": "openai/gpt-5",
            "audience": {"mode": "everyone", "user_ids": []},
            "has_key": {"openrouter": True, "anthropic": False, "openai": True},
            "limits": {"user_daily_tokens": 0, "company_monthly_tokens": 0},
            "prices": {"input": 0.0, "output": 0.0},
        })
        self.assertNotIn(KEY[:6], repr(settings))

    def test_change_model_keeps_saved_key(self):
        self.as_admin.save_api_key("openrouter", KEY, "openai/gpt-5")
        status = self.as_admin.save_api_key("openrouter", "", "anthropic/claude-opus")
        self.assertTrue(status["connected"])
        self.assertEqual(self.params.get_param("erp_assistant.openrouter_api_key"), KEY)
        self.assertEqual(self.params.get_param("erp_assistant.model"), "anthropic/claude-opus")

    def test_switch_back_to_provider_with_saved_key(self):
        self.as_admin.save_api_key("anthropic", KEY)
        self.as_admin.save_api_key("openrouter", "sk-other", "openai/gpt-5")
        status = self.as_admin.save_api_key("anthropic", None, "claude-sonnet-5-5")
        self.assertEqual((status["provider"], status["connected"]), ("anthropic", True))
        self.assertEqual(self.params.get_param("erp_assistant.anthropic_api_key"), KEY)
        self.assertEqual(self.params.get_param("erp_assistant.openrouter_api_key"), "sk-other")

    def test_empty_key_uses_env_var(self):
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": KEY}):
            status = self.as_admin.save_api_key("anthropic", "")
        self.assertEqual(status["provider"], "anthropic")
        self.assertFalse(self.params.get_param("erp_assistant.anthropic_api_key"))

    def test_non_admin_cannot_read_settings(self):
        with self.assertRaises(AccessError):
            self.as_user.get_settings()

    def test_chat_refused_when_not_connected(self):
        Conversation = self.env["erp.assistant.conversation"].with_user(self.user)
        conversations = Conversation.search_count([])
        messages = self.env["erp.assistant.message"].search_count([])
        with self.assertRaises(UserError):
            Conversation.send_chat_message(False, "Hello")
        self.assertEqual(Conversation.search_count([]), conversations)
        self.assertEqual(self.env["erp.assistant.message"].search_count([]), messages)

    def connect(self, audience=None):
        values = {"connection": {"provider": "openrouter", "api_key": KEY, "model": "some/model"}}
        if audience is not None:
            values["audience"] = audience
        return self.as_admin.save_settings(values)

    def test_everyone_can_use_by_default(self):
        self.connect()
        self.assertTrue(self.as_user.get_status()["can_use"])
        self.assertEqual(self.as_admin.get_settings()["audience"], {"mode": "everyone", "user_ids": []})

    def test_only_listed_people_can_use(self):
        portal = new_test_user(self.env, login="connection_portal", groups="base.group_portal")
        self.connect({"mode": "members", "user_ids": [self.admin.id, portal.id, "1; drop"]})
        self.assertEqual(self.as_admin.get_settings()["audience"], {"mode": "members", "user_ids": [self.admin.id]})
        self.assertTrue(self.as_admin.get_status()["can_use"])
        status = self.as_user.get_status()
        self.assertEqual((status["connected"], status["can_use"]), (True, False))
        Conversation = self.env["erp.assistant.conversation"].with_user(self.user)
        with self.assertRaises(AccessError):
            Conversation.send_chat_message(False, "Hello")
        self.assertFalse(Conversation.search([("user_id", "=", self.user.id)]))

    def test_members_need_at_least_one_internal_user(self):
        portal = new_test_user(self.env, login="connection_portal2", groups="base.group_portal")
        for audience in ({"mode": "members", "user_ids": []}, {"mode": "members", "user_ids": [portal.id]},
                         {"mode": "nobody"}, "everyone"):
            with self.subTest(audience=audience), self.assertRaises(UserError):
                self.connect(audience)
        self.assertFalse(self.params.get_param("erp_assistant.provider"), "a refused save changes nothing")

    def test_saving_without_audience_keeps_it(self):
        self.connect({"mode": "members", "user_ids": [self.user.id]})
        self.as_admin.save_api_key("openrouter", "", "other/model")
        self.assertEqual(self.as_admin.get_settings()["audience"]["user_ids"], [self.user.id])

    def test_settings_page_saves_only_the_parts_sent(self):
        self.connect()
        self.as_admin.save_settings({"audience": {"mode": "members", "user_ids": [self.user.id]}})
        settings = self.as_admin.get_settings()
        self.assertEqual((settings["provider"], settings["model"]), ("openrouter", "some/model"))
        self.assertEqual(settings["audience"]["user_ids"], [self.user.id])
        self.as_admin.save_settings({"app_access": {}})
        self.assertEqual(self.as_admin.get_settings()["audience"]["user_ids"], [self.user.id])

    def test_limits_and_prices_are_saved(self):
        limits = {"user_daily_tokens": 50_000, "company_monthly_tokens": 2_000_000}
        self.as_admin.save_settings({"limits": limits, "prices": {"input": 4, "output": 20.5}})
        settings = self.as_admin.get_settings()
        self.assertEqual(settings["limits"], limits)
        self.assertEqual(settings["prices"], {"input": 4.0, "output": 20.5})
        self.as_admin.save_settings({"limits": {**limits, "user_daily_tokens": 0}})
        self.assertEqual(self.as_admin.get_settings()["limits"]["user_daily_tokens"], 0)

    def test_bad_limits_and_prices_change_nothing(self):
        for values in (
            {"limits": {"user_daily_tokens": -1}}, {"limits": {"user_daily_tokens": "5"}},
            {"limits": {"user_daily_tokens": True}}, {"limits": {"user_daily_tokens": 1.5}},
            {"limits": {"provider": 1}}, {"limits": None},
            {"prices": {"input": -0.1}}, {"prices": {"input": float("nan")}}, {"prices": {"output": float("inf")}},
        ):
            with self.subTest(values=values), self.assertRaises(UserError):
                self.as_admin.save_settings({"audience": {"mode": "members", "user_ids": [self.user.id]}, **values})
        self.assertEqual(self.as_admin.get_settings()["audience"]["mode"], "everyone")

    def test_settings_page_validates_everything_before_writing(self):
        with self.assertRaises(UserError):
            self.as_admin.save_settings({
                "connection": {"provider": "openrouter", "api_key": KEY, "model": "some/model"},
                "audience": {"mode": "members", "user_ids": []},
            })
        self.assertFalse(self.params.get_param("erp_assistant.provider"))
        self.assertFalse(self.params.get_param("erp_assistant.openrouter_api_key"))

    def test_only_admins_save_the_settings_page(self):
        with self.assertRaises(AccessError):
            self.as_user.save_settings({"audience": {"mode": "everyone"}})
