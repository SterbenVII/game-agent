"""A minimal Claude client for the Werewolf agent.

One job: send a system prompt + user prompt, force a JSON answer that matches
a schema (via tool use), and give up within a hard time limit. Any failure
returns None, and the caller falls back to its rule-based choice, so a slow
or missing API never makes us time out in the game.

Configuration (.env):
    ANTHROPIC_API_KEY      required for LLM play (without it the agent plays rules-only)
    WEREWOLF_THINK_MODEL   decisions and analysis   (default claude-sonnet-5-5)
    WEREWOLF_CHAT_MODEL    writing chat messages     (default claude-haiku-5-5)
The key is never printed or logged.
"""

from __future__ import annotations

import json
import logging
import os
import time

import httpx

log = logging.getLogger(__name__)

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
DEFAULT_THINK_MODEL = "claude-sonnet-5-5"
DEFAULT_CHAT_MODEL = "claude-haiku-5-5"


class Claude:
    def __init__(self, api_key: str | None = None, think_model: str | None = None, chat_model: str | None = None):
        self.api_key = api_key if api_key is not None else os.environ.get("ANTHROPIC_API_KEY", "")
        self.think_model = think_model or os.environ.get("WEREWOLF_THINK_MODEL") or DEFAULT_THINK_MODEL
        self.chat_model = chat_model or os.environ.get("WEREWOLF_CHAT_MODEL") or DEFAULT_CHAT_MODEL
        self._client = httpx.Client(timeout=30.0)

    @property
    def available(self) -> bool:
        return bool(self.api_key)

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
        body = {
            "model": model or self.think_model,
            "max_tokens": max_tokens,
            # The playbook is long and identical across calls: cache it.
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": prompt}],
            "tools": [{"name": "answer", "description": "Give your answer.", "input_schema": schema}],
            "tool_choice": {"type": "tool", "name": "answer"},
        }
        headers = {"x-api-key": self.api_key, "anthropic-version": API_VERSION, "content-type": "application/json"}
        started = time.monotonic()
        try:
            r = self._client.post(API_URL, headers=headers, content=json.dumps(body), timeout=timeout)
            if r.status_code != 200:
                log.warning("Claude API returned HTTP %s: %s", r.status_code, r.text[:300])
                return None
            for block in r.json().get("content", []):
                if block.get("type") == "tool_use":
                    return block.get("input") or None
            return None
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("Claude API call failed after %.1fs: %s", time.monotonic() - started, type(exc).__name__)
            return None
