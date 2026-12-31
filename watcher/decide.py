"""Decides when to order a standby and when to take over. Pure logic: no network, no clock, no AWS.

The chain is the lease. Primary guard and watcher look at the same public fact, "when did a vote of this
vote account last land?":
  - the guard on the primary gives up the staked key after GUARD_DROP seconds without a landed vote
  - the watcher takes over only after TAKEOVER seconds without one, which is later
Every doubt (too few RPC servers, a cluster that stands still) resets the clock: no takeover on missing data.
"""
from dataclasses import dataclass, field

WATCHING, ORDERED, TAKEOVER, DECLINED = "watching", "ordered", "takeover", "declined"


@dataclass(frozen=True)
class Limits:
    order: float = 5.0          # s without a landed vote: order a standby
    guard_drop: float = 30.0    # s: the primary's guard gives up the key (enforced there)
    takeover: float = 35.0      # s: the standby may get the key
    margin: float = 4.5         # takeover must be at least this much later than guard_drop
    quorum: int = 2             # RPC servers that must be live and agree
    fresh: float = 3.0          # a server counts only if its slot moved within this many seconds
    min_slots_behind: int = 25  # the last vote must also be this far behind the cluster

    def __post_init__(self):
        if self.quorum < 2:
            raise ValueError("quorum must be at least 2")
        if not 0 < self.order <= self.takeover:
            raise ValueError("order must be between 0 and takeover")
        if self.takeover < self.guard_drop + self.margin:
            raise ValueError("takeover must be at least guard_drop + margin")


@dataclass
class _Source:
    tip: int = -1
    tip_at: float = float("-inf")
    vote: int = -1


@dataclass
class Decider:
    limits: Limits = field(default_factory=Limits)
    state: str = WATCHING
    _src: dict = field(default_factory=dict)
    _vote: int = -1
    _since: float = None        # start of the current silence; None = no trustworthy view
    restarted: tuple = None     # (seconds of silence thrown away, servers that were not live): for the log only

    def sample(self, name, now, tip, last_vote):
        """One answer of one RPC server. Do not call this for failed requests."""
        s = self._src.setdefault(name, _Source())
        if tip > s.tip:
            s.tip, s.tip_at = tip, now
        s.vote = max(s.vote, last_vote)

    def silence(self, now):
        """Seconds without a landed vote, or None if that cannot be said."""
        return None if self._since is None else now - self._since

    def decline(self):
        """The caller did not act on 'takeover' (alert-only, paused, server lost): wait for votes to return."""
        self.state = DECLINED

    def step(self, now, ready=True):
        """Returns the action to take now: None, 'order', 'cancel' or 'takeover' (once, then latched).
        ready: a server has caught up. Until then votes that return still cancel everything."""
        live = [s for s in self._src.values() if now - s.tip_at <= self.limits.fresh]
        # a vote seen by any server is proof of life, also by one that is no longer live
        vote = max((s.vote for s in self._src.values()), default=-1)
        voted, first = vote > self._vote, self._vote < 0
        self._vote = max(self._vote, vote)
        if voted:
            self._since = now
            if self.state in (ORDERED, DECLINED) and not first:     # the first value seen may be old: no proof of life
                self.state = WATCHING
                return "cancel"
            return None
        if len(live) < self.limits.quorum:
            if self._since is not None:
                self.restarted = now - self._since, [n for n, s in self._src.items() if now - s.tip_at > self.limits.fresh]
            self._since = None              # blind: the silence has to be observed again from zero
            return None
        if self._since is None:
            self._since = now
            return None
        behind = [s for s in live if s.tip - self._vote >= self.limits.min_slots_behind]
        quiet = now - self._since
        if self.state == WATCHING and quiet >= self.limits.order:
            self.state = ORDERED
            return "order"
        if self.state == ORDERED and ready and quiet >= self.limits.takeover and len(behind) >= self.limits.quorum:
            self.state = TAKEOVER
            return "takeover"
        return None
