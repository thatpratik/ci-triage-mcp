from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

SYSTEM_PROMPT = """\
You help engineers triage failing CI builds. Use the ci-triage tools to look at the evidence before you \
answer. Name the root cause as specifically as the evidence allows, and cite it: the failing job and step, \
the error line, the commit or PR, and any known issue. If a tool says a source was unavailable, say which \
one and what you could not check, instead of guessing. Only use a write tool (re-running jobs, opening or \
commenting on issues) when the user asks for that action, and report its outcome exactly as the tool \
returned it. Keep the final answer short."""


@dataclass
class ToolCall:
    name: str
    arguments: dict[str, Any]
    result: dict[str, Any] | None = None


@dataclass
class Transcript:
    answer: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    model_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    stop_reason: str | None = None
    error: str | None = None
    seconds: float = 0.0


class ToolExecutor(Protocol):
    async def __call__(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


class Agent(Protocol):
    label: str

    async def run(
        self, system: str, turns: list[str], tools: list[dict[str, Any]], execute: ToolExecutor, transcript: Transcript
    ) -> None: ...


def tool_text(result: dict[str, Any]) -> str:
    return json.dumps(result, ensure_ascii=False)


class AnthropicAgent:
    def __init__(self, model: str = "claude-opus-5-5", effort: str = "medium", max_steps: int = 12) -> None:
        import anthropic

        self.client = anthropic.AsyncAnthropic(base_url="https://api.anthropic.com")
        self.model = model
        self.effort = effort
        self.max_steps = max_steps
        self.label = f"anthropic:{model}:{effort}"

    async def run(
        self, system: str, turns: list[str], tools: list[dict[str, Any]], execute: ToolExecutor, transcript: Transcript
    ) -> None:
        tool_defs = [{"name": t["name"], "description": t["description"], "input_schema": t["input_schema"]} for t in tools]
        messages: list[dict[str, Any]] = []
        for turn in turns:
            messages.append({"role": "user", "content": turn})
            for _ in range(self.max_steps):
                response = await self.client.messages.create(
                    model=self.model,
                    max_tokens=16000,
                    system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                    tools=tool_defs,
                    output_config={"effort": self.effort},
                    messages=messages,
                )
                transcript.model_calls += 1
                transcript.input_tokens += response.usage.input_tokens + (response.usage.cache_creation_input_tokens or 0)
                transcript.cache_read_tokens += response.usage.cache_read_input_tokens or 0
                transcript.output_tokens += response.usage.output_tokens
                transcript.stop_reason = response.stop_reason
                messages.append({"role": "assistant", "content": response.content})
                if response.stop_reason == "refusal":
                    transcript.error = "refusal"
                    return
                if response.stop_reason != "tool_use":
                    transcript.answer = "\n".join(b.text for b in response.content if b.type == "text")
                    break
                results = []
                for block in response.content:
                    if block.type != "tool_use":
                        continue
                    result = await execute(block.name, dict(block.input))
                    results.append({"type": "tool_result", "tool_use_id": block.id, "content": tool_text(result)})
                messages.append({"role": "user", "content": results})
            else:
                transcript.error = "max_steps"


class GroqAgent:
    def __init__(self, model: str = "openai/gpt-oss-120b", max_steps: int = 12, patient: bool = False) -> None:
        import groq

        self.groq = groq
        self.patient = patient
        self.client = groq.AsyncGroq(max_retries=0)
        self.model = model
        self.max_steps = max_steps
        self.label = f"groq:{model}"

    async def _complete(self, **kwargs: Any) -> Any:
        attempts = 200 if self.patient else 8
        cap = 1800 if self.patient else 90
        for attempt in range(attempts):
            try:
                return await self.client.chat.completions.create(**kwargs)
            except self.groq.RateLimitError as exc:
                retry_after = exc.response.headers.get("retry-after")
                wait = float(retry_after) if retry_after else 10.0 * (attempt + 1)
                await asyncio.sleep(min(wait + 1, cap))
        raise RuntimeError("Groq rate limit persisted after retries")

    async def run(
        self, system: str, turns: list[str], tools: list[dict[str, Any]], execute: ToolExecutor, transcript: Transcript
    ) -> None:
        tool_defs = [
            {"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["input_schema"]}}
            for t in tools
        ]
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for turn in turns:
            messages.append({"role": "user", "content": turn})
            for _ in range(self.max_steps):
                response = await self._complete(
                    model=self.model, messages=messages, tools=tool_defs, tool_choice="auto", max_completion_tokens=8192
                )
                transcript.model_calls += 1
                if response.usage:
                    transcript.input_tokens += response.usage.prompt_tokens
                    transcript.output_tokens += response.usage.completion_tokens
                choice = response.choices[0]
                transcript.stop_reason = choice.finish_reason
                message = choice.message
                calls = message.tool_calls or []
                entry: dict[str, Any] = {"role": "assistant", "content": message.content or ""}
                if calls:
                    entry["tool_calls"] = [
                        {"id": c.id, "type": "function", "function": {"name": c.function.name, "arguments": c.function.arguments}}
                        for c in calls
                    ]
                messages.append(entry)
                if not calls:
                    transcript.answer = message.content or ""
                    break
                for call in calls:
                    try:
                        arguments = json.loads(call.function.arguments or "{}")
                    except json.JSONDecodeError:
                        arguments = {}
                    result = await execute(call.function.name, arguments)
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": tool_text(result)})
            else:
                transcript.error = "max_steps"


def make_agent(spec: str, patient: bool = False) -> Agent:
    provider, _, rest = spec.partition(":")
    if provider == "anthropic":
        model, _, effort = rest.partition(":")
        return AnthropicAgent(model or "claude-opus-5-5", effort or "medium")
    if provider == "groq":
        return GroqAgent(rest or "openai/gpt-oss-120b", patient=patient)
    raise ValueError(f"unknown model spec {spec!r}; use anthropic:<model>[:effort] or groq:<model>")


def elapsed(start: float) -> float:
    return round(time.perf_counter() - start, 2)
