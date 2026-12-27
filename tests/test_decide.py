import sys, unittest, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
from watcher.decide import Decider, Limits


def run(seconds, votes, live=lambda src, t: True, moving=lambda t: True, n=3):
    """votes(t) -> does a vote land in this second; returns [(t, action)]"""
    d, out, tip, vote = Decider(), [], 1000, 1000
    for t in range(seconds):
        if moving(t): tip += 4
        if votes(t): vote = tip
        for i in range(n):
            if live(i, t): d.sample(f"rpc{i}", float(t), tip, vote)
        a = d.step(float(t))
        if a: out.append((t, a))
    return out


class T(unittest.TestCase):
    def test_healthy(self): self.assertEqual(run(300, lambda t: True), [])
    def test_short_hiccup_does_nothing(self): self.assertEqual(run(60, lambda t: not 20 <= t < 24), [])
    def test_crash(self): self.assertEqual(run(90, lambda t: t < 20), [(24, "order"), (54, "takeover")])
    def test_recovers_after_order(self):
        self.assertEqual(run(90, lambda t: not 20 <= t < 30), [(24, "order"), (30, "cancel")])
    def test_outage_of_16_s_does_not_move_the_key(self):
        self.assertEqual(run(90, lambda t: not 20 <= t < 36), [(24, "order"), (36, "cancel")])
    def test_takeover_is_final(self):
        self.assertEqual(run(200, lambda t: t < 20 or t > 60), [(24, "order"), (54, "takeover")])
    def test_one_server_is_not_enough(self):
        self.assertEqual(run(90, lambda t: t < 20, live=lambda i, t: i == 0 or t < 20), [])
    def test_all_servers_gone(self): self.assertEqual(run(90, lambda t: t < 20, live=lambda i, t: t < 20), [])
    def test_cluster_halt(self): self.assertEqual(run(200, lambda t: t < 20, moving=lambda t: t < 20), [])
    def test_blindness_restarts_the_clock(self):
        r = run(120, lambda t: t < 20, live=lambda i, t: not 28 <= t < 50)
        self.assertEqual(r[0], (24, "order")); self.assertEqual(r[1][1], "takeover"); self.assertGreaterEqual(r[1][0], 85)
    def test_one_server_that_sees_votes_blocks_takeover(self):
        d = Decider(); acts = []
        for t in range(60):
            for i in range(3): d.sample(f"r{i}", float(t), 1000 + 4*t, 1000 + 4*t if i == 0 else 1000)
            acts.append(d.step(float(t)))
        self.assertEqual(set(acts), {None})
    def test_waits_for_a_ready_server_and_cancels_until_then(self):
        def go(back):
            d, vote, out = Decider(), 1000, []
            for t in range(100):
                tip = 1000 + 4*t
                if t < 20 or t >= back: vote = tip
                for i in range(2): d.sample(f"r{i}", float(t), tip, vote)
                a = d.step(float(t), ready=t >= 60)
                if a: out.append((t, a))
            return out
        self.assertEqual(go(999), [(24, "order"), (60, "takeover")])
        self.assertEqual(go(50), [(24, "order"), (50, "cancel")])
    def test_declined_waits_for_votes(self):
        d, vote, out = Decider(), 1000, []
        for t in range(120):
            tip = 1000 + 4*t
            if t < 20 or 60 <= t < 80: vote = tip
            for i in range(2): d.sample(f"r{i}", float(t), tip, vote)
            a = d.step(float(t))
            if a: out.append((t, a))
            if a == "takeover": d.decline()
        self.assertEqual(out, [(24, "order"), (54, "takeover"), (60, "cancel"), (84, "order"), (114, "takeover")])
    def test_never_before_the_guard(self):
        with self.assertRaises(ValueError): Limits(takeover=34)
        with self.assertRaises(ValueError): Limits(quorum=1)


if __name__ == "__main__": unittest.main()
