import pathlib, sys, unittest
sys.path[:0] = [str(pathlib.Path(__file__).parents[1] / x) for x in ("watcher", "image/boot")]
from ocs_watcher import Watcher
from decide import TAKEOVER


class Fake:
    """The table and EC2 in memory."""
    def __init__(self, **items): self.items, self.runs, self.killed, self.refuse, self.mails = items, [], [], False, []
    def get(self, id): x = self.items.get(id); return dict(x) if x else None
    def put(self, i): self.items[i["id"]] = dict(i)
    def delete(self, id): self.items.pop(id, None)
    def count_order(self, day, limit):
        n = self.items.setdefault("day#" + day, {"n": 0})
        if n["n"] >= limit: return False        # like the real table: a refused order is not counted
        n["n"] += 1; return True
    def uncount_order(self, day): self.items["day#" + day]["n"] -= 1
    def image(self): return "ami-1"
    def claim(self, item, now):
        c = self.items.get("control", {})
        if "claim" in self.items or c.get("mode") != "auto" or c.get("paused_until", 0) >= now: return False
        self.put(item); return True
    def run(self, image, type, subnet, token):
        if self.refuse: raise RuntimeError("InsufficientInstanceCapacity")
        self.runs.append((type, subnet)); return f"i-{len(self.runs)}"
    def terminate(self, id): self.killed.append(id)
    def gone(self, id): return id in self.killed
    def mail(self, *a): self.mails.append(a[0])


class World:
    def __init__(self, mode="auto", ready_after=30, **items):
        self.t, self.tip, self.vote, self.ready_after = 0.0, 1000, 1000, ready_after
        self.aws = Fake(control={"id": "control", "mode": mode}, watcher={"id": "watcher", "last_vote_at": 1_000_000, "last_vote": 1}, **items); self.start()
    def start(self): self.w = Watcher({"name": "my-validator", "vote": "V", "types": ["a", "b"], "subnets": ["x", "y"], "maxOrdersPerDay": 3}, self.aws, lambda: self.t, lambda: 1_000_000 + self.t)
    def said(self, text): return sum(text in x.get("text", "") for x in self.aws.items.values())
    def go(self, seconds, votes=True, halt=False, blind=()):
        for _ in range(int(seconds)):
            self.t += 1
            if not halt: self.tip += 4
            if votes: self.vote = self.tip
            s = self.aws.items.get("server")
            if s and self.w.wall() - float(s["ordered_at"]) >= self.ready_after:
                s.setdefault("ready_at", str(self.w.wall())); s.update(state="ready", seen_at=str(self.w.wall()))
            d = self.aws.items.get("drill")
            if d and d["state"] == "claimed": d.update(state="done", done_at=str(self.w.wall()))
            for i in set(range(3)) - set(blind): self.w.d.sample(str(i), self.t, self.tip, self.vote)
            self.w.refresh(); self.w.step()
        return self
    @property
    def claim(self): return self.aws.items.get("claim")


