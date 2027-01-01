import base64, http.server, json, os, pathlib, struct, subprocess, sys, tempfile, threading, time, unittest
R = pathlib.Path(__file__).resolve().parents[1]; sys.path.insert(0, str(R / "guard"))
from logic import Guard, Limits


def first_drop(votes, seconds=60, up=lambda i, t: True, moving=lambda t: True, lag=lambda t: 1.0, n=3, since=0.0, start=0):
    g, tip, vote = Guard(since), 1000, 1000
    for t in range(start, seconds):
        if moving(t): tip += 4
        if votes(t): vote = tip
        for i in range(n):
            if up(i, t): g.sample(str(i), float(t), tip, vote, lag(t))
        if g.must_drop(float(t)): return t
    return None


class Logic(unittest.TestCase):
    def test_healthy(self): self.assertIsNone(first_drop(lambda t: True))
    def test_votes_stop(self): self.assertEqual(first_drop(lambda t: t < 20), 49)
    def test_short_hiccup(self): self.assertIsNone(first_drop(lambda t: not 20 <= t < 48))
    def test_internet_gone_for_16_s_keeps_the_key(self): self.assertIsNone(first_drop(lambda t: not 20 <= t < 36, up=lambda i, t: not 20 <= t < 36))
    def test_network_gone(self): self.assertEqual(first_drop(lambda t: True, up=lambda i, t: t < 20), 49)
    def test_one_server_is_enough_as_proof(self): self.assertIsNone(first_drop(lambda t: True, up=lambda i, t: i == 0))
    def test_cluster_halt_keeps_the_key(self): self.assertIsNone(first_drop(lambda t: t < 20, moving=lambda t: t < 20))
    def test_halt_seen_by_one_server_only(self):
        self.assertEqual(first_drop(lambda t: t < 20, moving=lambda t: t < 20, up=lambda i, t: t < 20 or i == 0), 49)
    def test_replaying_the_past_is_no_proof(self):
        self.assertEqual(first_drop(lambda t: True, lag=lambda t: 1.0 if t < 20 else 30.0), 49)
    def test_never_voted(self): self.assertEqual(first_drop(lambda t: False), 30)
    def test_restart_keeps_the_clock(self): self.assertEqual(first_drop(lambda t: False, since=12.0, start=20), 42)
    def test_slow_answer_counts_from_the_request(self):
        g = Guard(0.0); g.sample("a", 0.0, 1, 1, 0); g.sample("a", 5.0, 9, 9, 0); self.assertFalse(g.must_drop(34.9)); self.assertTrue(g.must_drop(35.0))


class Budget(unittest.TestCase):
    def test_worst_case_ends_before_the_takeover(self):
        import ocs_guard; sys.path.insert(0, str(R)); from watcher.decide import Limits as W
        self.assertLessEqual(ocs_guard.WORST + .2, W().margin); self.assertLessEqual(Limits().drop, W().guard_drop)
        self.assertGreaterEqual(W().takeover, Limits().drop + W().margin)


