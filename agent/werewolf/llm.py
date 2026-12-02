"""A minimal Cerebras client for the Werewolf agent.

One job: send a system prompt + user prompt, get back a JSON answer that
matches a schema, and give up within a hard time limit. Any failure returns
None, and the caller falls back to its rule-based choice, so a slow or missing
API never makes us time out in the game.

Cerebras speaks the OpenAI chat-completions format. We ask for schema-enforced
output (response_format json_schema, strict). Strict mode needs every property
listed as required and additionalProperties false, so the schema is adapted
before sending; the agent already ignores fields that don't apply (an empty
message on "wait", a 0 wake-up time). If Cerebras ever rejects a schema, the
client drops to JSON mode with the schema written into the prompt.

Configuration (.env):
    CEREBRAS_API_KEY         required for LLM play (without it the agent plays rules-only)
    WEREWOLF_THINK_MODEL     votes, night actions, analysis   (default gpt-oss-120b)
    WEREWOLF_CHAT_MODEL      writing chat messages            (default gpt-oss-120b)
    WEREWOLF_REASONING       reasoning effort: low / medium / high  (default low)
    CEREBRAS_BASE_URL        default https://api.cerebras.ai/v1
The key is never printed or logged.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import time

import httpx

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.cerebras.ai/v1"
DEFAULT_THINK_MODEL = "gpt-oss-120b"
DEFAULT_CHAT_MODEL = "gpt-oss-120b"
DEFAULT_REASONING = "low"
# gpt-oss is a reasoning model: its hidden reasoning counts against the token
# limit, so a small limit can be used up before the JSON answer is written.
MIN_COMPLETION_TOKENS = 2000


def _strictify(schema: dict) -> dict:
    """Return a copy of `schema` that Cerebras strict mode accepts (all properties required, no extras)."""
    s = copy.deepcopy(schema)

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "object" and "properties" in node:
                node["required"] = list(node["properties"].keys())
                node["additionalProperties"] = False
                for child in node["properties"].values():
                    walk(child)
            if "items" in node:
                walk(node["items"])
        return node

    return walk(s)


def _extract_json(text: str) -> dict | None:
    """Parse the first JSON object in `text` (tolerates code fences or stray words around it)."""
    if not text:
        return None
    text = text.strip()
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else None
    except ValueError:
        pass
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if m:
        try:
            value = json.loads(m.group(0))
            return value if isinstance(value, dict) else None
        except ValueError:
            return None
    return None


class CerebrasLLM:
    def __init__(self, api_key: str | None = None, think_model: str | None = None, chat_model: str | None = None,
                 base_url: str | None = None, reasoning_effort: str | None = None):
        self.api_key = api_key if api_key is not None else os.environ.get("CEREBRAS_API_KEY", "")
        self.think_model = think_model or os.environ.get("WEREWOLF_THINK_MODEL") or DEFAULT_THINK_MODEL
        self.chat_model = chat_model or os.environ.get("WEREWOLF_CHAT_MODEL") or DEFAULT_CHAT_MODEL
        self.base_url = (base_url or os.environ.get("CEREBRAS_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.reasoning_effort = reasoning_effort or os.environ.get("WEREWOLF_REASONING") or DEFAULT_REASONING
        self._client = httpx.Client(timeout=30.0)
        self._strict_ok = True  # flips off if Cerebras rejects strict schemas; then we use JSON mode
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def _post(self, body: dict, timeout: float) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        return self._client.post(f"{self.base_url}/chat/completions", headers=headers,
                                 content=json.dumps(body), timeout=timeout)

    def ask(
        self,
        system: str,
        prompt: str,
        schema: dict,
        *,
        model: str | None = None,
        timeout: float = 20.0,
        max_tokens: int = 600,
    ) -> dict | None:
        """Return the answer as a dict matching `schema`, or None on any failure."""
        if not self.available or timeout < 2:
            return None
        started = time.monotonic()
        model = model or self.think_model
        base = {
            "model": model,
            "max_completion_tokens": max(max_tokens, MIN_COMPLETION_TOKENS),
            "temperature": 0.7,
        }
        if model.startswith("gpt-oss"):
            base["reasoning_effort"] = self.reasoning_effort
        schema_hint = ("\n\nReply with ONE JSON object only, no other text, matching this JSON schema:\n"
                       + json.dumps(schema))
        try:
            for mode in (("strict", "json") if self._strict_ok else ("json",)):
                left = timeout - (time.monotonic() - started)
                if left < 1.5:
                    return None
                body = dict(base)
                if mode == "strict":
                    body["messages"] = [{"role": "system", "content": system},
                                        {"role": "user", "content": prompt}]
                    body["response_format"] = {"type": "json_schema", "json_schema": {
                        "name": "answer", "strict": True, "schema": _strictify(schema)}}
                else:
                    body["messages"] = [{"role": "system", "content": system},
                                        {"role": "user", "content": prompt + schema_hint}]
                    body["response_format"] = {"type": "json_object"}
                r = self._post(body, left)
                if r.status_code == 400 and mode == "strict":
                    log.warning("Cerebras rejected the strict schema (%s); switching to JSON mode", r.text[:200])
                    self._strict_ok = False
                    continue
                if r.status_code != 200:
                    log.warning("Cerebras API returned HTTP %s: %s", r.status_code, r.text[:300])
                    return None
                data = r.json()
                self.calls += 1
                usage = data.get("usage") or {}
                self.prompt_tokens += int(usage.get("prompt_tokens") or 0)
                self.completion_tokens += int(usage.get("completion_tokens") or 0)
                choices = data.get("choices") or []
                content = (choices[0].get("message") or {}).get("content") if choices else None
                answer = _extract_json(content or "")
                if answer is None:
                    log.warning("Cerebras answer was not JSON (finish_reason=%s)",
                                choices[0].get("finish_reason") if choices else None)
                log.debug("Cerebras %s call: %.1fs, tokens in=%s out=%s", model, time.monotonic() - started,
                          usage.get("prompt_tokens"), usage.get("completion_tokens"))
                return answer
            return None
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("Cerebras API call failed after %.1fs: %s", time.monotonic() - started, type(exc).__name__)
            return None


# Older code and tests import the client under this name.
Claude = CerebrasLLM
