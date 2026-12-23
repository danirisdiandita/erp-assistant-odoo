import json
from contextlib import contextmanager
from unittest.mock import patch

from odoo.addons.erp_assistant.models.action import CONVERSATION_KEY
from odoo.addons.erp_assistant.providers import ProviderTurn, ToolCall

WRITE_TOOLS = frozenset({
    "create_record", "update_record", "delete_record", "run_action", "undo_change", "create_partner", "create_invoice",
})


class FakeProvider:
    """Replays scripted turns instead of calling an AI provider.

    Each scripted turn is either a ``ProviderTurn`` or a callable taking the
    history and returning one. Its text is streamed in two pieces. Every
    history the agent sends is kept in ``self.calls`` for assertions.
    """

    name = "fake"

    def __init__(self, turns):
        self.turns = list(turns)
        self.calls = []

    def stream(self, system, history, tools):
        self.calls.append(history)
        turn = self.turns.pop(0)
        turn = turn(history) if callable(turn) else turn
        half = len(turn.text) // 2
        for piece in (turn.text[:half], turn.text[half:]):
            if piece:
                yield piece
        return turn


def tool_turn(name, arguments, call_id="call_1"):
    return ProviderTurn(text="", tool_calls=[ToolCall(call_id, name, arguments)], stop="tool_use")


def text_turn(text):
    return ProviderTurn(text=text)


@contextmanager
def fake_provider(env, turns):
    # The chat refuses to run unless a provider is connected; mockup mode counts.
    env["ir.config_parameter"].sudo().set_param("erp_assistant.provider", "manual")
    env["ir.config_parameter"].sudo().set_param("erp_assistant.audience", False)
    provider = FakeProvider(turns)
    with patch.object(type(env["erp.assistant.conversation"]), "_get_provider", lambda self: provider):
        yield provider


def chat_agent(env):
    """The agent as it runs inside a new chat of ``env.user``, where write tools can propose."""
    conversation = env["erp.assistant.conversation"].create({})
    return env["erp.assistant.agent"].with_context(**{CONVERSATION_KEY: conversation.id})


def skip_form(agent, name):
    """Show the ready-made form ``name`` in the agent's chat, as if the user then typed instead."""
    result, is_error = agent._run_tool("ask_user", {"form": name})
    assert not is_error, result
    agent.env["erp.assistant.form"].browse(json.loads(result)["form_id"])._skip()


def run_tool(agent, name, arguments):
    """``agent._run_tool``, adding what the write tools insist on: a summary, and the invoice form."""
    if name in WRITE_TOOLS:
        arguments = {"summary": "Test change", **arguments}
    invoice = name == "create_invoice" or (arguments.get("values") or {}).get("move_type") == "out_invoice"
    chat = agent.env["erp.assistant.conversation"].browse(agent.env.context.get(CONVERSATION_KEY))
    if invoice and chat and not chat.form_ids:
        skip_form(agent, "customer_invoice")
    return agent._run_tool(name, arguments)


class ActionCase:
    """Proposes, approves and refuses changes the way the chat does."""

    def act_as(self, user, **levels):
        """Start a chat as ``user`` with these apps at these levels and the others off."""
        self.env["ir.config_parameter"].set_param("erp_assistant.app_access", json.dumps(levels))
        self.agent = chat_agent(self.env(user=user))

    def call(self, tool, **arguments):
        result, is_error = run_tool(self.agent, tool, arguments)
        self.assertFalse(is_error, result)
        return json.loads(result)

    def refused(self, tool, **arguments):
        result, is_error = run_tool(self.agent, tool, arguments)
        self.assertTrue(is_error, result)
        return result

    def propose(self, tool, **arguments):
        return self.agent.env["erp.assistant.action"].browse(self.call(tool, **arguments)["action_id"])

    @staticmethod
    def _run_arguments(name, record, params):
        return {"action": name, "model": record._name, "record_id": record.id, "params": params}

    def propose_action(self, name, record, **params):
        return self.propose("run_action", **self._run_arguments(name, record, params))

    def refuse_action(self, name, record, **params):
        return self.refused("run_action", **self._run_arguments(name, record, params))

    def approve(self, action):
        # As in the chat, where approving is a later request that reads the change back from the database.
        self.env.flush_all()
        self.env.invalidate_all()
        card = action.decide_action(action.id, True)
        self.assertEqual(card["state"], "done", card["error"])
        return card

    def run_action(self, name, record, **params):
        return self.approve(self.propose_action(name, record, **params))

    def rows(self, action):
        return [(row["label"], row["value"]) for row in action.preview]