class Sim:
    """A fake validator + RPC server, and the real guard process against it (time scaled down 5x)."""
    def __init__(self, **over):
        s = self; s.votes = s.moving = s.answer = True; s.id = "STAKED"; s.rpc_id = True; s.d = tempfile.TemporaryDirectory(); d = pathlib.Path(s.d.name)
        s.t0 = time.time(); s.vote = 1000; s.tip = 1000
        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_POST(self):
                q = json.loads(self.rfile.read(int(self.headers["content-length"])))["method"]
                if s.moving: s.tip = 1000 + int((time.time() - s.t0) * 50)
                if s.votes: s.vote = s.tip
                if (d / "junk").exists(): s.id = "JUNK"
                if not s.answer and q != "getIdentity" or q == "getIdentity" and (not s.rpc_id or (d / "killed").exists()): return self.send_error(500)
                r = {"getIdentity": {"identity": s.id}, "getVoteAccounts": {"current": [{"lastVote": s.vote}], "delinquent": []},
                     "getAccountInfo": {"value": {"data": [base64.b64encode(struct.pack("<QqQQq", s.tip, 0, 0, 0, int(time.time()))).decode()]}}}[q]
                b = json.dumps({"result": r}).encode(); self.send_response(200); self.send_header("content-length", str(len(b))); self.end_headers(); self.wfile.write(b)
        s.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H); threading.Thread(target=s.srv.serve_forever, daemon=True).start()
        u = f"http://127.0.0.1:{s.srv.server_port}"
        s.cfg = {"vote_account": "V", "staked_identity": "STAKED", "local_rpc": u, "rpc": [u, u], "state_file": str(d / "state"), "poll": .2, "tick": .05,
                 "limits": {"drop": 2.0, "fresh": .7}, "to_junk": ["touch", str(d / "junk")], "is_running": ["test", "!", "-e", str(d / "killed")], "kill": ["touch", str(d / "killed")], **over}
        (d / "c.json").write_text(json.dumps(s.cfg)); s.p = None; s.start()
    def start(self, *a):
        self.p = subprocess.Popen([sys.executable, str(R / "guard/ocs_guard.py"), self.d.name + "/c.json", *a], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    def has(self, f): return os.path.exists(f"{self.d.name}/{f}")
    def wait(self, f, limit):
        t = time.time()
        while not self.has(f) and time.time() - t < limit: time.sleep(.02)
        return time.time() - t if self.has(f) else None
    def end(self): self.p.kill(); o = self.p.communicate()[0]; self.srv.shutdown(); self.srv.server_close(); self.d.cleanup(); return o


class Process(unittest.TestCase):
    def sim(self, **k): s = Sim(**k); self.addCleanup(lambda: s.p.poll() is None and s.end()); return s
    def test_healthy_then_votes_stop(self):
        s = self.sim(); time.sleep(4); self.assertFalse(s.has("junk")); s.votes = False
        t = s.wait("junk", 5); self.assertIsNotNone(t); self.assertTrue(1.4 < t < 2.6, t); time.sleep(.6); self.assertFalse(s.has("killed"))
    def test_rpc_unreachable(self): s = self.sim(); time.sleep(1); s.answer = False; self.assertIsNotNone(s.wait("junk", 4))
    def test_switch_fails_so_kill(self):
        s = self.sim(to_junk=["false"]); time.sleep(1); s.votes = False; self.assertIsNotNone(s.wait("killed", 5))
    def test_switch_hangs_so_kill(self):
        s = self.sim(to_junk=["sleep", "60"]); time.sleep(1); s.votes = False; t = s.wait("killed", 8); self.assertIsNotNone(t); self.assertLess(t, 2 + 2.9 + .6)
    def test_validator_rpc_dead_so_kill(self):
        s = self.sim(to_junk=["false"]); time.sleep(1); s.rpc_id = False; s.votes = False; self.assertIsNotNone(s.wait("killed", 6))
    def test_guard_killed_midway_keeps_the_clock(self):
        s = self.sim(); time.sleep(1); s.votes = False; time.sleep(1.2); s.p.kill(); s.p.communicate(); s.start()
        t = s.wait("junk", 4); self.assertIsNotNone(t); self.assertLess(t, 1.5)
    def age(self, s, seconds):
        f = pathlib.Path(s.d.name) / "state"; f.write_text(" ".join(repr(float(x) - seconds) for x in f.read_text().split()))
    def stop(self, s): s.p.terminate(); return s.p.communicate(timeout=10)[0]
    def test_old_time_of_a_dry_run_is_not_used(self):
        s = self.sim(); self.stop(s); (pathlib.Path(s.d.name) / "state").unlink(missing_ok=True)
        s.start("--dry-run"); time.sleep(1); self.stop(s); self.assertFalse(s.has("state")); time.sleep(2.2)
        s.start(); self.assertIsNone(s.wait("junk", 2.5))
    def test_dry_run_leaves_the_clock_of_the_guard_alone(self):
        s = self.sim(); time.sleep(.6); self.stop(s); f = pathlib.Path(s.d.name) / "state"; x = f.read_text()
        s.start("--dry-run"); time.sleep(1); self.stop(s); self.assertEqual(f.read_text(), x)
    def test_started_long_after_a_normal_stop(self):
        s = self.sim(); time.sleep(1); self.stop(s); self.age(s, 300); s.start(); self.assertIsNone(s.wait("junk", 3))
        s.votes = False; self.assertIsNotNone(s.wait("junk", 4))
    def test_restart_by_hand_in_an_outage_keeps_the_clock(self):
        s = self.sim(); time.sleep(1); s.votes = False; time.sleep(1.2); self.stop(s); s.start()
        t = s.wait("junk", 4); self.assertIsNotNone(t); self.assertLess(t, 1.5)
    def test_guard_that_was_killed_long_ago_gives_the_key_up_at_once(self):      # votes landing now may be those from AWS
        s = self.sim(); time.sleep(1); s.p.kill(); s.p.communicate(); self.age(s, 300); s.start(); self.assertIsNotNone(s.wait("junk", 1.5))
    def test_says_why_the_switch_failed(self):
        s = self.sim(to_junk=["sh", "-c", "echo cannot open log >&2; exit 1"]); s.votes = False; self.assertIsNotNone(s.wait("killed", 5)); time.sleep(.3)
        self.assertIn("the switch said: cannot open log", self.stop(s))
    def test_switch_test(self):
        s = self.sim(to_junk=["sh", "-c", "touch $0/ran; echo no luck; exit 1", "DIR"]); self.stop(s); c = s.d.name + "/c.json"
        cfg = {**s.cfg, "to_junk": [x.replace("DIR", s.d.name) for x in s.cfg["to_junk"]]}; pathlib.Path(c).write_text(json.dumps(cfg))
        run = lambda: subprocess.run([sys.executable, str(R / "guard/ocs_guard.py"), c, "--test-switch"], capture_output=True, text=True)
        p = run(); self.assertEqual(p.returncode, 1); self.assertIn("STAKED", p.stderr); self.assertFalse(s.has("ran"))
        s.id = "JUNK"; p = run(); self.assertEqual(p.returncode, 1); self.assertIn("no luck", p.stderr); self.assertTrue(s.has("ran"))
        cfg["to_junk"] = ["sh", "-c", "echo the validator is already running as X; exit 1"]; pathlib.Path(c).write_text(json.dumps(cfg)); self.assertEqual(run().returncode, 0)
    def test_cluster_halt(self): s = self.sim(); time.sleep(1); s.moving = s.votes = False; self.assertIsNone(s.wait("junk", 4))
    def test_already_on_junk_does_nothing(self):
        s = self.sim(to_junk=["false"]); s.id = "JUNK"; s.votes = False; self.assertIsNone(s.wait("killed", 4))


if __name__ == "__main__": unittest.main()