class T(unittest.TestCase):
    def test_healthy_orders_nothing(self): self.assertEqual(World().go(500).aws.runs, [])
    def test_crash(self):
        w = World().go(20).go(30, False); self.assertEqual(len(w.aws.runs), 1); self.assertIsNone(w.claim)      # ordered, not ready
        w.go(10, False); self.assertEqual(w.claim["instance_id"], "i-1"); self.assertEqual(w.aws.killed, []); self.assertGreaterEqual(w.claim["floor"], w.vote)
    def test_votes_return_before_ready(self):
        w = World().go(20).go(25, False).go(60); self.assertIsNone(w.claim); self.assertEqual(w.aws.killed, ["i-1"]); self.assertNotIn("server", w.aws.items)
    def test_never_before_35_seconds(self):
        w = World(ready_after=0).go(20).go(34, False); self.assertIsNone(w.claim); w.go(4, False); self.assertIsNotNone(w.claim)
    def test_alert_does_nothing_but_tell(self):
        w = World("alert").go(20).go(100, False); self.assertEqual((w.aws.runs, w.claim), ([], None)); self.assertTrue(any("not voting" in x.get("text", "") for x in w.aws.items.values()))
    def test_drill_mode_never_claims(self): w = World("drill").go(20).go(200, False); self.assertIsNone(w.claim); self.assertEqual(w.aws.killed, ["i-1"])
    def test_paused(self):
        w = World(); w.aws.items["control"]["paused_until"] = 1_000_500; w.go(20).go(200, False); self.assertEqual((w.aws.runs, w.claim), ([], None))
    def test_still_down_when_the_pause_ends(self):
        w = World(); w.aws.items["control"]["paused_until"] = 1_000_100; w.go(20).go(70, False); self.assertEqual(w.aws.runs, []); w.go(60, False); self.assertIsNotNone(w.claim)
    def test_auto_switched_on_during_an_outage(self):
        w = World("alert").go(20).go(60, False); w.aws.items["control"]["mode"] = "auto"; w.go(40, False); self.assertIsNotNone(w.claim)
    def test_paused_while_ordered(self):
        w = World().go(20).go(20, False); w.aws.items["control"]["paused_until"] = 1_005_000; w.go(100, False); self.assertIsNone(w.claim); self.assertEqual(w.aws.killed, ["i-1"])
    def test_halted_cluster(self): self.assertEqual(World().go(20).go(300, False, halt=True).aws.runs, [])
    def test_validator_that_never_voted(self):
        w = World(); w.w.last_vote_at = 0; w.go(100, False); self.assertEqual((w.aws.runs, w.claim), ([], None))
    def test_daily_limit(self):
        w = World(ready_after=9999).go(20).go(5000, False); self.assertEqual(len(w.aws.runs), 3); self.assertIsNone(w.claim)
    def test_false_alarms_leave_the_orders_for_a_real_crash(self):
        w = World().go(20)
        for _ in range(8): w.go(10, False).go(20)
        self.assertEqual((len(w.aws.runs), len(w.aws.killed)), (8, 8)); self.assertIsNone(w.claim); self.assertEqual(w.said("daily limit"), 0)
        w.go(60, False); self.assertEqual(w.claim["instance_id"], "i-9")
    def test_false_alarms_have_their_own_limit(self):
        w = World().go(20)
        for _ in range(40): w.go(10, False).go(20)
        self.assertEqual(len(w.aws.runs), 23); self.assertGreater(w.said("daily limit"), 0)
    def test_slow_cancel_uses_an_order(self):
        w = World(ready_after=9999).go(20)
        for _ in range(4): w.go(200, False).go(20)
        self.assertEqual(len(w.aws.runs), 3)
    def test_countdown_restart_is_logged(self):
        w = World().go(20).go(20, False); self.assertEqual(w.said("countdown restarted"), 0)
        w.go(6, False, blind=(0, 1)); self.assertEqual(w.said("countdown restarted"), 1); self.assertEqual(w.said("RPC server 1, server 2"), 1)
        w.go(30, False); self.assertIsNone(w.claim); w.go(10, False); self.assertIsNotNone(w.claim)
    def test_one_stalled_server_of_three_does_not_restart_it(self):
        w = World().go(20).go(45, False, blind=(1,)); self.assertEqual(w.said("countdown restarted"), 0); self.assertIsNotNone(w.claim)
    def test_backup_servers_are_asked_rarely_until_something_is_wrong(self):
        w = World().go(20); x = w.w; x.hurry = x.worried(x.d.silence(w.t)); self.assertFalse(x.hurry)
        self.assertFalse(x.due(w.t - 29)); self.assertTrue(x.due(w.t - 30))
        w.go(3, False); self.assertTrue(x.worried(x.d.silence(w.t))); x.hurry = True; self.assertTrue(x.due(w.t))
        w.go(5, False); self.assertTrue(x.worried(0)); w.go(5); self.assertFalse(x.worried(x.d.silence(w.t))); self.assertTrue(x.worried(None))
    def test_answering_knows_the_slower_backup_servers(self):
        w = World().go(1); x = w.w; x.c["rpc"] = ["a", "b"]; n = x.wall()
        x.answers = {"0": n - 1, "1": n - 6, "2": n - 34, "3": n - 36}; self.assertEqual(x.answering(), 2)
    def test_server_that_falls_behind_is_logged(self):
        w = World(ready_after=10).go(20).go(20, False); self.assertEqual(w.said("emergency server is ready"), 1)
        w.ready_after = 9999; w.aws.items["server"]["state"] = "behind"; w.go(40, False); self.assertIsNone(w.claim); self.assertEqual(w.said("emergency server is behind"), 1)
        w.ready_after = 10; w.go(5, False); self.assertIsNotNone(w.claim)
    def test_no_capacity_then_capacity(self):
        w = World(); w.aws.refuse = True; w.go(20).go(300, False)
        self.assertEqual(sum("no server could" in x.get("text", "") for x in w.aws.items.values()), 1); w.aws.refuse = False; w.go(80, False); self.assertIsNotNone(w.claim)
    def test_watcher_restarts_in_an_outage(self):
        w = World().go(20).go(20, False); w.start(); w.go(60, False); self.assertEqual(len(w.aws.runs), 1); self.assertEqual(w.claim["instance_id"], "i-1")
    def test_watcher_restarts_after_takeover(self):
        w = World().go(20).go(60, False); w.start(); self.assertEqual(w.w.d.state, TAKEOVER); w.go(100); w.go(100, False); self.assertEqual(len(w.aws.runs), 1)
    def test_not_voting_warning_counts_from_the_takeover(self):
        said = lambda w: any("NOT voting" in x.get("text", "") for x in w.aws.items.values())
        w = World(ready_after=70).go(20)
        while not w.claim: w.go(1, False)
        w.go(50, False); self.assertFalse(said(w)); w.go(15, False); self.assertTrue(said(w))
    def test_failed_server_is_replaced(self):
        w = World(ready_after=9999).go(20).go(20, False); w.aws.items["server"]["state"] = "failed"; w.ready_after = 30; w.go(60, False)
        self.assertEqual(w.aws.killed, ["i-1"]); self.assertEqual(w.claim["instance_id"], "i-2")
    def test_drill_command(self):
        w = World("alert").go(20); w.aws.put({"id": "drill", "state": "wanted"}); w.go(60)
        self.assertEqual((w.aws.runs, w.aws.killed), ([("a", "x")], ["i-1"])); self.assertNotIn("drill", w.aws.items); self.assertIsNone(w.claim)
    def test_drills_leave_the_emergency_orders_alone(self):
        w = World().go(20)
        for _ in range(5): w.aws.put({"id": "drill", "state": "wanted"}); w.go(60)
        self.assertEqual(len(w.aws.runs), 5); w.go(60, False); self.assertEqual(w.claim["instance_id"], "i-6")
    def test_real_crash_during_a_drill(self):
        w = World().go(20); w.aws.put({"id": "drill", "state": "wanted"}); w.go(10).go(60, False); self.assertEqual(len(w.aws.runs), 1); self.assertEqual(w.claim["instance_id"], "i-1")


if __name__ == "__main__": unittest.main()
