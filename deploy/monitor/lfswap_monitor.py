#!/usr/bin/env python3
"""Watches Lightning Fork Swap and sends an alert when something needs the
operator. Run every few minutes by cron (/etc/cron.d/lfswap-monitor); safe to
run by hand. Python 3 standard library only.

Configuration, from deploy/.env (all optional):

  ALERT_WEBHOOK_URL       where alerts go; without it they are only printed
  ALERT_WEBHOOK_KIND      discord, slack (also Mattermost), telegram, ntfy or
                          json (default json: {"title", "text", "alerts"})
  ALERT_TELEGRAM_CHAT_ID  the chat, for telegram (the URL carries the token:
                          https://api.telegram.org/bot<token>/sendMessage)
  MONITOR_MIN_WALLET_SAT  alert when the on-chain wallet holds less
  MONITOR_MIN_PEERS       alert when lnd has fewer peers (default 1)
  MONITOR_MAX_TIP_AGE_MIN alert when the newest block is older (default 120)
  MONITOR_REPEAT_HOURS    repeat an alert that is still true (default 6)
  MONITOR_HEARTBEAT_HOURS a message that the monitor runs (default 24, 0 off)
  MONITOR_BOOT_GRACE_MIN  after the host boots, hold alerts this long while
                          Knots, lnd and the backend start (default 15)
  DONATION_ADDRESS        set: also watch the donation services, and report
                          donations sent without replay protection
  MONITOR_SHA256_MAX_SAT  alert when the SHA256-donation wallet holds more
                          on the SHA256 chain (default 5,000,000)
  MONITOR_DONATIONS_STALE_MINUTES
                          alert when the donation watcher has not completed
                          a pass for this long (default 30)

State (what was sent, where the logs were read up to) is kept in
$LFSWAP_ROOT/monitor/state.json.

  MONITOR_MIN_OUTBOUND_SAT alert when lnd can send less over its channels
  MONITOR_MIN_INBOUND_SAT  alert when lnd can receive less over its channels

  lfswap_monitor.py           check once, send what is new
  lfswap_monitor.py --test    send a test alert and exit
  lfswap_monitor.py --dry-run check once, print, send nothing, keep no state
  lfswap_monitor.py --report [--days N] [--send]
                              balances, what each kind of swap can take now,
                              swaps and fees over N days (default 7) and in
                              all, and what telemetry says about sizing;
                              --send also sends it to the webhook
  lfswap_monitor.py --analysis [--days N]
                              findings from the telemetry over N days
                              (default 30): needs, flows, refusals, channels
  lfswap_monitor.py --export TABLE
                              a telemetry table as CSV on stdout (snapshot,
                              channel_snapshot, event, swap, terms_change,
                              daily)

Each run also records telemetry for sizing decisions in
$LFSWAP_ROOT/telemetry/telemetry.db (lfswap_telemetry.py); MONITOR_TELEMETRY=off
turns that off.
"""

import datetime
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lfswap_telemetry  # noqa: E402

DEPLOY = os.environ.get("LFSWAP_DEPLOY", "/opt/lfswap/deploy")

SERVICES = ["knots", "shim", "tor", "lnd", "postgres", "boltz", "graph"]
# Watched once a donation address is set (DONATION_ADDRESS in .env)
DONATION_SERVICES = ["donations-worker", "donations-api"]
# And once channel donations are on (CHANNEL_DONATIONS=on)
CHANNEL_SERVICES = ["donations-channels", "donations-guard"]
# And SHA256-chain donations (SHA256_DONATIONS=on)
SHA256_SERVICES = ["donations-sha256"]
# Its log lines that need a person (the worker marks them)
SHA256_LOG_PATTERNS = [r"\bALERT:"]

# Lines in the backend's log that need a person. Each is reported once, when
# it first appears.
LOG_PATTERNS = [
    # A lockup may be on chain while the swap is not recorded as locked up
    r"may have been broadcast before this error",
    r"Not locking up .* could not check whether",
    r"was already locked up in .* recording it",
    r"which the wallet sent without it being recorded",
    r"Not expiring Reverse Swap .* yet",
    # Reverse swaps: an HTLC that would not outlast the lockup, a late lockup
    r"Cancelling hold invoice of Reverse Swap .* its HTLC expires",
    r"Cancelling hold invoice of Reverse Swap .* paid in \d+ parts",
    # A refund that does not confirm, or could not be sent again
    r"is not confirmed \d+ blocks after the swap's timeout",
    r"Could not send refund .* again",
    r"Not acting on confirmed server lockup transaction .* because it is",
    r"Could not settle invoice of",
    # Submarine swaps
    r"was paid but not claimed",
    r"Claim of .* failed",
    r"Batch claim .* failed",
    r"Abandoning Swap",
    r"may still have it in flight",
    r"Prevented .* from paying an invoice because it already signed a refund",
    r"Prevented .* lockup",
    r"Not rolling back Swap",
    r"refused a coinbase|coinbase lockups are not accepted",
    # The chain and the node
    r"Stopping:",
    r"chain identity",
    r"lagged behind",
    r"has no subscriber",
    r"Could not initialize Boltz",
]

# The same for the txindex shim
SHIM_LOG_PATTERNS = [
    r"index has not synced",
]

ANSI = re.compile(r"\x1b\[[0-9;]*m")


def load_env(path):
    env = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                env[key.strip()] = value.strip().strip("'\"")
    except FileNotFoundError:
        pass
    return env


def number(env, key, default):
    value = env.get(key, "")
    if value == "":
        return default
    try:
        return float(value)
    except ValueError:
        return default


class Alert:
    """One thing that is wrong. `key` identifies it from run to run."""

    def __init__(self, key, text, event=False):
        self.key = key
        self.text = text
        # An event is reported once; a condition until it clears
        self.event = event

    def __repr__(self):
        return f"Alert({self.key!r}, {self.text!r})"


