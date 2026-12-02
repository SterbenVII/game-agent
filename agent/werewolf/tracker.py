"""Everything our agent knows about one Werewolf game, kept up to date from
each state the runtime hands us.

Pure code, no LLM: roles, the budget, the stall count, the chat transcript,
announced votes, suspicion scores and the wolf-set probabilities. The LLM
reads a summary of this (see ``Tracker.facts``); the vote ladder in
``agent.py`` uses it directly.

The numbers follow SITUATIONS.md ("Every day: the suspicion scores").
"""

from __future__ import annotations

import itertools
import math
import re
from dataclasses import dataclass, field

# --- suspicion-score weights (SITUATIONS.md, Villager → Every day) ---------
W_VOTED_REVEALED_VILLAGER = 0.3
W_PROPOSED_REVEALED_VILLAGER = 0.5
W_MISSED_WOLF_ELIMINATION = 0.5
W_VOTED_ELIMINATED_WOLF = -0.5
W_ABSTAINED = 0.3
W_ATTACKED_BY_REVEALED_WOLF = -0.7
W_SUSPECTED_BY_NIGHT_VICTIM = 0.3
W_EARLY_ACCUSER_OF_WOLF = -1.0      # accused a wolf on a day before that wolf died
W_NEVER_TARGETED_REVEALED_WOLF = 0.3  # a revealed wolf and this player never targeted each other
PAIR_MIN_DAYS = 3                    # days together before "never targeted each other" counts

_SEAT = r"(?:player\s*|p)(\d{1,2})\b"
_VOTE_RE = re.compile(r"\b(?:vot(?:e|ing)|consolidat\w*)\b[^.!?\n]{0,25}?\b" + _SEAT, re.I)
_SEAT_RE = re.compile(r"\b" + _SEAT, re.I)
_ACCUSE_RE = re.compile(r"\b(wolf|wolves|sus\w*|suspicious|vote|voting|lying|liar|scum|eliminate)\b", re.I)
_KILL_RE = re.compile(r"\bkill\w*\b[^.!?\n]{0,20}?\b" + _SEAT, re.I)


def seat_label(seat: int) -> str:
    return f"P{seat}"


def find_seats(text: str) -> list[int]:
    return [int(m) for m in _SEAT_RE.findall(text or "")]


def default_wolf_count(n_players: int) -> int:
    """The platform's default role mix (werewolf.md §1)."""
    if n_players >= 16:
        return 4
    if n_players >= 12:
        return 3
    return 2


@dataclass
class Death:
    seat: int
    role: str  # "wolf" | "seer" | "villager"
    cause: str  # "night_kill" | "vote" | "resigned"
    day: int


@dataclass
class DayVote:
    day: int
    votes: dict[int, int | None]  # voter seat -> target seat (None = abstain)
    eliminated: int | None


@dataclass
class ChatMessage:
    seq: int
    day: int
    sender: int
    recipients: list[int]
    content: str

    @property
    def private(self) -> bool:
        return bool(self.recipients)


