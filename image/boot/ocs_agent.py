#!/usr/bin/env python3
"""ocs-agent: runs on the emergency server. Reports when Firedancer has caught up, and takes the staked key once the
claim in the table names this server. The key stays in memory: AWS Secrets Manager -> this process -> Firedancer (stdin)."""
import base64, json, pathlib, re, struct, subprocess, sys, threading, time, urllib.request

RUN = pathlib.Path("/run/ocs"); FD = "/opt/ocs/firedancer/firedancer"; HISTORY = "/mnt/ocs/ledger"
IDLE_LIMIT = 3600       # s: without a claim the server deletes itself, also if the watcher is gone
CLOSE = 5               # slots behind the newest slot that still count as caught up
FLOOR = 4               # extra slots before the first vote
PROOF = 16              # blocks in a row whose bank hash must match the network before the server counts as caught up
WRONG = 15              # s without a matching block after a mismatch: this server has wrong data
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58(b):
    n, s = int.from_bytes(b, "big"), ""
    while n: n, r = divmod(n, 58); s = B58[r] + s
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + s


def parse_key(text):
    """64-byte Solana keypair file -> (bytes, public key). Raises if private and public half do not belong together."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    k = bytes(json.loads(text))
    if len(k) != 64 or Ed25519PrivateKey.from_private_bytes(k[:32]).public_key().public_bytes(Encoding.Raw, PublicFormat.Raw) != k[32:]:
        raise ValueError("not a Solana keypair")
    return k, b58(k[32:])


def history(key, slot):
    """A signed vote history that says: voted up to `slot`. The validator then votes only in later leader windows."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    data = key[32:] + bytes(9 * 8) + struct.pack("<Q", slot)        # identity, nine empty lists, root
    return struct.pack("<I", 0) + Ed25519PrivateKey.from_private_bytes(key[:32]).sign(data) + struct.pack("<Q", len(data)) + data


def rpc(url, method, timeout=1.5):
    q = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": [{"commitment": "processed"}] if method == "getSlot" else []}).encode(),
                               {"content-type": "application/json", "user-agent": "on-crash-standby"})
    return json.load(urllib.request.urlopen(q, timeout=timeout))["result"]


def replayed():
    """Newest block Firedancer has replayed. From its counters: its RPC answers only once the full snapshot is loaded."""
    m = re.search(rb"^replay_reset_slot\S*\s+(\d+)", urllib.request.urlopen("http://127.0.0.1:7999/metrics", timeout=1.5).read(), re.M)
    return int(m[1])


def identity():
    p = subprocess.run([FD, "get-identity", "--config", str(RUN / "firedancer.toml")], capture_output=True, timeout=10)
    return re.findall("[1-9A-HJ-NP-Za-km-z]{32,44}", (p.stdout or p.stderr).decode(errors="replace"))


class Blocks:
    """Does this server calculate what the network calculated? Every block names the bank hash it must produce. Firedancer
    compares it and logs the result. A bad block of somebody else is one mismatch and then goes on; a server with wrong
    data stays stuck behind its mismatch, because it cannot replay anything built on that block."""
    def __init__(self, path): self.path, self.pos, self.rest, self.row, self.last, self.bad, self.bad_at = path, 0, b"", 0, 0, 0, None

    def read(self, now):
        try:
            with open(self.path, "rb") as f: f.seek(self.pos); data = f.read(1 << 24)
        except OSError: return
        self.pos += len(data); lines = (self.rest + data).split(b"\n"); self.rest = lines.pop()
        for l in lines:
            m = re.search(rb"slot (\d+): bank hash (matches|mismatch)", l)
            if not m: continue
            if m[2] == b"matches": self.row += 1; self.last = max(self.last, int(m[1])); self.bad_at = None
            else: self.row, self.bad, self.bad_at = 0, int(m[1]), self.bad_at or now

    def proven(self, tip): return self.row >= PROOF and self.last >= tip - 2 * CLOSE
    def wrong(self, now): return self.bad_at is not None and now - self.bad_at > WRONG
    def __str__(self): return f"{self.row} blocks in a row match the network, newest {self.last}" + (f"; bank hash mismatch at slot {self.bad}" if self.bad else "")