class Runner:
    """Runs commands; replaced by a fake in the tests."""

    def __init__(self, deploy):
        self.deploy = deploy

    def run(self, args, timeout=60):
        result = subprocess.run(
            args,
            cwd=self.deploy,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"{' '.join(args[:6])}: exit {result.returncode}: "
                f"{(result.stderr or result.stdout).strip()[:300]}"
            )
        return result.stdout

    def compose(self, *args, timeout=60):
        return self.run(["docker", "compose", *args], timeout=timeout)

    def read(self, path):
        with open(path) as f:
            return f.read()

    def read_bytes(self, path):
        with open(path, "rb") as f:
            return f.read()

    def mtime(self, path):
        return os.stat(path).st_mtime

    def dir_size(self, path):
        total = 0
        for entry in os.scandir(path):
            if entry.is_file(follow_symlinks=False):
                total += entry.stat(follow_symlinks=False).st_size
        return total

    def disk_usage(self, path):
        return shutil.disk_usage(path)

    def http_get(self, url):
        with urllib.request.urlopen(url, timeout=20) as response:
            return response.read().decode()

    def http_answers(self, url, timeout=10):
        """Whether anything answers HTTP at url in time, even with an error"""
        try:
            with urllib.request.urlopen(url, timeout=timeout):
                return True
        except urllib.error.HTTPError:
            return True
        except (urllib.error.URLError, OSError):
            return False


