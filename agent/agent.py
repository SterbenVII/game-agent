"""The agent `python -m agent` plays with.

Werewolf games are played by our agent (agent/werewolf/, playbook in
agent/werewolf/SITUATIONS.md). Any other game falls back to the starter's
placeholder, which plays the first legal move: it finishes Werewolf but not
Pokémon or Red Alert, so those need their own agent.

create_agent() is called once per game, in that game's own process, before
the game type is known; the router below picks the real agent on the first
decision.
"""

from __future__ import annotations

from dotenv import load_dotenv

from altruagent import DecisionContext, GameState, TERMINATE_MESSAGING


def _first_legal(state: GameState, context: DecisionContext):
    return state.legal_actions[0]


class Router:
    def __init__(self) -> None:
        self._agent = None

    def _pick(self, context: DecisionContext):
        if self._agent is None:
            if (context.game_type or "").startswith("werewolf"):
                from agent.werewolf import WerewolfAgent

                import os

                self._agent = WerewolfAgent(log_dir=os.environ.get("WEREWOLF_LOG_DIR", "logs"))
            else:
                self._agent = False  # placeholder
        return self._agent

    def choose_action(self, state: GameState, context: DecisionContext):
        agent = self._pick(context)
        return agent.choose_action(state, context) if agent else _first_legal(state, context)

    def choose_message(self, state: GameState, context: DecisionContext):
        agent = self._pick(context)
        return agent.choose_message(state, context) if agent else TERMINATE_MESSAGING


def create_agent():
    load_dotenv()  # CEREBRAS_API_KEY etc. from .env; never overrides real environment variables
    return Router()
