"""Thin async client for the local Nemotron vLLM server (OpenAI-compatible), returning reasoning + content.

AgentRAN's shared/llm_client.VLLMClient only returns the final content; the demo UI also shows the model's
reasoning, so the agents here use this helper with the same endpoint.

Role in the demo: the one LLM entry point for both agents (NOC reasoning agent and AgentRAN PRB agent). Both run on
the same local Nemotron-3-Nano served by scripts/llm.sh; the returned `reasoning` is what the dashboard shows as the
agent's "thinking" for every step.
"""

import json
import os
import re

from openai import AsyncOpenAI

BASE_URL = os.environ.get("VLLM_URL", "http://127.0.0.1:8000/v1")
MODEL = os.environ.get("VLLM_MODEL", "nemotron")

# one shared client; long timeout because a reasoning turn with tool schemas can take a while on the local GPU
_client = AsyncOpenAI(base_url=BASE_URL, api_key="none", timeout=600)


def _reasoning(msg) -> str:
    """Extract the model's reasoning text, wherever this vLLM / openai version puts it (attribute or extras)."""
    for attr in ("reasoning_content", "reasoning"):
        val = getattr(msg, attr, None)
        if val:
            return val
    extra = getattr(msg, "model_extra", None) or {}
    return extra.get("reasoning_content") or extra.get("reasoning") or ""


async def chat(messages, tools=None, temperature=0.3, max_tokens=8192, thinking=True):
    """One chat-completion turn; returns {"reasoning", "content", "tool_calls", "usage", "finish_reason"}.

    `tools` are OpenAI-style function schemas (the NOC recipe's 17 tools, or AgentRAN's MCP tools); tool calls are
    returned as plain dicts so the agent loops can execute them and append the results. `thinking` toggles
    Nemotron's reasoning mode via the chat template. If the reasoning parser missed a `</think>`, the reasoning
    is split out of the content here so the UI still shows them separately.
    """
    kw = dict(model=MODEL, messages=messages, temperature=temperature, top_p=0.95, max_tokens=max_tokens,
              extra_body={"chat_template_kwargs": {"enable_thinking": thinking}})
    if tools:
        # The schemas go to vLLM, which renders them into the prompt via the chat template. The model may answer
        # or call a tool ("auto"). A call comes back parsed (--tool-call-parser qwen3_coder) as msg.tool_calls;
        # nothing is executed here or in vLLM: the caller's loop runs it (noc_live.run_noc_session).
        kw.update(tools=tools, tool_choice="auto")
    resp = await _client.chat.completions.create(**kw)
    msg = resp.choices[0].message
    calls = [{"id": tc.id, "name": tc.function.name, "arguments": tc.function.arguments}
             for tc in (msg.tool_calls or [])]
    content = msg.content or ""
    reasoning = _reasoning(msg)
    if "</think>" in content:  # parser fallback
        pre, content = content.split("</think>", 1)
        reasoning = (reasoning + pre).strip()
    return {"reasoning": reasoning, "content": content.strip(), "tool_calls": calls, "usage": resp.usage,
            "finish_reason": resp.choices[0].finish_reason}


async def ready() -> bool:
    """True when the vLLM server is up and serves MODEL (the dashboard's LLM status light, and a pre-run check)."""
    try:
        models = await _client.models.list()
        return any(m.id == MODEL for m in models.data)
    except Exception:  # noqa: BLE001
        return False


def last_json_object(text: str):
    """Return the last top-level JSON object found in text (handles ```json fences).

    The agents are asked to end with a JSON decision (e.g. the PRB ranges to block); this pulls it out of free-form
    model output, preferring a fenced block and otherwise scanning balanced braces. Returns None if there is none.
    """
    for block in reversed(re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text or "", flags=re.DOTALL)):
        try:
            return json.loads(block)
        except json.JSONDecodeError:
            pass
    depth, start, found = 0, None, None
    for i, ch in enumerate(text or ""):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0 and start is not None:
                try:
                    found = json.loads(text[start:i + 1])
                except json.JSONDecodeError:
                    pass
    return found
