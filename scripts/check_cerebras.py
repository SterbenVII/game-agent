"""Check that the Werewolf agent can reach Cerebras with the key in .env.

    python scripts/check_cerebras.py

Sends one tiny schema-constrained request with the same client the agent uses
and prints the answer, the time it took and the tokens used. The key is never printed.
"""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv  # noqa: E402

from agent.werewolf.llm import CerebrasLLM  # noqa: E402


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    load_dotenv()
    llm = CerebrasLLM()
    if not llm.available:
        print("CEREBRAS_API_KEY is not set (put it in .env). The agent would play rules-only.")
        return 1
    print(f"Model: {llm.think_model} (chat: {llm.chat_model}), reasoning effort: {llm.reasoning_effort}")
    schema = {"type": "object", "properties": {"choice": {"type": "integer"}, "why": {"type": "string"}},
              "required": ["choice", "why"]}
    started = time.monotonic()
    answer = llm.ask("You are playing Werewolf. Answer briefly.",
                     "Pick a seat to vote for from: P2, P5, P7. Answer with the seat number.",
                     schema, timeout=25)
    took = time.monotonic() - started
    if not answer:
        print(f"FAILED after {took:.1f}s: no usable answer (see warnings above).")
        return 1
    print(f"OK in {took:.1f}s: {answer}")
    print(f"Tokens: {llm.prompt_tokens} in, {llm.completion_tokens} out; strict schemas: {llm._strict_ok}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
