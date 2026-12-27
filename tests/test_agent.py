import json, os, pathlib, struct, subprocess, sys, tempfile, tomllib, unittest
sys.path.insert(0, str(pathlib.Path(__file__).parents[1] / "image/boot"))
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
import ocs_agent as A


def new():
    p = Ed25519PrivateKey.generate(); return p.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption()) + p.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


class T(unittest.TestCase):
    def test_base58(self): self.assertEqual(A.b58(bytes(32)), "1" * 32); self.assertEqual(A.b58(bytes([0, 0, 1])), "112")
    def test_key(self):
        k = new(); self.assertEqual(A.parse_key(json.dumps(list(k)))[1], A.b58(k[32:]))
        for bad in (k[:32] + new()[32:], k[:63]):
            with self.assertRaises(ValueError): A.parse_key(json.dumps(list(bad)))
    def test_history(self):
        k = new(); h = A.history(k, 12345); self.assertEqual(len(h), 4 + 64 + 8 + 32 + 72 + 8); self.assertEqual(struct.unpack("<Q", h[-8:])[0], 12345)
        Ed25519PublicKey.from_public_bytes(k[32:]).verify(h[4:68], h[76:])          # raises if the signature is wrong
    def test_caught_up_needs_five_rounds(self):
        a = A.Agent.__new__(A.Agent); a.close, a.tips, a.local, a.blocks = 0, {"0": 100}, 98, A.Blocks("/nonexistent"); a.blocks.row, a.blocks.last = 16, 98; self.assertEqual([a.caught_up() for _ in range(5)], [False]*4 + [True])
        a.local = 90; self.assertFalse(a.caught_up()); a.local = None; self.assertFalse(a.caught_up())
        a.local, a.close, a.blocks.row = 98, 9, 15; self.assertFalse(a.caught_up())      # not enough proof

    def log(self, b, now, *lines, end="\n"):
        with open(b.path, "a") as f: f.write("\n".join(lines) + end)
        b.read(now)

    def test_blocks(self):
        ok = lambda s: f"2026-12-24 x INFO y: slot {s}: bank hash matches, footer declares A, executed A"
        bad = lambda s: f"2026-12-24 x WARNING y: slot {s}: bank hash mismatch, footer declares A but executed B. "
        with tempfile.TemporaryDirectory() as d:
            b = A.Blocks(d + "/log"); b.read(0); self.assertFalse(b.proven(10))
            self.log(b, 1, *map(ok, range(100, 115))); self.assertFalse(b.proven(115))
            self.log(b, 1, ok(115)[:40], end=""); self.assertEqual(b.row, 15); self.log(b, 1, ok(115)[40:]); self.assertTrue(b.proven(118))    # half a line
            self.assertFalse(b.proven(140))                                             # proof is old
            self.log(b, 2, bad(116)); self.assertFalse(b.proven(117)); self.assertFalse(b.wrong(10))
            self.log(b, 3, *map(ok, range(117, 133))); self.assertTrue(b.proven(133)); self.assertFalse(b.wrong(99))     # one bad block of somebody else
            self.log(b, 100, bad(133)); self.log(b, 110, bad(134)); self.assertFalse(b.wrong(114)); self.assertTrue(b.wrong(116)); self.assertFalse(b.proven(134))

    def test_server_reports_metrics(self):          # required by the Solana Foundation Delegation Program
        t = (pathlib.Path(__file__).parents[1] / "image/boot/firedancer.toml.in").read_text().replace("@ENTRYPOINTS@", "")
        c = tomllib.loads(t); self.assertIs(c["telemetry"], True); self.assertNotIn("event", c["tiles"]); self.assertEqual(c["log"]["level_logfile"], "INFO")


if __name__ == "__main__": unittest.main()