class Monitor:
    def __init__(self, runner, env, now, network="mainnet"):
        self.runner = runner
        self.env = env
        self.now = now
        self.network = network
        self.alerts = []
        self.height = None

    def add(self, key, text, event=False):
        self.alerts.append(Alert(key, text, event))

    def knots(self, *args):
        return self.runner.compose(
            "exec", "-T", "knots", "bitcoin-cli", "-datadir=/data", *args
        )

    def lncli(self, *args):
        return self.runner.compose(
            "exec", "-T", "lnd", "lncli", f"--network={self.network}", *args
        )

    def donations_on(self):
        return bool(self.env.get("DONATION_ADDRESS"))

    def channels_on(self):
        return self.env.get("CHANNEL_DONATIONS") == "on"

    def sha256_on(self):
        return self.env.get("SHA256_DONATIONS") == "on"

    def psql(self, query, database="boltz"):
        out = self.runner.compose(
            "exec", "-T", "postgres", "psql", "-U", "boltz", "-d", database,
            "-At", "-F", "|", "-c", query,
        )
        return [line.split("|") for line in out.splitlines() if line]

    # --- checks -----------------------------------------------------------

    def check_containers(self):
        out = self.runner.compose("ps", "--all", "--format", "json")
        # One object per line, or one array, depending on the compose version
        rows = []
        for line in out.splitlines():
            line = line.strip()
            if not line:
                continue
            parsed = json.loads(line)
            rows.extend(parsed if isinstance(parsed, list) else [parsed])
        state = {row.get("Service"): row.get("State") for row in rows}
        services = SERVICES + (DONATION_SERVICES if self.donations_on()
                               else []) + (CHANNEL_SERVICES
                                           if self.channels_on() else []) + (
            SHA256_SERVICES if self.sha256_on() else [])
        for service in services:
            if state.get(service) != "running":
                self.add(
                    f"container:{service}",
                    f"Container {service} is {state.get(service) or 'missing'}",
                )

    def check_chain(self):
        info = json.loads(self.knots("getblockchaininfo"))
        self.height = info["blocks"]
        if info["headers"] - info["blocks"] > 2:
            self.add(
                "chain:behind",
                f"Knots is {info['headers'] - info['blocks']} blocks behind "
                f"the headers it knows (at {info['blocks']})",
            )
        header = json.loads(self.knots("getblockheader", info["bestblockhash"]))
        age_min = (self.now.timestamp() - header["time"]) / 60
        max_age = number(self.env, "MONITOR_MAX_TIP_AGE_MIN", 120)
        if age_min > max_age:
            self.add(
                "chain:stale",
                f"No new block for {age_min:.0f} minutes (tip {info['blocks']})",
            )

        for tip in json.loads(self.knots("getchaintips")):
            # A branch of two or more blocks that lost: a reorganisation as
            # deep as the confirmations a lockup needs comes close to them
            if tip["status"] in ("valid-fork", "valid-headers") and tip[
                "branchlen"
            ] >= 2 and self.height - tip["height"] < 1000:
                self.add(
                    f"chain:fork:{tip['hash']}",
                    f"A {tip['branchlen']}-block branch at height "
                    f"{tip['height']} lost to the active chain "
                    f"(status {tip['status']}): check the swaps of those blocks",
                    event=True,
                )

    def check_wallet(self):
        floor = number(self.env, "MONITOR_MIN_WALLET_SAT", None)
        balances = json.loads(self.knots("-rpcwallet=boltz", "getbalances"))
        trusted = round(balances["mine"]["trusted"] * 100_000_000)
        if floor is not None and trusted < floor:
            self.add(
                "wallet:low",
                f"On-chain wallet holds {trusted:,} sat, below {int(floor):,}",
            )

    def check_lnd(self):
        info = json.loads(self.lncli("getinfo"))
        if not info.get("synced_to_chain"):
            self.add("lnd:unsynced", "lnd is not synced to the chain")
        min_peers = number(self.env, "MONITOR_MIN_PEERS", 1)
        if info.get("num_peers", 0) < min_peers:
            self.add(
                "lnd:peers",
                f"lnd has {info.get('num_peers', 0)} peers "
                f"(alert below {int(min_peers)})",
            )
        balance = json.loads(self.lncli("channelbalance"))
        local = int(balance.get("local_balance", {}).get("sat", 0))
        remote = int(balance.get("remote_balance", {}).get("sat", 0))
        for key, have, side, swaps in (
            ("MONITOR_MIN_OUTBOUND_SAT", local, "send", "submarine"),
            ("MONITOR_MIN_INBOUND_SAT", remote, "receive", "reverse"),
        ):
            floor = number(self.env, key, None)
            if floor is not None and have < floor:
                self.add(
                    f"lnd:liquidity:{side}",
                    f"lnd can {side} only {have:,} sat over its channels "
                    f"(alert below {int(floor):,}): {swaps} swaps are "
                    "limited to that",
                )

        height = info.get("block_height") or self.height
        channels = json.loads(self.lncli("listchannels"))["channels"]
        for channel in channels:
            for htlc in channel.get("pending_htlcs", []):
                left = int(htlc["expiration_height"]) - int(height)
                # lnd cancels a held invoice 18 blocks before; an HTLC this
                # close was not cancelled, or is an outgoing one stuck
                if left <= 24:
                    self.add(
                        f"lnd:htlc:{htlc['hash_lock']}",
                        f"{'Incoming' if htlc['incoming'] else 'Outgoing'} "
                        f"HTLC {htlc['hash_lock'][:16]}... on channel "
                        f"{channel.get('scid_str') or channel['chan_id']} "
                        f"expires in {left} blocks",
                    )

    def check_pairs(self):
        # The backend serves no pairs when it has no Lightning node, which
        # happens when lnd was still starting as it started
        for kind in ("submarine", "reverse"):
            pairs = json.loads(self.runner.http_get(
                f"http://127.0.0.1:9001/v2/swap/{kind}"))
            if not pairs.get("BTC", {}).get("BTC"):
                self.add(
                    f"api:pairs:{kind}",
                    f"The API offers no {kind} swaps (is the backend "
                    "connected to lnd? docker compose restart boltz)",
                )

    def check_sidecar(self):
        # The sidecar (boltzr) serves the WebSocket, rescue and restore, and
        # the backend asks it about every new swap and payment: when it
        # stops answering (it spun at full CPU after lnd restarted, before
        # 2026-12), no swap can be created, yet the pairs still answer
        if not self.runner.http_answers(
                "http://127.0.0.1:9005/v2/swap/submarine/stats/BTC/BTC"):
            self.add(
                "api:sidecar",
                "The backend's sidecar does not answer: new swaps and "
                "payments wait on it (docker compose restart boltz)",
            )

    def check_swaps(self):
        height = self.height
        if height is not None:
            for swap_id, status, timeout in self.psql(
                'SELECT id, status, "timeoutBlockHeight" FROM "reverseSwaps" '
                "WHERE status IN ('transaction.mempool', "
                "'transaction.confirmed') "
                f'AND "timeoutBlockHeight" - {int(height)} <= 30'
            ):
                self.add(
                    f"reverse:near-timeout:{swap_id}",
                    f"Reverse swap {swap_id} is {status} with "
                    f"{int(timeout) - height} blocks to its timeout and the "
                    "user has not claimed",
                )

        for swap_id, age in self.psql(
            "SELECT id, round(extract(epoch FROM now() - \"updatedAt\") / 60) "
            "FROM swaps WHERE status = 'invoice.pending' "
            "AND \"updatedAt\" < now() - interval '1 hour'"
        ):
            self.add(
                f"submarine:pending:{swap_id}",
                f"Submarine swap {swap_id} has been paying its invoice for "
                f"{age} minutes",
            )

        for table in ("swaps", '"reverseSwaps"'):
            for swap_id, age in self.psql(
                "SELECT id, round(extract(epoch FROM now() - \"updatedAt\") "
                f"/ 60) FROM {table} WHERE status = "
                "'transaction.claim.pending' "
                "AND \"updatedAt\" < now() - interval '30 minutes'"
            ):
                self.add(
                    f"claim:pending:{swap_id}",
                    f"Swap {swap_id} has waited {age} minutes for its claim",
                )

        for swap_id, status in self.psql(
            'SELECT s.id, s.status FROM "lightningPayments" p '
            'JOIN swaps s ON s."preimageHash" = p."preimageHash" '
            "WHERE p.status = 1 AND s.status NOT IN ('invoice.paid', "
            "'transaction.claim.pending', 'transaction.claimed')"
        ):
            self.add(
                f"submarine:paid-not-claimed:{swap_id}",
                f"Submarine swap {swap_id} was paid but is {status}: claim "
                "its lockup",
            )

    def check_donations(self):
        """The donation watcher still works, and donations that were sent
        without replay protection, or were replayed, reach Paul once."""
        if not self.donations_on():
            return
        rows = self.psql("SELECT value FROM worker_state "
                         "WHERE key = 'last_pass'", "donations")
        last = None
        if rows:
            try:
                last = datetime.datetime.fromisoformat(
                    rows[0][0].replace("Z", "+00:00"))
            except ValueError:
                pass
        stale = number(self.env, "MONITOR_DONATIONS_STALE_MINUTES", 30)
        if last is None or (self.now - last).total_seconds() > stale * 60:
            self.add(
                "donations:stale",
                "The donation watcher has not completed a pass "
                + (f"since {last:%Y-%m-%d %H:%M} UTC" if last else "yet")
                + ": donations are not being checked for replay protection",
            )

        # Each found within the last 3 days; events are remembered for a
        # week, so each is sent once
        for txid, amount, addresses in self.psql(
            "SELECT txid, amount_sat, array_to_string(at_risk_addresses, ' ') "
            "FROM replay_checks WHERE verdict = 'at_risk' "
            "AND first_seen > now() - interval '3 days'", "donations"
        ):
            self.add(
                f"donation:at-risk:{txid}",
                f"Donation {txid} ({sats(amount)}) was sent without replay "
                "protection: the donor's coins at "
                f"{' '.join(short_address(a) for a in addresses.split()) or 'their addresses'}"
                " can be copied to the "
                "SHA256 chain. Watch it with: donations replay show "
                f"{txid}",
                event=True,
            )
        # A replayed donation is final and not checked again: last_checked
        # is when the replay was found
        for txid, amount, height in self.psql(
            "SELECT txid, amount_sat, coalesce(replayed_height, 0) "
            "FROM replay_checks WHERE verdict = 'replayed' "
            "AND last_checked > now() - interval '3 days'", "donations"
        ):
            self.add(
                f"donation:replayed:{txid}",
                f"Donation {txid} ({sats(amount)}) was replayed on the "
                f"SHA256 chain (height {height}): the service now holds "
                "that donor's SHA256-chain coins at the donation address. "
                "Return them if the donor asks and proves ownership "
                "(OPERATING.md, Donations)",
                event=True,
            )
        for txid, amount in self.psql(
            "SELECT txid, amount_sat FROM replay_checks "
            "WHERE verdict = 'unknown' "
            "AND first_seen < now() - interval '1 day' "
            "AND first_seen > now() - interval '4 days'", "donations"
        ):
            self.add(
                f"donation:unknown:{txid}",
                f"Donation {txid} ({sats(amount)}) could not be judged for "
                "replay protection in a day: look at it with donations "
                f"replay show {txid}",
                event=True,
            )

    def check_sha256_donations(self):
        """The SHA256-donation worker passes; each donation, forward and copy
        reaches Paul once; what the SHA256 chain gave is not left to pile up
        in a hot wallet."""
        if not self.sha256_on():
            return
        rows = self.psql("SELECT value FROM sha256_settings "
                         "WHERE key = 'last_pass'", "donations")
        last = None
        if rows:
            try:
                last = datetime.datetime.fromisoformat(
                    rows[0][0].replace("Z", "+00:00"))
            except ValueError:
                pass
        if last is None or (self.now - last).total_seconds() > 15 * 60:
            self.add(
                "sha256:stale",
                "The SHA256-donation worker has not completed a pass "
                + (f"since {last:%Y-%m-%d %H:%M} UTC" if last else "yet")
                + ": deposits are not being looked for, nor passed on",
            )
        for request, txid, vout, amount in self.psql(
            "SELECT request_id, txid, vout, value_sat FROM sha256_deposits "
            "WHERE chain = 'sha256' AND state = 'confirmed' "
            "AND first_seen > now() - interval '3 days'", "donations"
        ):
            self.add(
                f"sha256:donation:{txid}:{vout}",
                f"SHA256-chain donation of {sats(amount)} ({txid}:{vout}, "
                f"request {request})",
                event=True,
            )
        for txid, amount, dest, state, error in self.psql(
            "SELECT txid, amount_sat, dest, state, error FROM sha256_forwards "
            "WHERE created_at > now() - interval '3 days'", "donations"
        ):
            if state == "failed":
                self.add(
                    f"sha256:forward-failed:{txid}",
                    f"A forward of {sats(amount)} to {short_address(dest)} was refused by "
                    f"our node ({error}); its coins wait for the next pass",
                    event=True,
                )
            else:
                self.add(
                    f"sha256:forward:{txid}",
                    f"Passed on {sats(amount)} of BLAKE2b coins to {short_address(dest)} "
                    f"({txid})",
                    event=True,
                )
        for txid, amount, dest, state, error in self.psql(
            "SELECT txid, amount_sat, dest, state, error FROM sha256_sweeps "
            "WHERE created_at > now() - interval '3 days'", "donations"
        ):
            if state == "failed":
                self.add(
                    f"sha256:sweep-failed:{txid}",
                    f"A sweep of {sats(amount)} to {dest} was not relayed "
                    f"({error}); its coins wait for the next one",
                    event=True,
                )
            else:
                self.add(
                    f"sha256:sweep:{txid}",
                    f"Swept {sats(amount)} of SHA256-chain donations to "
                    f"{dest} ({txid})",
                    event=True,
                )
        for request, txid in self.psql(
            "SELECT request_id, txid FROM sha256_deposits "
            "WHERE chain = 'sha256' AND copy_state = 'copied' "
            "AND first_seen > now() - interval '3 days'", "donations"
        ):
            self.add(
                f"sha256:copied:{txid}",
                f"Copied {txid} to the BLAKE2b chain (request {request}, "
                "asked for with its inputs' proofs)",
                event=True,
            )
        # Held on the SHA256 chain: donations not yet locked, and locks'
        # outputs not yet swept
        rows = self.psql(
            "SELECT coalesce((SELECT sum(value_sat) FROM sha256_deposits "
            "WHERE chain = 'sha256' AND state = 'confirmed'), 0) + "
            "coalesce((SELECT sum(value_sat) FROM sha256_locks "
            "WHERE state <> 'failed' AND sweep_id IS NULL), 0)", "donations")
        held = int(rows[0][0]) if rows else 0
        limit = number(self.env, "MONITOR_SHA256_MAX_SAT", 5_000_000)
        if held > limit:
            self.add(
                "sha256:balance",
                f"The SHA256-donation wallet holds {sats(held)} on the SHA256 "
                f"chain, above {sats(limit)}: move it to cold storage "
                "(OPERATING.md, SHA256-chain donations)",
            )

    def check_channel_donations(self):
        """The channel worker works; orders are not stuck; and every channel
        we opened as a donation is one, with nothing pushed."""
        if not self.channels_on():
            return
        db = "donations"
        rows = self.psql("SELECT value FROM channel_settings "
                         "WHERE key = 'last_pass'", db)
        last = None
        if rows:
            try:
                last = datetime.datetime.fromisoformat(
                    rows[0][0].replace("Z", "+00:00"))
            except ValueError:
                pass
        if last is None or (self.now - last).total_seconds() > 600:
            self.add("channels:stale",
                     "The channel donation worker has not completed a pass "
                     + (f"since {last:%Y-%m-%d %H:%M} UTC" if last else "yet")
                     + " (lnd, the guard or the database)")
        for order, state, minutes in self.psql(
            "SELECT id, state, round(extract(epoch FROM now() - updated_at) "
            "/ 60) FROM channel_orders WHERE state IN ('payment_confirmed', "
            "'connecting', 'opening') AND updated_at < now() - interval "
            "'30 minutes'", db):
            self.add(f"channels:stuck:{order}",
                     f"Channel donation {order} has been {state} for "
                     f"{minutes} minutes")
        for order, minutes in self.psql(
            "SELECT id, round(extract(epoch FROM now() - updated_at) / 60) "
            "FROM channel_orders WHERE state = 'funding_broadcast' AND "
            "funding_confs = 0 AND updated_at < now() - interval '6 hours'",
                db):
            self.add(f"channels:unconfirmed:{order}",
                     f"Channel donation {order}: its funding transaction is "
                     f"unconfirmed after {minutes} minutes (bump it: "
                     "lncli wallet bumpfee)")
        unpaid = self.psql(
            "SELECT count(*) FROM channel_orders WHERE state IN ('new', "
            "'awaiting_payment') AND received_sat = 0", db)
        if unpaid and int(unpaid[0][0]) >= 50:
            self.add("channels:budget",
                     f"{unpaid[0][0]} channel donations wait unpaid (of 100 "
                     "allowed): each holds an lnd address")
        for order, code in self.psql(
            "SELECT id, error_code FROM channel_orders WHERE state = "
            "'needs_attention' AND attention_since > now() - interval "
            "'3 days'", db):
            self.add(f"channels:attention:{order}",
                     f"Channel donation {order} waits for the donor ({code})",
                     event=True)

        # The invariant: a channel with a donation memo belongs to that
        # order; none of ours pushed anything
        orders = dict(self.psql("SELECT id, coalesce(channel_point, '') "
                                "FROM channel_orders", db))
        channels = json.loads(self.lncli("listchannels"))["channels"]
        pending = json.loads(self.lncli("pendingchannels")).get(
            "pending_open_channels", [])
        ours = [(c.get("channel_point"), c.get("memo", ""),
                 int(c.get("push_amount_sat", 0) or 0))
                for c in channels if c.get("initiator")]
        ours += [(p["channel"].get("channel_point"),
                  p["channel"].get("memo", ""), 0) for p in pending
                 if p["channel"].get("initiator") == "INITIATOR_LOCAL"]
        for point, memo, push in ours:
            if push:
                self.add(f"channels:push:{point}",
                         f"Channel {point} was opened by us with "
                         f"{push:,} sat pushed to the peer: if you did not "
                         "do it, stop channel donations and look",
                         event=True)
            if memo.startswith("donation:"):
                order = memo[len("donation:"):]
                if orders.get(order) != point:
                    self.add(f"channels:unknown:{point}",
                             f"Channel {point} says it is donation {order}, "
                             "which has no such channel: stop channel "
                             "donations (COMPOSE_PROFILES) and look",
                             event=True)

    def check_logs(self, since):
        watched = [
            ("boltz", "Backend", LOG_PATTERNS),
            ("shim", "Shim", SHIM_LOG_PATTERNS),
        ]
        if self.sha256_on():
            watched.append(("donations-sha256", "SHA256 donations",
                            SHA256_LOG_PATTERNS))
        for service, label, patterns in watched:
            out = self.runner.compose(
                "logs", "--no-color", "--no-log-prefix", "--since", since,
                service, timeout=120,
            )
            compiled = [re.compile(p, re.IGNORECASE) for p in patterns]
            # One alert per pattern and run, not per line: a burst of one
            # warning (2,500 "lagged behind" while Knots revalidated, on
            # 2026-12-02) made 2,500 alerts and flooded the chat
            matched = {}
            for line in out.splitlines():
                line = ANSI.sub("", line).strip()
                for index, pattern in enumerate(compiled):
                    if pattern.search(line):
                        matched.setdefault(index, []).append(line)
                        break
            for index, lines in sorted(matched.items()):
                first = lines[0]
                digest = hashlib.sha256(
                    f"{service}:{index}:{first}".encode()).hexdigest()[:16]
                more = (f" (and {len(lines) - 1} more like it)"
                        if len(lines) > 1 else "")
                self.add(f"log:{digest}", f"{label}: {first[:400]}{more}",
                         event=True)

    def check_host(self, root):
        usage = self.runner.disk_usage("/")
        used = usage.used / usage.total
        if used > 0.9:
            self.add(
                "host:disk",
                f"Disk {used:.0%} full ({usage.free / 2**30:.1f} GiB free)",
            )
        # Knots compacts its UTXO database by writing it anew: it needs about
        # its size free, or it stops halfway with the disk full (2026-10-16)
        try:
            chainstate = self.runner.dir_size(
                os.path.join(root, "knots", "data", "chainstate"))
        except OSError:
            chainstate = 0
        if chainstate and usage.free < chainstate + 2 * 2**30:
            self.add(
                "host:compaction",
                f"Only {usage.free / 2**30:.1f} GiB free; Knots' chainstate is "
                f"{chainstate / 2**30:.1f} GiB and may need as much again to "
                "compact (it stops, and swaps with it, when the disk fills)",
            )
        for kind in ("io", "memory"):
            try:
                text = self.runner.read(f"/proc/pressure/{kind}")
            except OSError:
                continue
            match = re.search(r"full avg10=\S+ avg60=\S+ avg300=(\S+)", text)
            if match and float(match.group(1)) > 10:
                self.add(
                    f"host:pressure:{kind}",
                    f"The host stalls on {kind}: {match.group(1)}% of the last "
                    "5 minutes with every task waiting (Knots, lnd and the "
                    "backend slow down or time out)",
                )

    def check_graph(self, root):
        """The network sky's generator has looked at the graph within the
        hour (it does every 10 minutes)."""
        path = os.path.join(root, "graph", "meta.json")
        try:
            meta = json.loads(self.runner.read(path))
            checked = datetime.datetime.fromisoformat(
                meta["checkedAt"].replace("Z", "+00:00"))
        except (OSError, ValueError, KeyError, TypeError):
            self.add("graph:missing",
                     "The network sky has no meta.json yet (the graph "
                     "service)")
            return
        age = (self.now - checked).total_seconds()
        if age > 3600:
            self.add("graph:stale",
                     f"The network sky was last refreshed {age / 3600:.1f} "
                     "hours ago (docker compose logs graph)")

    def check_backup(self, root):
        scb = f"{root}/lnd/data/chain/bitcoin/{self.network}/channel.backup"
        copy = f"{root}/secrets/channel.backup"
        try:
            live = self.runner.read_bytes(scb)
        except OSError:
            return
        try:
            saved = self.runner.read_bytes(copy)
        except OSError:
            saved = None
        if live != saved:
            # The hourly copy runs at minute 17; give it two chances
            mtime = self.runner.mtime(scb)
            if self.now.timestamp() - mtime > 2.5 * 3600:
                self.add(
                    "backup:channel",
                    "lnd's channel.backup changed more than two hours ago and "
                    "the copy in secrets/ is not the same: check "
                    "/etc/cron.d/lfswap-backup",
                )

    def check_jobs(self, root):
        """The unattended jobs did their work: the retention job succeeded
        within two days (when on), the access log's tag key was replaced
        within 26 hours, and the rebalancer is not blocked."""
        now = self.now.timestamp()
        if self.env.get("RETENTION_MODE") == "on":
            path = os.path.join(root, "retention", "last-success")
            try:
                age = now - self.runner.mtime(path)
            except OSError:
                age = None
            if age is None or age > 2 * 86400:
                self.add(
                    "jobs:retention",
                    "The retention job has not succeeded "
                    + ("yet" if age is None else
                       f"for {age / 86400:.1f} days")
                    + f": see {root}/retention/retention.log")
        try:
            key_age = now - self.runner.mtime(TAG_KEY_FILE)
        except OSError:
            key_age = None
        if key_age is not None and key_age > 26 * 3600:
            self.add(
                "jobs:log-key",
                f"The access log's tag key is {key_age / 3600:.0f} hours "
                "old: scripts/log-key.sh did not replace it (tags of "
                "different days can be linked until it does)")
        try:
            state = json.loads(
                self.runner.read(os.path.join(root, "rebalance",
                                              "state.json")))
        except (OSError, ValueError):
            state = {}
        if isinstance(state, dict) and state.get("blocked"):
            self.add(
                "jobs:rebalance-blocked",
                "The rebalancer is blocked (a move conflicted with another "
                f"transaction: {str(state['blocked'])[:80]}); see "
                "OPERATING.md \"Automatic moves\" to clear it")

    def check_certificate(self, domain):
        if not domain:
            return
        path = f"/etc/letsencrypt/live/{domain}/fullchain.pem"
        try:
            out = self.runner.run(
                ["openssl", "x509", "-enddate", "-noout", "-in", path]
            )
        except (OSError, RuntimeError):
            return
        end = datetime.datetime.strptime(
            out.strip().split("=", 1)[1], "%b %d %H:%M:%S %Y %Z"
        ).replace(tzinfo=datetime.timezone.utc)
        days = (end - self.now).total_seconds() / 86400
        if days < 14:
            self.add(
                "host:certificate",
                f"The TLS certificate for {domain} expires in {days:.0f} days "
                "(certbot renews at 30)",
            )

    def run_all(self, since, root, domain):
        checks = [
            ("containers", self.check_containers),
            ("chain", self.check_chain),
            ("wallet", self.check_wallet),
            ("lnd", self.check_lnd),
            ("pairs", self.check_pairs),
            ("sidecar", self.check_sidecar),
            ("swaps", self.check_swaps),
            ("donations", self.check_donations),
            ("channel donations", self.check_channel_donations),
            ("SHA256 donations", self.check_sha256_donations),
            ("logs", lambda: self.check_logs(since)),
            ("host", lambda: self.check_host(root)),
            ("backup", lambda: self.check_backup(root)),
            ("graph", lambda: self.check_graph(root)),
            ("certificate", lambda: self.check_certificate(domain)),
            ("jobs", lambda: self.check_jobs(root)),
        ]
        for name, check in checks:
            try:
                check()
            except Exception as error:  # a check that cannot run is an alert
                self.add(
                    f"check:{name}",
                    f"Could not check {name}: {str(error)[:300]}",
                )
        return self.alerts


