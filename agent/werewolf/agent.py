"""Our Werewolf agent.

Division of labour:
- Code (tracker.py) keeps the facts: roles, deaths, votes, the budget,
  announced votes, suspicion scores. Code also decides WHEN to speak, and
  has a rule-based answer for every decision, so the agent plays a full
  legal game even with no API key and never times out waiting on a model.
- Claude (llm.py) writes the chat and makes the judgment calls, reading the
  playbook (SITUATIONS.md) for its role.

The discussion schedule for each day (SITUATIONS.md, Section 0 and roles):
  1. Opener: our lean plus an invitation (only the invitation if nobody has
     spoken yet; then a follow-up read once a few players have).
  2. Private duties (at most 2 per day): wolves agree tonight's kill and
     today's vote with their partners; the seer backs its results up with
     up to two cleared villagers; a villager confirms receipt of a seer's
     private message.
  3. Responses: when we're accused, or someone claims seer.
  4. With ~30 s left: "Consolidating: vote PX." Then we end our turn.
"""

from __future__ import annotations

import logging
import random
import re
import time
from dataclasses import dataclass, field

from altruagent import TERMINATE_MESSAGING, WAIT, DecisionContext, GameState, LegalAction, SendMessage

from .llm import Claude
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

_SUSPICION_WORDS = re.compile(r"\b(wolf|wolves|sus\w*|suspicious|vote|lying|liar|scum|eliminate)\b", re.I)
_SEER_CLAIM = re.compile(r"\b(i\s*'?a?m\s+(the\s+)?seer|i\s+am\s+(the\s+)?seer|seer\s+here|as\s+(the\s+)?seer|i\s+checked|seer\s+claim)\b", re.I)
# Stricter: an explicit "I am the seer". Used where a match makes someone a certain wolf (we are the seer).
_EXPLICIT_SEER_CLAIM = re.compile(r"(\b(i\s*'?m|i\s+am)\s+(the\s+)?seer\b|\bseer\s+here\b|^\s*seer\s*[.:,])", re.I)
_WOLF_LEAKS = re.compile(
    r"\b(fellow wolf|my partner|we wolves|as a wolf|i'?m a wolf|i am a wolf|my (wolf|pack)|other wolves? (and|&) (i|me))\b", re.I
)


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

    @property
    def total(self) -> int:
        return self.public_sent + self.private_sent


