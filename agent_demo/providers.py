"""LLM providers for the demo agent.

``Provider`` is the interface: given the conversation so far and the tool
definitions, return the model's next turn (text and/or tool calls). Messages use
the OpenAI chat format, which Gemini, OpenAI, Groq, Ollama, vLLM and others accept.

- ``OpenAICompatibleProvider``: a real model behind any OpenAI-compatible
  ``/chat/completions`` endpoint. Configured with SAFERUN_AGENT_BASE_URL,
  SAFERUN_AGENT_MODEL and SAFERUN_AGENT_API_KEY (default: Gemini's endpoint).
- ``ScriptedProvider``: no model. It replays a fixed sequence of turns, so the demo
  and its tests run without an API key, deterministically. Everything after the
  "model" (the tool calls hitting SafeRun) is real.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

GEMINI_OPENAI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
DEFAULT_MODEL = "gemini-2.5-flash"

Message = dict[str, Any]


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class AssistantTurn:
    text: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)

    def as_message(self) -> Message:
        """The turn as an OpenAI-format assistant message, to append to the history."""
        msg: Message = {"role": "assistant", "content": self.text}
        if self.tool_calls:
            msg["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.name, "arguments": json.dumps(c.arguments)},
                }
                for c in self.tool_calls
            ]
        return msg


class Provider(Protocol):
    name: str

    async def complete(
        self, messages: Sequence[Message], tools: Sequence[Message]
    ) -> AssistantTurn:
        """Return the model's next turn."""
        ...


class ProviderError(Exception):
    pass


class OpenAICompatibleProvider:
    """Any endpoint that implements OpenAI's ``POST /chat/completions`` with tools."""

    name = "openai-compatible"

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str,
        *,
        timeout_s: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not api_key:
            raise ProviderError("SAFERUN_AGENT_API_KEY is not set")
        self.model = model
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout_s,
            transport=transport,
        )

    @classmethod
    def from_env(cls) -> OpenAICompatibleProvider:
        return cls(
            os.environ.get("SAFERUN_AGENT_BASE_URL", GEMINI_OPENAI_URL),
            os.environ.get("SAFERUN_AGENT_MODEL", DEFAULT_MODEL),
            os.environ.get("SAFERUN_AGENT_API_KEY", ""),
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def complete(
        self, messages: Sequence[Message], tools: Sequence[Message]
    ) -> AssistantTurn:
        resp = await self._http.post(
            "chat/completions",
            json={
                "model": self.model,
                "messages": list(messages),
                "tools": list(tools),
                "tool_choice": "auto",
            },
        )
        if resp.status_code >= 400:
            # The body may echo the request; keep only the start, never the key.
            raise ProviderError(f"LLM endpoint returned {resp.status_code}: {resp.text[:300]}")
        return parse_chat_completion(resp.json())


def parse_chat_completion(data: dict[str, Any]) -> AssistantTurn:
    """Turn an OpenAI-format response into an ``AssistantTurn``."""
    try:
        msg = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ProviderError(f"unexpected LLM response: {str(data)[:300]}") from exc
    calls: list[ToolCall] = []
    for i, raw in enumerate(msg.get("tool_calls") or []):
        fn = raw.get("function") or {}
        args = fn.get("arguments") or "{}"
        try:
            parsed = json.loads(args) if isinstance(args, str) else dict(args)
        except json.JSONDecodeError:
            # Models sometimes emit invalid JSON; pass the raw text back so the agent
            # can report it as a tool error instead of crashing.
            parsed = {"_invalid_json": args}
        calls.append(
            ToolCall(id=raw.get("id") or f"call_{i}", name=fn.get("name", ""), arguments=parsed)
        )
    return AssistantTurn(text=msg.get("content"), tool_calls=calls)


# A scripted step looks at the conversation so far (e.g. the last tool result) and
# returns the next turn.
ScriptStep = Callable[[Sequence[Message]], AssistantTurn]


class ScriptedProvider:
    """Replays fixed steps instead of calling a model (offline demo and tests)."""

    name = "scripted"

    def __init__(self, steps: Sequence[ScriptStep]) -> None:
        self._steps = list(steps)
        self._next = 0

    async def complete(
        self, messages: Sequence[Message], tools: Sequence[Message]
    ) -> AssistantTurn:
        if self._next >= len(self._steps):
            return AssistantTurn(text="(script finished)")
        step = self._steps[self._next]
        self._next += 1
        return step(messages)

    async def aclose(self) -> None:
        return None