# --- the report -------------------------------------------------------------

SUBMARINE_DONE = ("invoice.paid", "transaction.claim.pending",
                  "transaction.claimed")


TAG_KEY_FILE = "/etc/nginx/lfswap-tag-key.conf"


def sats(value):
    return f"{int(value):,} sat"


def short_address(address):
    """A donor's address in an alert: enough to recognise it, not the whole
    of it (alerts leave the host; the database has it in full)."""
    address = address.strip()
    return address if len(address) <= 14 else address[:10] + "…"


def report(monitor, days):
    """Balances, capacity and earnings, as lines of text."""
    m = monitor
    lines = []

    knots = json.loads(m.knots("-rpcwallet=boltz", "getbalances"))["mine"]
    hot = round(knots["trusted"] * 1e8)
    pending = round(knots.get("untrusted_pending", 0) * 1e8)
    lnd_chain = int(json.loads(m.lncli("walletbalance"))[
        "confirmed_balance"])
    balance = json.loads(m.lncli("channelbalance"))
    local = int(balance.get("local_balance", {}).get("sat", 0))
    remote = int(balance.get("remote_balance", {}).get("sat", 0))
    channels = json.loads(m.lncli("listchannels"))["channels"]
    active = sum(1 for c in channels if c.get("active"))
    pending_channels = json.loads(m.lncli("pendingchannels"))
    opening = len(pending_channels.get("pending_open_channels", []))

    lines.append("Balances")
    lines.append(f"  hot wallet (reverse lockups): {sats(hot)}"
                 + (f" (+{sats(pending)} unconfirmed)" if pending else ""))
    lines.append(f"  lnd on chain: {sats(lnd_chain)}")
    lines.append(f"  channels: {active} active of {len(channels)}"
                 + (f", {opening} opening" if opening else "")
                 + f"; can send {sats(local)}, can receive {sats(remote)}")
    lines.append(f"  total: {sats(hot + pending + lnd_chain + local)}")

    lines.append("What swaps can take now (before the pair limits)")
    lines.append(f"  submarine (chain to Lightning): up to {sats(local)}, "
                 "what lnd can send")
    lines.append(f"  reverse (Lightning to chain): up to "
                 f"{sats(min(hot, remote))}, the smaller of the hot wallet "
                 "and what lnd can receive")

    def swap_totals(since):
        cond = (f' AND "createdAt" >= now() - interval \'{int(since)} days\''
                if since else "")
        done = ", ".join(f"'{s}'" for s in SUBMARINE_DONE)
        sub = m.psql(
            "SELECT count(*), coalesce(sum(\"invoiceAmount\"), 0), "
            "coalesce(sum(fee), 0), coalesce(sum(\"minerFee\"), 0), "
            "coalesce(sum(\"routingFee\"), 0), "
            "coalesce(sum(\"onchainAmount\"), 0) FROM swaps "
            f"WHERE status IN ({done}){cond}")[0]
        rev = m.psql(
            "SELECT count(*), coalesce(sum(\"onchainAmount\"), 0), "
            "coalesce(sum(fee), 0), coalesce(sum(\"invoiceAmount\"), 0) "
            "FROM \"reverseSwaps\" "
            f"WHERE status = 'invoice.settled'{cond}")[0]
        # Every lockup costs its miner fee, claimed or refunded
        lockups = m.psql(
            "SELECT coalesce(sum(\"minerFee\"), 0) FROM \"reverseSwaps\" "
            f"WHERE \"transactionId\" IS NOT NULL{cond}")[0]
        return ([int(x) for x in sub], [int(x) for x in rev],
                int(lockups[0]))

    for label, since in ((f"Last {days} days", days), ("Since the start",
                                                       None)):
        sub, rev, lockup_fees = swap_totals(since)
        fees = sub[2] + rev[2]
        # Users pay the network fees in the quote, on top of the service fee:
        # what a swap brought in beyond what it paid out, less the service fee
        paid_by_users = (sub[5] - sub[1] - sub[2]) + (rev[3] - rev[1] - rev[2])
        spent = sub[3] + round(sub[4] / 1000) + lockup_fees
        gained = fees + paid_by_users - spent
        lines.append(label)
        lines.append(f"  submarine: {sub[0]} swaps, {sats(sub[1])} paid out")
        lines.append(f"  reverse: {rev[0]} swaps, {sats(rev[1])} locked up")
        lines.append(f"  service fees earned: {sats(fees)}")
        lines.append(f"  network fees: users paid {sats(paid_by_users)}, the "
                     f"service spent {sats(spent)} (claim and lockup miner "
                     "fees, Lightning routing fees)")
        if since:
            forwards = json.loads(m.lncli(
                "fwdinghistory", "--start_time", f"-{int(since)}d",
                "--max_events", "50000"))
            routed = sum(int(f.get("fee_msat", 0))
                         for f in forwards.get("forwarding_events", []))
            lines.append(f"  routing fees earned by lnd: "
                         f"{sats(round(routed / 1000))} "
                         f"({len(forwards.get('forwarding_events', []))} "
                         "forwards)")
            lines.append(f"  net: {sats(gained + round(routed / 1000))}")
        else:
            lines.append(f"  net (without routing income): "
                         f"{sats(gained)}")

    if m.donations_on():
        lines.extend(donation_lines(m, days))
    if m.channels_on():
        lines.extend(channel_donation_lines(m, days))
    return lines


