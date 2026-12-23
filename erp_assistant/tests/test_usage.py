from unittest.mock import patch

from freezegun import freeze_time

from odoo.exceptions import AccessError
from odoo.modules import module
from odoo.tests import TransactionCase, new_test_user, tagged

from odoo.addons.erp_assistant.providers import ProviderError, ProviderTurn

from .common import fake_provider, text_turn, tool_turn


def counted_turn(input=0, output=0, cache_read=0, cache_write=0, text="Hi"):
    usage = {"input": input, "output": output, "cache_read": cache_read, "cache_write": cache_write}
    return ProviderTurn(text=text, model="test-model", usage=usage)


@tagged("post_install", "-at_install")
class TestUsage(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Usage = cls.env["erp.assistant.usage"]
        cls.Usage.sudo().search([]).unlink()
        cls.admin = cls.env.ref("base.user_admin")
        cls.user = new_test_user(cls.env, login="usage_user", groups="base.group_user", tz="Asia/Jakarta")
        cls.other = new_test_user(cls.env, login="usage_other", groups="base.group_user", tz="UTC")
        cls.set_budget()

    @classmethod
    def set_budget(cls, user=0, company=0, input=0, output=0):
        cls.env["erp.assistant.connection"].with_user(cls.admin).save_settings({
            "limits": {"user_daily_tokens": user, "company_monthly_tokens": company},
            "prices": {"input": input, "output": output},
        })

    def chat(self, user, *turns):
        """Send one message; returns the chat's last visible message."""
        Conversation = self.env["erp.assistant.conversation"].with_user(user)
        with fake_provider(self.env, turns):
            payload = Conversation.send_chat_message(False, "Hello")
        self.conversation = Conversation.browse(payload["session"]["id"])
        return payload["messages"][-1]

    def summary(self):
        return self.Usage.with_user(self.admin).get_summary()

    def test_each_model_call_is_stored_and_survives_the_chat(self):
        self.chat(self.user, counted_turn(input=100, output=20, cache_read=1000, cache_write=80))
        chat_id = self.conversation.id
        self.conversation.unlink()
        row = self.Usage.with_user(self.admin).search([])
        self.assertEqual(
            (row.user_id, row.company_id, row.provider, row.model, row.chat_id),
            (self.user, self.user.company_id, "fake", "test-model", chat_id),
        )
        self.assertEqual(
            (row.input_tokens, row.output_tokens, row.cache_read_tokens, row.cache_write_tokens), (100, 20, 1000, 80)
        )
        self.assertEqual(row.tokens, 320, "100 input + 10% of 1000 read + 125% of 80 written + 20 output")

    def test_mockup_replies_use_no_tokens(self):
        self.env["ir.config_parameter"].set_param("erp_assistant.provider", "manual")
        self.env["erp.assistant.conversation"].with_user(self.user).send_chat_message(False, "Hello")
        self.assertFalse(self.Usage.search([]))

    def test_nobody_edits_usage_and_only_admins_read_it(self):
        self.chat(self.user, counted_turn(input=1))
        row = self.Usage.search([])
        for user in (self.user, self.admin):
            with self.assertRaises(AccessError):
                row.with_user(user).write({"tokens": 0})
            with self.assertRaises(AccessError):
                row.with_user(user).unlink()
            with self.assertRaises(AccessError):
                self.Usage.with_user(user).create({"company_id": self.env.company.id})
        with self.assertRaises(AccessError):
            row.with_user(self.user).read(["tokens"])
        with self.assertRaises(AccessError):
            self.Usage.with_user(self.user).get_summary()
        self.assertEqual(row.with_user(self.admin).input_tokens, 1)

    def test_daily_limit_stops_only_the_user_who_reached_it(self):
        self.set_budget(user=100)
        self.assertEqual(self.chat(self.user, counted_turn(input=99))["content"], "Hi")
        self.assertEqual(self.chat(self.user, counted_turn(input=1))["content"], "Hi")
        stopped = self.chat(self.user, text_turn("Never sent"))
        self.assertEqual(stopped["role"], "error")
        self.assertIn("daily limit of 100", stopped["content"])
        self.assertEqual(self.chat(self.other, text_turn("Hi"))["content"], "Hi")

    def test_limit_stops_the_agent_between_steps(self):
        self.set_budget(user=100)
        step = tool_turn("get_context", {})
        step.usage = {"input": 100}
        self.assertEqual(self.chat(self.user, step, text_turn("Never sent"))["role"], "error")

    def test_day_follows_the_users_timezone(self):
        self.set_budget(user=100)
        Usage = self.Usage.with_user(self.user)
        with freeze_time("2026-03-10 16:30:00"):  # 23:30 in Jakarta
            self.chat(self.user, counted_turn(input=100))
            with self.assertRaisesRegex(ProviderError, "03/11/2026"):
                Usage._check_budget()
        with freeze_time("2026-03-10 17:00:00"):  # midnight in Jakarta
            Usage._check_budget()
        with freeze_time("2026-03-10 23:30:00"):
            self.chat(self.other, counted_turn(input=100))
            with self.assertRaises(ProviderError):
                self.Usage.with_user(self.other)._check_budget()

    def test_monthly_limit_covers_the_whole_company(self):
        self.set_budget(company=1000)
        with freeze_time("2026-03-02 12:00:00"):
            self.chat(self.user, counted_turn(output=1000))
        with freeze_time("2026-03-31 12:00:00"):
            with self.assertRaises(ProviderError) as stopped:
                self.Usage.with_user(self.other)._check_budget()
            self.assertIn("monthly limit of 1,000", str(stopped.exception))
            self.assertIn("04/01/2026", str(stopped.exception))
            self.assertNotIn(self.user.name, str(stopped.exception))
            company = self.env["res.company"].create({"name": "Second"})
            self.admin.company_ids |= company
            self.Usage.with_user(self.admin).with_company(company)._check_budget()
        with freeze_time("2026-04-01 00:00:00"):
            self.Usage.with_user(self.other)._check_budget()

    def test_summary_lists_the_months_users_highest_first(self):
        with freeze_time("2026-03-10 12:00:00"):
            self.chat(self.user, counted_turn(input=1_000_000))
            self.assertEqual((self.summary()["month_cost"], self.summary()["users"][0]["cost"]), (False, False))
        with freeze_time("2026-03-12 12:00:00"):
            self.chat(self.other, counted_turn(input=1_000_000, output=1_000_000))
            self.set_budget(input=4, output=20)
            self.assertEqual(self.summary(), {
                "today_tokens": 2_000_000,
                "month_tokens": 3_000_000,
                "month_cost": 28.0,
                "users": [
                    {"name": self.other.name, "tokens": 2_000_000, "cost": 24.0},
                    {"name": self.user.name, "tokens": 1_000_000, "cost": 4.0},
                ],
            })
        with freeze_time("2026-04-12 12:00:00"):
            self.assertEqual(self.summary(), {"today_tokens": 0, "month_tokens": 0, "month_cost": 0.0, "users": []})

    def test_usage_outlives_a_rolled_back_chat_and_reaches_other_chats(self):
        """With real transactions: rows are committed at once and read by a chat already open."""
        registry, uid, name = self.registry, self.admin.id, "erp.assistant.usage"

        def clean_up():
            with registry.cursor() as cr:
                self.env(cr=cr)[name].sudo().search([]).unlink()

        self.addCleanup(clean_up)
        limits = {"user_daily_tokens": 100, "company_monthly_tokens": 0}
        self.patch(type(self.env["erp.assistant.connection"]), "_budget", lambda self, part: limits)
        with patch.object(module, "current_test", False), registry.cursor() as open_cr:
            open_chat = self.env(cr=open_cr, user=uid)
            open_chat[name]._check_budget()
            with registry.cursor() as cr:
                chat = self.env(cr=cr, user=uid)
                message = chat["erp.assistant.conversation"].create({})._add_message("assistant", provider="fake")
                chat[name]._record(message, counted_turn(input=100))
                cr.rollback()
            with self.assertRaises(ProviderError):
                open_chat[name]._check_budget()