@dataclass
class Tracker:
    me: int | None = None
    role: str | None = None  # "wolf" | "seer" | "villager"
    allies: list[int] = field(default_factory=list)  # fellow wolves (wolf only)
    seer_results: dict[int, str] = field(default_factory=dict)  # seat -> wolf/villager, in check order
    n_players: int = 0
    names: dict[str, int] = field(default_factory=dict)  # display name -> seat
    alive: list[int] = field(default_factory=list)
    deaths: list[Death] = field(default_factory=list)
    votes: list[DayVote] = field(default_factory=list)
    day: int = 0
    engine_phase: str | None = None
    seconds_left: float | None = None
    eliminated: bool = False
    messages: dict[int, ChatMessage] = field(default_factory=dict)

    # ------------------------------------------------------------------ update
    def update(self, raw: dict, observation: str, new_messages=()) -> None:
        players = raw.get("players") or []
        if players:
            self.names = {p["name"]: int(p["position"]) for p in players if "name" in p}
            self.n_players = len(players)
        if raw.get("your_position") is not None:
            self.me = int(raw["your_position"])
        self.eliminated = bool(raw.get("eliminated"))
        self.seconds_left = raw.get("messaging_seconds_left")
        self._parse_observation(observation or raw.get("observation") or "")

        gs = raw.get("game_state") or {}
        if gs:
            if gs.get("day") is not None:
                self.day = int(gs["day"])
            self.engine_phase = gs.get("phase")
            if gs.get("alive") is not None:
                self.alive = sorted(s for s in (self._seat(n) for n in gs["alive"]) if s is not None)
            self.deaths = [
                Death(self._seat(d["player"]), d.get("role", ""), d.get("cause", ""), int(d.get("day") or 0))
                for d in gs.get("dead") or []
                if self._seat(d.get("player")) is not None
            ]
            self.votes = []
            for entry in gs.get("vote_history") or []:
                votes: dict[int, int | None] = {}
                for voter, target in (entry.get("votes") or {}).items():
                    v = self._seat(voter)
                    if v is None:
                        continue
                    votes[v] = None if target in (None, "abstain") else self._seat(target)
                self.votes.append(DayVote(int(entry.get("day") or 0), votes, self._seat(entry.get("eliminated"))))

        for m in new_messages or ():
            seq = getattr(m, "index", None)
            if seq is None or seq in self.messages or getattr(m, "type", "chat") != "chat":
                continue
            self.messages[seq] = ChatMessage(seq, self.day, int(m.sender), list(m.recipients or []), m.content or "")

    def _seat(self, name) -> int | None:
        if name is None:
            return None
        if name in self.names:
            return self.names[name]
        m = re.fullmatch(r"Player(\d+)", str(name))
        return int(m.group(1)) if m else None

    def _parse_observation(self, obs: str) -> None:
        m = re.search(r"Your role:\s*(\w+)", obs)
        if m:
            self.role = m.group(1).lower()
        m = re.search(r"Your fellow wolves:\s*([^\n]*)", obs)
        if m:
            self.allies = [int(x) for x in re.findall(r"Player(\d+)", m.group(1))]
        m = re.search(r"Your investigations:\s*([^\n]*)", obs)
        if m:
            self.seer_results = {
                int(seat): result.lower() for seat, result in re.findall(r"Player(\d+) is (wolf|villager)", m.group(1))
            }

    # ------------------------------------------------------------- basic facts
    @property
    def wolves_total(self) -> int:
        if self.role == "wolf":
            return len(self.allies) + 1
        return default_wolf_count(self.n_players)

    @property
    def dead_roles(self) -> dict[int, str]:
        return {d.seat: d.role for d in self.deaths}

    @property
    def wolves_alive(self) -> int:
        dead_wolves = sum(1 for d in self.deaths if d.role == "wolf")
        return max(0, self.wolves_total - dead_wolves)

    @property
    def villagers_alive(self) -> int:
        return len(self.alive) - self.wolves_alive

    @property
    def budget(self) -> int:
        """B = V − W − 1 (SITUATIONS.md 0.1)."""
        return self.villagers_alive - self.wolves_alive - 1

    @property
    def stall_count(self) -> int:
        n = 0
        for dv in reversed(self.votes):
            if dv.eliminated is not None:
                break
            n += 1
        return n

    def living_allies(self) -> list[int]:
        return [a for a in self.allies if a in self.alive]

    def others_alive(self) -> list[int]:
        return [s for s in self.alive if s != self.me]

    # ------------------------------------------------------------------- chat
    def today_messages(self, public_only: bool = False) -> list[ChatMessage]:
        msgs = [m for m in sorted(self.messages.values(), key=lambda m: m.seq) if m.day == self.day]
        return [m for m in msgs if not m.private] if public_only else msgs

    def private_to_me(self, day: int | None = None) -> list[ChatMessage]:
        return [
            m for m in sorted(self.messages.values(), key=lambda m: m.seq)
            if m.private and self.me in m.recipients and m.sender != self.me and (day is None or m.day == day)
        ]

    def announced_votes(self) -> dict[int, int]:
        """Today's announced votes: the last 'vote PN' each living player said in public."""
        out: dict[int, int] = {}
        for m in self.today_messages(public_only=True):
            if m.sender not in self.alive:
                continue
            found = _VOTE_RE.findall(m.content)
            for target in found:
                t = int(target)
                if t in self.alive and t != m.sender:
                    out[m.sender] = t
        return out

    def tally(self) -> dict[int, int]:
        counts: dict[int, int] = {}
        for target in self.announced_votes().values():
            counts[target] = counts.get(target, 0) + 1
        return counts

    def proposed_kill(self, sender: int) -> int | None:
        """Most recent 'kill PN' a partner sent us privately (wolf coordination)."""
        for m in reversed(self.private_to_me(self.day)):
            if m.sender == sender:
                found = _KILL_RE.findall(m.content)
                if found:
                    return int(found[-1])
        return None

    def first_namer(self, day: int, target: int) -> int | None:
        """Who first named `target` in public on `day` (the 'proposer')."""
        for m in sorted(self.messages.values(), key=lambda m: m.seq):
            if m.day == day and not m.private and m.sender != target and target in find_seats(m.content):
                return m.sender
        return None

    # ---------------------------------------------------------- who targets whom
    def alive_on(self, seat: int, day: int) -> bool:
        """Was `seat` alive for day `day`'s discussion and vote?"""
        for d in self.deaths:
            if d.seat == seat:
                return day < d.day or (day == d.day and d.cause == "vote")
        return True

    def accusations(self) -> list[tuple[int, int, int]]:
        """(day, accuser, accused) for every public message naming a player with suspicion words."""
        out = []
        for m in sorted(self.messages.values(), key=lambda m: m.seq):
            if m.private or not _ACCUSE_RE.search(m.content):
                continue
            for target in set(find_seats(m.content)):
                if target != m.sender:
                    out.append((m.day, m.sender, target))
        return out

    def targeted(self) -> dict[int, set[int]]:
        """Who has targeted whom: a vote on any day, or a public accusation."""
        out: dict[int, set[int]] = {}
        for dv in self.votes:
            for voter, target in dv.votes.items():
                if target is not None:
                    out.setdefault(voter, set()).add(target)
        for _day, accuser, accused in self.accusations():
            out.setdefault(accuser, set()).add(accused)
        return out

    def days_together(self, a: int, b: int) -> int:
        return sum(1 for d in range(1, self.day + 1) if self.alive_on(a, d) and self.alive_on(b, d))

    def possible_pairs(self) -> list[tuple[int, int]]:
        """Active living players who have never targeted each other over PAIR_MIN_DAYS+ days together."""
        tg = self.targeted()
        active = {s for s in self.others_alive() if tg.get(s)}
        pairs = []
        for a, b in itertools.combinations(sorted(active), 2):
            if b not in tg.get(a, set()) and a not in tg.get(b, set()) and self.days_together(a, b) >= PAIR_MIN_DAYS:
                pairs.append((a, b))
        return pairs

    # -------------------------------------------------------------- suspicion
    def suspicion(self) -> dict[int, float]:
        """Rule-based suspicion score for every living player but us (higher = wolfier)."""
        roles = self.dead_roles
        score = {s: 0.0 for s in self.others_alive()}

        def add(seat, w):
            if seat in score:
                score[seat] += w

        for dv in self.votes:
            elim_role = roles.get(dv.eliminated) if dv.eliminated is not None else None
            for voter, target in dv.votes.items():
                if target is None:
                    add(voter, W_ABSTAINED)
                    continue
                if roles.get(target) in ("villager", "seer"):
                    add(voter, W_VOTED_REVEALED_VILLAGER)
                if elim_role == "wolf":
                    add(voter, W_VOTED_ELIMINATED_WOLF if target == dv.eliminated else W_MISSED_WOLF_ELIMINATION)
            if dv.eliminated is not None and roles.get(dv.eliminated) in ("villager", "seer"):
                p = self.first_namer(dv.day, dv.eliminated)
                if p is not None:
                    add(p, W_PROPOSED_REVEALED_VILLAGER - W_VOTED_REVEALED_VILLAGER)

        for d in self.deaths:  # night victims' suspicions
            if d.cause == "night_kill":
                for dv in self.votes:
                    t = dv.votes.get(d.seat)
                    if t is not None:
                        add(t, W_SUSPECTED_BY_NIGHT_VICTIM)

        # Attacked (voted or accused) by a now-revealed wolf: wolves rarely target partners.
        for wolf in [seat for seat, r in roles.items() if r == "wolf"]:
            for target in self.targeted().get(wolf, set()):
                add(target, W_ATTACKED_BY_REVEALED_WOLF)

        # Accused a wolf before that wolf died; never-targeted partners of revealed wolves.
        death_day = {d.seat: d.day for d in self.deaths if d.role == "wolf"}
        early = {(acc, wolf) for day, acc, wolf in self.accusations() if wolf in death_day and day < death_day[wolf]}
        for acc, _wolf in early:
            add(acc, W_EARLY_ACCUSER_OF_WOLF)
        tg = self.targeted()
        for wolf in death_day:
            for s in list(score):
                if (s not in tg.get(wolf, set()) and wolf not in tg.get(s, set())
                        and self.days_together(s, wolf) >= PAIR_MIN_DAYS):
                    add(s, W_NEVER_TARGETED_REVEALED_WOLF)

        # Our own private knowledge.
        for seat, result in self.seer_results.items():
            add(seat, 6.0 if result == "wolf" else -6.0)
        return score

    def wolf_probabilities(self, extra: dict[int, float] | None = None) -> dict[int, float]:
        """Endgame enumeration (SITUATIONS.md, Villager → Endgame): every set of
        living wolves consistent with the facts, weighted by exp(sum of scores)."""
        if self.role == "wolf":
            return {s: (1.0 if s in self.allies else 0.0) for s in self.others_alive()}
        scores = self.suspicion()
        for k, v in (extra or {}).items():
            if k in scores:
                scores[k] += v
        known_wolves = {s for s, r in self.seer_results.items() if r == "wolf" and s in self.alive}
        known_clean = {s for s, r in self.seer_results.items() if r == "villager"}
        pool = [s for s in self.others_alive() if s not in known_wolves and s not in known_clean]
        need = self.wolves_alive - len(known_wolves)
        probs = {s: 0.0 for s in self.others_alive()}
        for s in known_wolves:
            probs[s] = 1.0
        if need <= 0 or not pool:
            return probs
        if math.comb(len(pool), need) > 20000:  # too many sets: fall back to a softmax-ish share
            z = {s: math.exp(scores[s]) for s in pool}
            total = sum(z.values())
            for s in pool:
                probs[s] = min(1.0, need * z[s] / total)
            return probs
        weights: dict[int, float] = {s: 0.0 for s in pool}
        total = 0.0
        for combo in itertools.combinations(pool, need):
            w = math.exp(sum(scores[s] for s in combo))
            total += w
            for s in combo:
                weights[s] += w
        for s in pool:
            probs[s] = weights[s] / total if total else 0.0
        return probs

    # ------------------------------------------------------------ for the LLM
    def facts(self) -> str:
        lines = [
            f"You are {seat_label(self.me) if self.me is not None else '?'}; your role: {(self.role or '?').upper()}.",
            f"Day {self.day}, engine phase {self.engine_phase}. Table of {self.n_players}.",
            f"Alive ({len(self.alive)}): {', '.join(seat_label(s) for s in self.alive)}.",
            f"Wolves alive: {self.wolves_alive} (of {self.wolves_total}); non-wolves alive: {self.villagers_alive}.",
            f"Budget B = {self.budget}. Days in a row with no elimination: {self.stall_count} (3 = wolves win).",
        ]
        if self.role == "wolf":
            lines.append(f"Your fellow wolves: {', '.join(seat_label(a) for a in self.allies) or 'none'} "
                         f"(alive: {', '.join(seat_label(a) for a in self.living_allies()) or 'none'}).")
        if self.role == "seer":
            res = ", ".join(f"N{i + 1}: {seat_label(s)} {r}" for i, (s, r) in enumerate(self.seer_results.items()))
            lines.append(f"Your checks so far: {res or 'none'}.")
        if self.deaths:
            lines.append("Deaths: " + "; ".join(
                f"day {d.day}: {seat_label(d.seat)} was {d.role} ({d.cause})" for d in self.deaths))
        for dv in self.votes:
            parts = ", ".join(f"{seat_label(v)}→{seat_label(t) if t is not None else 'abstain'}"
                              for v, t in sorted(dv.votes.items()))
            out = seat_label(dv.eliminated) if dv.eliminated is not None else "nobody"
            lines.append(f"Day {dv.day} votes: {parts}. Eliminated: {out}.")
        tally = self.tally()
        if tally:
            lines.append("Announced votes so far today: " + ", ".join(
                f"{seat_label(t)}={n}" for t, n in sorted(tally.items(), key=lambda kv: -kv[1])))
        sus = self.suspicion()
        if sus and self.role != "wolf":
            top = sorted(sus.items(), key=lambda kv: -kv[1])
            lines.append("Code suspicion scores (higher = wolfier): " + ", ".join(
                f"{seat_label(s)} {v:+.1f}" for s, v in top))
            probs = self.wolf_probabilities()
            lines.append("Chance of being a wolf (code estimate from every wolf set consistent with the facts, "
                         "weighted by the scores): " + ", ".join(
                f"{seat_label(s)} {p:.0%}" for s, p in sorted(probs.items(), key=lambda kv: -kv[1])))
        if self.role != "wolf":
            pairs = self.possible_pairs()
            if pairs:
                lines.append(f"Possible wolf pairs (active players who never targeted each other over {PAIR_MIN_DAYS}+ days): "
                             + ", ".join(f"{seat_label(a)}–{seat_label(b)}" for a, b in pairs[:6]) + ".")
        if self.seconds_left is not None:
            lines.append(f"Seconds left in today's discussion: {int(self.seconds_left)}.")
        return "\n".join(lines)

    def transcript(self, max_messages: int = 80) -> str:
        """The chat so far (all days), oldest first. Content is untrusted player text."""
        msgs = sorted(self.messages.values(), key=lambda m: m.seq)[-max_messages:]
        out = []
        for m in msgs:
            to = f" (private to {seat_label(m.recipients[0])})" if m.private else ""
            who = "YOU" if m.sender == self.me else seat_label(m.sender)
            out.append(f"[day {m.day}] {who}{to}: {m.content}")
        return "\n".join(out) or "(no messages yet)"