def channel_donation_lines(m, days):
    """Channel donations: opened, open now, kept as general donations."""
    lines = ["Channel donations"]
    opened, capacity = m.psql(
        "SELECT count(*), coalesce(sum(capacity_sat), 0) FROM channel_orders "
        f"WHERE opened_at >= now() - interval '{int(days)} days'",
        "donations")[0]
    lines.append(f"  last {days} days: {int(opened)} opened, "
                 f"{sats(capacity)} of capacity")
    states = dict(m.psql("SELECT state, count(*) FROM channel_orders "
                         "GROUP BY state", "donations"))
    for state, text in (("open", "open now"),
                        ("funding_broadcast", "confirming"),
                        ("needs_attention", "waiting for the donor"),
                        ("retrying", "retrying"),
                        ("fell_back", "kept as general donations")):
        if int(states.get(state, 0)):
            lines.append(f"  {states[state]} {text}")
    return lines


def donation_lines(m, days):
    """Donations received, and any to look at for replay protection."""
    lines = ["Donations"]
    for label, cond in (
        (f"last {days} days",
         f"WHERE first_seen >= now() - interval '{int(days)} days'"),
        ("since the start", ""),
    ):
        count, total = m.psql(
            "SELECT count(*), coalesce(sum(amount_sat), 0) "
            f"FROM replay_checks {cond}", "donations")[0]
        lines.append(f"  {label}: {sats(total)} in {int(count)} "
                     + ("transaction" if int(count) == 1 else "transactions"))
    verdicts = dict(m.psql(
        "SELECT verdict, count(*) FROM replay_checks "
        "WHERE verdict IN ('at_risk', 'replayed', 'unknown') "
        "GROUP BY verdict", "donations"))
    for verdict, text in (
        ("at_risk", "sent without replay protection, still copyable"),
        ("replayed", "replayed on the SHA256 chain (donor coins held)"),
        ("unknown", "not judged (look at them)"),
    ):
        if int(verdicts.get(verdict, 0)):
            lines.append(f"  {verdicts[verdict]} {text}: donations replay "
                         f"list --{verdict.replace('_', '-')}")
    return lines


