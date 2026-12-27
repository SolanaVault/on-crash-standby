#!/usr/bin/env python3
"""Read-only: how long are the normal pauses between landed votes? observe.py VOTE_ACCOUNT SECONDS RPC_URL RPC_URL [...]"""
import json, pathlib, sys, threading, time, urllib.request
sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
from watcher.decide import Decider

vote, secs, urls = sys.argv[1], float(sys.argv[2]), sys.argv[3:]
d, lock, end = Decider(), threading.Lock(), time.monotonic() + float(sys.argv[2])
ok, bad, seen, gaps, acts = {}, {}, {}, [], []

def call(url, method, params):
    q = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                               {"content-type": "application/json", "user-agent": "on-crash-standby"})
    return json.load(urllib.request.urlopen(q, timeout=2))["result"]

def poll(i, url):
    while time.monotonic() < end:
        t = time.monotonic()
        try:
            tip = call(url, "getSlot", [{"commitment": "processed"}])
            r = call(url, "getVoteAccounts", [{"votePubkey": vote, "commitment": "processed"}])
            v = (r["current"] + r["delinquent"])[0]["lastVote"]
            with lock: d.sample(str(i), time.monotonic(), tip, v); ok[i] = ok.get(i, 0) + 1
        except Exception as e:
            with lock: bad[i] = bad.get(i, 0) + 1; seen[i] = repr(e)[:80]
        time.sleep(max(0, 1 - (time.monotonic() - t)))

for i, u in enumerate(urls): threading.Thread(target=poll, args=(i, u), daemon=True).start()
last, at = -1, None
while time.monotonic() < end:
    time.sleep(.1); now = time.monotonic()
    with lock:
        a = d.step(now)
        if a: acts.append((time.strftime("%H:%M:%S", time.gmtime()), a)); print(*acts[-1], flush=True)
        if d._vote > last:
            if at: gaps.append((round(now - at, 1), time.strftime("%H:%M:%S", time.gmtime()), d._vote))
            last, at = d._vote, now
print("answers", ok, "failed", bad, seen); print("vote advances", len(gaps), "longest pauses (s):", sorted(gaps, reverse=True)[:6]); print("actions it would have taken:", acts)
