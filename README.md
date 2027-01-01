# on-crash-standby (OCS)

**Your validator crashes while you sleep. A new one votes with your key about two minutes later, or in under a minute with the experimental fast image.**

> **Status: beta.** Tested on mainnet with a staked key: a validator killed with SIGKILL had votes landing from AWS 41 seconds
> later (fast image). See [test results](#test-results). Start in mode `alert`, then `drill`. Read [the known gaps](DESIGN.md#known-gaps-to-be-solved-or-accepted-openly) before `auto`.

A community tool provided by Rockooor and the Vault. Tested on mainnet on **mesh**, with a real crash and its staked
identity key (`meshRrDTME9cL2FSQ9E56EncfkZ7vL8apwcCFsw3o6Y`).

[on-demand-standby (ODS)](https://github.com/SolanaVault/on-demand-standby) is for planned downtime: you start it.
OCS is for crashes: it starts itself, in your own AWS account. You pay for a very small watcher all the time and for a
big server only while you need it.

| Seconds without a landed vote | What happens |
|---|---|
| 5 | the watcher orders a server; it starts on a throwaway key |
| 30 | the guard on your validator gives up the staked key, if the machine still runs |
| 35 or later | the new server has caught up: it gets the staked key and votes |

If your votes come back before the last step, the order is cancelled. [DESIGN.md](DESIGN.md) explains why two servers do
not vote at the same time, and the gaps that remain.

## You need
- a Solana mainnet validator whose **identity is also the authorized voter**, and which **always starts on a junk key** (you
  give it the staked key by hand or with a script after the start)
- an AWS account with an EC2 quota of at least 96 vCPUs for "Running On-Demand Standard instances" in your region
- Python 3.10+, Node 22.18+ and the AWS command line v2 on the computer you deploy from. This can be your laptop
- at least two RPC servers that support `getVoteAccounts`, and one RPC server **you trust** for the snapshot

## Set up

Get the code on the computer you deploy from, and later on your validator machine too (for the guard, step 5):

    git clone https://github.com/SolanaVault/on-crash-standby && cd on-crash-standby

**1. The AWS role, once, as an administrator of the account.** It creates the role `ocs-deploy-<REGION>` for all later steps; read
[setup/ocs-setup.yaml](setup/ocs-setup.yaml) first. `cdk bootstrap` is not needed.

    aws cloudformation deploy --region <REGION> --stack-name ocs-setup --template-file setup/ocs-setup.yaml \
      --capabilities CAPABILITY_NAMED_IAM --parameter-overrides TrustedPrincipalArn=<ARN_OF_YOUR_IAM_USER>

`<ARN_OF_YOUR_IAM_USER>` is the user whose access key you use for the later steps. Ask AWS instead of typing it from
memory, with that key: `aws sts get-caller-identity --query Arn --output text`. If the stack fails (for example "Invalid
principal": that user does not exist), delete it before you try again: `aws cloudformation delete-stack --region <REGION>
--stack-name ocs-setup`.

Then add a profile to `~/.aws/config` and use it for everything below:

    [profile ocs]
    role_arn = arn:aws:iam::<ACCOUNT>:role/ocs-deploy-<REGION>
    source_profile = default
    region = <REGION>

    export AWS_PROFILE=ocs

**2. Deploy.** Confirm the e-mail AWS sends you afterwards, or you get no alerts.

    cp ocs.config.example.json ocs.config.json      # fill it in
    ./ocs deploy

You are now in mode `alert`: OCS watches and only sends e-mail.

**3. Build the server image** from source, in your account (see [image/](image/) for `standard` and `fast`):

    ./ocs build-image standard

`fast` only works if your `snapshotSources` serve Firedancer's instant-boot stream, see
[the snapshot server](image/README.md#the-snapshot-server).

**4. Rehearse.** Orders a real server, lets it catch up, gives it a throwaway key and deletes it. Your validator is not touched.

    ./ocs drill

**5. The guard, on your validator machine.** Without it, OCS cannot know that your own validator has stopped. Fill in an
[example](guard/) as `/etc/ocs/guard.json` and watch it for a while with `--dry-run`. Then install it:

    sudo guard/install.sh --dry-run
    sudo guard/install.sh

**Test the switch to the junk key** the next time your validator runs on its junk identity, for example after a restart:

    sudo guard/install.sh --test-switch

It runs your `to_junk` command the way the service does. If that command fails in an outage, the guard has to kill the
validator, which then needs a full restart. With Firedancer, set `user` in its configuration file: a service has no login
user that Firedancer could take instead.

**6. Switch it on.**

    ./ocs put-key <STAKED_IDENTITY_JSON>            # only the emergency server can read it back
    ./ocs drill                                     # now also checks that the key can be read
    ./ocs mode auto

## Test results
All on mainnet, with one validator (mesh).

| With the staked key | Image | Votes landing from AWS after |
|---|---|---|
| Key given up by hand, server already caught up | standard | 22 s |
| Key given up by hand, cold start | fast | 44 s |
| **Validator killed with SIGKILL, cold start** | fast | **41 s** |

The key went back to the original validator after each test. With throwaway keys, a new server caught up 25 to 38 s after the
order with the fast image, and after 102 to 105 s with the standard image. The guard ran for 24 hours in watch-only mode,
across an epoch change: its only alarm was a real 13 s internet outage, which is why it now waits 30 s.

After a takeover the emergency server is a normal Firedancer validator, but without a Jito block engine: its blocks earn
fees and no bundle tips. Not seen in a test yet: a real crash with the standard
image, a leader turn on the emergency server, and an epoch change during a takeover.

## RPC servers
A takeover needs two RPC servers that are up to date and agree. If fewer are, the countdown starts again from zero, so
with only two servers one hiccup delays a takeover. Use three or more, from different providers.

The watcher sends every server in `rpc` two requests per second, about 5 million requests a month each. Put servers with a
paid or limited plan in `rpcBackup` instead: they are asked every 30 seconds while all is well (about 175,000 requests a month),
and every second as soon as votes are missing for 2 seconds or too few of the others are up to date.

    "rpc": ["https://api.mainnet-beta.solana.com", "<ANOTHER_PUBLIC_RPC_URL>"],
    "rpcBackup": ["<PRIVATE_RPC_URL_1>", "<PRIVATE_RPC_URL_2>"],

Run `./ocs deploy` after a change. URLs with an API key are stored in your AWS account, in the settings of the watcher and
the emergency server. Do not limit such a key to the IP address of your validator: the requests come from AWS.

## Every day
`./ocs status` and `./ocs log` show what is going on. During an outage the log also says why a countdown restarted. **Run `./ocs pause 2h` before you restart or move your validator**,
and stop the guard (`systemctl stop ocs-guard`) if votes will be missing for more than 30 seconds.

**With [on-demand-standby](https://github.com/SolanaVault/on-demand-standby) (`ods`):** set `OCS_PAUSE_CMD` (`ocs pause hold`) and
`OCS_RESUME_CMD` (`ocs resume`) in its `ods.conf`. It then pauses OCS around every move, and does not give the key back by
itself after a crash (`AUTO_RESTAKE`) while the guard is installed. Without that, both could give out the key at once.
Any other tool that gives your validator the staked key by itself must be switched off.

**Updating OCS:** run `./ocs deploy` first and `sudo guard/install.sh` second. The guard must never wait longer than the
watcher expects.

## After a takeover
Your old validator must not get the staked key back by itself. Repair it, start it on its junk key, let it catch up. Then:

    sudo python3 -I /opt/ocs/guard/ocs_guard.py /etc/ocs/guard.json --rearm
    ./ocs return --history <FILE> --then "<COMMAND THAT GIVES YOUR VALIDATOR THE STAKED KEY AND THIS VOTE HISTORY>"
    ./ocs reset
    ./ocs mode auto

Firedancer takes the file with `set-identity <KEY> --vote-history-file <FILE>`. Agave reads it from its ledger folder:
save it there as `vote_history-<STAKED_IDENTITY_PUBKEY>.bin`, then run `agave-validator set-identity`.
Start the guard's clock (`--rearm`) and `return` within 30 seconds, or the guard gives the key up again.

## Where your key lives
The staked key is encrypted in AWS Secrets Manager, in your account. Only the role of the emergency server may read it; there
it stays in memory. The weak spot is an administrator of the AWS account, or anyone who steals the AWS access key you deploy
with: they can deploy other rules and get at the key. OCS does not need that access key for a takeover, so do not leave it
on a disk: [svi](https://github.com/SolanaVault/sealed-validator-identity) can seal it. You need it again for every `ocs` command.

## Costs
Always: one t4g.nano with a public address, a small table, one secret, one alarm; about 11 dollars a month. In an
emergency or drill: a server with 96 vCPUs, billed per second while it runs. In Frankfurt (December 2026) an i7i.24xlarge
costs $10.80 an hour, plus an estimated $4-8 an hour for traffic while it votes. A drill costs an estimated $1-2, an
image build less. Check today's prices for `instanceTypes` in your region. `maxOrdersPerDay` limits the orders (an order cancelled within two minutes, because the votes came back, does not count; at most 20 of those a day), and a server without a claim deletes itself after an hour.

## Parts
| Folder | What |
|---|---|
| `setup/` | the one-time AWS role, bucket and permission limits |
| `cdk/` | everything else in AWS |
| `watcher/` | watches the votes, orders servers, writes the claim. Cannot read the key |
| `image/` | builds the server image; `boot/ocs_agent.py` takes the key after the claim |
| `guard/` | runs on your validator, gives up the staked key when votes stop landing |
| `ocs` | the command |
| `tests/` | `python3 -m unittest discover -s tests` (needs python3-cryptography) |

`python3 tools/observe.py <VOTE_ACCOUNT> 60 <RPC_URL> <RPC_URL>` shows, without any AWS, the longest pauses between your
votes and what OCS would have done.
