from dataclasses import dataclass, field

# Neutral history format passed to every adapter (a list of dicts):
#   {"role": "user", "content": str, "files": [file, ...]}
#     file: {"name", "kind": "image" | "pdf" | "text", "mimetype",
#            "data": base64 str (image, pdf) | "text": str (text)}
#   {"role": "assistant", "content": str, "tool_calls": [{"id", "name", "arguments"}],
#    "provider": str, "raw": provider-native content or None}
#   {"role": "tool", "tool_call_id": str, "name": str, "content": str, "is_error": bool}
#
# Neutral tool definition: {"name": str, "description": str, "parameters": JSON schema}
#
# Every adapter has ``stream(system, history, tools)``: a generator that yields
# the reply's text as it arrives (str pieces) and returns a ``ProviderTurn``.


class ProviderError(Exception):
    """A provider call failed; the message is safe to show to the user."""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: object  # dict when the model sent valid JSON, otherwise None


@dataclass
class ProviderTurn:
    text: str
    tool_calls: list = field(default_factory=list)
    # "end" | "tool_use" | "max_tokens" | "refusal"
    stop: str = "end"
    # Provider-native assistant content, replayed unchanged to the same
    # provider (Claude needs its thinking blocks back as they were sent).
    raw: object = None
    model: str = ""
    # {"input", "output", "cache_read", "cache_write"} token counts. They don't overlap:
    # "input" leaves out the tokens read from or written to the provider's cache.
    usage: dict = field(default_factory=dict)


def finish(stream):
    """Run a provider stream to its end; returns ``(text pieces, ProviderTurn)``."""
    pieces = []
    while True:
        try:
            pieces.append(next(stream))
        except StopIteration as stop:
            return pieces, stop.value