class WerewolfAgent:
    def __init__(self, llm: Claude | None = None, rng: random.Random | None = None, clock=time.monotonic):
        self.t = Tracker()
        self.llm = llm if llm is not None else Claude()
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
        for m in self.t.private_to_me():
            if _SEER_CLAIM.search(m.content) and m.sender not in self.private_seer_claims:
                self.private_seer_claims[m.sender] = m.content
                if self.t.role == "seer" and _EXPLICIT_SEER_CLAIM.search(m.content):
                    self.known_wolves.add(m.sender)  # there is only one seer: us
        if self.t.role == "seer":  # anyone else publicly claiming seer is lying (SITUATIONS.md, Seer → Every day)
            for m in self.t.messages.values():
                if not m.private and m.sender != self.t.me and _EXPLICIT_SEER_CLAIM.search(m.content):
                    self.known_wolves.add(m.sender)
        plan = self.days.setdefault(self.t.day, DayPlan())
        if plan.plan_seq is None:  # when our own kill proposal went out (earliest proposal wins)
            for m in self.t.today_messages():
                if m.sender == self.t.me and m.private and m.content.startswith("Plan: kill"):
                    plan.plan_seq = m.seq
                    break
        return plan

    def _system(self) -> str:
        return system_prompt(self.t.role or "villager")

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
                notes.append(f"{seat_label(s)} privately claimed seer to you, so {seat_label(s)} is certainly a wolf.")
            else:
                notes.append(f"{seat_label(s)} privately sent you: \"{text}\" (unconfirmed until they die as seer).")
        if self.t.role == "seer":
            directive = self._seer_claim_directive()
            if directive:
                notes.append(directive)
        return "\n".join(notes)

    def _seer_claim_directive(self) -> str | None:
        t = self.t
        wolves_found = [s for s, r in t.seer_results.items() if r == "wolf" and s in t.alive] + [
            s for s in self.known_wolves if s in t.alive]
        living_clears = [s for s, r in t.seer_results.items() if r == "villager" and s in t.alive]
        if wolves_found and t.day >= 2:
            return f"PLAYBOOK: claim seer TODAY with every result in order (you have found {', '.join(map(seat_label, wolves_found))})."
        if wolves_found and t.day == 1:
            return "PLAYBOOK: do NOT claim today. Vote for the wolf you found, with a concrete public reason, and voice mild doubt about one other player."
        if t.day >= 3 and len(living_clears) >= 2:
            return "PLAYBOOK: no wolf found by day 3 with 2+ living clears: claim seer today with every result in order."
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
        text = " ".join((text or "").split())
        if not text:
            return None
        words = text.split(" ")
        if len(words) > WORD_LIMIT:
            text = " ".join(words[:WORD_LIMIT])
        text = text[:1000]
        if self.t.role == "wolf" and (_WOLF_LEAKS.search(text) or any(
                re.search(rf"\bP(layer)?\s*{a}\b[^.]*\bwolf\b[^.]*\b(ally|partner|team)\b", text, re.I) for a in self.t.allies)):
            log.warning("Blocked a message that could reveal our role.")
            return None
        return text

    def _time_left(self) -> float:
        return float(self.t.seconds_left) if self.t.seconds_left is not None else 120.0

    # ============================================================ discussion
    def choose_message(self, state: GameState, context: DecisionContext):
        plan = self._update(state)
        if plan.terminated or self.t.eliminated:
            return WAIT
        left = self._time_left()
        if plan.total >= MESSAGES_PER_DAY or left <= STOP_TALKING_AT:
            plan.terminated = True
            return TERMINATE_MESSAGING

        new_public = [m for m in self.t.today_messages(public_only=True) if m.seq > plan.seen_seq and m.sender != self.t.me]
        if self.t.today_messages():
            plan.seen_seq = max(plan.seen_seq, max(m.seq for m in self.t.today_messages()))

        # 4. Consolidate near the end.
        if left <= CONSOLIDATE_AT and not plan.consolidated:
            plan.consolidated = True
            target = self._vote_target(llm=False)
            if target is not None:
                return self._public(plan, f"Consolidating: vote {seat_label(target)}.")
        if plan.consolidated:
            plan.terminated = True
            return TERMINATE_MESSAGING

        public_room = MESSAGES_PER_DAY - plan.private_sent - plan.public_sent - 1  # keep one for consolidating

        # 1. Opener.
        if not plan.opener_done and public_room > 0:
            plan.opener_done = True
            others_spoke = len({m.sender for m in self.t.today_messages(public_only=True) if m.sender != self.t.me})
            msg = self._write("opener", others_spoke=others_spoke, plan=plan)
            if msg:
                return self._public(plan, msg)

        # 2. Private duties.
        dm = self._private_duty(plan)
        if dm is not None:
            return dm

        # 3. Responses.
        if public_room > 0 and left > CONSOLIDATE_AT + 5:
            me = self.t.me
            accused = [m for m in new_public if me in find_seats(m.content) and _SUSPICION_WORDS.search(m.content)]
            if accused and not plan.answered_accusation:
                plan.answered_accusation = True
                msg = self._write("accused", trigger=accused[-1].content)
                if msg:
                    return self._public(plan, msg)
            claims = [m for m in new_public if _SEER_CLAIM.search(m.content) and m.sender not in plan.answered_claims]
            if claims:
                plan.answered_claims.update(m.sender for m in claims)
                msg = self._write("seer_claim", trigger=claims[-1].content)
                if msg:
                    return self._public(plan, msg)
            spoke = {m.sender for m in self.t.today_messages(public_only=True) if m.sender != me}
            if plan.opener_done and not plan.opener_named and not plan.followup_done and len(spoke) >= 3:
                plan.followup_done = True
                msg = self._write("followup")
                if msg:
                    return self._public(plan, msg)
        return WAIT

    def _public(self, plan: DayPlan, text: str):
        clean = self._clean(text)
        if clean is None:
            return WAIT
        plan.public_sent += 1
        return SendMessage(clean)

    def _private(self, plan: DayPlan, seat: int, text: str):
        clean = self._clean(text)
        if clean is None:
            return None
        plan.private_sent += 1
        plan.dm_done.add(seat)
        return SendMessage(clean, recipients=[seat])

    def _private_duty(self, plan: DayPlan):
        t = self.t
        if plan.private_sent >= PRIVATE_PER_DAY or plan.total >= MESSAGES_PER_DAY - 1:
            return None
        if t.role == "wolf":
            partners = [a for a in t.living_allies() if a not in plan.dm_done]
            if not partners:
                return None
            if plan.kill_target is None:
                self._wolf_plan(plan)
            if plan.kill_target is None:
                return None
            backup = f" (backup {seat_label(plan.kill_backup)})" if plan.kill_backup is not None else ""
            vote = f" Vote {seat_label(plan.vote_target)} today." if plan.vote_target is not None else ""
            return self._private(plan, partners[0], f"Plan: kill {seat_label(plan.kill_target)} tonight{backup}.{vote}")
        if t.role == "seer":
            results = list(t.seer_results.items())
            if not results:
                return None
            clears = [s for s, r in results if r == "villager" and s in t.alive]
            for seat in clears[:2]:
                if self.backup_sent.get(seat, 0) < len(results) and seat not in plan.dm_done:
                    self.backup_sent[seat] = len(results)
                    body = ", ".join(
                        f"N{i + 1}: {seat_label(s)} {r}{' (you)' if s == seat else ''}" for i, (s, r) in enumerate(results))
                    return self._private(plan, seat, f"Seer here, keep secret unless I die or claim. {body}.")
            return None
        # Plain villager: acknowledge a seer's private message once.
        for sender in self.private_seer_claims:
            if sender not in self.confirmed_seers and sender in t.alive:
                self.confirmed_seers.add(sender)
                return self._private(plan, sender, "Got it, holding.")
        return None

    def _write(self, kind: str, *, others_spoke: int = 0, trigger: str = "", plan: DayPlan | None = None) -> str | None:
        t = self.t
        tasks = {
            "opener": (
                "Write your FIRST public message today. "
                + ("Nobody else has spoken yet: give no read; just invite everyone to share their lean."
                   if others_spoke == 0 and t.day == 1 else
                   "Give your hedged lean on one player with a concrete reason from the record or chat, then invite others to share theirs.")
            ),
            "followup": "Several players have spoken. Give your hedged lean on one player with a concrete reason.",
            "accused": f"You are being accused. Defend with your checkable record and redirect to your best suspect with a reason. The accusation: <chat>{trigger}</chat>",
            "seer_claim": f"Someone just made a seer claim. Respond as the playbook says for your role. The message: <chat>{trigger}</chat>",
        }
        prompt = self._context(
            f"TASK: {tasks[kind]}\nAt most 45 words. Refer to players as P0, P1, ... "
            "Set `names_suspect` true if your message names a suspect."
        )
        schema = {
            "type": "object",
            "properties": {
                "message": {"type": "string", "description": "the chat message to send"},
                "names_suspect": {"type": "boolean"},
            },
            "required": ["message", "names_suspect"],
        }
        timeout = min(CHAT_LLM_SECONDS, max(0.0, self._time_left() - CONSOLIDATE_AT - 3))
        answer = self.llm.ask(self._system(), prompt, schema, model=self.llm.chat_model, timeout=timeout, max_tokens=300)
        if answer and answer.get("message"):
            if kind == "opener" and plan is not None:
                plan.opener_named = bool(answer.get("names_suspect"))
            return answer["message"]
        return self._template(kind, others_spoke, plan)

    def _template(self, kind: str, others_spoke: int, plan: DayPlan | None) -> str | None:
        """Rules-only messages, used when the model is unavailable or too slow."""
        target = self._vote_target(llm=False)
        if kind == "opener":
            if others_spoke == 0 and self.t.day == 1:
                return "No info yet. What's everyone's lean? I'll name mine once a few of you have spoken."
            if target is None:
                return "What's everyone's lean? Let's agree on one name early so the vote doesn't split."
            if plan is not None:
                plan.opener_named = True
            return f"Weak read: {seat_label(target)}, based on the vote record so far. Open to better reads. What's everyone's lean?"
        if kind == "followup" and target is not None:
            return f"My lean is {seat_label(target)}. Let's not split the vote: back one name."
        if kind == "accused":
            return ("I'm not a wolf. Check my votes against the revealed roles. "
                    + (f"I'd rather we look at {seat_label(target)}." if target is not None else ""))
        return None

    # ================================================================ wolves
    def _wolf_plan(self, plan: DayPlan) -> None:
        """Tonight's kill and today's bloc vote. Back a partner's earlier proposal if there is one."""
        t = self.t
        targets = [s for s in t.others_alive() if s not in t.allies]
        if not targets:
            return
        for partner in t.living_allies():
            proposed = t.proposed_kill(partner)
            if proposed in targets:
                plan.kill_target = proposed
                break
        if plan.kill_target is None:
            answer = self.llm.ask(
                self._system(),
                self._context(
                    "TASK: You are a wolf. Choose tonight's kill (following the Night 2+ kill priority), a backup kill "
                    "in case today's vote removes the first, and today's vote target for all wolves (a non-wolf the "
                    f"table already suspects is best). Valid targets: {', '.join(map(seat_label, targets))}. "
                    "Answer with seat numbers."),
                {"type": "object", "properties": {
                    "kill": {"type": "integer"}, "backup": {"type": "integer"}, "vote": {"type": "integer"},
                    "why": {"type": "string"}}, "required": ["kill", "backup", "vote"]},
                timeout=min(CHAT_LLM_SECONDS, max(0.0, self._time_left() - CONSOLIDATE_AT - 3)),
            )
            if answer:
                if answer.get("kill") in targets:
                    plan.kill_target = answer["kill"]
                if answer.get("backup") in targets and answer.get("backup") != plan.kill_target:
                    plan.kill_backup = answer["backup"]
                if answer.get("vote") in targets:
                    plan.vote_target = answer["vote"]
        ranked = self._wolf_threats(targets)
        if plan.kill_target is None and ranked:
            plan.kill_target = ranked[0]
        if plan.kill_backup is None:
            plan.kill_backup = next((s for s in ranked if s != plan.kill_target), None)
        if plan.vote_target is None:
            plan.vote_target = self._wolf_vote_target(targets)

    def _wolf_threats(self, targets: list[int]) -> list[int]:
        """Rule-based kill ranking: claimed seer, then players whose suspicions land on wolves.
        Ties in the 'accurate villager' tier are broken at random (SITUATIONS.md, Wolf → kill priority)."""
        t = self.t
        wolves = set(t.allies) | ({t.me} if t.me is not None else set())
        threat = {s: 0.0 for s in targets}
        for m in t.messages.values():
            if m.private or m.sender not in threat:
                continue
            if _SEER_CLAIM.search(m.content):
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
    def _vote_target(self, llm: bool) -> int | None:
        """The vote ladder (SITUATIONS.md, Villager → choosing your vote), or the wolf vote."""
        t = self.t
        others = t.others_alive()
        if not others:
            return None
        if t.role == "wolf":
            return self._wolf_vote(others)

        known = [s for s, r in t.seer_results.items() if r == "wolf" and s in t.alive] + [
            s for s in self.known_wolves if s in t.alive]
        if known:
            return known[0]
        excluded = {s for s, r in t.seer_results.items() if r == "villager"}
        candidates = [s for s in others if s not in excluded] or others
        probs = t.wolf_probabilities()
        if llm:
            pick = self._llm_vote(candidates)
            if pick is not None:
                return pick
        tally = {s: n for s, n in t.tally().items() if s in candidates}
        if tally:
            ranked_by_prob = sorted(candidates, key=lambda s: probs.get(s, 0.0))
            bottom_third = set(ranked_by_prob[: len(ranked_by_prob) // 3])
            front = max(tally, key=lambda s: (tally[s], probs.get(s, 0.0)))
            if tally[front] >= 3 and front not in bottom_third:
                return front
        return max(candidates, key=lambda s: (probs.get(s, 0.0), tally.get(s, 0), -s))

    def _wolf_vote(self, others: list[int]) -> int | None:
        t = self.t
        targets = [s for s in others if s not in t.allies]
        tally = t.tally()
        # Vote out a doomed partner (SITUATIONS.md, Wolf → Day 2+).
        best_other = max((n for s, n in tally.items() if s in targets), default=0)
        for ally in t.living_allies():
            if tally.get(ally, 0) > best_other + len(t.living_allies()) + 1:
                return ally
        plan = self.days.get(t.day)
        for partner in t.living_allies():  # a partner's private 'vote PX' wins ties of opinion
            for m in reversed(t.private_to_me(t.day)):
                if m.sender == partner:
                    seats = [int(x) for x in re.findall(r"\bvote\b[^.]*?\bP(?:layer)?\s*(\d+)", m.content, re.I)]
                    seats = [x for x in seats if x in targets]
                    if seats:
                        return seats[-1]
        if plan and plan.vote_target in targets:
            return plan.vote_target
        return self._wolf_vote_target(targets)

    def _llm_vote(self, candidates: list[int]) -> int | None:
        answer = self.llm.ask(
            self._system(),
            self._context(
                "TASK: It is time to vote. Apply the playbook's vote ladder (known wolf → never a cleared player → "
                "a plausible frontrunner → your top suspect). Consider seer claims and counterclaims carefully. "
                f"Allowed targets: {', '.join(map(seat_label, candidates))}. Never abstain. Answer with a seat number."),
            {"type": "object", "properties": {"vote": {"type": "integer"}, "why": {"type": "string"}},
             "required": ["vote"]},
            timeout=DECISION_LLM_SECONDS,
        )
        if answer and answer.get("vote") in candidates:
            return answer["vote"]
        return None

    # ================================================================ actions
    def choose_action(self, state: GameState, context: DecisionContext):
        self._update(state)
        legal = self._legal_seats(state)
        phase = (self.t.engine_phase or "").lower()
        labels = " ".join(a.label or "" for a in state.legal_actions).lower()
        if not legal:
            return state.legal_actions[0]
        pick: int | None = None
        try:
            if phase == "night_wolf" or "kill" in labels:
                pick = self._night_kill(legal)
            elif phase == "night_seer" or "investigate" in labels:
                pick = self._night_check(legal)
            else:
                pick = self._vote_target(llm=True)
        except Exception:  # never let a bug cost us the turn
            log.exception("Decision failed; playing a fallback.")
        if pick not in legal:
            pick = self._fallback(legal)
        return legal[pick]

    def _fallback(self, legal: dict[int, LegalAction]) -> int:
        t = self.t
        if t.role == "wolf":
            ok = [s for s in legal if s not in t.allies] or list(legal)
            return self._wolf_threats(ok)[0] if ok else next(iter(legal))
        probs = t.wolf_probabilities()
        return max(legal, key=lambda s: (probs.get(s, 0.0), -s))

    def _night_kill(self, legal: dict[int, LegalAction]) -> int | None:
        t = self.t
        plan = self.days.get(t.day) or DayPlan()
        # A partner's proposal that came before ours wins, so all wolves name the same seat.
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
            if plan.plan_seq is None or proposals[0][0] < plan.plan_seq:
                if proposals[0][1] in legal:
                    return proposals[0][1]
        for s in (plan.kill_target, plan.kill_backup):
            if s in legal:
                return s
        ranked = self._wolf_threats([s for s in legal if s not in t.allies])
        return ranked[0] if ranked else None

    def _night_check(self, legal: dict[int, LegalAction]) -> int | None:
        t = self.t
        unchecked = [s for s in legal if s not in t.seer_results and s not in self.known_wolves]
        if not unchecked:
            return None
        if t.day <= 1 and not t.messages:
            return self.rng.choice(unchecked)
        answer = self.llm.ask(
            self._system(),
            self._context(
                "TASK: Night. Choose who to investigate, following the Seer's Night 2+ rules (e.g. the player who led a "
                "push against a villager you know is innocent; otherwise the most suspicious unchecked player not "
                f"about to be eliminated anyway). Unchecked choices: {', '.join(map(seat_label, unchecked))}."),
            {"type": "object", "properties": {"check": {"type": "integer"}, "why": {"type": "string"}},
             "required": ["check"]},
            timeout=DECISION_LLM_SECONDS,
        )
        if answer and answer.get("check") in unchecked:
            return answer["check"]
        probs = t.wolf_probabilities()
        return max(unchecked, key=lambda s: (probs.get(s, 0.0), -s))
