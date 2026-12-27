# The server image

The emergency server gets your staked key, so you should not have to trust a binary from us. There is none:
**you build the image from source, in your own AWS account.** We never publish an image.

| Mode | What it is | Order to caught up |
|---|---|---|
| `standard` (default) | the official Firedancer release, unpatched | 102 to 105 s on mainnet, throwaway keys (69 s of it is the full snapshot) |
| `fast` (opt-in, **experimental**) | instant boot (Firedancer PR 12930, a draft) plus the patches below | 25, 36 and 38 s in three runs of this image on mainnet, throwaway keys |

    ../ocs build-image standard            # build the image and save it, private, in your account
    ./compile.sh standard <OUT_DIR>         # only compile, on any Ubuntu 24.04 machine

`versions.env` pins the exact commits. `BUILD-INFO` in the image lists source, patches and checksums.

**Builds are reproducible.** The result depends on the exact compiler, which `BUILD-INFO` names. With gcc 13.3.0-6ubuntu2~24.04.2
(what the AWS builder installed in December 2026) you should get these files:

    f0e39e991f8f764a7e262e63f39018ed828d1746ffed471e86dae5c07a77e915  standard (one AWS build so far)
    743752af27659b11b605e798df1efe24d40e4a0dec5b78c67a129f577c6ccb18  fast (same result on two AWS builders)

With the older 13.3.0-6ubuntu2~24.04.1 the checksums are different:

    c0dfb3762967abdb665c87576866c50c9ee9363672bad0959baffe128cecf0ab  standard
    fa36f3b4f1e8c234f4cc7ad95af7fb4df10932197ac6e098254f89defacf27cf  fast

## The patches (fast mode only)

- **0001-parallel-page-zeroing**: prepares memory with several threads. Submitted to Firedancer as
  [PR 13213](https://github.com/firedancer-io/firedancer/pull/13213).
- **0002-newest-slot-hint**: tells a new node the newest slot, read from `/run/fd-tip-slot`, so it fetches missed blocks
  right away. An experiment, described in
  [PR 12930](https://github.com/firedancer-io/firedancer/pull/12930#issuecomment-8006282303). With it, Firedancer's own
  "caught up" log line comes too early, so do not use that line to decide on a takeover.

Neither touches voting or keys.

## The helper

`helper/snapfan.rs` (one file, Rust standard library only) downloads the snapshot over many connections and hands it to
Firedancer on the same machine.

## The snapshot server

`snapshotSources` in `ocs.config.json` names it as `IP:PORT`. `standard` needs normal full and incremental snapshots. `fast`
also needs Firedancer's instant-boot stream, which few servers offer. This must answer with a redirect (302):

    curl -sI http://<IP:PORT>/fast-boot-stream.tar.zst

Our tests used [Snappie](https://snappie.sh) by Corvus Labs and DedicatedNodes, which serves both; its address is on that page.
Thanks to them, and to the Firedancer team for instant boot: the fast times are not possible without either.

## Wrong data from the snapshot server

**Use a snapshot server that you run yourself or trust, in both modes.** Firedancer (v26.11.5 and the fast version) checks the
total balance of a full snapshot, but does not compare every account with the snapshot's hash. What it does check: every
block names the bank hash it must produce, and a server that gets another result does not vote for that block.

So `ocs-agent` calls a server caught up only when its last 16 or more blocks in a row match the network. A server that is
stuck behind a mismatch for 15 s is replaced. Test on mainnet, December 2026, fast mode, a proxy added 0.000000001 SOL to one
wallet in the stream:

| Changed wallet | Result |
|---|---|
| used early in the stream | mismatch in the block that uses it; never ready; given up 15 s later |
| used about 60 blocks later | 58 blocks matched, close to the tip for about 3 s, then a mismatch; stuck, given up 15 s later |

What this does not solve:
- Wrong data in an account that no block has used yet goes unnoticed until one does (an earlier test: bytes apparently in
  stake data, no warning for 80 s). As in the second test, a server can be ready first and get stuck later. After a takeover
  that means no votes, not wrong votes, and OCS mails you after a minute.
- Fast mode depends on the stream until the full snapshot is loaded, about a minute longer than the takeover itself.

Voting with stake was tested with both images, see the [test results](../README.md#test-results).

## What happens at boot
`boot/ocs-boot` stripes the empty local drives, reads the settings from the EC2 user data, makes a new throwaway key and
starts Firedancer on it. `boot/ocs_agent.py` reports to the table and takes the staked key after the claim. The staked key
is not in the image, not in the user data and is never written to a disk.
