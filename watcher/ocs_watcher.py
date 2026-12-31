#!/usr/bin/env python3
"""ocs-watcher CONFIG.json: watches the votes of one validator, orders an emergency server, writes the claim.

It never sees the staked key: the emergency server reads the key itself, and only after the claim names it.
Everything is stored in one DynamoDB table (items: control, server, claim, drill, watcher, day#..., event#...).
"""
import json, os, pathlib, socket, sys, threading, time, urllib.request
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from decide import Decider, WATCHING, ORDERED, TAKEOVER, DECLINED

BOOT_LIMIT = 600        # s: a server that is not ready by then is replaced
QUICK = 120             # s: an order cancelled within this time does not use up maxOrdersPerDay ...
MAX_CANCELLED = 20      # ... but at most this many per day, because every order costs money
MAX_NOTES = 40          # log lines per outage about what holds a takeover up
BACKUP_EVERY = 30       # s between two questions to an rpcBackup server while all is well
SEEN_ALIVE = 86400      # s: never act for a validator that has not voted in this time


def rpc(url, method, params, timeout=2):
    q = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                               {"content-type": "application/json", "user-agent": "on-crash-standby"})
    return json.load(urllib.request.urlopen(q, timeout=timeout))["result"]


class Aws:
    """All AWS calls. The tests replace this class."""
    def __init__(self, c):
        import boto3
        from botocore.config import Config
        k = dict(region_name=c["region"], config=Config(connect_timeout=2, read_timeout=8, retries={"max_attempts": 2}))
        self.c, self.t = c, boto3.resource("dynamodb", **k).Table(c["table"])
        self.ec2, self.sns, self.cw, self.ssm = (boto3.client(x, **k) for x in ("ec2", "sns", "cloudwatch", "ssm"))

    def get(self, id): return self.t.get_item(Key={"id": id}, ConsistentRead=True).get("Item")
    def put(self, item): self.t.put_item(Item=item)
    def delete(self, id): self.t.delete_item(Key={"id": id})

    def count_order(self, day, limit):
        """True if this order is within the daily limit."""
        try:
            self.t.update_item(Key={"id": "day#" + day}, UpdateExpression="ADD orders :one SET expires=:e", ConditionExpression="attribute_not_exists(orders) OR orders < :m",
                               ExpressionAttributeValues={":one": 1, ":m": limit, ":e": int(time.time()) + 30*86400})
            return True
        except self.t.meta.client.exceptions.ConditionalCheckFailedException: return False

    def uncount_order(self, day):
        """AWS refused it: a lack of capacity must not use up the daily limit."""
        self.t.update_item(Key={"id": "day#" + day}, UpdateExpression="ADD orders :one", ExpressionAttributeValues={":one": -1})

    def image(self):
        i = self.ssm.get_parameter(Name=self.c["image"])["Parameter"]["Value"]
        if not i.startswith("ami-"): raise RuntimeError("there is no server image yet: ocs build-image")
        return i

    def claim(self, item, now):
        """The one step that must be atomic: only without an earlier claim, in mode auto, not paused."""
        n = self.c["table"]
        try:
            self.t.meta.client.transact_write_items(TransactItems=[
                {"Put": {"TableName": n, "Item": item, "ConditionExpression": "attribute_not_exists(id)"}},
                {"ConditionCheck": {"TableName": n, "Key": {"id": "control"}, "ConditionExpression": "#m = :a AND (attribute_not_exists(paused_until) OR paused_until < :n)",
                                    "ExpressionAttributeNames": {"#m": "mode"}, "ExpressionAttributeValues": {":a": "auto", ":n": int(now)}}}])
            return True
        except self.t.meta.client.exceptions.TransactionCanceledException: return False

    def run(self, image, type, subnet, token):
        r = self.ec2.run_instances(MinCount=1, MaxCount=1, ImageId=image, LaunchTemplate={"LaunchTemplateId": self.c["template"], "Version": "$Latest"}, InstanceType=type,
                                   SubnetId=subnet, ClientToken=token, TagSpecifications=[{"ResourceType": "instance", "Tags": [{"Key": "ocs", "Value": "server"}, {"Key": "ocs-name", "Value": self.c["name"]}, {"Key": "Name", "Value": f"ocs-{self.c['name']}-server"}]}])
        return r["Instances"][0]["InstanceId"]

    def terminate(self, id): self.ec2.terminate_instances(InstanceIds=[id])
    def gone(self, id):
        try: r = self.ec2.describe_instances(InstanceIds=[id])["Reservations"]
        except Exception as e: return "NotFound" in str(e)
        return not r or r[0]["Instances"][0]["State"]["Name"] in ("shutting-down", "terminated", "stopped", "stopping")
    def mail(self, subject, text): self.sns.publish(TopicArn=self.c["topic"], Subject=subject[:99], Message=text)
    def alive(self): self.cw.put_metric_data(Namespace="ocs", MetricData=[{"MetricName": "Alive", "Value": 1, "Dimensions": [{"Name": "name", "Value": self.c["name"]}]}])


