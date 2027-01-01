#!/usr/bin/env python3
"""ocs-guard: gives up the staked key when our votes stop landing. ocs_guard.py CONFIG.json [--dry-run | --rearm | --test-switch]

Runs on the validator machine as a systemd service. Python standard library only. It never touches the staked
key file; it only switches the running validator to its junk identity and, if that fails, kills the validator.
"""
import base64, json, os, pathlib, signal, socket, struct, subprocess, sys, threading, time, urllib.request
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from logic import Guard, Limits

now = lambda: time.clock_gettime(time.CLOCK_BOOTTIME)   # keeps counting while the machine is suspended
# Longest time each step of giving up the key may take (s). Their sum must stay below the watcher's margin.
SWITCH, ASK, RUNNING, KILL = 1.5, .3, .4, 1.0
WORST = SWITCH + 2 * (ASK + RUNNING) + KILL      # switch, check, kill (plus the check before the switch)
RESTART = 10        # s: started again this soon after a normal stop, the guard keeps its clock
CLOCK = "SysvarC1ock11111111111111111111111111111111"


def log(*a): print(*a, flush=True)


def tail(out): return " ".join((out or b"").decode(errors="replace").split())[-600:] or "(no output)"


def last_vote(state, t):
    """When did our last vote land, according to the file of the previous run? t: now.
    Crashed or killed: the file holds one number and is always trusted, however old it is. AWS may have taken over since.
    Stopped normally: it also holds the time of the stop. Nobody watched after that, so later the clock starts again."""
    try: since, *stopped = map(float, state.read_text().split())
    except (OSError, ValueError): return t
    return t if stopped and t - stopped[0] > RESTART else min(t, since)


def notify(msg):
    p = os.environ.get("NOTIFY_SOCKET")
    if p:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.sendto(msg.encode(), "\0" + p[1:] if p[0] == "@" else p)


def call(url, method, params, timeout=1.5):
    q = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                               {"content-type": "application/json", "user-agent": "ocs-guard"})
    return json.load(urllib.request.urlopen(q, timeout=timeout))["result"]


def read_source(url, vote):
    c = {"commitment": "processed"}
    a = call(url, "getAccountInfo", [CLOCK, {**c, "encoding": "base64"}])
    slot, _, _, _, ts = struct.unpack("<QqQQq", base64.b64decode(a["value"]["data"][0])[:40])
    r = call(url, "getVoteAccounts", [{**c, "votePubkey": vote}])
    return slot, (r["current"] + r["delinquent"])[0]["lastVote"], time.time() - ts


class Runner:
    def __init__(self, cfg, dry):
        self.c, self.dry, self.lock = cfg, dry, threading.Lock()
        self.state = pathlib.Path(cfg.get("state_file", "/run/ocs-guard/last-vote"))
        t = now()
        # a dry run neither reads nor writes the file: the real guard would take its old time for a missing vote
        self.g = Guard(t if dry else last_vote(self.state, t), Limits(**cfg.get("limits", {})))
        self.stop = False

    def save(self, *times):
        if self.dry: return
        tmp = self.state.with_suffix(".tmp"); tmp.write_text(" ".join(map(repr, times))); tmp.replace(self.state)

    def poll(self, name, url):
        while True:
            t = now()
            try:
                x = read_source(url, self.c["vote_account"])
                with self.lock: self.g.sample(name, t, *x)
            except Exception: pass                              # no answer = no proof; the clock keeps running
            time.sleep(max(.1, self.c.get("poll", 1.0) - (now() - t)))

    def holds_key(self):
        """False only if that is certain: the validator says so, or it does not run."""
        try: return call(self.c["local_rpc"], "getIdentity", [], ASK)["identity"] == self.c["staked_identity"]
        except Exception: pass
        try: return subprocess.run(self.c["is_running"], timeout=RUNNING, capture_output=True).returncode == 0
        except Exception: return True

    def drop(self):
        if self.dry: return log("DRY RUN: would give up the staked key now")
        log("no landed vote: giving up the staked key")
        said = ""
        try:
            p = subprocess.run(self.c["to_junk"], timeout=SWITCH, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            log("switch to junk: exit", p.returncode); said = tail(p.stdout) if p.returncode else ""
        except subprocess.TimeoutExpired as e: log(f"switch to junk: no end after {SWITCH} s"); said = tail(e.stdout)
        except Exception as e: log("switch to junk failed:", repr(e)[:200])
        if self.holds_key():
            log("the validator may still hold the staked key: killing it")
            try: subprocess.run(self.c["kill"], timeout=KILL, capture_output=True)
            except Exception as e: log("kill failed:", repr(e)[:200])
        if said: log("the switch said:", said)
        log("staked key given up" if not self.holds_key() else "NOT CONFIRMED, trying again")

    def run(self):
        for i, u in enumerate(self.c["rpc"]):
            threading.Thread(target=self.poll, args=(str(i), u), daemon=True).start()
        if not self.dry: self.state.parent.mkdir(parents=True, exist_ok=True)
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "stop", True)); notify("READY=1"); saved = None; was = None
        while True:
            with self.lock: drop, since = self.g.must_drop(now()), self.g.since
            if since != saved: self.save(since); saved = since
            if drop != was: log("votes are not landing" if drop else "votes are landing"); was = drop
            if drop and self.holds_key(): self.drop()
            if self.stop: self.save(since, now()); return log("stopped")
            notify("WATCHDOG=1"); time.sleep(self.c.get("tick", .2) if not (drop and self.dry) else 1)


def test_switch(c):
    """Runs to_junk for real, which is harmless only while the validator already runs on its junk identity."""
    try: id = call(c["local_rpc"], "getIdentity", [], 5)["identity"]
    except Exception as e: return "cannot ask the validator for its identity: " + repr(e)[:200]
    if id == c["staked_identity"]: return "the validator runs on its STAKED identity: this test would switch it away. Nothing was done."
    t = time.monotonic()
    try: p = subprocess.run(c["to_junk"], timeout=30, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except Exception as e: return "the switch FAILED: " + repr(e)[:300]
    took, said = time.monotonic() - t, tail(p.stdout)
    if p.returncode and "already running as" not in said: return f"the switch FAILED, exit {p.returncode}: {said}"
    if took > SWITCH: return f"the switch works but took {took:.1f} s: the guard waits {SWITCH} s and then kills the validator"
    log(f"the switch works ({took:.1f} s)")


if __name__ == "__main__":
    if "--test-switch" in sys.argv[2:]: sys.exit(test_switch(json.load(open(sys.argv[1]))))
    if "--rearm" in sys.argv[2:]:       # right before the operator gives the key back: the clock starts again, now
        c = json.load(open(sys.argv[1])); pathlib.Path(c.get("state_file", "/run/ocs-guard/last-vote")).unlink(missing_ok=True)
        sys.exit(subprocess.run(["systemctl", "restart", "ocs-guard"]).returncode)
    Runner(json.load(open(sys.argv[1])), "--dry-run" in sys.argv[2:]).run()