def rebalance_block(env, root, days, now, telemetry):
    """The on-chain rebalancer's moves, fees and time below the floors, when
    it runs (deploy/rebalance)."""
    if (env.get("REBALANCE_MODE") or "off") == "off":
        return []
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "rebalance"))
    import lfswap_rebalance
    state = lfswap_rebalance.load_state(
        os.path.join(root, "rebalance", "state.json"))
    lines = lfswap_rebalance.report_lines(state, days, now, telemetry, env)
    lines[0] += f" ({env['REBALANCE_MODE']})"
    return lines


def telemetry_path(root):
    return os.path.join(root, "telemetry", "telemetry.db")


def record_telemetry(monitor, env, root, since):
    """Records this run's telemetry; an alert when part of it failed."""
    if env.get("MONITOR_TELEMETRY", "on") == "off":
        return
    try:
        t = lfswap_telemetry.Telemetry(telemetry_path(root))
        try:
            failed = t.record(monitor, root)
            t.record_logs(monitor, since, "/var/log/nginx/access.log")
            t.record_terms(env, monitor.now.timestamp())
            t.rollup(monitor.now)
        finally:
            t.close()
    except Exception as error:  # noqa: BLE001 (never stops the monitor)
        failed = [f"database: {str(error)[:200]}"]
    if failed:
        monitor.add("check:telemetry",
                    "Telemetry could not read: " + "; ".join(failed)[:400])