def settings(): return dict(l.split("=", 1) for l in (RUN / "settings").read_text().splitlines() if "=" in l)


class Agent:
    def __init__(self):
        self.s = settings(); self.id = (RUN / "instance-id").read_text().strip(); self.tips = {}; self.local = None; self.close = 0
        self.ready_at = None; self.held = None; self.note = ""; self.blocks = Blocks(HISTORY + "/firedancer.log")

    def connect(self):
        import boto3
        from botocore.config import Config
        k = dict(region_name=self.s["REGION"], config=Config(connect_timeout=2, read_timeout=4, retries={"max_attempts": 3}))
        self.t = boto3.resource("dynamodb", **k).Table(self.s["TABLE"]); self.sm = boto3.client("secretsmanager", **k)

    def save(self, id, **v):
        """Only if the item still names this server."""
        n = {f"#{i}": k for i, k in enumerate(v)}; x = {f":{i}": a for i, a in enumerate(v.values())}
        try:
            self.t.update_item(Key={"id": id}, UpdateExpression="SET " + ", ".join(f"#{i}=:{i}" for i in range(len(v))), ConditionExpression="instance_id = :me",
                               ExpressionAttributeNames=n, ExpressionAttributeValues={**x, ":me": self.id})
        except Exception as e: print("not saved:", id, repr(e)[:200], flush=True)

    def get(self, id): return self.t.get_item(Key={"id": id}, ConsistentRead=True).get("Item") or {}

    def poll(self, name, url):
        while True:
            try:
                x = replayed() if name == "local" else rpc(url, "getSlot")
                if name == "local": self.local = x
                else: self.tips[name] = max(x, self.tips.get(name, 0))
            except Exception:
                if name == "local": self.local = None
            time.sleep(.3 if name == "local" else 1)

    @property
    def tip(self): return max(self.tips.values(), default=0)

    def caught_up(self):
        ok = self.local is not None and self.tip and self.tip - self.local <= CLOSE and self.blocks.proven(self.tip)
        self.close = self.close + 1 if ok else 0
        return self.close >= 5                              # five rounds in a row

    def switch(self, key, pub, floor):
        f = RUN / "history.bin"; f.write_bytes(history(key, max(floor, self.tip) + FLOOR))
        p = subprocess.run([FD, "set-identity", "-", "--config", str(RUN / "firedancer.toml"), "--vote-history-file", str(f)], input=json.dumps(list(key)).encode(), capture_output=True, timeout=20)
        if p.returncode: raise RuntimeError("set-identity: " + (p.stderr or p.stdout).decode(errors="replace")[-400:])
        got = identity()
        if pub not in got: raise RuntimeError(f"Firedancer reports identity {got}")
        self.held = pub

    def take(self, id, item):
        """id 'claim': the staked key from Secrets Manager. id 'drill': a key made here, everything else is the same."""
        t = time.time(); print("taking over:", id, flush=True)
        try:
            text = self.sm.get_secret_value(SecretId=self.s["SECRET"])["SecretString"]
            if id == "drill":
                note = "staked key readable"
                try: note = "staked key readable" if parse_key(text)[1] == self.s["STAKED_IDENTITY"] else "the stored key is NOT stakedIdentity"
                except Exception: note = "no staked key stored yet (ocs put-key)"
                from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
                from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
                p = Ed25519PrivateKey.generate(); text = json.dumps(list(p.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption()) + p.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)))
            key, pub = parse_key(text)
            if id == "claim":
                note = ""
                if pub != self.s["STAKED_IDENTITY"]: raise RuntimeError("the stored key is not stakedIdentity")
            self.switch(key, pub, int(item.get("floor", 0)))
            self.save(id, state="done" if id == "drill" else "voting", done_at=str(time.time()), note=f"{note} key switched in {time.time() - t:.2f} s".strip())
            return True
        except Exception as e:
            print("takeover failed:", repr(e)[:600], flush=True); self.save(id, state="failed" if id == "drill" else "claimed", note=repr(e)[:400]); return False

    def release(self):
        """Give the staked key up and hand its vote history to the operator."""
        pub = self.held or self.s["STAKED_IDENTITY"]
        try:
            p = subprocess.run([FD, "set-identity", str(RUN / "key/junk.json"), "--config", str(RUN / "firedancer.toml")], capture_output=True, timeout=20)
            now = identity()
            if p.returncode or not now or pub in now: raise RuntimeError("set-identity: " + (p.stderr or p.stdout).decode(errors="replace")[-400:])
            f = [x for x in (pathlib.Path(HISTORY) / f"vote_history-{pub}.bin.bak", pathlib.Path(HISTORY) / f"vote_history-{pub}.bin") if x.exists()]
            self.save("claim", state="released", history=base64.b64encode(f[0].read_bytes()).decode() if f else "", note="" if f else "no vote history file found"); self.held = None
        except Exception as e: self.save("claim", note=repr(e)[:400])

    def details(self):
        """Why it is not ready: the boot timeline and Firedancer's last errors."""
        try: a = (RUN / "timeline").read_text()[-2500:]
        except OSError: a = ""
        try: a += "".join(re.sub(r"^\S+\s+\S+ (\S+?\.\d{3})\d* .*?\]: ", r"\1 ", l)[:150] + "\n" for l in (pathlib.Path(HISTORY) / "firedancer.log").read_text(errors="replace").splitlines() if re.search("fast boot|snapshot load completed|replay ready|caught up to| ERR | CRIT ", l))[-1500:]
        except OSError: pass
        try: b = subprocess.run("journalctl -u ocs-boot -u ocs-firedancer -u ocs-snapfan -o cat --no-pager -n 400 | grep -E 'ERR|FAILED|error|panic' | tail -5 | cut -c1-300; systemctl is-failed ocs-boot ocs-firedancer | paste -sd,", shell=True, capture_output=True, timeout=5).stdout.decode(errors="replace")
        except Exception: b = ""
        return a, b

    def run(self):
        self.connect(); start = time.monotonic(); sent = -9; failed = {}
        for n, u in [("local", "http://127.0.0.1:8899")] + [(str(i), u) for i, u in enumerate(self.s["RPC"].split(",") + ["http://" + x for x in self.s["SNAPSHOT_SOURCES"].split(",")])]:
            threading.Thread(target=self.poll, args=(n, u), daemon=True).start()
        while True:
            now = time.monotonic(); self.blocks.read(now); up = self.caught_up()
            if up and not self.ready_at: self.ready_at = time.time(); sent = -9; print("caught up", flush=True)
            if now - sent >= 1:
                sent = now; v = dict(state="ready" if up else "booting" if not self.ready_at else "behind", seen_at=str(time.time()), slot=self.local or 0, tip=self.tip, blocks=str(self.blocks))
                if self.ready_at: v["ready_at"] = str(self.ready_at)
                if int(now) % 5 == 0 or up: v["timeline"], v["errors"] = self.details()
                if "failed" in v.get("errors", "").rsplit("\n", 2)[-2:][0] and not self.held: v["state"], v["note"] = "failed", "ocs-boot or Firedancer failed: " + v["errors"][-300:]
                if self.blocks.wrong(now) and not self.held: v["state"], v["note"] = "failed", f"wrong data from the snapshot server? {self.blocks}"
                self.save("server", **v)
            try:
                c = self.get("claim")
                if c.get("instance_id") == self.id:
                    if c["state"] == "claimed" and self.held != self.s["STAKED_IDENTITY"]: self.take("claim", c)
                    elif c["state"] == "release": self.release()
                elif not c and self.ready_at:
                    d = self.get("drill")
                    if d.get("instance_id") == self.id and d.get("state") == "claimed": self.take("drill", d)
                if not c and now - start > IDLE_LIMIT: print("no claim in an hour: deleting this server", flush=True); subprocess.run(["poweroff"])
            except Exception as e: print("error:", repr(e)[:300], flush=True)
            time.sleep(.2)


if __name__ == "__main__": Agent().run()
