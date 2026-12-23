from types import SimpleNamespace as NS

from odoo.tests import BaseCase, tagged

from odoo.addons.erp_assistant.providers import finish
from odoo.addons.erp_assistant.providers.anthropic_provider import (
    AnthropicProvider, replayable_content, to_anthropic_messages,
)
from odoo.addons.erp_assistant.providers.openai_provider import OpenAIProvider, to_openai_messages


def openai_chunk(content=None, tool_calls=None, finish_reason=None):
    delta = NS(content=content, tool_calls=tool_calls)
    return NS(model="gpt-test", choices=[NS(delta=delta, finish_reason=finish_reason)], usage=None)


def tool_piece(index, id=None, name=None, arguments=None):
    return NS(index=index, id=id, function=NS(name=name, arguments=arguments))

HISTORY = [
    {"role": "user", "content": "Invoice PT ABC"},
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "t1", "name": "search_partners", "arguments": {"query": "ABC"}},
            {"id": "t2", "name": "get_context", "arguments": {}},
        ],
        "provider": "openai",
        "raw": None,
    },
    {"role": "tool", "tool_call_id": "t1", "name": "search_partners", "content": "[]", "is_error": False},
    {"role": "tool", "tool_call_id": "t2", "name": "get_context", "content": "{}", "is_error": False},
    {"role": "assistant", "content": "", "tool_calls": [], "provider": "anthropic", "raw": []},
]


@tagged("post_install", "-at_install")
class TestProviders(BaseCase):
    def test_anthropic_groups_tool_results_and_skips_empty_turns(self):
        messages = to_anthropic_messages(HISTORY)
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "user"])
        self.assertEqual([b["tool_use_id"] for b in messages[2]["content"]], ["t1", "t2"])
        self.assertEqual(messages[1]["content"][0]["type"], "tool_use")

    def test_anthropic_replays_raw_content_unchanged(self):
        raw = [{"type": "thinking", "thinking": "", "signature": "sig"}, {"type": "text", "text": "Hi"}]
        history = [
            {"role": "user", "content": "Hi"},
            {"role": "assistant", "content": "Hi", "tool_calls": [], "provider": "anthropic", "raw": raw},
        ]
        self.assertIs(to_anthropic_messages(history)[1]["content"], raw)

    def test_openai_format(self):
        messages = to_openai_messages("sys", HISTORY)
        self.assertEqual([m["role"] for m in messages], ["system", "user", "assistant", "tool", "tool"])
        self.assertEqual(messages[2]["tool_calls"][0]["function"]["arguments"], '{"query": "ABC"}')

    def test_openai_stream_yields_text_and_assembles_tool_calls(self):
        chunks = [
            openai_chunk(content="Let me "),
            openai_chunk(content="check."),
            openai_chunk(tool_calls=[tool_piece(0, id="c1", name="search_records", arguments='{"model": ')]),
            openai_chunk(tool_calls=[tool_piece(0, arguments='"res.partner"}')]),
            openai_chunk(tool_calls=[tool_piece(1, id="c2", name="get_context", arguments="")]),
            openai_chunk(finish_reason="tool_calls"),
        ]
        provider = OpenAIProvider("openai", model="gpt-test", api_key="test")
        provider.client = NS(chat=NS(completions=NS(create=lambda **kwargs: iter(chunks))))
        pieces, turn = finish(provider.stream(system="sys", history=[], tools=[]))
        self.assertEqual(pieces, ["Let me ", "check."])
        self.assertEqual(turn.text, "Let me check.")
        self.assertEqual(turn.stop, "tool_use")
        self.assertEqual(
            [(c.id, c.name, c.arguments) for c in turn.tool_calls],
            [("c1", "search_records", {"model": "res.partner"}), ("c2", "get_context", {})],
        )

    def openai_usage(self, usage):
        from openai.types import CompletionUsage

        requests = []

        def create(**kwargs):
            requests.append(kwargs)
            last = NS(model="gpt-test", choices=[], usage=CompletionUsage.model_validate(usage))
            return iter([openai_chunk(content="Hi", finish_reason="stop"), last])

        provider = OpenAIProvider("openai", model="gpt-test", api_key="test")
        provider.client = NS(chat=NS(completions=NS(create=create)))
        _pieces, turn = finish(provider.stream(system="sys", history=[], tools=[]))
        self.assertEqual(requests[0]["stream_options"], {"include_usage": True})
        return turn.usage

    def test_openai_usage_does_not_count_cached_tokens_twice(self):
        self.assertEqual(
            self.openai_usage({
                "prompt_tokens": 12000, "completion_tokens": 300, "total_tokens": 12300,
                "prompt_tokens_details": {"cached_tokens": 4000, "cache_write_tokens": 7000},
            }),
            {"input": 1000, "output": 300, "cache_read": 4000, "cache_write": 7000},
        )
        self.assertEqual(
            self.openai_usage({"prompt_tokens": 50, "completion_tokens": 5, "total_tokens": 55}),
            {"input": 50, "output": 5, "cache_read": 0, "cache_write": 0},
        )

    def anthropic_usage(self, usage, model="claude-opus-5-5"):
        from anthropic.types.beta import BetaMessage

        message = BetaMessage.model_validate({
            "id": "msg_1", "type": "message", "role": "assistant", "model": model, "stop_reason": "end_turn",
            "stop_sequence": None, "content": [{"type": "text", "text": "Hi"}], "usage": usage,
        })

        class Stream:
            __enter__ = lambda self: self
            __exit__ = lambda self, *args: None
            __iter__ = lambda self: iter([NS(type="text", text="Hi")])
            get_final_message = lambda self: message

        provider = AnthropicProvider(model=model, api_key="test")
        messages = NS(stream=lambda **kwargs: Stream())
        provider.client = NS(beta=NS(messages=messages), messages=messages)
        _pieces, turn = finish(provider.stream(system="sys", history=[], tools=[]))
        return turn.usage

    def test_anthropic_usage(self):
        self.assertEqual(
            self.anthropic_usage({
                "input_tokens": 20, "output_tokens": 300,
                "cache_read_input_tokens": 4000, "cache_creation_input_tokens": 700,
            }),
            {"input": 20, "output": 300, "cache_read": 4000, "cache_write": 700},
        )

    def test_anthropic_usage_counts_the_declined_attempt_of_a_fallback(self):
        cached = {"cache_read_input_tokens": 100, "cache_creation_input_tokens": 0}
        served = {"input_tokens": 412, "output_tokens": 264, **cached}
        self.assertEqual(
            self.anthropic_usage({**served, "iterations": [
                {"type": "message", "model": "a", "input_tokens": 535, "output_tokens": 7, **cached},
                {"type": "fallback_message", "model": "b", **served},
            ]}),
            {"input": 947, "output": 271, "cache_read": 200, "cache_write": 0},
        )

    def test_anthropic_drops_declined_attempt_before_a_fallback(self):
        content = [
            {"type": "thinking", "thinking": "", "signature": "a"},
            {"type": "text", "text": "Partial"},
            {"type": "tool_use", "id": "t1", "name": "create_record", "input": {}},
            {"type": "fallback", "model": "claude-opus-4-8"},
            {"type": "thinking", "thinking": "", "signature": "b"},
            {"type": "text", "text": "Answer"},
        ]
        self.assertEqual(
            [b["type"] for b in replayable_content(content)], ["text", "fallback", "thinking", "text"]
        )
        without_fallback = content[:2]
        self.assertIs(replayable_content(without_fallback), without_fallback)