# --- deciding what to send ------------------------------------------------


def plan(alerts, state, now, repeat_hours, heartbeat_hours):
    """What to send this run, and the state to keep. Conditions are sent when
    they appear, again every `repeat_hours` while they hold, and once more
    when they clear; events once."""
    t = now.timestamp()
    active = state.get("active", {})
    seen_events = state.get("events", {})
    new, repeated, cleared = [], [], []

    current = {}
    for alert in alerts:
        if alert.event:
            if alert.key not in seen_events:
                new.append(alert)
            seen_events[alert.key] = t
            continue
        current[alert.key] = alert.text
        previous = active.get(alert.key)
        if previous is None:
            new.append(alert)
            active[alert.key] = {"since": t, "sent": t, "text": alert.text}
        else:
            previous["text"] = alert.text
            if t - previous["sent"] >= repeat_hours * 3600:
                repeated.append(alert)
                previous["sent"] = t

    for key in list(active):
        if key not in current:
            cleared.append(Alert(key, active.pop(key)["text"]))

    # Forget events after a week; their log lines are long gone by then
    seen_events = {k: v for k, v in seen_events.items() if t - v < 7 * 86400}

    heartbeat = False
    if heartbeat_hours > 0 and t - state.get("heartbeat", 0) >= (
        heartbeat_hours * 3600
    ):
        heartbeat = True

    return (
        {"new": new, "repeated": repeated, "cleared": cleared,
         "heartbeat": heartbeat},
        {**state, "active": active, "events": seen_events},
    )


# Lines in one message at most: a message is one chat message, whatever
# happens (the rest are in monitor.log)
MESSAGE_MAX_LINES = 25


def message(outcome, active_count, max_lines=MESSAGE_MAX_LINES):
    lines = []
    for alert in outcome["new"]:
        lines.append(f"NEW {alert.text}")
    for alert in outcome["repeated"]:
        lines.append(f"STILL {alert.text}")
    for alert in outcome["cleared"]:
        lines.append(f"CLEARED {alert.text}")
    if max_lines is not None and len(lines) > max_lines:
        lines = lines[:max_lines] + [
            f"... and {len(lines) - max_lines} more (monitor.log has them)"]
    if not lines:
        if outcome["heartbeat"]:
            return "Lightning Fork Swap monitor", (
                f"Monitor running; {active_count} open alert(s)."
            )
        return None
    title = f"Lightning Fork Swap: {len(outcome['new'])} new, " + (
        f"{len(outcome['repeated'])} still open, "
        f"{len(outcome['cleared'])} cleared"
    )
    return title, "\n".join(lines)


def payload(kind, title, text, env):
    """URL-independent body and headers for each kind of webhook."""
    if kind == "discord":
        body = {"content": f"**{title}**\n{text}"[:1990]}
    elif kind == "slack":
        body = {"text": f"*{title}*\n{text}"}
    elif kind == "telegram":
        body = {
            "chat_id": env.get("ALERT_TELEGRAM_CHAT_ID", ""),
            "text": f"{title}\n{text}"[:4000],
            "disable_web_page_preview": True,
        }
    elif kind == "ntfy":
        return text.encode(), {"Title": title, "Content-Type": "text/plain"}
    else:
        body = {"title": title, "text": text}
    return json.dumps(body).encode(), {"Content-Type": "application/json"}


