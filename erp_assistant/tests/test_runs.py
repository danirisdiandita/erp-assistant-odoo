from contextlib import closing
from unittest.mock import patch

from psycopg2 import IntegrityError

from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, new_test_user, tagged
from odoo.tools import mute_logger

from odoo.addons.erp_assistant.models import conversation as conversation_module
from odoo.addons.erp_assistant.models import run as run_module
from odoo.addons.erp_assistant.models.run import MAX_CRASHES
from odoo.addons.erp_assistant.providers import ProviderTurn, ToolCall
from odoo.addons.erp_assistant.providers.anthropic_provider import to_anthropic_messages

from .common import fake_provider, text_turn, tool_turn


@tagged("post_install", "-at_install")
class TestRuns(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = new_test_user(cls.env, login="run_user", groups="base.group_user", lang="en_US")
        cls.other = new_test_user(cls.env, login="run_other", groups="base.group_user")
        cls.root = cls.env
        cls.env = cls.env(user=cls.user)
        cls.Conversation = cls.env["erp.assistant.conversation"]
        cls.queue = cls.root["erp.assistant.run"]

    def disconnect_after(self, event_type, text="Do it"):
        """Send a message and close the stream at the first ``event_type``, as a closed tab does."""
        with closing(self.Conversation._chat_events(False, text)) as events:
            for event in events:
                if event["type"] == "session":
                    conversation = self.Conversation.browse(event["session"]["id"])
                if event["type"] == event_type:
                    return conversation

    def crash(self, conversation, silent="7 minutes"):
        """Leave the run as a killed worker does: still running, with an old heartbeat."""
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE erp_assistant_run SET state = 'running', heartbeat = now() - %s::interval"
            " WHERE conversation_id = %s", [silent, conversation.id],
        )
        self.env.invalidate_all()

    def roles(self, conversation):
        return conversation.message_ids.mapped("role")

    def assert_calls_answered(self, conversation):
        calls = [c["id"] for m in conversation.message_ids for c in m.tool_calls or []]
        self.assertEqual(calls, conversation.message_ids.filtered(lambda m: m.role == "tool").mapped("tool_call_id"))

    # ----------------------------------------------------------- hand-over

    def test_a_closed_tab_queues_the_run_and_the_scheduler_finishes_it(self):
        triggers = self.root["ir.cron.trigger"].search_count([])
        turns = [tool_turn("get_context", {}), tool_turn("find_apps", {"query": "sale"}, "call_2"), text_turn("Done.")]
        with fake_provider(self.env, turns) as provider:
            conversation = self.disconnect_after("tool")
            self.assertEqual(self.roles(conversation), ["user", "assistant", "tool"], "the step under way is kept")
            self.assertEqual(self.Conversation.get_chat_state(conversation.id)["run"], {"state": "queued", "tool": False})
            self.assertEqual(self.root["ir.cron.trigger"].search_count([]), triggers + 1)
            self.queue._process_queue()
        self.assertEqual(len(provider.calls), 3, "no model call was repeated")
        self.assertEqual(self.roles(conversation), ["user", "assistant", "tool", "assistant", "tool", "assistant"])
        self.assertEqual(conversation.message_ids[-1].content, "Done.")
        state = self.Conversation.get_chat_state(conversation.id)
        self.assertFalse(state["run"])
        self.assertFalse(state["session"]["running"])

    def test_a_tab_closed_during_the_answer_still_saves_all_of_it(self):
        with fake_provider(self.env, [text_turn("A long answer.")]):
            conversation = self.disconnect_after("text")
        self.assertEqual(conversation.message_ids[-1].content, "A long answer.")
        self.assertFalse(conversation.running)

    def test_a_tab_closed_before_the_model_was_called(self):
        with fake_provider(self.env, [text_turn("Hi.")]) as provider:
            conversation = self.disconnect_after("session")
            self.assertFalse(provider.calls)
            self.queue._process_queue()
        self.assertEqual(self.roles(conversation), ["user", "assistant"])

    def test_a_reply_past_the_time_slice_goes_on_in_the_background(self):
        with fake_provider(self.env, [tool_turn("get_context", {}), text_turn("Done.")]):
            conversation = self.Conversation.create({})
            conversation._add_message("user", content="Go")
            lease = self.env["erp.assistant.run"]._start(conversation, False)
            self.assertEqual([e["type"] for e in conversation._advance(lease, deadline=0)], ["tool"])
            self.assertEqual(conversation.run_ids.state, "queued")
            self.queue._process_queue()
        self.assertEqual(conversation.message_ids[-1].content, "Done.")

    def test_the_scheduler_acts_as_the_runs_user(self):
        company = self.root["res.company"].create({"name": "Run company"})
        self.user.sudo().company_ids += company
        seen = []

        with fake_provider(self.env, [tool_turn("get_context", {}), text_turn("Done.")]):
            Conversation = self.Conversation.with_context(allowed_company_ids=company.ids)
            with closing(Conversation._chat_events(False, "Who am I?")) as events:
                next(events)
            agent = type(self.env["erp.assistant.agent"])
            tool = agent._tool_get_context

            def spy(agent, **arguments):
                seen.append((agent.env.user, agent.env.su, agent.env.company))
                return tool(agent, **arguments)

            with patch.object(agent, "_tool_get_context", spy):
                self.queue._process_queue()
        self.assertEqual(seen, [(self.user, False, company)])

    def test_one_failing_run_does_not_block_the_others(self):
        def broken(_history):
            raise ValueError("boom")

        with fake_provider(self.env, [broken, text_turn("Fine.")]):
            first, second = self.disconnect_after("session"), self.disconnect_after("session")
            with self.assertLogs("odoo.addons.erp_assistant.models.conversation", "ERROR"):
                self.queue._process_queue()
        self.assertEqual((first.run_ids.state, self.roles(first)), ("failed", ["user", "error"]))
        self.assertNotIn("boom", first.message_ids[-1].content)
        self.assertEqual((second.run_ids.state, self.roles(second)), ("done", ["user", "assistant"]))

    # --------------------------------------------------------------- crash

    def test_a_lost_worker_is_replaced_only_after_its_lease(self):
        with fake_provider(self.env, [text_turn("Done.")]):
            conversation = self.disconnect_after("session")
            self.crash(conversation, silent="1 minute")
            self.queue._process_queue()
            self.assertEqual(self.roles(conversation), ["user"])
            self.crash(conversation)
            self.queue._process_queue()
        self.assertEqual(self.roles(conversation), ["user", "assistant"])

    def test_a_run_that_keeps_killing_workers_is_given_up(self):
        with fake_provider(self.env, []) as provider:
            conversation = self.disconnect_after("session")
            for _i in range(MAX_CRASHES):
                self.crash(conversation)
                lease = self.queue._claim_next(False)
            list(conversation._advance(lease))
        self.assertFalse(provider.calls)
        self.assertEqual((conversation.run_ids.state, self.roles(conversation)), ("failed", ["user", "error"]))

    def test_a_replaced_worker_can_save_nothing(self):
        """A worker wakes up after another one took its run over."""
        def taken_over(_history):
            self.crash(conversation)
            self.assertTrue(self.queue._claim_next(False))
            return text_turn("Too late.")

        with fake_provider(self.env, [taken_over]):
            conversation = self.disconnect_after("session")
            list(conversation._advance(self.queue._claim_next(False)))
        self.assertEqual(self.roles(conversation), ["user"])
        self.assertEqual(conversation.run_ids.state, "running", "the new worker keeps the run")

    # ---------------------------------------------------------------- stop

    def test_stop_during_a_step_keeps_what_is_saved(self):
        def stopped(_history):
            self.assertFalse(self.Conversation.stop_run(conversation.id)["run"])
            return tool_turn("get_context", {}, "call_2")

        with fake_provider(self.env, [tool_turn("get_context", {}), stopped]):
            conversation = self.disconnect_after("tool")
            self.queue._process_queue()
        self.assertEqual(self.roles(conversation), ["user", "assistant", "tool"])
        self.assertEqual(conversation.run_ids.state, "stopped")
        with fake_provider(self.env, [text_turn("Yes?")]) as provider:
            self.Conversation.send_chat_message(conversation.id, "Never mind")
        self.assertEqual(to_anthropic_messages(provider.calls[0])[-1], {"role": "user", "content": "Never mind"})
        self.assert_calls_answered(conversation)

    def test_stop_interrupts_a_long_answer(self):
        with patch.object(run_module, "BEAT_SECONDS", 0), fake_provider(self.env, [text_turn("A long answer.")]):
            received = []
            for event in self.Conversation._chat_events(False, "Write a lot"):
                received.append(event["type"])
                if event["type"] == "text":
                    self.Conversation.stop_run(conversation.id)
                elif event["type"] == "session":
                    conversation = self.Conversation.browse(event["session"]["id"])
        self.assertEqual(received, ["session", "text", "done"], "the second half never comes")
        self.assertEqual(self.roles(conversation), ["user"])

    def test_stop_a_queued_run(self):
        with fake_provider(self.env, []):
            conversation = self.disconnect_after("session")
            self.assertFalse(self.Conversation.stop_run(conversation.id)["session"]["running"])
            self.queue._process_queue()
        self.assertEqual(self.roles(conversation), ["user"])

    def test_stop_without_a_run_changes_nothing(self):
        with fake_provider(self.env, [text_turn("Hi.")]):
            result = self.Conversation.send_chat_message(False, "Hello")
        conversation = self.Conversation.browse(result["session"]["id"])
        self.assertEqual(self.Conversation.stop_run(conversation.id)["messages"], result["messages"])
        self.assertEqual(conversation.run_ids.state, "done")

    # ------------------------------------------------ changes during a run

    def test_a_message_is_refused_while_a_run_is_active(self):
        with fake_provider(self.env, [text_turn("Done.")]):
            conversation = self.disconnect_after("session")
            with self.assertRaisesRegex(UserError, "still working"):
                self.Conversation.send_chat_message(conversation.id, "Hurry")
        self.assertEqual(self.roles(conversation), ["user"])

    def test_the_database_allows_one_active_run_per_chat(self):
        conversation = self.Conversation.create({})
        Run = self.env["erp.assistant.run"].sudo()
        vals = {"conversation_id": conversation.id, "user_id": self.user.id, "state": "running"}
        first = Run.create(vals)
        with mute_logger("odoo.sql_db"), self.assertRaises(IntegrityError), self.env.cr.savepoint():
            Run.create({**vals, "state": "queued"})
        first.write({"state": "done"})
        self.env.flush_all()
        Run.create(vals)

    def test_deleting_the_chat_ends_the_run(self):
        def deleted(_history):
            conversation.unlink()
            return tool_turn("get_context", {})

        with fake_provider(self.env, [deleted]):
            conversation = self.disconnect_after("session")
            self.queue._process_queue()
        self.assertFalse(conversation.exists())

    def test_a_pause_or_a_lost_permission_ends_the_run(self):
        params = self.root["ir.config_parameter"].sudo()
        for name, value in (("paused", "1"), ("audience", '{"mode": "members", "user_ids": []}')):
            with self.subTest(name), fake_provider(self.env, [tool_turn("get_context", {})]) as provider:
                conversation = self.disconnect_after("tool")
                params.set_param(f"erp_assistant.{name}", value)
                self.queue._process_queue()
                params.set_param(f"erp_assistant.{name}", False)
                self.assertEqual(len(provider.calls), 1)
                self.assertEqual(self.roles(conversation), ["user", "assistant", "tool", "error"])
                self.assertEqual(conversation.run_ids.state, "failed")

    def test_a_decision_made_during_the_answer_is_acted_on(self):
        note = "[App access] allowed"

        def decided(_history):
            conversation._add_message("action", content=note)
            return text_turn("Allow it below.")

        with fake_provider(self.env, [decided, text_turn("Thanks, going on.")]) as provider:
            conversation = self.disconnect_after("session")
            self.queue._process_queue()
        self.assertEqual(provider.calls[1][-1], {"role": "user", "content": note})
        self.assertEqual(
            [m["content"] for m in conversation.get_chat_messages()],
            ["Do it", "Allow it below.", "Thanks, going on."],
        )

    # -------------------------------------------------------------- limits

    def test_a_cut_off_turn_leaves_no_unanswered_call(self):
        turn = ProviderTurn(text="", tool_calls=[ToolCall("call_1", "get_context", {})], stop="max_tokens")
        with fake_provider(self.env, [turn]):
            conversation = self.Conversation.browse(self.Conversation.send_chat_message(False, "Hi")["session"]["id"])
        self.assertEqual(self.roles(conversation), ["user", "assistant", "tool", "error"])
        self.assert_calls_answered(conversation)

    def test_a_run_ends_after_the_last_allowed_step(self):
        turns = [tool_turn("get_context", {}, f"call_{i}") for i in range(3)]
        with patch.object(conversation_module, "MAX_STEPS", 3), fake_provider(self.env, turns) as provider:
            messages = self.Conversation.send_chat_message(False, "Loop")["messages"]
        self.assertEqual(len(provider.calls), 3)
        self.assertEqual(messages[-1]["role"], "error")

    def test_a_long_chat_takes_no_new_message_but_continues_after_a_decision(self):
        conversation = self.Conversation.create({})
        conversation._add_message("user", content="x" * conversation_module.MAX_SESSION_CHARS)
        conversation._add_message("assistant", content="Approve it below.")
        with fake_provider(self.env, [text_turn("Next.")]):
            with self.assertRaisesRegex(UserError, "Start a new chat"):
                self.Conversation.send_chat_message(conversation.id, "More")
            conversation._add_message("action", content="[Approval] The user approved: X.")
            self.Conversation.send_chat_message(conversation.id, "")
        self.assertEqual(conversation.message_ids[-1].content, "Next.")

    # ------------------------------------------------------------ security

    def test_users_reach_only_their_own_runs_and_cannot_write_them(self):
        with fake_provider(self.env, []):
            conversation = self.disconnect_after("session")
        self.env.invalidate_all()
        foreign = self.Conversation.with_user(self.other)
        for method in (foreign.get_chat_state, foreign.stop_run):
            with self.subTest(method.__name__), self.assertRaises(AccessError):
                method(conversation.id)
        self.assertEqual(conversation.run_ids.state, "queued")
        self.assertFalse(self.env["erp.assistant.run"].with_user(self.other).search([]))
        with self.assertRaises(AccessError):
            conversation.run_ids.write({"state": "running"})
        with self.assertRaises(AccessError):
            self.env["erp.assistant.run"].create({
                "conversation_id": conversation.id, "user_id": self.user.id, "state": "queued",
            })
