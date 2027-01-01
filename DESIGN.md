# Design

## Timeline (targets; seconds without a landed vote)

| Second | What happens |
|---|---|
| 5 | Watcher orders an AWS server with a prebuilt image. It starts on a throwaway key. |
| 30 | Guard on the primary gives up the staked key, if the primary still runs. |
| 35 | Watcher may take over, if every condition below holds. |
| ~30-43 | New server has caught up (fast image, order to caught up measured on mainnet: 25, 36 and 38 s; the standard image took 102 to 105 s). |
| ~40-45 | New server votes with the staked key (fast image, two cold starts with stake: 41 and 44 s). |

If votes return before the takeover, the order is cancelled and the server deleted.

## Never two voters

A dead-looking primary cannot be asked to stop, so nothing may depend on reaching it.
**The chain is the lease**: both sides look at the same public fact, "when did our last vote land?"

- **Guard (on the primary):** no landed vote for 30 s, or no way to tell: switch to the junk key. If that fails,
  kill the validator. Even if every step hangs, that is done about 34.1 s after the last vote.
  A halted cluster is the exception: then the guard keeps the key, and the watcher does not take over. The validator must always start on its junk key, also after a reboot.
- **Watcher (in AWS):** takeover only after 35 s without a landed vote, seen by at least two RPC servers that
  are themselves live. Missing data or a halted cluster resets the clock.
- **Claim (DynamoDB, one atomic write):** only possible without an earlier claim, in mode `auto` and not paused. It is
  written as late as possible: when a server has caught up. The emergency server reads the staked key only after the claim
  names it. The guard never takes the key back; a takeover is final until the operator runs `ocs return` and `ocs reset`.
- **Vote floor:** the new server gets a signed vote history that says "voted up to the newest slot + 4". Firedancer then
  votes only from the next leader window on, so never on a slot the old validator can have voted on.

**Why 30 and 35 s:** short internet outages of 10-20 s happen, and moving for one costs more votes than waiting. A cold server
is ordered after 5 s and needs longer than 35 s to be ready anyway, so a real crash costs hardly any more votes.

An AWS outage alone does not make the guard drop the key: it drops it when votes stop landing.

### Known gaps, to be solved or accepted openly
1. Guard dead or hung: systemd restarts it, and it remembers when the last vote landed.
   Only after a normal stop, or if it was not running when installed, does its clock start again. If systemd itself or the whole
   machine hangs while the validator still sends votes, nothing stops it. Not solved.
2. A machine that freezes completely and continues later may send a few votes before the guard acts.
3. If the guard is not installed, nothing stops a primary whose votes do not land but which is still running.
   OCS cannot check this; `ocs mode auto` asks.
4. Around an epoch change the new server needs the full snapshot first, so it takes longer.
5. If AWS has no server (capacity, quota, daily limit), the guard has still given up the key: nobody votes until you act.
   You get an e-mail.
6. If the emergency server itself fails after the takeover, OCS only sends an e-mail. It does not order a second one.

## Who may do what
| Role | May | May not |
|---|---|---|
| `ocs-NAME-server` | read the staked key; write its own status | start or delete servers |
| `ocs-NAME-watcher` | order servers from the one template and OCS images, delete those, write the claim | read the key |
| `ocs-NAME-builder` | read the build files | anything else |
| `ocs-deploy-REGION` (you) | deploy, store the key, build images | read the key back |

Every role is capped by the policy `ocs-boundary-REGION`. The server image has no SSH and no cloud-init, so nobody who can start
a server can run commands on it through user data. An administrator of the AWS account can still get at everything,
and whoever has the deploy role can get at the staked key by deploying a changed version.

## Not done yet
Blocks produced by the emergency server, a second snapshot source to compare with (see [image/](image/)), epoch change during a takeover, several regions.

## Command line
`ocs` (**o**n-**c**rash **s**tandby). It differs from `ods` by one letter, so no `ocs` command moves a key
without asking for confirmation. The automatic takeover runs in AWS and does not use the command line.

## Trust
No binaries from us: users build the image from source in their own account, see [image/](image/). Default is the
official Firedancer release; the faster patched version is opt-in.

## Limits: what was measured
- Normal voting of one mainnet validator for a day, across an epoch change: longest pause between landed votes 3.0 s.
- One internet outage of 13 s in that time: 16 s without votes. That is why the guard waits 30 s.
- Validator killed with SIGKILL, fast image, cold start: server ordered after about 8 s, ready after 37 s, votes landing after 41 s.

One validator and few tests, so no proof for others. Run in mode `alert` first and look at your own pauses with `tools/observe.py`.