# What fits in one message, title included, for the kinds that cut longer ones
MESSAGE_LIMITS = {"discord": 1900, "telegram": 3900}
SEND_MAX_PIECES = 3


def split_text(text, limit):
    """Pieces of at most limit characters, cut between lines where possible.
    Each alert is sent once, so none may be cut off."""
    pieces, current = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                pieces.append(current)
                current = ""
            pieces.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            pieces.append(current)
            current = line
        else:
            current = candidate
    if current or not pieces:
        pieces.append(current)
    return pieces


def send(env, title, text):
    url = env.get("ALERT_WEBHOOK_URL", "")
    if not url:
        return False
    kind = env.get("ALERT_WEBHOOK_KIND", "json")
    limit = MESSAGE_LIMITS.get(kind)
    pieces = split_text(text, limit - len(title) - 16) if limit else [text]
    # Three chat messages a run at most, whatever the text
    if len(pieces) > SEND_MAX_PIECES:
        pieces = pieces[:SEND_MAX_PIECES]
        pieces[-1] += "\n... (cut; monitor.log has the rest)"
    for number, piece in enumerate(pieces, 1):
        part = title if len(pieces) == 1 else \
            f"{title} ({number}/{len(pieces)})"
        data, headers = payload(kind, part, piece, env)
        request = urllib.request.Request(url, data=data, headers=headers,
                                         method="POST")
        with urllib.request.urlopen(request, timeout=20) as response:
            if response.status >= 300:
                raise RuntimeError(f"webhook answered {response.status}")
    return True


def uptime_seconds():
    """How long the host has been up, or None when unknown."""
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def main(argv):
    env = load_env(os.path.join(DEPLOY, ".env"))
    root = env.get("LFSWAP_ROOT", "/srv/lfswap")
    network = env.get("NETWORK", "mainnet") or "mainnet"
    now = datetime.datetime.now(datetime.timezone.utc)
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    if "--test" in argv:
        sent = send(env, "Lightning Fork Swap: test alert",
                    f"Sent by lfswap_monitor.py --test at {stamp}.")
        print("sent" if sent else "no ALERT_WEBHOOK_URL in .env")
        return 0

    if "--report" in argv:
        days = 7
        if "--days" in argv:
            days = int(argv[argv.index("--days") + 1])
        monitor = Monitor(Runner(DEPLOY), env, now, network)
        lines = report(monitor, days)
        t = None
        if os.path.exists(telemetry_path(root)):
            t = lfswap_telemetry.Telemetry(telemetry_path(root))
        try:
            if t is not None:
                lines += lfswap_telemetry.sizing_block(t, env, now)
            lines += rebalance_block(env, root, days, now, t)
        finally:
            if t is not None:
                t.close()
        text = "\n".join(lines)
        print(text)
        if "--send" in argv:
            send(env, f"Lightning Fork Swap report, {stamp[:10]}", text)
        return 0

    if "--analysis" in argv or "--export" in argv:
        if not os.path.exists(telemetry_path(root)):
            print("no telemetry yet", file=sys.stderr)
            return 1
        t = lfswap_telemetry.Telemetry(telemetry_path(root))
        try:
            if "--export" in argv:
                t.export(argv[argv.index("--export") + 1], sys.stdout)
            else:
                days = 30
                if "--days" in argv:
                    days = int(argv[argv.index("--days") + 1])
                print("\n".join(lfswap_telemetry.analysis(t, env, now, days)))
        finally:
            t.close()
        return 0

    dry = "--dry-run" in argv
    state_dir = os.path.join(root, "monitor")
    state_path = os.path.join(state_dir, "state.json")
    # One run at a time: a run that outlasts five minutes (a hanging
    # docker or Knots) must not be joined by the next, sending the same
    # alerts twice and writing the state over each other
    if not dry:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        lock = open(os.path.join(state_dir, "lock"), "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print(f"{stamp} another run is in progress", file=sys.stderr)
            return 0
    try:
        with open(state_path) as f:
            state = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        state = {}

    if os.path.exists(os.path.join(root, "MIGRATED")):
        print(f"{stamp} this host was migrated away; nothing to watch")
        return 0

    # Just after a boot, Knots loads its block index, lnd its wallet and
    # the backend waits for both (scripts/settle-backend.sh restarts it if
    # needed): every check would fail and every startup error be read as
    # an alert. Hold the alerts and skip those log lines; a check that is
    # still failing after the grace alerts then.
    grace = number(env, "MONITOR_BOOT_GRACE_MIN", 15)
    up = uptime_seconds()
    if not dry and grace and up is not None and up < grace * 60:
        print(f"{stamp} the host booted {int(up // 60)} min ago; "
              f"checking from {grace} min on")
        state["logs_since"] = stamp
        tmp = state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, state_path)
        return 0

    since = state.get("logs_since") or (now - datetime.timedelta(
        minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
    monitor = Monitor(Runner(DEPLOY), env, now, network)
    alerts = monitor.run_all(since, root, env.get("DOMAIN", ""))
    if not dry:
        record_telemetry(monitor, env, root, since)
        alerts = monitor.alerts

    outcome, new_state = plan(
        alerts, state, now,
        number(env, "MONITOR_REPEAT_HOURS", 6),
        number(env, "MONITOR_HEARTBEAT_HOURS", 24),
    )
    msg = message(outcome, len(new_state["active"]))
    if dry:
        for alert in alerts:
            print(f"{stamp} {alert.key}: {alert.text}")
        if msg:
            print(f"--- would send ---\n{msg[0]}\n{msg[1]}")
        return 0

    if msg:
        # The whole list in the log, the capped one in the chat
        full = message(outcome, len(new_state["active"]), max_lines=None)
        print(f"{stamp} {full[0]}\n{full[1]}")
        try:
            send(env, *msg)
            # Any message, sent or only logged, shows the monitor runs
            new_state["heartbeat"] = now.timestamp()
        except Exception as error:
            # Keep the old state so the same alerts are sent next run
            print(f"{stamp} could not send the alert: {error}", file=sys.stderr)
            return 1

    new_state["logs_since"] = stamp
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    tmp = state_path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(new_state, f)
    os.replace(tmp, state_path)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
