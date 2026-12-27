"""When must the primary give up the staked key? Pure logic: no network, no clock.

Rule: no vote of ours landed for `drop` seconds, or no way to tell -> give up the key. The only exception is a
halted cluster: at least `quorum` servers answer and none of them moves. The watcher refuses to act then, too.
"""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Limits:
    drop: float = 30.0      # s without a landed vote; never raise it above guard_drop in watcher/decide.py
    fresh: float = 3.0      # s: how recent an answer / a slot change must be to count
    max_lag: float = 4.0    # s: a server whose newest block is older than this proves nothing (it replays the past)
    quorum: int = 2         # servers that must agree that the cluster has halted


@dataclass
class _Source:
    tip: int = -1
    tip_at: float = float("-inf")
    seen_at: float = float("-inf")


@dataclass
class Guard:
    since: float                                # last landed vote; at start: now, or what the state file says
    limits: Limits = field(default_factory=Limits)
    vote: int = -1
    _src: dict = field(default_factory=dict)

    def sample(self, name, asked_at, tip, last_vote, lag):
        """One answer. asked_at: when the request was SENT, so a slow answer never looks newer than it is."""
        s = self._src.setdefault(name, _Source())
        s.seen_at = max(s.seen_at, asked_at)
        if tip > s.tip:
            s.tip, s.tip_at = tip, asked_at
        if last_vote > self.vote:
            first, self.vote = self.vote < 0, last_vote
            # the first value ever seen may be old: it is only a starting point, not proof of life
            if not first and lag <= self.limits.max_lag:
                self.since = max(self.since, asked_at)

    def halted(self, now):
        f = self.limits.fresh
        up = [s for s in self._src.values() if now - s.seen_at <= f]
        return len(up) >= self.limits.quorum and all(now - s.tip_at > f for s in up)

    def must_drop(self, now):
        if self.halted(now):
            self.since = max(self.since, now - self.limits.fresh)
        return now - self.since >= self.limits.drop