class Watcher:
    def __init__(self, c, aws, clock=time.monotonic, wall=time.time):
        self.c, self.aws, self.clock, self.wall, self.lock = c, aws, clock, wall, threading.Lock()
        w = aws.get("watcher") or {}
        self.last_vote_at = int(w.get("last_vote_at", 0)); self.seen_vote = int(w.get("last_vote", -1))
        self.last_mode = None; self.reset(); self.refresh()
        if self.claim: self.d.state = TAKEOVER
        elif self.server: self.d.state = ORDERED        # we were restarted in the middle of an outage

    def reset(self):
        self.why = getattr(self, "why", {})
        self.d, self.claim, self.server, self.drill, self.control = Decider(), None, None, None, {}
        self.silent_note, self.launch_retry, self.refused = False, 0, False
        self.phase, self.notes = None, 0

    def refresh(self):
        self.control = self.aws.get("control") or {}
        self.server, self.claim, self.drill = self.aws.get("server"), self.aws.get("claim"), self.aws.get("drill")

    @property
    def mode(self):
        if int(self.control.get("paused_until", 0)) > self.wall(): return "paused"
        return self.control.get("mode", "alert")

    def tell(self, subject, text="", mail=True):
        now = self.wall(); print(subject, text, flush=True)
        try: self.aws.put({"id": f"event#{now:.3f}", "at": int(now), "text": (subject + ". " + text).strip(), "expires": int(now) + 30*86400})
        except Exception as e: print("event not saved:", repr(e)[:200], flush=True)
        if mail:
            threading.Thread(target=self._mail, args=(f"OCS {self.c['name']}: {subject}", f"{subject}\n\n{text}\n\nVote account {self.c['vote']}"), daemon=True).start()

    def _mail(self, s, t):
        for _ in range(3):
            try: return self.aws.mail(s, t)
            except Exception as e: print("mail failed:", repr(e)[:200], flush=True); time.sleep(2)

    # ---- servers
    def launch(self, why):
        if self.server: return
        now = self.wall(); day = time.strftime("%Y-%m-%d", time.gmtime(now))
        counted = why != "drill"            # drills started by a person must not use up the emergency orders
        if counted and not self.aws.count_order(day, self.c["maxOrdersPerDay"]):
            self.launch_retry = self.clock() + 300
            return self.tell("no server ordered: the daily limit is reached", f"Limit: {self.c['maxOrdersPerDay']} per day. Your validator needs you.")
        errors = []
        try: image = self.aws.image(); types = self.c["types"]
        except Exception as e: errors.append(str(e)[-300:]); types = []
        for type in types:
            for i, subnet in enumerate(self.c["subnets"]):
                try: id = self.aws.run(image, type, subnet, f"ocs-{int(now*1000)}-{type}-{i}")
                except Exception as e: errors.append(f"{type}/{i}: {str(e)[-160:]}"); continue
                self.server = {"id": "server", "instance_id": id, "ordered_at": str(now), "type": type, "why": why, "state": "booting"}
                self.aws.put(self.server); self.refused = False
                return self.tell(f"emergency server ordered ({why})", f"{type} {id}", mail=False)
        if counted: self.aws.uncount_order(day)
        self.launch_retry = self.clock() + 5
        if not self.refused: self.refused = True; self.tell("no server could be ordered, trying again every few seconds", "\n".join(errors)[:1500])

    def refund(self, server):
        """The votes came back quickly: false alarms must not use up the orders for a real crash."""
        ordered = float(server["ordered_at"])
        if server.get("why") == "drill" or self.wall() - ordered > QUICK: return
        day = time.strftime("%Y-%m-%d", time.gmtime(ordered))
        try:
            if self.aws.count_order(day + "#cancelled", MAX_CANCELLED): self.aws.uncount_order(day)
        except Exception as e: print("order not refunded:", repr(e)[:200], flush=True)

    def note(self, text):
        self.notes += 1
        if self.notes <= MAX_NOTES: self.tell(text, mail=False)

    def explain(self, restarted, quiet):
        """Log what holds a takeover up. Decides nothing."""
        if self.d.state != ORDERED: self.phase, self.notes = None, 0; return
        if restarted:
            bad = ", ".join(f"server {int(n) + 1}" + (f" ({self.why[n]})" if self.why.get(n) else "") for n in restarted[1])
            self.note(f"countdown restarted after {restarted[0]:.0f} s: no fresh slots from RPC {bad}")
        s = self.server
        if not s: phase = None
        elif s.get("state") == "ready" and not self.ready: phase = "ready, but it stopped reporting"
        else: phase = s.get("state")
        if phase == "ready" and quiet is not None and quiet > self.d.limits.takeover + 1: phase = "ready, but the RPC servers do not agree that the votes stopped"
        if phase != self.phase:
            self.phase = phase
            if s: self.note(f"emergency server is {phase}, slot {s.get('slot', '-')} of {s.get('tip', '-')}, silence {'unknown' if quiet is None else f'{quiet:.0f} s'}")

    def drop_server(self, why):
        if not self.server: return
        id = self.server["instance_id"]; self.aws.terminate(id); self.aws.delete("server"); self.server = None
        self.tell(f"emergency server deleted ({why})", id, mail=False)

    @property
    def ready(self): return bool(self.server and self.server.get("state") == "ready" and self.wall() - float(self.server.get("seen_at", 0)) < 5)

    # ---- one round
    def step(self):
        """Call about ten times per second."""
        now = self.clock(); mode = self.mode; acting = mode in ("drill", "auto")
        if mode != self.last_mode and self.d.state == DECLINED: self.d.state = WATCHING     # pause over, or auto switched on in an outage
        self.last_mode = mode
        with self.lock:
            before, vote = self.d.state, self.d._vote
            a = self.d.step(now, ready=self.ready or not acting)
            tip, last, quiet = max((s.tip for s in self.d._src.values()), default=-1), self.d._vote, self.d.silence(now)
            restarted, self.d.restarted = self.d.restarted, None
        if last > max(vote, self.seen_vote) and vote >= 0: self.last_vote_at = int(self.wall())
        self.seen_vote = max(self.seen_vote, last)
        if self.claim: return self.after_takeover(quiet)
        known = self.wall() - self.last_vote_at < SEEN_ALIVE
        if a in ("order", "takeover") and not known: self.d.decline(); return
        if a == "cancel":
            server = self.server
            if before == ORDERED or server: self.drop_server("votes are back")
            if server: self.refund(server)
            self.tell("votes are landing again")
        elif a == "order":
            self.tell(f"no vote landed for {quiet:.0f} seconds", f"Mode: {mode}. Last vote: slot {last}.", mail=False)
            if acting: self.launch("no votes")
        elif a == "takeover":
            if mode == "auto": self.take(tip, last)
            else:
                self.d.decline()
                self.tell(f"your validator is not voting ({quiet:.0f} s)", {"alert": "Mode is alert: OCS does nothing else.", "paused": "OCS is paused and does nothing else.",
                          "drill": "Mode is drill: the server was ready, a real takeover would happen now."}[mode] + f" Last vote: slot {last}.")
                if mode == "drill": self.drop_server("drill")
        elif self.d.state == ORDERED:
            if not acting: self.drop_server("mode changed")
            elif not self.server and now >= self.launch_retry: self.launch("still no votes")
            else: self.check_server()
        elif self.drill or self.server: self.run_drill(tip)
        if not a: self.explain(restarted, quiet)

    def take(self, tip, last):
        item = {"id": "claim", "instance_id": self.server["instance_id"], "at": str(self.wall()), "floor": tip, "last_vote": last, "state": "claimed"}
        if self.aws.claim(item, self.wall()):
            self.claim = item
            return self.tell("TAKEOVER: the emergency server gets the staked key", f"{item['instance_id']}. Do not start the old validator on its staked key.")
        self.refresh()
        if not self.claim: self.d.decline(); self.tell("takeover refused by the table", "The mode was changed or OCS was paused at the last moment.")

    def check_server(self):
        s = self.server
        if not s: return
        if s.get("state") == "failed" or self.wall() - float(s["ordered_at"]) > BOOT_LIMIT and not self.ready:
            self.tell("the emergency server did not get ready", "\n".join(str(s.get(k, "")) for k in ("note", "timeline", "errors")).strip() or "it never reported"); self.drop_server("not ready")

    def after_takeover(self, quiet):
        s = self.claim.get("state")
        if s in ("release", "released"): return
        since = self.wall() - float(self.claim["at"])      # the silence before the takeover does not count
        if quiet is not None and min(quiet, since) > 60 and not self.silent_note:
            self.silent_note = True; self.tell("the emergency server is NOT voting", f"No vote for a minute after the takeover. State: {s} {self.claim.get('note', '')}")
        elif self.silent_note and quiet is not None and quiet < 2: self.silent_note = False; self.tell("the emergency server is voting")

    # ---- drill: the whole path with a throwaway key, while the validator keeps voting
    def run_drill(self, tip):
        d = self.drill or {}
        if d.get("state") == "wanted" and not self.server: self.launch("drill"); d["state"] = "booting" if self.server else "failed"; self.aws.put(d)
        elif d.get("state") == "booting" and self.ready:
            d.update(state="claimed", instance_id=self.server["instance_id"], floor=tip, claimed_at=str(self.wall())); self.aws.put(d)
        elif d.get("state") in ("done", "failed"):
            o = float(self.server["ordered_at"]) if self.server else 0
            if self.server and d["state"] == "done": self.tell("drill finished", f"Order to caught up {float(self.server['ready_at']) - o:.1f} s, order to key switched {float(d['done_at']) - o:.1f} s. {d.get('note', '')}\n{self.server.get('timeline', '')}")
            elif d["state"] == "failed": self.tell("drill FAILED", str(d.get("note", "")) + "\n" + str((self.server or {}).get("timeline", "")))
            self.aws.delete("drill"); self.drill = None; self.drop_server("drill over")
        elif not d and self.server: self.drop_server("nobody needs it")
        elif self.server:
            self.check_server()
            if not self.server: d.update(state="failed", note="server not ready"); self.aws.put(d)

    # ---- loops
    def worried(self, quiet):
        """The backup RPC servers are needed: no trustworthy view, a silence that is no longer normal, or an order."""
        return quiet is None or quiet > 2 or self.d.state == ORDERED

    def due(self, asked): return self.hurry or self.clock() - asked >= BACKUP_EVERY

    def answering(self):
        """How many RPC servers answered lately. A backup server is asked less often while all is well."""
        return sum(self.wall() - x < 5 + (BACKUP_EVERY if int(n) >= len(self.c["rpc"]) else 0) for n, x in self.answers.items())

    def poll(self, name, url, backup=False):
        t = float("-inf")
        while True:
            while backup and not self.due(t): time.sleep(.1)
            t = self.clock()
            try:
                tip = rpc(url, "getSlot", [{"commitment": "processed"}])
                r = rpc(url, "getVoteAccounts", [{"votePubkey": self.c["vote"], "commitment": "processed", "keepUnstakedDelinquents": True}])
                r = r["current"] + r["delinquent"]
                if not r: raise RuntimeError("does not know the vote account")
                last = r[0]["lastVote"]
                with self.lock: self.d.sample(name, self.clock(), tip, last); self.answers[name] = self.wall(); self.why.pop(name, None)
            except Exception as e: self.why[name] = str(e)[:100]     # no answer counts as not seen
            time.sleep(max(.2, 1 - (self.clock() - t)))

    def run(self):
        self.answers, self.why, self.hurry = {}, {}, True
        main = len(self.c["rpc"]); urls = self.c["rpc"] + self.c.get("rpcBackup", [])
        for i, u in enumerate(urls): threading.Thread(target=self.poll, args=(str(i), u, i >= main), daemon=True).start()
        self.tell(f"watcher started, mode {self.mode}", mail=False); notify("READY=1"); state = beat = minute = 0
        while True:
            now = self.clock()
            try:
                q = self.d.silence(now); self.hurry = self.worried(q); busy = self.server or self.claim or self.drill or self.d.state != WATCHING or q is None or q > 2
                if now - state >= (.5 if busy else 2):       # fewer paid table reads while all is well
                    had = self.claim; self.refresh(); state = now
                    if had and not self.claim: self.reset(); self.refresh(); self.tell("reset: watching again", mail=False)
                    if self.server and int(now) % 10 == 0 and self.aws.gone(self.server["instance_id"]) and not self.claim:
                        self.aws.delete("server"); self.server = None; self.tell("the emergency server disappeared")
                self.step()
                if now - beat >= 5:
                    beat = now
                    self.aws.put({"id": "watcher", "at": int(self.wall()), "state": self.d.state, "last_vote": self.seen_vote, "last_vote_at": self.last_vote_at,
                                  "silence": "unknown" if q is None else f"{q:.1f}", "rpc_live": self.answering(), "rpc_total": len(urls), "rpc_errors": "; ".join(f"server {int(k) + 1}: {v}" for k, v in sorted(self.why.items()))})
                if now - minute >= 60: minute = now; self.aws.alive()
                notify("WATCHDOG=1")
            except Exception as e: print("error:", repr(e)[:400], flush=True); time.sleep(.5)
            time.sleep(.1)


def notify(msg):
    p = os.environ.get("NOTIFY_SOCKET")
    if p:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s: s.sendto(msg.encode(), "\0" + p[1:] if p[0] == "@" else p)


if __name__ == "__main__":
    cfg = json.load(open(sys.argv[1])); Watcher(cfg, Aws(cfg)).run()
