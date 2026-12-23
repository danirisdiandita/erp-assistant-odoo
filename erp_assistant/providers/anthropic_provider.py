import json

from .base import ProviderError, ProviderTurn, ToolCall

DEFAULT_MODEL = "claude-opus-5-5"
MAX_TOKENS = 16000
TIMEOUT_SECONDS = 120

# Models that take output_config.effort and the server-side refusal fallback.
CURRENT_MODELS = {
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-sonnet-5-5",
    "claude-fable-5-2",
    "claude-fable-5-1",
}


def file_block(file):
    if file["kind"] == "image":
        source = {"type": "base64", "media_type": file["mimetype"], "data": file["data"]}
        return {"type": "image", "source": source}
    if file["kind"] == "pdf":
        source = {"type": "base64", "media_type": "application/pdf", "data": file["data"]}
    else:
        source = {"type": "text", "media_type": "text/plain", "data": file["text"]}
    return {"type": "document", "source": source, "title": file["name"]}


def user_content(item):
    files = item.get("files")
    if not files:
        return item["content"]
    blocks = [file_block(f) for f in files]
    if item["content"]:
        blocks.append({"type": "text", "text": item["content"]})
    return blocks


def to_anthropic_messages(history):
    """Convert the neutral history into Messages API ``messages``."""
    messages = []
    for item in history:
        role = item["role"]
        if role == "user":
            messages.append({"role": "user", "content": user_content(item)})
        elif role == "assistant":
            if item.get("provider") == "anthropic" and item.get("raw"):
                content = item["raw"]
            else:
                content = []
                if item.get("content"):
                    content.append({"type": "text", "text": item["content"]})
                for call in item.get("tool_calls") or []:
                    content.append({
                        "type": "tool_use",
                        "id": call["id"],
                        "name": call["name"],
                        "input": call["arguments"] if isinstance(call["arguments"], dict) else {},
                    })
            if content:
                messages.append({"role": "assistant", "content": content})
        elif role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": item["tool_call_id"],
                "content": item["content"],
                "is_error": bool(item.get("is_error")),
            }
            last = messages[-1] if messages else None
            # All results for one assistant turn go back in a single user message.
            if (
                last
                and last["role"] == "user"
                and isinstance(last["content"], list)
                and all(b.get("type") == "tool_result" for b in last["content"])
            ):
                last["content"].append(block)
            else:
                messages.append({"role": "user", "content": [block]})
    return messages


def replayable_content(content):
    """The content to keep for a turn that fell back to another model mid-stream.

    Before the last ``fallback`` block only text may be echoed back: thinking and
    tool calls from the declined attempt are dropped, so they are never run.
    """
    cut = max((i for i, b in enumerate(content) if b.get("type") == "fallback"), default=None)
    if cut is None:
        return content
    return [b for b in content[:cut] if b.get("type") == "text"] + content[cut:]


def token_usage(usage):
    """The neutral counts of a Messages API ``usage`` object.

    After a refusal fallback the top-level counts cover only the model that answered;
    ``iterations`` lists every attempt.
    """
    attempts = usage.get("iterations") or [usage]

    def total(name):
        return sum(attempt.get(name) or 0 for attempt in attempts)

    return {
        "input": total("input_tokens"),
        "output": total("output_tokens"),
        "cache_read": total("cache_read_input_tokens"),
        "cache_write": total("cache_creation_input_tokens"),
    }


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, model=None, api_key=None):
        try:
            import anthropic
        except ImportError as e:
            raise ProviderError("The 'anthropic' Python package is not installed on the Odoo server.") from e
        self._anthropic = anthropic
        self.model = model or DEFAULT_MODEL
        if not api_key:
            raise ProviderError("No Anthropic API key. Set it in Settings > ERP Assistant.")
        self.client = anthropic.Anthropic(api_key=api_key, timeout=TIMEOUT_SECONDS, max_retries=2)

    def stream(self, system, history, tools):
        anthropic = self._anthropic
        kwargs = {
            "model": self.model,
            "max_tokens": MAX_TOKENS,
            "system": system,
            "messages": to_anthropic_messages(history),
            "tools": [
                {"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
                for t in tools
            ],
            # Caches the system prompt, tools and history between turns.
            "cache_control": {"type": "ephemeral"},
        }
        try:
            if self.model in CURRENT_MODELS:
                manager = self.client.beta.messages.stream(
                    **kwargs,
                    output_config={"effort": "medium"},
                    # If a safety classifier declines, the API retries on a
                    # suitable fallback model within the same stream.
                    betas=["server-side-fallback-2026-07-01"],
                    fallbacks="default",
                )
            else:
                manager = self.client.messages.stream(**kwargs)
            with manager as stream:
                started = False
                for event in stream:
                    if event.type == "content_block_start" and event.content_block.type == "text" and started:
                        yield "\n"
                    elif event.type == "text" and event.text:
                        started = True
                        yield event.text
                response = stream.get_final_message()
        except anthropic.AuthenticationError as e:
            raise ProviderError("Anthropic rejected the API key.") from e
        except anthropic.PermissionDeniedError as e:
            raise ProviderError("The Anthropic API key is not allowed to use this model.") from e
        except anthropic.NotFoundError as e:
            raise ProviderError(f"Anthropic does not know the model {self.model!r}.") from e
        except anthropic.RateLimitError as e:
            raise ProviderError("Anthropic rate limit reached. Try again in a minute.") from e
        except anthropic.BadRequestError as e:
            raise ProviderError(f"Anthropic rejected the request: {e.message}") from e
        except anthropic.APIStatusError as e:
            raise ProviderError(f"Anthropic API error ({e.status_code}): {e.message}") from e
        except anthropic.APIConnectionError as e:
            raise ProviderError("Could not reach the Anthropic API.") from e
        except anthropic.APIError as e:
            raise ProviderError(f"Anthropic API error: {e.message}") from e

        message = json.loads(response.to_json())
        raw = replayable_content(message["content"])
        text = "\n".join(b["text"] for b in raw if b["type"] == "text").strip()
        calls = [ToolCall(b["id"], b["name"], b["input"]) for b in raw if b["type"] == "tool_use"]
        stop = {"tool_use": "tool_use", "max_tokens": "max_tokens", "refusal": "refusal"}.get(
            response.stop_reason, "end"
        )
        return ProviderTurn(
            text=text, tool_calls=calls, stop=stop, raw=raw, model=response.model,
            usage=token_usage(message["usage"]),
        )
