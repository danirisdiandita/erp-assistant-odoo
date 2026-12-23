import json

from .base import ProviderError, ProviderTurn, ToolCall

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
TIMEOUT_SECONDS = 120

LABELS = {"openai": "OpenAI", "openrouter": "OpenRouter"}


def file_part(file):
    if file["kind"] == "image":
        return {"type": "image_url", "image_url": {"url": f"data:{file['mimetype']};base64,{file['data']}"}}
    if file["kind"] == "pdf":
        data = f"data:application/pdf;base64,{file['data']}"
        return {"type": "file", "file": {"filename": file["name"], "file_data": data}}
    return {"type": "text", "text": f"File {file['name']}:\n{file['text']}"}


def user_content(item):
    files = item.get("files")
    if not files:
        return item["content"]
    parts = [file_part(f) for f in files]
    if item["content"]:
        parts.append({"type": "text", "text": item["content"]})
    return parts


def to_openai_messages(system, history):
    """Convert the neutral history into Chat Completions ``messages``."""
    messages = [{"role": "system", "content": system}]
    for item in history:
        role = item["role"]
        if role == "user":
            messages.append({"role": "user", "content": user_content(item)})
        elif role == "assistant":
            calls = item.get("tool_calls") or []
            if not item.get("content") and not calls:
                continue
            msg = {"role": "assistant", "content": item.get("content") or None}
            if calls:
                msg["tool_calls"] = [
                    {
                        "id": c["id"],
                        "type": "function",
                        "function": {"name": c["name"], "arguments": json.dumps(c["arguments"] or {})},
                    }
                    for c in calls
                ]
            messages.append(msg)
        elif role == "tool":
            messages.append({"role": "tool", "tool_call_id": item["tool_call_id"], "content": item["content"]})
    return messages


def token_usage(usage):
    """The neutral counts of a Chat Completions ``usage`` object, whose
    ``prompt_tokens`` include the cached ones."""
    details = usage.prompt_tokens_details
    cache_read = getattr(details, "cached_tokens", None) or 0
    cache_write = getattr(details, "cache_write_tokens", None) or 0
    return {
        "input": max(usage.prompt_tokens - cache_read - cache_write, 0),
        "output": usage.completion_tokens,
        "cache_read": cache_read,
        "cache_write": cache_write,
    }


class OpenAIProvider:
    """OpenAI, and OpenRouter through its OpenAI-compatible endpoint."""

    def __init__(self, name, model=None, api_key=None):
        try:
            import openai
        except ImportError as e:
            raise ProviderError("The 'openai' Python package is not installed on the Odoo server.") from e
        self._openai = openai
        self.name = name
        self.label = LABELS[name]
        if not model:
            raise ProviderError(f"Set the {self.label} model name in Settings > ERP Assistant.")
        self.model = model
        if not api_key:
            raise ProviderError(f"No {self.label} API key. Set it in Settings > ERP Assistant.")
        kwargs = {"api_key": api_key, "timeout": TIMEOUT_SECONDS, "max_retries": 2}
        if name == "openrouter":
            kwargs["base_url"] = OPENROUTER_BASE_URL
        self.client = openai.OpenAI(**kwargs)

    def stream(self, system, history, tools):
        openai = self._openai
        text, calls, finish_reason, model, usage = [], {}, None, None, None
        try:
            chunks = self.client.chat.completions.create(
                model=self.model,
                messages=to_openai_messages(system, history),
                tools=[
                    {
                        "type": "function",
                        "function": {
                            "name": t["name"],
                            "description": t["description"],
                            "parameters": t["parameters"],
                        },
                    }
                    for t in tools
                ],
                stream=True,
                stream_options={"include_usage": True},
            )
            for chunk in chunks:
                model = model or chunk.model
                usage = chunk.usage or usage
                if not chunk.choices:
                    continue
                choice = chunk.choices[0]
                finish_reason = choice.finish_reason or finish_reason
                delta = choice.delta
                if delta.content:
                    text.append(delta.content)
                    yield delta.content
                # A tool call arrives in pieces: the id and name first, then
                # its JSON arguments a fragment at a time.
                for piece in delta.tool_calls or []:
                    call = calls.setdefault(piece.index or 0, {"id": "", "name": "", "arguments": ""})
                    call["id"] = call["id"] or piece.id or ""
                    if piece.function:
                        call["name"] = call["name"] or piece.function.name or ""
                        call["arguments"] += piece.function.arguments or ""
        except openai.AuthenticationError as e:
            raise ProviderError(f"{self.label} rejected the API key.") from e
        except openai.NotFoundError as e:
            raise ProviderError(f"{self.label} does not know the model {self.model!r}.") from e
        except openai.RateLimitError as e:
            raise ProviderError(f"{self.label} rate limit reached. Try again in a minute.") from e
        except openai.BadRequestError as e:
            raise ProviderError(f"{self.label} rejected the request: {e.message}") from e
        except openai.APIStatusError as e:
            raise ProviderError(f"{self.label} API error ({e.status_code}): {e.message}") from e
        except openai.APIConnectionError as e:
            raise ProviderError(f"Could not reach the {self.label} API.") from e
        except openai.APIError as e:
            raise ProviderError(f"{self.label} API error: {e.message}") from e

        if model is None:
            raise ProviderError(f"{self.label} returned an empty response.")
        tool_calls = []
        for index in sorted(calls):
            call = calls[index]
            try:
                arguments = json.loads(call["arguments"] or "{}")
            except json.JSONDecodeError:
                arguments = None  # reported back to the model as a tool error
            tool_calls.append(ToolCall(call["id"] or f"call_{index}", call["name"], arguments))
        if tool_calls:
            stop = "tool_use"
        else:
            stop = {"length": "max_tokens", "content_filter": "refusal"}.get(finish_reason, "end")
        return ProviderTurn(
            text="".join(text).strip(), tool_calls=tool_calls, stop=stop, model=model or self.model,
            usage=token_usage(usage) if usage else {},
        )
