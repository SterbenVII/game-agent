"""Our Werewolf agent.

The model makes every decision: when to speak and what to say (public or
private), how to vote, whom to kill or investigate. The code:
- keeps the facts (tracker.py): roles, deaths, votes, the budget, announced
  votes, suspicion scores;
- turns the playbook (SITUATIONS.md) into recommendations, each with its
  reason, and passes them to the model with every decision;
- enforces only legality and the platform's limits (legal moves, 5 messages
  a day, one valid recipient, 50 words);
- asks the model again in the discussion when the day opens, then whenever
  the model said it wants to be woken (the next message, a time left, or both);
- gives an invalid answer one retry, saying what was wrong;
- falls back to rule-based choices only when the model gives no usable
  answer in time, so we never time out.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import time
from dataclasses import dataclass, field

from altruagent import TERMINATE_MESSAGING, WAIT, DecisionContext, GameState, LegalAction, SendMessage

from .llm import CerebrasLLM
from .prompts import system_prompt, wrap_chat
from .tracker import Tracker, find_seats, seat_label

log = logging.getLogger(__name__)

MESSAGES_PER_DAY = 5
PRIVATE_PER_DAY = 2
WORD_LIMIT = 48  # the server's cap is 50; keep a margin
CONSOLIDATE_AT = 30  # seconds left in the discussion window
STOP_TALKING_AT = 6
CHAT_LLM_SECONDS = 12.0
DECISION_LLM_SECONDS = 25.0

_SILENCE_REASON = re.compile(
    r"\b(quiet|silent|silence|hasn'?t\s+(spoken|said|offered|given|shared)|haven'?t\s+(spoken|said|heard)|"
    r"no\s+read|not\s+(talking|speaking)|said\s+(little|nothing)|lurk\w*)\b", re.I)
_SUSPICION_WORDS = re.compile(r"\b(wolf|wolves|sus\w*|suspicious|vote|lying|liar|scum|eliminate)\b", re.I)
_SEER_CLAIM = re.compile(r"(\b(i\s*'?a?m\s+(the\s+)?seer|i\s+am\s+(the\s+)?seer|seer\s+here)\b|\bas\s+(the\s+)?seer\s*,|"
                         r"\bi\s+(checked|investigated|looked\s+at)\s+P(?:layer)?\s*\d)", re.I)
# Stricter: an explicit "I am the seer". Used where a match makes someone a certain wolf (we are the seer).
_EXPLICIT_SEER_CLAIM = re.compile(r"(\b(i\s*'?m|i\s+am)\s+(the\s+)?seer\b|\bseer\s+here\b)", re.I)
# "Seer. N1: P4 villager." / "Seer: ..." counts only together with results ("Seer, could you share?" is a question).
_SEER_HEADER = re.compile(r"^\s*seer\s*[.:]", re.I)
# A seer result in chat: "P4 villager", "P4 is a wolf", "N1: P4 (you) villager", "P4 = clear", "cleared P4".
_RESULT_AFTER = re.compile(
    r"\bP(?:layer)?\s*(\d+)\s*(?:\(you\)\s*)?(?:[:=\-]\s*)?(?:is\s+)?(?:an?\s+)?(?:the\s+)?"
    r"(villager|town|innocent|clear(?:ed)?|non-?wolf|werewolf|wolf)\b", re.I)
_RESULT_CLEARED = re.compile(r"\bclear(?:ed|s)?\s+P(?:layer)?\s*(\d+)\b", re.I)


def _is_seer_claim(text: str, results: dict | None = None) -> bool:
    """A public or private message that claims the seer role (not one that asks the seer something)."""
    text = text or ""
    if results is None:
        results = _parse_seer_results(text)
    if re.search(r"\b(not|n't|if|were|was)\s+(?:\w+\s+){0,2}seer\b", text, re.I) and not results:
        return False  # "I'm not the seer", "if I were the seer"
    if _EXPLICIT_SEER_CLAIM.search(text):
        return True
    return bool(results) and bool(_SEER_HEADER.search(text) or _SEER_CLAIM.search(text))


def _parse_seer_results(text: str) -> dict[int, str]:
    """Seat -> "wolf" / "villager" for every result stated in a seer claim."""
    out: dict[int, str] = {}
    for seat, word in _RESULT_AFTER.findall(text or ""):
        out[int(seat)] = "wolf" if "wolf" in word.lower() and "non" not in word.lower() else "villager"
    for seat in _RESULT_CLEARED.findall(text or ""):
        out.setdefault(int(seat), "villager")
    return out


@dataclass
class DayPlan:
    public_sent: int = 0
    private_sent: int = 0
    opener_done: bool = False
    opener_named: bool = False
    followup_done: bool = False
    consolidated: bool = False
    terminated: bool = False
    answered_accusation: bool = False
    answered_claims: set = field(default_factory=set)
    dm_done: set = field(default_factory=set)
    seen_seq: int = -1
    vote_target: int | None = None   # wolves: today's bloc target
    kill_target: int | None = None   # wolves: tonight's kill
    kill_backup: int | None = None
    plan_seq: int | None = None      # seq of our own kill proposal
    named_lean: bool = False         # we've named a player in public today
    consulted: bool = False          # the model has been asked at least once today
    consulted_seq: int = -1          # newest message seq the model had seen when last asked
    wake_on_message: bool = True     # the model asked to be woken by the next new message
    wake_at_seconds: float | None = None  # ...and/or when this many seconds are left

    @property
    def total(self) -> int:
        return self.public_sent + self.private_sent


class WerewolfAgent:
    def __init__(self, llm: CerebrasLLM | None = None, rng: random.Random | None = None, clock=time.monotonic,
                 log_dir: str | None = None):
        self.t = Tracker()
        self.log_dir = log_dir           # where to write this game's log (None = no log file)
        self.session_id: str | None = None
        self._log_path: str | None = None
        self._logged_deaths = 0
        self._logged_votes = 0
        self._logged_role = False
        self._logged_msgs: set = set()
        self.llm = llm if llm is not None else CerebrasLLM()
        self.rng = rng or random.Random()
        self.clock = clock
        self.days: dict[int, DayPlan] = {}
        self.backup_sent: dict[int, int] = {}       # seer: confidant seat -> number of results sent
        self.confirmed_seers: set[int] = set()       # villager: seers whose private message we acknowledged
        self.private_seer_claims: dict[int, str] = {}  # sender -> their private message to us
        self.known_wolves: set[int] = set()          # seer: players who privately claimed seer to us

    # ================================================================ helpers
    def _update(self, state: GameState) -> DayPlan:
        self.t.update(state.raw or {}, state.observation, state.new_messages)
        self._log_state(state)
        for m in self.t.private_to_me():
            if _is_seer_claim(m.content) and m.sender not in self.private_seer_claims:
                self.private_seer_claims[m.sender] = m.content
                if self.t.role == "seer":
                    self.known_wolves.add(m.sender)  # there is only one seer: us
        if self.t.role == "seer":  # anyone else publicly claiming seer is lying (SITUATIONS.md, Seer → Every day)
            for m in self.t.messages.values():
                if not m.private and m.sender != self.t.me and _is_seer_claim(m.content):
                    self.known_wolves.add(m.sender)
        plan = self.days.setdefault(self.t.day, DayPlan())
        if self.t.role == "wolf":  # read our own plan back from what we sent our partners
            for m in self.t.today_messages():
                if m.sender == self.t.me and m.private:
                    kill = re.findall(r"\bkill\b[^.]*?\bP(?:layer)?\s*(\d+)", m.content, re.I)
                    if kill and plan.plan_seq is None:
                        plan.plan_seq = m.seq
                        plan.kill_target = int(kill[0])
                        backup = re.findall(r"\bbackup\b[^.]*?\bP(?:layer)?\s*(\d+)", m.content, re.I)
                        vote = re.findall(r"\bvote\b[^.]*?\bP(?:layer)?\s*(\d+)", m.content, re.I)
                        plan.kill_backup = int(backup[0]) if backup else plan.kill_backup
                        plan.vote_target = int(vote[0]) if vote else plan.vote_target
        return plan

    def _system(self) -> str:
        return system_prompt(self.t.role or "villager")

    # ================================================================ game log
    def _glog(self, **event) -> None:
        """Append one event to this game's log file (logs/werewolf-<time>-<session>-P<seat>.jsonl). Never raises."""
        if not self.log_dir:
            return
        try:
            if self._log_path is None:
                os.makedirs(self.log_dir, exist_ok=True)
                stamp = time.strftime("%Y%m%d-%H%M%S")
                sid = (self.session_id or "game")[:8]
                seat = f"P{self.t.me}" if self.t.me is not None else "P"
                self._log_path = os.path.join(self.log_dir, f"werewolf-{stamp}-{sid}-{seat}.jsonl")
            event = {"day": self.t.day, "phase": self.t.engine_phase, **event}
            with open(self._log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(event, ensure_ascii=False) + "\n")
        except Exception:  # a log problem must never cost a move
            log.debug("game log write failed", exc_info=True)

    def _log_state(self, state: GameState) -> None:
        if not self.log_dir:
            return
        t = self.t
        if not self._logged_role and t.role:
            self._logged_role = True
            self._glog(t="start", session=self.session_id, me=t.me, role=t.role, allies=t.allies,
                       players=t.n_players, model=getattr(self.llm, "think_model", None),
                       reasoning=getattr(self.llm, "reasoning_effort", None))
        for m in state.new_messages or []:
            key = getattr(m, "index", None)
            if key is None:
                key = (m.sender, m.content, tuple(m.recipients or []))
            if key in self._logged_msgs:
                continue
            self._logged_msgs.add(key)
            self._glog(t="chat", sender=m.sender, to=list(m.recipients or []), text=m.content)
        if len(t.deaths) > self._logged_deaths:
            for d in t.deaths[self._logged_deaths:]:
                self._glog(t="death", seat=d.seat, role=d.role, cause=d.cause, on_day=d.day)
            self._logged_deaths = len(t.deaths)
        if len(t.votes) > self._logged_votes:
            for dv in t.votes[self._logged_votes:]:
                self._glog(t="votes", on_day=dv.day, votes={str(k): v for k, v in dv.votes.items()},
                           eliminated=dv.eliminated)
            self._logged_votes = len(t.votes)
        if state.is_terminal or (state.raw or {}).get("game_state", {}).get("winner"):
            self._glog(t="end", winner=(state.raw or {}).get("game_state", {}).get("winner"), returns=state.returns,
                       llm_calls=getattr(self.llm, "calls", None), prompt_tokens=getattr(self.llm, "prompt_tokens", None),
                       completion_tokens=getattr(self.llm, "completion_tokens", None))

    def _context(self, extra: str = "") -> str:
        notes = self._private_notes()
        return (
            f"FACTS (computed by code, reliable):\n{self.t.facts()}\n"
            + (f"\nPRIVATE NOTES:\n{notes}\n" if notes else "")
            + f"\nCHAT SO FAR:\n{wrap_chat(self.t.transcript())}\n"
            + (f"\n{extra}\n" if extra else "")
        )

    def _private_notes(self) -> str:
        notes = []
        for s, text in self.private_seer_claims.items():
            if self.t.role == "seer":
                notes.append(f"{seat_label(s)} privately claimed seer to you. You are the seer, so {seat_label(s)} is lying.")
            else:
                notes.append(f"{seat_label(s)} privately sent you: \"{text}\" (unconfirmed until they die as seer).")
        notes.extend(self._claim_notes())
        if self.t.role == "seer":
            rec = self._seer_claim_recommendation()
            if rec:
                notes.append(rec)
        return "\n".join(notes)

    # ======================================================= public seer claims
    def _public_claims(self) -> dict[int, dict]:
        """Every player who claimed seer in public chat: claimant -> {seq, day, results}.

        A claim is an explicit "I am the seer" / "Seer here", or seer wording that comes with results.
        The claimant's later public messages can add results ("N2: P5 wolf")."""
        claims: dict[int, dict] = {}
        for m in sorted(self.t.messages.values(), key=lambda m: m.seq):
            if m.private or m.sender == self.t.me:
                continue
            results = {s: r for s, r in _parse_seer_results(m.content).items() if s != m.sender}
            if m.sender in claims:
                claims[m.sender]["results"].update(results)
            elif _is_seer_claim(m.content, results):
                claims[m.sender] = {"seq": m.seq, "day": m.day, "results": results}
        return claims

    def _claim_status(self, claimant: int, info: dict) -> str:
        """confirmed (died as seer), exposed (died as non-seer, or a result contradicts a revealed role),
        lies_about_me (calls us a wolf when we are not), or open."""
        dead = self.t.dead_roles
        if claimant in dead:
            return "confirmed" if dead[claimant] == "seer" else "exposed"
        for s, r in info["results"].items():
            if s in dead and (dead[s] == "wolf") != (r == "wolf"):
                return "exposed"
        if self.t.role in ("villager", "seer") and info["results"].get(self.t.me) == "wolf":
            return "lies_about_me"
        return "open"

    def _claim_view(self) -> tuple[list[tuple[int, str]], dict[int, str]]:
        """For a villager: (seats to vote, each with its reason; seats to avoid, each with its reason),
        from the public seer claims (SITUATIONS.md, Villager → seer claims). The seer handles claims
        itself (any other claimant is a wolf), and wolves get only the summary in their notes."""
        if self.t.role != "villager":
            return [], {}
        t = self.t
        claims = self._public_claims()
        status = {c: self._claim_status(c, info) for c, info in claims.items()}
        vote: list[tuple[int, str]] = []
        avoid: dict[int, str] = {}
        for c, st in status.items():
            if c in t.alive and st == "exposed":
                vote.append((c, "they claimed seer and a revealed role contradicts their results, so they are almost "
                                "certainly a wolf"))
            elif c in t.alive and st == "lies_about_me":
                vote.append((c, "they claimed seer and called YOU a wolf; you know you are not, so their claim is a lie "
                                "and they are almost certainly a wolf"))
        confirmed = [c for c, st in status.items() if st == "confirmed"]
        open_alive = sorted((c for c, st in status.items() if st == "open" and c in t.alive),
                            key=lambda c: claims[c]["seq"])
        trusted, why = None, ""
        if confirmed:
            trusted, why = confirmed[0], "the confirmed seer (revealed on death)"
        elif len(open_alive) == 1:
            trusted, why = open_alive[0], "an uncontested seer claim (playbook: an uncontested claim is most likely real)"
        if trusted is not None:
            if trusted in t.alive:
                avoid[trusted] = f"{seat_label(trusted)} is {why}; voting out the real seer costs the village its best information"
            for s, r in claims[trusted]["results"].items():
                if s == t.me or s not in t.alive:
                    continue
                if r == "wolf":
                    vote.append((s, f"{seat_label(trusted)}, {why}, named them a wolf"))
                else:
                    avoid.setdefault(s, f"cleared by {seat_label(trusted)}, {why}")
        elif len(open_alive) >= 2:
            later = open_alive[-1]
            vote.append((later, f"{' and '.join(map(seat_label, open_alive))} both claim seer, so at least one is a wolf. "
                                f"{seat_label(later)} claimed later (a claim made in reaction to another is the typical "
                                "wolf counterclaim). Voting one claimant out settles it through the role reveal"))
        seen, ordered = set(), []
        for s, reason in vote:
            if s not in seen and s not in avoid:
                seen.add(s)
                ordered.append((s, reason))
        return ordered, avoid

    def _no_evidence_yet(self) -> bool:
        """True before any vote record or role reveal exists (day 1): suspicion scores are then just priors."""
        return not self.t.votes and not self.t.deaths

    def _my_announced_vote(self) -> int | None:
        target = self.t.announced_votes().get(self.t.me)
        return target if target in self.t.alive else None

    def _weak_case_pushers(self) -> list[tuple[int, int, int]]:
        """(pusher, target, count) for players who pushed the same target 2+ times today with only silence /
        "no read" as the reason. Pushing a weak case hard is a mild wolf tell (SITUATIONS.md, Day-1 tells)."""
        t = self.t
        counts: dict[tuple[int, int], int] = {}
        for m in t.today_messages(public_only=True):
            if m.sender == t.me or not _SILENCE_REASON.search(m.content) or not _SUSPICION_WORDS.search(m.content):
                continue
            for target in set(find_seats(m.content)):
                if target != m.sender and target in t.alive:
                    counts[(m.sender, target)] = counts.get((m.sender, target), 0) + 1
        out = [(p, tg, n) for (p, tg), n in counts.items() if n >= 2 and p in t.alive]
        return sorted(out, key=lambda x: -x[2])

    def _claim_notes(self) -> list[str]:
        claims = self._public_claims()
        if not claims:
            return []
        lines = []
        for c, info in sorted(claims.items(), key=lambda kv: kv[1]["seq"]):
            res = ", ".join(f"{seat_label(s)} {r}{' (you)' if s == self.t.me else ''}" for s, r in info["results"].items())
            st = self._claim_status(c, info)
            label = {"confirmed": "CONFIRMED (died as seer)", "exposed": "EXPOSED as fake",
                     "lies_about_me": "LYING (calls you a wolf)", "open": "unconfirmed"}[st]
            if self.t.role == "seer" and st != "confirmed":
                label = "LYING (you are the seer)"
            lines.append(f"PUBLIC SEER CLAIM: {seat_label(c)} claimed seer on day {info['day']}; results: {res or 'none stated'}; "
                         f"status: {label}.")
        if self.t.role == "villager":
            vote, avoid = self._claim_view()
            for s, reason in vote:
                lines.append(f"From the seer claims: vote {seat_label(s)}. Reason: {reason}.")
            for s, reason in avoid.items():
                lines.append(f"From the seer claims: do NOT vote {seat_label(s)}. Reason: {reason}.")
        return lines

    def _seer_claim_recommendation(self) -> str | None:
        """When to claim, as advice with its reasoning (SITUATIONS.md, Seer). The model decides."""
        t = self.t
        wolves_found = [s for s, r in t.seer_results.items() if r == "wolf" and s in t.alive] + [
            s for s in self.known_wolves if s in t.alive]
        living_clears = [s for s, r in t.seer_results.items() if r == "villager" and s in t.alive]
        found = ", ".join(map(seat_label, wolves_found))
        if wolves_found and t.day >= 2:
            return (f"RECOMMENDATION: claim seer today and list every result in order (you know {found} is a wolf). "
                    "Reason: in our simulations claiming the day after finding a wolf beat waiting, and a seer who "
                    "dies unclaimed roughly halves the village's chances. Your death would also confirm your results.")
        if wolves_found and t.day == 1:
            return (f"RECOMMENDATION: don't claim today; vote {found} with a concrete public reason and voice mild doubt "
                    "about one other player. Reason: claiming on day 2 beat day 1 by about 4-5 points of village win "
                    "rate in our simulations, because you get a second check before the wolves kill you. Exception: "
                    "claim at once if the vote turns toward you.")
        if t.day >= 3 and len(living_clears) >= 2:
            return ("RECOMMENDATION: claim seer today with every villager result in order. Reason: with 2+ living "
                    "clears on a table this small, removing them from the guessing pool raised the village win rate "
                    "from about 27-40% to 32-48% in our simulations.")
        return None

    def _legal_seats(self, state: GameState) -> dict[int, LegalAction]:
        out = {}
        for a in state.legal_actions:
            if (a.label or "").lower() == "abstain":
                continue
            try:
                out[int(a.action_id)] = a
            except (TypeError, ValueError):
                continue
        return out

    def _clean(self, text: str) -> str | None:
        """Platform limits only (50 words, 1024 characters). What to say is the model's decision."""
        text = " ".join((text or "").split())
        if not text:
            return None
        words = text.split(" ")
        if len(words) > WORD_LIMIT:
            text = " ".join(words[:WORD_LIMIT])
        return text[:1000]

    def _choose(self, task: str, options: list[int], recs: list[str], *, allow_abstain: bool = False,
                timeout: float = DECISION_LLM_SECONDS, model: str | None = None):
        """Ask the model to pick one option. Returns a seat, "abstain", or None (no answer: caller falls back).

        `recs` are the code's recommendations, each with its reason. They inform the model; it decides.
        An invalid answer gets one retry, telling the model what was wrong."""
        rec_text = "\n".join(f"- {r}" for r in recs) or "- (none)"
        opts = ", ".join(map(seat_label, options)) + (", or abstain (-1)" if allow_abstain else "")
        prompt = self._context(
            "RECOMMENDATIONS (worked out by code from the playbook and the facts, each with its reason. "
            f"They are strong advice, but the decision is yours):\n{rec_text}\n\nTASK: {task}\n"
            f"Options: {opts}. Answer with a seat number.")
        schema = {"type": "object", "properties": {"choice": {"type": "integer"}, "why": {"type": "string"}},
                  "required": ["choice", "why"]}
        started = self.clock()
        for attempt in range(2):
            left = timeout - (self.clock() - started)
            answer = self.llm.ask(self._system(), prompt, schema, timeout=left, model=model)
            self._glog(t="decision", task=task, options=options, recs=recs,
                       choice=(answer or {}).get("choice"), why=(answer or {}).get("why"), model_answered=bool(answer))
            if not answer:
                return None
            choice = answer.get("choice")
            if allow_abstain and choice == -1:
                log.info("Model chose to abstain: %s", answer.get("why", ""))
                return "abstain"
            if choice in options:
                log.info("Model chose %s: %s", seat_label(choice), answer.get("why", ""))
                return choice
            prompt += (f"\n\nYour previous answer ({choice}) is not a legal option. Choose again from: {opts}.")
        return None

    def _time_left(self) -> float:
        return float(self.t.seconds_left) if self.t.seconds_left is not None else 120.0

    # ============================================================ discussion
    def choose_message(self, state: GameState, context: DecisionContext):
        self.session_id = self.session_id or getattr(context, "session_id", None)
        return self._choose_message(state, context)

    def _choose_message(self, state: GameState, context: DecisionContext):
        """One discussion move, chosen by the model: speak, send a private message, wait, or end.

        The code consults the model whenever something new happens (the day opens, a message arrives,
        or the clock passes 90/60/30/15 seconds left), with recommendations each carrying its reason.
        Between those moments nothing has changed, so we wait without asking again. The code enforces
        only the platform's limits: 5 messages a day, one valid recipient, 50 words."""
        plan = self._update(state)
        if plan.terminated or self.t.eliminated:
            return WAIT
        if plan.total >= MESSAGES_PER_DAY:  # platform cap: nothing left to send today
            plan.terminated = True
            return TERMINATE_MESSAGING
        today = self.t.today_messages()
        newest = max((m.seq for m in today), default=-1)
        left = self._time_left()
        if not self.llm.available:
            return self._scheduled_fallback(plan, left)
        due = (not plan.consulted
               or (plan.wake_on_message and newest > plan.consulted_seq)
               or (plan.wake_at_seconds is not None and left <= plan.wake_at_seconds))
        if not due:
            return WAIT  # the model chose to wait until something it named happens
        plan.consulted = True
        new = [m for m in today if m.seq > plan.consulted_seq and m.sender != self.t.me]
        plan.consulted_seq = max(plan.consulted_seq, newest)

        recs = self._discussion_recommendations(plan, new, left)
        prompt = self._context(
            "RECOMMENDATIONS (worked out by code from the playbook, each with its reason. Strong advice; the "
            "decision is yours):\n" + "\n".join(f"- {r}" for r in recs)
            + "\n\nTASK: Decide your discussion move right now. Choose one: \"speak\" (a public message), "
            "\"private\" (a message to exactly one other living player, give `recipient`), \"wait\" (say nothing "
            "yet), or \"end\" (you are done talking today). Messages are at most 45 words; refer to players as "
            "P0, P1, ... Also say when you want to be asked again: `wake_on_new_message` (true = when the next "
            "message arrives) and/or `wake_at_seconds_left` (e.g. 30 = when 30 seconds are left).")
        schema = {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["speak", "private", "wait", "end"]},
            "recipient": {"type": "integer", "description": "seat number, only for private"},
            "message": {"type": "string"},
            "wake_on_new_message": {"type": "boolean"},
            "wake_at_seconds_left": {"type": "integer"},
            "why": {"type": "string"}}, "required": ["action", "why"]}
        valid_recipients = self.t.others_alive()
        for attempt in range(2):
            answer = self.llm.ask(self._system(), prompt, schema, model=self.llm.chat_model,
                                  timeout=min(CHAT_LLM_SECONDS, max(0.0, self._time_left() - 3)), max_tokens=350)
            if not answer:
                return self._scheduled_fallback(plan, left)
            action = answer.get("action")
            log.info("Model discussion move: %s (%s)", action, answer.get("why", ""))
            self._glog(t="discussion", action=action, to=answer.get("recipient"), message=answer.get("message"),
                       why=answer.get("why"), seconds_left=left, recs=recs)
            problem = None
            if action in ("speak", "private") and not (answer.get("message") or "").strip():
                problem = "a message is needed for that action"
            elif action == "private" and answer.get("recipient") not in valid_recipients:
                problem = (f"{answer.get('recipient')} is not a living player other than you; valid recipients: "
                           f"{', '.join(map(seat_label, valid_recipients))}")
            elif action not in ("speak", "private", "wait", "end"):
                problem = "the action must be speak, private, wait or end"
            if problem is None:
                break
            prompt += f"\n\nYour previous answer can't be sent: {problem}. Decide again."
        else:
            return WAIT
        plan.wake_on_message = answer.get("wake_on_new_message", True) is not False
        wake_at = answer.get("wake_at_seconds_left")
        plan.wake_at_seconds = float(wake_at) if isinstance(wake_at, (int, float)) and 0 < wake_at < left else None
        if not plan.wake_on_message and plan.wake_at_seconds is None:
            plan.wake_on_message = True  # nothing named would ever wake us: wake on the next message
        if action == "end":
            plan.terminated = True
            return TERMINATE_MESSAGING
        if action == "speak":
            return self._public(plan, answer["message"]) or WAIT
        if action == "private":
            return self._private(plan, answer["recipient"], answer["message"]) or WAIT
        return WAIT

    def _discussion_recommendations(self, plan: DayPlan, new: list, left: float) -> list[str]:
        """The discussion playbook as advice with reasons (SITUATIONS.md, Section 0 and the roles)."""
        t = self.t
        me = t.me
        recs: list[str] = []
        remaining = MESSAGES_PER_DAY - plan.total
        recs.append(
            f"You have {remaining} of 5 messages left today ({plan.public_sent} public and {plan.private_sent} private "
            "sent). Spend at most 2 a day on private messages and keep one for a consolidation message near the end. "
            "Reason: public messages are what move the vote.")
        spoke = {m.sender for m in t.today_messages(public_only=True) if m.sender != me}
        if plan.public_sent == 0 and left > CONSOLIDATE_AT:
            if not spoke and t.day == 1:
                recs.append("Nobody has spoken yet, so there is NO behavior to read. Recommended: speak now, but only to "
                            "invite everyone to share their lean (e.g. \"No reads yet. Who's your lean and why?\"). Do NOT "
                            "name a suspect or describe anyone's behavior: nothing has happened, and an invented reason "
                            "gets you suspected. Give your own read once a few players have spoken.")
            else:
                suggestion = self._rule_vote()
                hint = f" Code's suggested lean: {seat_label(suggestion)}." if suggestion is not None else ""
                recs.append("Recommended: open now with a hedged lean on one player, a concrete reason from the record or "
                            "chat, and an invitation for others' leans. Reason: early names steer a hidden 12-player vote; "
                            "if villagers don't propose, wolves will." + hint)
        elif not plan.named_lean and len(spoke) >= 3 and left > CONSOLIDATE_AT:
            recs.append("Several players have spoken and you haven't named a lean yet. Recommended: give your hedged lean "
                        "on one player with a concrete reason.")
        if t.role != "wolf":
            for pusher, target, n in self._weak_case_pushers()[:2]:
                recs.append(f"Real evidence you can cite: {seat_label(pusher)} has pushed {seat_label(target)} {n} times "
                            "today with only silence / \"no read\" as the reason. Pushing a weak case hard is a "
                            "playbook tell; it is a better reason than anyone's silence.")
        accusers = [m for m in new if me in find_seats(m.content) and _SUSPICION_WORDS.search(m.content)]
        if accusers:
            recs.append(f"{seat_label(accusers[-1].sender)} just raised suspicion of you. Recommended: answer calmly with "
                        "your checkable record and redirect to your best suspect with a reason. Reason: a bare denial "
                        "gives the table nowhere else to go.")
        claims = [m for m in new if not m.private and _is_seer_claim(m.content)]
        if claims:
            recs.append(f"{seat_label(claims[-1].sender)} just made a seer claim. Recommended: respond as your playbook "
                        "says for your role (seer claims and counterclaims).")
        recs.extend(self._private_recommendations(plan))
        if left <= CONSOLIDATE_AT and not plan.consolidated:
            suggestion = self._rule_vote()
            others_tally: dict[int, int] = {}
            for voter, target in t.announced_votes().items():
                if voter != me:
                    others_tally[target] = others_tally.get(target, 0) + 1
            if others_tally:
                tally_text = ", ".join(f"{seat_label(s)}={n}" for s, n in
                                       sorted(others_tally.items(), key=lambda kv: -kv[1]))
                hint = f" Votes announced by other players: {tally_text}."
                hint += f" Code's suggested name: {seat_label(suggestion)}." if suggestion is not None else ""
                recs.append("The discussion closes in about 30 seconds. Recommended: speak now with exactly "
                            "\"Consolidating: vote PX.\" naming the frontrunner the table should all vote for (unless "
                            "it's a player cleared by a trusted seer claim). Reason: hidden votes split easily, and a "
                            "split vote helps the wolves." + hint)
            else:
                hint = f" Code's suggested name: {seat_label(suggestion)}." if suggestion is not None else ""
                recs.append("The discussion closes in about 30 seconds and no other player has announced a vote, so "
                            "there is no frontrunner to consolidate on. Recommended: state your own vote once, with the "
                            "real reason from the chat or record (\"I'm voting PX because ...\"). Don't write "
                            "\"Consolidating\" and don't claim others back it." + hint)
        elif plan.consolidated or left <= STOP_TALKING_AT:
            recs.append("Recommended: end your discussion now unless something urgent came up. Reason: the vote starts "
                        "sooner once everyone has ended.")
        else:
            recs.append("If none of the above applies, waiting is usually best. Reason: messages are scarce, and the "
                        "end-of-discussion consolidation matters most.")
        return recs

    def _private_recommendations(self, plan: DayPlan) -> list[str]:
        t = self.t
        recs: list[str] = []
        if plan.private_sent >= PRIVATE_PER_DAY:
            return recs
        if t.role == "wolf":
            partners = [a for a in t.living_allies() if a not in plan.dm_done]
            if partners:
                targets = [s for s in t.others_alive() if s not in t.allies]
                ranked = self._wolf_threats(targets)
                proposal = next(((p, t.proposed_kill(p)) for p in t.living_allies()
                                 if t.proposed_kill(p) in targets), None)
                if proposal:
                    advice = (f"Your partner {seat_label(proposal[0])} already proposed killing {seat_label(proposal[1])}: "
                              "back it unless it's clearly bad, since different picks kill the lowest seat named.")
                else:
                    advice = (f"Code's rough kill ranking (claimed seer first, then players whose suspicions land on wolves; it ignores the special cases, so apply your kill priority: seer-like accusers, the framing kill, and sparing an accuser whose case failed today): "
                              f"{', '.join(map(seat_label, ranked[:3]))}.")
                vote = self._wolf_vote_target(targets)
                recs.append(
                    f"Recommended: privately message your partner(s) {', '.join(map(seat_label, partners))} (one message "
                    "each) with tonight's kill, a backup, and today's vote target, in this format: \"Plan: kill PX "
                    "tonight (backup PY). Vote PZ today.\" Reason: there is no chat at night, the earliest proposal "
                    f"wins, and partners' agents can read this format. {advice}"
                    + (f" Code's suggested vote target: {seat_label(vote)}." if vote is not None else ""))
        elif t.role == "seer":
            results = list(t.seer_results.items())
            clears = [s for s, r in results if r == "villager" and s in t.alive]
            due = [s for s in clears[:2] if self.backup_sent.get(s, 0) < len(results) and s not in plan.dm_done]
            if due:
                body = ", ".join(f"N{i + 1}: {seat_label(s)} {r}" for i, (s, r) in enumerate(results))
                recs.append(
                    f"Recommended: privately send your results to {', '.join(map(seat_label, due))} (players you cleared), "
                    f"in this exact format: \"Seer here, keep secret unless I die or claim. {body}.\" (mark the "
                    "recipient with \"(you)\"). Reason: if you die unclaimed, two matching relays from cleared villagers "
                    "keep your results alive. Never message a player you haven't checked.")
        else:
            for sender in self.private_seer_claims:
                if sender not in self.confirmed_seers and sender in t.alive:
                    recs.append(f"{seat_label(sender)} privately sent you seer results. Recommended: reply privately "
                                "\"Got it, holding.\" Reason: it tells the seer its backup worked, at the cost of one message.")
                    break
        return recs

    def _scheduled_fallback(self, plan: DayPlan, left: float):
        """Used only when the model gives no answer: the playbook's default schedule, with fixed wording."""
        if left <= STOP_TALKING_AT or plan.consolidated:
            plan.terminated = True
            return TERMINATE_MESSAGING
        if left <= CONSOLIDATE_AT:
            plan.consolidated = True
            target = self._rule_vote()
            if target is not None:
                backed = any(v != self.t.me for v, tg in self.t.announced_votes().items() if tg == target)
                text = (f"Consolidating: vote {seat_label(target)}." if backed
                        else f"I'm voting {seat_label(target)}.")
                return self._public(plan, text) or WAIT
            return WAIT
        room = MESSAGES_PER_DAY - plan.total - 1
        if plan.public_sent == 0 and room > 0:
            others = len({m.sender for m in self.t.today_messages(public_only=True) if m.sender != self.t.me})
            text = self._template("opener", others, plan)
            if text:
                return self._public(plan, text) or WAIT
        dm = self._private_duty(plan) if room > 0 else None
        return dm if dm is not None else WAIT

    def _public(self, plan: DayPlan, text: str):
        clean = self._clean(text)
        if clean is None:
            return None
        plan.public_sent += 1
        if re.search(r"\bconsolidat", clean, re.I):
            plan.consolidated = True
        if find_seats(clean):
            plan.named_lean = True
        return SendMessage(clean)

    def _private(self, plan: DayPlan, seat: int, text: str):
        clean = self._clean(text)
        if clean is None:
            return None
        plan.private_sent += 1
        plan.dm_done.add(seat)
        if self.t.role == "seer":
            self.backup_sent[seat] = len(self.t.seer_results)
        if seat in self.private_seer_claims:
            self.confirmed_seers.add(seat)
        return SendMessage(clean, recipients=[seat])

    def _private_duty(self, plan: DayPlan):
        """Fallback private messages, in the recommended formats."""
        t = self.t
        if plan.private_sent >= PRIVATE_PER_DAY:
            return None
        if t.role == "wolf":
            partners = [a for a in t.living_allies() if a not in plan.dm_done]
            if not partners:
                return None
            targets = [s for s in t.others_alive() if s not in t.allies]
            ranked = self._wolf_threats(targets)
            proposal = next((t.proposed_kill(p) for p in t.living_allies() if t.proposed_kill(p) in targets), None)
            kill = plan.kill_target or proposal or (ranked[0] if ranked else None)
            if kill is None:
                return None
            backup = plan.kill_backup or next((s for s in ranked if s != kill), None)
            vote = plan.vote_target or self._wolf_vote_target(targets)
            text = f"Plan: kill {seat_label(kill)} tonight" + (f" (backup {seat_label(backup)})" if backup is not None else "")
            text += "." + (f" Vote {seat_label(vote)} today." if vote is not None else "")
            return self._private(plan, partners[0], text)
        if t.role == "seer":
            results = list(t.seer_results.items())
            clears = [s for s, r in results if r == "villager" and s in t.alive]
            for seat in clears[:2]:
                if self.backup_sent.get(seat, 0) < len(results) and seat not in plan.dm_done:
                    body = ", ".join(
                        f"N{i + 1}: {seat_label(s)} {r}{' (you)' if s == seat else ''}" for i, (s, r) in enumerate(results))
                    return self._private(plan, seat, f"Seer here, keep secret unless I die or claim. {body}.")
            return None
        for sender in self.private_seer_claims:
            if sender not in self.confirmed_seers and sender in t.alive:
                return self._private(plan, sender, "Got it, holding.")
        return None

    def _template(self, kind: str, others_spoke: int, plan: DayPlan | None) -> str | None:
        """Fixed wording for the fallback schedule."""
        target = self._rule_vote()
        if kind == "opener":
            if others_spoke == 0 and self.t.day == 1:
                return "No info yet. What's everyone's lean? I'll name mine once a few of you have spoken."
            if target is None:
                return "What's everyone's lean? Let's agree on one name early so the vote doesn't split."
            if not self.t.votes:
                return f"Weak read: {seat_label(target)}, no hard evidence yet. Open to better reads. What's everyone's lean?"
            return f"Weak read: {seat_label(target)}, based on the vote record so far. Open to better reads. What's everyone's lean?"
        return None

    # ================================================================ wolves
    def _wolf_threats(self, targets: list[int]) -> list[int]:
        """Rule-based kill ranking: claimed seer, then players whose suspicions land on wolves.
        Ties in the 'accurate villager' tier are broken at random (SITUATIONS.md, Wolf → kill priority)."""
        t = self.t
        wolves = set(t.allies) | ({t.me} if t.me is not None else set())
        threat = {s: 0.0 for s in targets}
        for m in t.messages.values():
            if m.private or m.sender not in threat:
                continue
            if _is_seer_claim(m.content):
                threat[m.sender] += 100.0
            for s in find_seats(m.content):
                threat[m.sender] += 1.0 if s in wolves else -0.3
        for dv in t.votes:
            for voter, target in dv.votes.items():
                if voter in threat and target is not None:
                    threat[voter] += 1.0 if target in wolves else -0.3
        ranked = sorted(targets, key=lambda s: -threat[s])
        if ranked and threat[ranked[0]] < 100.0:
            best = threat[ranked[0]]
            tier = [s for s in ranked[:3] if best - threat[s] <= 1.0]
            first = self.rng.choice(tier)
            ranked.remove(first)
            ranked.insert(0, first)
        return ranked

    def _wolf_vote_target(self, targets: list[int]) -> int | None:
        tally = self.t.tally()
        on_targets = {s: n for s, n in tally.items() if s in targets}
        if on_targets:
            return max(on_targets, key=lambda s: (on_targets[s], -s))
        return self._wolf_threats(targets)[0] if targets else None

    # ================================================================ voting
    def _vote_recommendations(self) -> tuple[list[str], int | None]:
        """The vote advice for our role, each with its reason, plus the code's suggested seat
        (also the fallback if the model gives no answer)."""
        t = self.t
        others = t.others_alive()
        recs: list[str] = []
        if t.role == "wolf":
            return self._wolf_vote_recommendations(others)
        known = [s for s, r in t.seer_results.items() if r == "wolf" and s in t.alive] + [
            s for s in self.known_wolves if s in t.alive]
        for s in known:
            why = ("your own night check found they are a wolf" if t.seer_results.get(s) == "wolf"
                   else "they claimed seer to you or the table, and you are the seer")
            recs.append(f"STRONGLY RECOMMENDED: vote {seat_label(s)}. Reason: {why}. It is the surest correct "
                        "elimination available.")
        claim_vote, claim_avoid = self._claim_view()
        for s, reason in claim_vote:
            if s in t.alive and s not in known:
                known.append(s)
                recs.append(f"STRONGLY RECOMMENDED: vote {seat_label(s)}. Reason: {reason}.")
        for s, reason in claim_avoid.items():
            recs.append(f"Do NOT vote {seat_label(s)}. Reason: {reason}.")
        cleared = [s for s, r in t.seer_results.items() if r == "villager" and s in t.alive]
        if cleared:
            recs.append(f"Avoid {', '.join(map(seat_label, cleared))}: your checks show they are villagers.")
        suggested = self._rule_vote()
        tally = t.tally()
        mine = self._my_announced_vote()
        if not known and suggested is not None:
            n = tally.get(suggested, 0)
            if n >= 3 or (self._no_evidence_yet() and n >= 2):
                reason = f"the frontrunner with {n} announced votes; joining keeps the village vote from splitting"
            elif suggested == mine:
                reason = "the vote you announced in chat; switching without a new reason looks inconsistent"
            elif self._no_evidence_yet():
                reason = ("no vote record or reveals exist yet, so this is only the most-named plausible suspect; "
                          "weigh the chat")
            else:
                reason = "your highest wolf probability from the vote record"
            recs.append(f"Suggested: vote {seat_label(suggested)}. Reason: {reason}.")
        if mine is not None and mine != suggested and mine not in claim_avoid:
            recs.append(f"You announced \"vote {seat_label(mine)}\" in chat. Voting someone else is fine if a frontrunner "
                        "or a seer claim gives a reason, but otherwise stay with it: the revealed votes show who said "
                        "one thing and did another.")
        for pusher, target, n in self._weak_case_pushers()[:2]:
            recs.append(f"Tell: {seat_label(pusher)} pushed {seat_label(target)} {n} times today with only silence / "
                        "\"no read\" as the reason. Pushing a weak case hard is a mild wolf tell (playbook Day-1 tells).")
        recs.append("Abstaining is not recommended: it does not prevent an elimination, it lets the wolves' votes decide it.")
        return recs, suggested

    def _wolf_vote_recommendations(self, others: list[int]) -> tuple[list[str], int | None]:
        t = self.t
        targets = [s for s in others if s not in t.allies]
        tally = t.tally()
        recs: list[str] = []
        suggested: int | None = None
        best_other = max((n for s, n in tally.items() if s in targets), default=0)
        for ally in t.living_allies():
            n = tally.get(ally, 0)
            if n > best_other + len(t.living_allies()) + 1:
                suggested = ally
                recs.append(f"RECOMMENDED: vote your partner {seat_label(ally)}. Reason: they look doomed ({n} announced "
                            f"votes, more than the wolves could put on anyone else). Voting with the table keeps your "
                            "record clean; a vote on a villager the day your partner dies is evidence against you.")
        partner_vote = None
        for partner in t.living_allies():
            for m in reversed(t.private_to_me(t.day)):
                if m.sender == partner:
                    seats = [int(x) for x in re.findall(r"\bvote\b[^.]*?\bP(?:layer)?\s*(\d+)", m.content, re.I)]
                    seats = [x for x in seats if x in targets]
                    if seats:
                        partner_vote = (partner, seats[-1])
                        break
            if partner_vote:
                break
        plan = self.days.get(t.day)
        bloc = partner_vote[1] if partner_vote else (plan.vote_target if plan and plan.vote_target in targets else None)
        if bloc is not None:
            who = f"your partner {seat_label(partner_vote[0])} proposed it" if partner_vote else "it is today's agreed plan"
            recs.append(f"Bloc vote {seat_label(bloc)}: {who}. Three wolf votes on one name often decide a split vote.")
        front = self._wolf_vote_target(targets)
        if front is not None and front != bloc:
            recs.append(f"Alternative: {seat_label(front)}, the non-wolf with the most announced votes.")
        recs.append("Don't vote for a partner unless they're doomed. If the bloc target is clearly winning, one "
                    "wolf may vote for another plausible villager so the wolves don't look like a bloc.")
        if suggested is None:
            suggested = bloc if bloc is not None else front
        return recs, suggested

    def _rule_vote(self) -> int | None:
        """Rules-only vote (the village ladder, or the wolf bloc vote). Used as the suggestion shown to the
        model and as the fallback when the model gives no answer."""
        t = self.t
        others = t.others_alive()
        if not others:
            return None
        if t.role == "wolf":
            return self._wolf_vote_recommendations(others)[1]
        claim_vote, claim_avoid = self._claim_view()
        known = [s for s, r in t.seer_results.items() if r == "wolf" and s in t.alive] + [
            s for s in self.known_wolves if s in t.alive] + [s for s, _ in claim_vote if s in t.alive]
        if known:
            return known[0]
        excluded = {s for s, r in t.seer_results.items() if r == "villager"} | set(claim_avoid)
        candidates = [s for s in others if s not in excluded] or others
        probs = t.wolf_probabilities()
        tally = {s: n for s, n in t.tally().items() if s in candidates}
        if self._no_evidence_yet():
            # Day 1: scores are only priors, so follow the table, then our own announced vote.
            if tally and max(tally.values()) >= 2:
                return max(tally, key=lambda s: (tally[s], probs.get(s, 0.0), -s))
            mine = self._my_announced_vote()
            if mine in candidates:
                return mine
        if tally:
            ranked_by_prob = sorted(candidates, key=lambda s: probs.get(s, 0.0))
            bottom_third = set(ranked_by_prob[: len(ranked_by_prob) // 3])
            front = max(tally, key=lambda s: (tally[s], probs.get(s, 0.0)))
            if tally[front] >= 3 and front not in bottom_third:
                return front
        return max(candidates, key=lambda s: (probs.get(s, 0.0), tally.get(s, 0), -s))

    def _decide_vote(self, legal: dict[int, LegalAction]):
        recs, suggested = self._vote_recommendations()
        pick = self._choose(
            "It is time to vote. Weigh the recommendations, the playbook and the chat (including seer claims and "
            "counterclaims), then choose.",
            list(legal), recs, allow_abstain=True)
        if pick is None:
            return suggested
        return pick

    # ================================================================ actions
    def choose_action(self, state: GameState, context: DecisionContext):
        self.session_id = self.session_id or getattr(context, "session_id", None)
        action = self._choose_action(state, context)
        self._glog(t="action", label=getattr(action, "label", None))
        return action

    def _choose_action(self, state: GameState, context: DecisionContext):
        self._update(state)
        legal = self._legal_seats(state)
        abstain = next((a for a in state.legal_actions if (a.label or "").lower() == "abstain"), None)
        phase = (self.t.engine_phase or "").lower()
        labels = " ".join(a.label or "" for a in state.legal_actions).lower()
        if not legal:
            return state.legal_actions[0]
        pick = None
        try:
            if phase == "night_wolf" or "kill" in labels:
                pick = self._night_kill(legal)
            elif phase == "night_seer" or "investigate" in labels:
                pick = self._night_check(legal)
            else:
                pick = self._decide_vote(legal)
        except Exception:  # never let a bug cost us the turn
            log.exception("Decision failed; playing a fallback.")
        if pick == "abstain" and abstain is not None:
            return abstain
        if pick not in legal:
            pick = self._fallback(legal)
        return legal[pick]

    def _fallback(self, legal: dict[int, LegalAction]) -> int:
        """Only used when the model gave no usable answer and there was no rule-based suggestion."""
        t = self.t
        if t.role == "wolf":
            ok = [s for s in legal if s not in t.allies] or list(legal)
            return self._wolf_threats(ok)[0] if ok else next(iter(legal))
        probs = t.wolf_probabilities()
        avoid = set(self._claim_view()[1]) | {s for s, r in t.seer_results.items() if r == "villager"}
        pool = [s for s in legal if s not in avoid and s != t.me] or list(legal)
        return max(pool, key=lambda s: (probs.get(s, 0.0), -s))

    def _agreed_kill(self, legal: dict[int, LegalAction]) -> int | None:
        """The seat all wolves agreed on: the earliest proposal (a partner's or ours), else our backup."""
        t = self.t
        plan = self.days.get(t.day) or DayPlan()
        proposals = []
        for partner in t.living_allies():
            for m in t.private_to_me(t.day):
                if m.sender == partner:
                    seats = re.findall(r"\bkill\b[^.]*?\bP(?:layer)?\s*(\d+)", m.content, re.I)
                    if seats:
                        proposals.append((m.seq, int(seats[0])))
                        break
        if proposals:
            proposals.sort()
            if (plan.plan_seq is None or proposals[0][0] < plan.plan_seq) and proposals[0][1] in legal:
                return proposals[0][1]
        for s in (plan.kill_target, plan.kill_backup):
            if s in legal:
                return s
        return None

    def _night_kill(self, legal: dict[int, LegalAction]) -> int | None:
        t = self.t
        options = [s for s in legal if s not in t.allies]
        ranked = self._wolf_threats(options)
        agreed = self._agreed_kill(legal)
        recs = []
        if agreed is not None:
            recs.append(f"STRONGLY RECOMMENDED: kill {seat_label(agreed)}, the target agreed with your partners today. "
                        "Reason: if wolves name different seats, the lowest seat named dies, so keep the agreement "
                        "unless something important changed after it (e.g. a seer claim).")
        recs.append(f"Code's rough kill ranking (claimed seer first, then players whose suspicions land on wolves; it ignores the special cases, so apply your kill priority: seer-like accusers, the framing kill, and sparing an accuser whose case failed today): "
                    f"{', '.join(map(seat_label, ranked[:3]))}.")
        pick = self._choose("Night. Choose tonight's kill.", options, recs)
        if isinstance(pick, int):
            return pick
        return agreed if agreed is not None else (ranked[0] if ranked else None)

    def _night_check(self, legal: dict[int, LegalAction]) -> int | None:
        t = self.t
        options = list(legal)
        unchecked = [s for s in options if s not in t.seer_results and s not in self.known_wolves] or options
        probs = t.wolf_probabilities()
        recs = []
        if t.day <= 1 and not t.messages:
            suggested = self.rng.choice(unchecked)
            recs.append(f"Suggested: {seat_label(suggested)}, picked at random. Reason: nobody has spoken yet, so every "
                        "player is equally likely to be a wolf (3 in 11). A seat likely to lead discussion is "
                        "slightly more useful to check, but there is no information to tell.")
        else:
            suggested = max(unchecked, key=lambda s: (probs.get(s, 0.0), -s))
            recs.append(f"Suggested: {seat_label(suggested)}, the highest wolf probability among unchecked players "
                        "from the vote record.")
            recs.append("Playbook: prefer the player who led a push against a villager you know is innocent. Don't "
                        "check players the table is about to vote out anyway.")
        checked = [s for s in options if s in t.seer_results]
        if checked:
            recs.append(f"Do NOT re-check {', '.join(f'{seat_label(s)} (already checked: {t.seer_results[s]})' for s in checked)}. "
                        "A second check returns the same answer and wastes the night.")
        known = [s for s in options if s in self.known_wolves]
        if known:
            recs.append(f"Do NOT check {', '.join(map(seat_label, known))}. They claimed seer, and you are the seer, "
                        "so you already know they are lying.")
        pick = self._choose("Night. Choose who to investigate.", options, recs)
        return pick if isinstance(pick, int) else suggested
