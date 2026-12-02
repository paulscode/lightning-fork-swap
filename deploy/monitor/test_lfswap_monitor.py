"""Tests for lfswap_monitor.py: python3 -m unittest discover deploy/monitor"""

import collections
import datetime
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
import lfswap_monitor as m  # noqa: E402

NOW = datetime.datetime(2026, 10, 7, 12, 0, tzinfo=datetime.timezone.utc)
Usage = collections.namedtuple("Usage", "total used free")


def healthy():
    """Command outputs of a healthy service at height 976000."""
    return {
        ("ps",): "\n".join(
            json.dumps({"Service": s, "State": "running"})
            for s in m.SERVICES + ["guard"]
        ).replace('"guard", "State": "running"', '"guard", "State": "exited"'),
        ("knots", "getblockchaininfo"): json.dumps(
            {"blocks": 976000, "headers": 976000, "bestblockhash": "tip"}
        ),
        ("knots", "getblockheader"): json.dumps(
            {"time": NOW.timestamp() - 600}
        ),
        ("knots", "getchaintips"): json.dumps(
            [{"height": 976000, "hash": "tip", "branchlen": 0,
              "status": "active"},
             {"height": 975990, "hash": "stale1", "branchlen": 1,
              "status": "valid-fork"}]
        ),
        ("knots", "-rpcwallet=boltz"): json.dumps(
            {"mine": {"trusted": 0.3, "untrusted_pending": 0, "immature": 0}}
        ),
        ("lnd", "getinfo"): json.dumps(
            {"synced_to_chain": True, "num_peers": 3, "block_height": 976000}
        ),
        ("lnd", "channelbalance"): json.dumps(
            {"local_balance": {"sat": "500000"},
             "remote_balance": {"sat": "300000"}}
        ),
        ("lnd", "walletbalance"): json.dumps({"confirmed_balance": "20000"}),
        ("lnd", "pendingchannels"): json.dumps({"pending_open_channels": []}),
        ("lnd", "fwdinghistory"): json.dumps({"forwarding_events": [
            {"fee_msat": "1500"}, {"fee_msat": "2600"}]}),
        ("lnd", "listchannels"): json.dumps(
            {"channels": [{"chan_id": "1", "pending_htlcs": [
                {"incoming": True, "hash_lock": "ab" * 32,
                 "expiration_height": 976200}]}]}
        ),
        ("postgres",): "",
        ("http", "submarine"): json.dumps({"BTC": {"BTC": {"rate": 1}}}),
        ("http", "reverse"): json.dumps({"BTC": {"BTC": {"rate": 1}}}),
        ("logs", "boltz"): "",
        ("logs", "shim"): "2026/10/07 11:56:00 indexed to 976000 of 976000\n",
    }


class FakeRunner:
    def __init__(self, outputs, files=None, disk=(100, 50, 50)):
        self.outputs = outputs
        self.files = files or {}
        self.disk = Usage(*disk)
        self.queries = []
        self.databases = []
        self.calls = []

    def compose(self, *args, timeout=60):
        self.calls.append(args)
        if args[0] == "ps":
            return self.lookup(("ps",))
        if args[0] == "logs":
            return self.lookup(("logs", args[-1]))
        service = args[2]
        if service == "postgres":
            query = args[-1]
            self.queries.append(query)
            self.databases.append(args[args.index("-d") + 1])
            for fragment, out in self.outputs.get("sql", {}).items():
                if fragment in query:
                    return out
            return ""
        # exec -T <service> <cli> <its first option> <command> ...
        return self.lookup((service, args[5]))

    def lookup(self, key):
        value = self.outputs[key]
        if isinstance(value, Exception):
            raise value
        return value

    def run(self, args, timeout=60):
        if args[0] == "openssl":
            return self.outputs.get("openssl", "notAfter=Jan  5 12:00:00 2027 GMT")
        raise RuntimeError("unexpected")

    def read(self, path):
        if path in self.files:
            return self.files[path]
        raise OSError(path)

    def read_bytes(self, path):
        if path in self.files:
            return self.files[path]
        raise OSError(path)

    def mtime(self, path):
        return self.files.get(path + ":mtime", NOW.timestamp())

    def disk_usage(self, path):
        return self.disk

    def dir_size(self, path):
        if path in self.files:
            return self.files[path]
        raise OSError(path)

    def http_get(self, url):
        return self.lookup(("http", url.rsplit("/", 1)[1]))

    def http_answers(self, url, timeout=10):
        return self.outputs.get(("answers", url), True)


GRAPH_META = "/srv/lfswap/graph/meta.json"


def run(outputs=None, env=None, **kwargs):
    files = kwargs.pop("files", None)
    if files is None:
        files = {GRAPH_META: json.dumps(
            {"version": 3, "checkedAt": "2026-10-07T11:55:00Z"})}
    kwargs["files"] = files
    runner = FakeRunner(outputs or healthy(), **kwargs)
    monitor = m.Monitor(runner, env or {}, NOW)
    alerts = monitor.run_all("2026-10-07T11:55:00Z", "/srv/lfswap",
                             "lightningfork.com")
    return {a.key: a for a in alerts}, runner


class ChecksTest(unittest.TestCase):
    def test_a_healthy_service_raises_nothing(self):
        alerts, _ = run()
        self.assertEqual(alerts, {})

    def test_a_stopped_container(self):
        outputs = healthy()
        outputs[("ps",)] = outputs[("ps",)].replace(
            '"lnd", "State": "running"', '"lnd", "State": "restarting"')
        alerts, _ = run(outputs)
        self.assertIn("container:lnd", alerts)
        self.assertIn("restarting", alerts["container:lnd"].text)

    def test_compose_ps_as_one_array(self):
        outputs = healthy()
        outputs[("ps",)] = json.dumps(
            [{"Service": s, "State": "running"} for s in m.SERVICES])
        alerts, _ = run(outputs)
        self.assertNotIn("container:knots", alerts)

    def test_a_stale_tip_and_a_node_behind(self):
        outputs = healthy()
        outputs[("knots", "getblockheader")] = json.dumps(
            {"time": NOW.timestamp() - 3 * 3600})
        outputs[("knots", "getblockchaininfo")] = json.dumps(
            {"blocks": 976000, "headers": 976010, "bestblockhash": "tip"})
        alerts, _ = run(outputs)
        self.assertIn("chain:stale", alerts)
        self.assertIn("180 minutes", alerts["chain:stale"].text)
        self.assertIn("chain:behind", alerts)

    def test_the_tip_age_threshold_is_configurable(self):
        outputs = healthy()
        outputs[("knots", "getblockheader")] = json.dumps(
            {"time": NOW.timestamp() - 3 * 3600})
        alerts, _ = run(outputs, env={"MONITOR_MAX_TIP_AGE_MIN": "240"})
        self.assertNotIn("chain:stale", alerts)

    def test_a_lost_branch_of_two_blocks_is_an_event(self):
        outputs = healthy()
        outputs[("knots", "getchaintips")] = json.dumps(
            [{"height": 976000, "hash": "tip", "branchlen": 0,
              "status": "active"},
             {"height": 975999, "hash": "lost", "branchlen": 2,
              "status": "valid-fork"},
             {"height": 960000, "hash": "ancient", "branchlen": 3,
              "status": "valid-fork"},
             {"height": 975998, "hash": "headers", "branchlen": 4,
              "status": "headers-only"}])
        alerts, _ = run(outputs)
        self.assertIn("chain:fork:lost", alerts)
        self.assertTrue(alerts["chain:fork:lost"].event)
        self.assertNotIn("chain:fork:ancient", alerts)
        self.assertNotIn("chain:fork:headers", alerts)

    def test_a_wallet_below_its_floor(self):
        alerts, _ = run(env={"MONITOR_MIN_WALLET_SAT": "50000000"})
        self.assertIn("wallet:low", alerts)
        self.assertIn("30,000,000 sat", alerts["wallet:low"].text)
        alerts, _ = run(env={"MONITOR_MIN_WALLET_SAT": "10000000"})
        self.assertNotIn("wallet:low", alerts)

    def test_lnd_without_peers_or_unsynced(self):
        outputs = healthy()
        outputs[("lnd", "getinfo")] = json.dumps(
            {"synced_to_chain": False, "num_peers": 0, "block_height": 976000})
        alerts, _ = run(outputs)
        self.assertIn("lnd:unsynced", alerts)
        self.assertIn("lnd:peers", alerts)
        alerts, _ = run(outputs, env={"MONITOR_MIN_PEERS": "0"})
        self.assertNotIn("lnd:peers", alerts)

    def test_an_htlc_close_to_its_expiry(self):
        outputs = healthy()
        outputs[("lnd", "listchannels")] = json.dumps({"channels": [
            {"chan_id": "7", "pending_htlcs": [
                {"incoming": True, "hash_lock": "cd" * 32,
                 "expiration_height": 976020},
                {"incoming": False, "hash_lock": "ef" * 32,
                 "expiration_height": 976025}]}]})
        alerts, _ = run(outputs)
        self.assertIn("lnd:htlc:" + "cd" * 32, alerts)
        self.assertIn("expires in 20 blocks",
                      alerts["lnd:htlc:" + "cd" * 32].text)
        self.assertNotIn("lnd:htlc:" + "ef" * 32, alerts)

    def test_no_pairs(self):
        outputs = healthy()
        outputs[("http", "reverse")] = "{}"
        alerts, _ = run(outputs)
        self.assertIn("api:pairs:reverse", alerts)
        self.assertNotIn("api:pairs:submarine", alerts)
        outputs[("http", "submarine")] = RuntimeError("connection refused")
        alerts, _ = run(outputs)
        self.assertIn("check:pairs", alerts)

    def test_liquidity_floors(self):
        alerts, _ = run(env={"MONITOR_MIN_OUTBOUND_SAT": "600000",
                             "MONITOR_MIN_INBOUND_SAT": "200000"})
        self.assertIn("lnd:liquidity:send", alerts)
        self.assertIn("500,000 sat", alerts["lnd:liquidity:send"].text)
        self.assertNotIn("lnd:liquidity:receive", alerts)
        alerts, _ = run()
        self.assertNotIn("lnd:liquidity:send", alerts)

    def test_swap_states(self):
        outputs = healthy()
        outputs["sql"] = {
            '"reverseSwaps" WHERE status IN': "rev1|transaction.confirmed|976020\n",
            "status = 'invoice.pending'": "sub1|75\n",
            "FROM swaps WHERE status = 'transaction.claim.pending'": "sub2|45\n",
            '"lightningPayments"': "sub3|invoice.failedToPay\n",
        }
        alerts, runner = run(outputs)
        self.assertIn("reverse:near-timeout:rev1", alerts)
        self.assertIn("20 blocks", alerts["reverse:near-timeout:rev1"].text)
        self.assertIn("submarine:pending:sub1", alerts)
        self.assertIn("claim:pending:sub2", alerts)
        self.assertIn("submarine:paid-not-claimed:sub3", alerts)
        self.assertTrue(any("- 976000 <= 30" in q for q in runner.queries))

    def test_the_sky_generator_is_watched(self):
        alerts, _ = run(files={GRAPH_META: json.dumps(
            {"checkedAt": "2026-10-07T10:30:00Z"})})
        self.assertIn("1.5 hours ago", alerts["graph:stale"].text)
        alerts, _ = run(files={})
        self.assertIn("graph:missing", alerts)
        alerts, _ = run(files={GRAPH_META: "{not json"})
        self.assertIn("graph:missing", alerts)

    def test_donations_are_not_watched_without_an_address(self):
        alerts, runner = run()
        self.assertNotIn("donations", runner.databases)
        self.assertFalse(any(k.startswith("container:donations")
                             for k in alerts))

    def donations(self, sql, ps_extra=True):
        outputs = healthy()
        if ps_extra:
            outputs[("ps",)] += "\n" + "\n".join(
                json.dumps({"Service": s, "State": "running"})
                for s in m.DONATION_SERVICES)
        outputs["sql"] = sql
        return run(outputs, env={"DONATION_ADDRESS": "bc1pdonate"})

    def test_a_watched_donation_service_that_is_down(self):
        alerts, _ = self.donations(
            {"last_pass": "2026-10-07T11:59:00Z\n"}, ps_extra=False)
        self.assertIn("container:donations-worker", alerts)
        self.assertIn("container:donations-api", alerts)

    def test_a_healthy_donation_watcher_raises_nothing(self):
        alerts, runner = self.donations(
            {"last_pass": "2026-10-07T11:59:00Z\n"})
        self.assertEqual(alerts, {})
        self.assertIn("donations", runner.databases)

    def test_a_watcher_that_stopped_passing(self):
        alerts, _ = self.donations({"last_pass": "2026-10-07T11:00:00Z\n"})
        self.assertIn("since 2026-10-07 11:00 UTC",
                      alerts["donations:stale"].text)
        self.assertFalse(alerts["donations:stale"].event)
        alerts, _ = self.donations({})
        self.assertIn("yet", alerts["donations:stale"].text)
        alerts, _ = self.donations({"last_pass": "garbage\n"})
        self.assertIn("donations:stale", alerts)

    def test_the_stale_threshold_is_configurable(self):
        outputs = healthy()
        outputs[("ps",)] += "\n" + "\n".join(
            json.dumps({"Service": s, "State": "running"})
            for s in m.DONATION_SERVICES)
        outputs["sql"] = {"last_pass": "2026-10-07T11:00:00Z\n"}
        alerts, _ = run(outputs, env={
            "DONATION_ADDRESS": "x", "MONITOR_DONATIONS_STALE_MINUTES": "90"})
        self.assertNotIn("donations:stale", alerts)

    def test_donations_at_risk_replayed_and_unknown_are_events(self):
        tx = "ab" * 32
        alerts, runner = self.donations({
            "last_pass": "2026-10-07T11:59:00Z\n",
            "verdict = 'at_risk'": f"{tx}|50000|bc1qdonorfirstaddressxxxxxxxxxx "
                                   "bc1qdonorsecondaddressxxxxxxxxx\n",
            "verdict = 'replayed'": f"{tx}|50000|976100\n",
            "verdict = 'unknown'": f"{tx}|7000\n",
        })
        at_risk = alerts[f"donation:at-risk:{tx}"]
        self.assertTrue(at_risk.event)
        self.assertIn("50,000 sat", at_risk.text)
        # The donor's addresses, cut short: alerts leave the host
        self.assertIn("bc1qdonorf… bc1qdonors…", at_risk.text)
        self.assertNotIn("firstaddress", at_risk.text)
        replayed = alerts[f"donation:replayed:{tx}"]
        self.assertTrue(replayed.event)
        self.assertIn("height 976100", replayed.text)
        self.assertIn("SHA256 chain", replayed.text)
        self.assertNotIn("Bitcoin", replayed.text + at_risk.text)
        self.assertTrue(alerts[f"donation:unknown:{tx}"].event)
        # Only recent ones: an event is remembered for a week
        recent = [q for q in runner.queries if "verdict = " in q]
        self.assertEqual(len(recent), 3)
        for q in recent:
            self.assertIn("days'", q)

    def channels(self, sql, channels=(), pending=(), extra_ps=True):
        outputs = healthy()
        if extra_ps:
            outputs[("ps",)] += "\n" + "\n".join(
                json.dumps({"Service": s, "State": "running"})
                for s in m.CHANNEL_SERVICES)
        outputs["sql"] = {"key = 'last_pass'": "2026-10-07T11:59:00Z\n", **sql}
        outputs[("lnd", "listchannels")] = json.dumps(
            {"channels": list(channels)})
        outputs[("lnd", "pendingchannels")] = json.dumps(
            {"pending_open_channels": [{"channel": c} for c in pending]})
        return run(outputs, env={"CHANNEL_DONATIONS": "on"})

    def test_channel_donations_off_by_default(self):
        alerts, runner = run()
        self.assertFalse(any("channel_orders" in q for q in runner.queries))

    def test_a_healthy_channel_worker(self):
        order = "AbCdEfGhIjKlMnOpQrSt_-"
        alerts, _ = self.channels(
            {"SELECT id, coalesce(channel_point": f"{order}|aa:0\n"},
            channels=[{"channel_point": "aa:0", "initiator": True,
                       "memo": f"donation:{order}", "push_amount_sat": "0"},
                      {"channel_point": "bb:1", "initiator": True,
                       "memo": "", "push_amount_sat": "0"}],
            pending=[{"channel_point": "cc:0", "initiator": "INITIATOR_REMOTE",
                      "memo": "donation:Xx"}])
        self.assertEqual(alerts, {})

    def test_channel_workers_down_or_stale(self):
        alerts, _ = self.channels({}, extra_ps=False)
        self.assertIn("container:donations-channels", alerts)
        self.assertIn("container:donations-guard", alerts)
        alerts, _ = self.channels({"key = 'last_pass'": "2026-10-07T11:40:00Z\n"})
        self.assertIn("since 2026-10-07 11:40 UTC", alerts["channels:stale"].text)

    def test_stuck_unconfirmed_attention_and_budget(self):
        alerts, _ = self.channels({
            "'connecting', 'opening')": "o1|connecting|45\n",
            "funding_confs = 0": "o2|400\n",
            "received_sat = 0": "60\n",
            "needs_attention": "o3|unreachable\n",
        })
        self.assertIn("connecting for 45 minutes", alerts["channels:stuck:o1"].text)
        self.assertIn("bumpfee", alerts["channels:unconfirmed:o2"].text)
        self.assertIn("60 channel donations", alerts["channels:budget"].text)
        self.assertTrue(alerts["channels:attention:o3"].event)

    def test_the_invariant_on_channels_we_opened(self):
        order = "AbCdEfGhIjKlMnOpQrSt_-"
        alerts, _ = self.channels(
            {"SELECT id, coalesce(channel_point": f"{order}|aa:0\n"},
            channels=[
                # A donation memo for an order that has another channel
                {"channel_point": "dd:0", "initiator": True,
                 "memo": f"donation:{order}", "push_amount_sat": "0"},
                # Pushed to the peer
                {"channel_point": "ee:0", "initiator": True, "memo": "",
                 "push_amount_sat": "5000"},
            ],
            pending=[{"channel_point": "ff:0", "initiator": "INITIATOR_LOCAL",
                      "memo": "donation:NoSuchOrderXXXXXXXXXXX"}])
        self.assertIn("channels:unknown:dd:0", alerts)
        self.assertIn("channels:unknown:ff:0", alerts)
        self.assertIn("5,000 sat pushed", alerts["channels:push:ee:0"].text)
        for key in ("channels:unknown:dd:0", "channels:push:ee:0"):
            self.assertTrue(alerts[key].event)

    def sha256(self, sql, extra_ps=True):
        outputs = healthy()
        if extra_ps:
            outputs[("ps",)] += "\n" + "\n".join(
                json.dumps({"Service": s, "State": "running"})
                for s in m.SHA256_SERVICES)
        outputs["sql"] = {"FROM sha256_settings": "2026-10-07T11:58:00Z\n", **sql}
        outputs[("logs", "donations-sha256")] = sql.pop("logs", "")
        return run(outputs, env={"SHA256_DONATIONS": "on"})

    def test_sha256_donations_off_by_default(self):
        alerts, runner = run()
        self.assertFalse(any("sha256_" in q for q in runner.queries))
        self.assertFalse(any(c[-1] == "donations-sha256" for c in runner.calls))

    def test_a_healthy_sha256_worker(self):
        alerts, runner = self.sha256({})
        self.assertEqual(alerts, {})
        self.assertIn("donations-sha256",
                      [c[-1] for c in runner.calls if c[0] == "logs"])

    def test_sha256_worker_down_or_stale(self):
        alerts, _ = self.sha256({}, extra_ps=False)
        self.assertIn("container:donations-sha256", alerts)
        alerts, _ = self.sha256({"FROM sha256_settings": "2026-10-07T11:30:00Z\n"})
        self.assertIn("since 2026-10-07 11:30 UTC", alerts["sha256:stale"].text)

    def test_sha256_donations_forwards_and_copies_are_events(self):
        tx = "ab" * 32
        alerts, _ = self.sha256({
            "state = 'confirmed' AND first_seen": f"req1|{tx}|1|50000\n",
            "FROM sha256_forwards": f"{'cd' * 32}|49000|bc1qdonorreturnaddressxxxx|sent|\n"
                                    f"{'ef' * 32}|7000|bc1qdonorreturnaddressxxxx|failed|min relay fee not met\n",
            "copy_state = 'copied'": f"req1|{tx}\n",
            "FROM sha256_sweeps": f"{'12' * 32}|69000|bc1qmine|sent|\n",
            "logs": "2026/10/07 11:59:00 ALERT: forward x refused by our node: y\n",
        })
        donation = alerts[f"sha256:donation:{tx}:1"]
        self.assertTrue(donation.event)
        self.assertIn("50,000 sat", donation.text)
        self.assertIn("SHA256-chain donation", donation.text)
        forward = alerts[f"sha256:forward:{'cd' * 32}"].text
        self.assertIn("bc1qdonorr…", forward)
        self.assertNotIn("returnaddress", forward)
        self.assertIn("min relay fee", alerts[f"sha256:forward-failed:{'ef' * 32}"].text)
        self.assertTrue(alerts[f"sha256:copied:{tx}"].event)
        sweep = alerts[f"sha256:sweep:{'12' * 32}"]
        self.assertTrue(sweep.event)
        self.assertIn("Swept 69,000 sat", sweep.text)
        self.assertTrue(any(a.text.startswith("SHA256 donations: ") and "ALERT" in a.text
                            for a in alerts.values()))
        for a in alerts.values():
            self.assertNotIn("Bitcoin", a.text)

    def test_a_large_sha256_balance(self):
        alerts, _ = self.sha256({"FROM sha256_locks": "6000000\n"})
        self.assertIn("6,000,000 sat", alerts["sha256:balance"].text)
        self.assertFalse(alerts["sha256:balance"].event)
        alerts, _ = self.sha256({"FROM sha256_locks": "4000000\n"})
        self.assertNotIn("sha256:balance", alerts)

    def test_log_lines_that_need_a_person(self):
        outputs = healthy()
        outputs[("logs", "shim")] = (
            "2026/10/07 11:58:00 index has not synced for 6m0s: lookups may "
            "miss new blocks\n")
        outputs[("logs", "boltz")] = "\n".join([
            "07/10/2026 11:56:00:000 info: Locked up 100000 BTC",
            "07/10/2026 11:57:00:000 error: Lockup of Reverse Swap abc may "
            "have been broadcast before this error; not failing the swap",
            "\x1b[2m2026-10-07T11:58:00Z\x1b[0m \x1b[33m WARN\x1b[0m UTXO "
            "nursery BTC block stream lagged behind by 3 messages",
            "07/10/2026 11:59:00:000 warn: Not locking up Reverse Swap xyz: "
            "could not check whether the BTC wallet already sent",
        ])
        alerts, runner = run(outputs)
        texts = [a.text for a in alerts.values() if a.key.startswith("log:")]
        self.assertEqual(len(texts), 4)
        self.assertTrue(any(t.startswith("Shim: ") for t in texts))
        self.assertTrue(all(a.event for a in alerts.values()))
        self.assertFalse(any("\x1b" in t for t in texts))
        logs_call = [c for c in runner.calls if c[0] == "logs"][0]
        self.assertIn("2026-10-07T11:55:00Z", logs_call)

    def test_disk_and_pressure(self):
        files = {
            "/proc/pressure/io": "some avg10=40.00 avg60=35.00 avg300=30.00 "
            "total=1\nfull avg10=20.00 avg60=18.00 avg300=15.50 total=1\n",
            "/proc/pressure/memory": "some avg10=1.00 avg60=1.00 avg300=1.00 "
            "total=1\nfull avg10=0.50 avg60=0.40 avg300=0.30 total=1\n",
        }
        alerts, _ = run(files=files, disk=(100, 95, 5))
        self.assertIn("host:disk", alerts)
        self.assertIn("host:pressure:io", alerts)
        self.assertNotIn("host:pressure:memory", alerts)

    def test_a_channel_backup_that_was_not_copied(self):
        scb = "/srv/lfswap/lnd/data/chain/bitcoin/mainnet/channel.backup"
        copy = "/srv/lfswap/secrets/channel.backup"
        files = {scb: b"new", copy: b"old",
                 scb + ":mtime": NOW.timestamp() - 3 * 3600}
        alerts, _ = run(files=files)
        self.assertIn("backup:channel", alerts)
        # Changed recently: the hourly copy has not run yet
        files[scb + ":mtime"] = NOW.timestamp() - 1800
        alerts, _ = run(files=files)
        self.assertNotIn("backup:channel", alerts)
        files[copy] = b"new"
        files[scb + ":mtime"] = NOW.timestamp() - 3 * 3600
        alerts, _ = run(files=files)
        self.assertNotIn("backup:channel", alerts)

    def test_a_certificate_about_to_expire(self):
        outputs = healthy()
        outputs["openssl"] = "notAfter=Oct 15 12:00:00 2026 GMT\n"
        alerts, _ = run(outputs)
        self.assertIn("host:certificate", alerts)
        self.assertIn("8 days", alerts["host:certificate"].text)

    def test_a_check_that_fails_is_an_alert_and_the_others_still_run(self):
        outputs = healthy()
        outputs[("lnd", "getinfo")] = RuntimeError("lnd: exit 1: wallet locked")
        outputs[("knots", "-rpcwallet=boltz")] = "not json"
        alerts, _ = run(outputs, env={"MONITOR_MIN_WALLET_SAT": "1"})
        self.assertIn("check:lnd", alerts)
        self.assertIn("wallet locked", alerts["check:lnd"].text)
        self.assertIn("check:wallet", alerts)
        self.assertNotIn("check:chain", alerts)


class ReportTest(unittest.TestCase):
    def test_report(self):
        outputs = healthy()
        outputs["sql"] = {
            "FROM swaps WHERE status IN": "3|300000|1500|420|9000|302400\n",
            "status = 'invoice.settled'": "2|190000|1000|191500\n",
            '"transactionId" IS NOT NULL': "450\n",
        }
        runner = FakeRunner(outputs)
        lines = m.report(m.Monitor(runner, {}, NOW), 7)
        text = "\n".join(lines)
        self.assertIn("hot wallet (reverse lockups): 30,000,000 sat", text)
        self.assertIn("can send 500,000 sat, can receive 300,000 sat", text)
        self.assertIn("reverse (Lightning to chain): up to 300,000 sat", text)
        self.assertIn("submarine: 3 swaps, 300,000 sat paid out", text)
        self.assertIn("service fees earned: 2,500 sat", text)
        # Users paid 302,400 - 300,000 - 1,500 = 900 on submarine swaps and
        # 191,500 - 190,000 - 1,000 = 500 on reverse ones; the service spent
        # 420 claim + 9 routing (9000 msat) + 450 lockup
        self.assertIn("network fees: users paid 1,400 sat, the service spent "
                      "879 sat", text)
        self.assertIn("routing fees earned by lnd: 4 sat (2 forwards)", text)
        # 2,500 + 1,400 - 879 = 3,021, plus 4 routed
        self.assertIn("net: 3,025 sat", text)
        self.assertIn("net (without routing income): 3,021 sat", text)
        self.assertTrue(any("interval '7 days'" in q for q in runner.queries))
        self.assertNotIn("Donations", text)

    def test_report_with_channel_donations(self):
        outputs = healthy()
        outputs["sql"] = {
            "FROM swaps WHERE status IN": "0|0|0|0|0|0\n",
            "status = 'invoice.settled'": "0|0|0|0\n",
            '"transactionId" IS NOT NULL': "0\n",
            "WHERE opened_at >=": "2|3999070\n",
            "GROUP BY state": "open|3\nfell_back|1\n",
        }
        runner = FakeRunner(outputs)
        text = "\n".join(m.report(m.Monitor(runner, {"CHANNEL_DONATIONS": "on"},
                                              NOW), 7))
        self.assertIn("Channel donations\n  last 7 days: 2 opened, "
                      "3,999,070 sat of capacity", text)
        self.assertIn("3 open now", text)
        self.assertIn("1 kept as general donations", text)
        self.assertNotIn("retrying", text)

    def test_report_with_donations(self):
        outputs = healthy()
        outputs["sql"] = {
            "FROM swaps WHERE status IN": "0|0|0|0|0|0\n",
            "status = 'invoice.settled'": "0|0|0|0\n",
            '"transactionId" IS NOT NULL': "0\n",
            "FROM replay_checks WHERE first_seen >=": "2|150000\n",
            "sum(amount_sat), 0) FROM replay_checks ": "5|1250000\n",
            "GROUP BY verdict": "at_risk|1\nreplayed|2\n",
        }
        runner = FakeRunner(outputs)
        lines = m.report(m.Monitor(runner, {"DONATION_ADDRESS": "x"}, NOW), 7)
        text = "\n".join(lines)
        self.assertIn("Donations\n  last 7 days: 150,000 sat in 2 "
                      "transactions", text)
        self.assertIn("since the start: 1,250,000 sat in 5 transactions",
                      text)
        self.assertIn("1 sent without replay protection", text)
        self.assertIn("replay list --at-risk", text)
        self.assertIn("2 replayed on the SHA256 chain", text)
        self.assertNotIn("not judged", text)


class RebalanceBlockTest(unittest.TestCase):
    def test_only_when_the_rebalancer_runs(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "rebalance"))
            with open(os.path.join(root, "rebalance", "state.json"), "w") as f:
                json.dump({"moves": [
                    {"ts": NOW.timestamp() - 3600, "amount": 1_000_000,
                     "source": "lnd", "dest": "hot", "rule": 1,
                     "fee": 210}]}, f)
            self.assertEqual(m.rebalance_block({}, root, 7, NOW, None), [])
            lines = m.rebalance_block({"REBALANCE_MODE": "on"}, root, 7, NOW,
                                      None)
            self.assertEqual(lines[0], "Rebalancing (on)")
            self.assertIn("1 move, 1,000,000 sat, fees 210 sat", lines[1])


class PlanTest(unittest.TestCase):
    def test_new_repeated_and_cleared(self):
        t0 = NOW
        cond = m.Alert("lnd:peers", "lnd has 0 peers")
        outcome, state = m.plan([cond], {}, t0, 6, 0)
        self.assertEqual([a.key for a in outcome["new"]], ["lnd:peers"])

        outcome, state = m.plan([cond], state, t0 + datetime.timedelta(
            hours=1), 6, 0)
        self.assertEqual(outcome["new"] + outcome["repeated"], [])
        self.assertIsNone(m.message(outcome, 1))

        outcome, state = m.plan([cond], state, t0 + datetime.timedelta(
            hours=6, minutes=5), 6, 0)
        self.assertEqual([a.key for a in outcome["repeated"]], ["lnd:peers"])

        outcome, state = m.plan([], state, t0 + datetime.timedelta(hours=7),
                                6, 0)
        self.assertEqual([a.key for a in outcome["cleared"]], ["lnd:peers"])
        self.assertEqual(state["active"], {})
        title, text = m.message(outcome, 0)
        self.assertIn("1 cleared", title)
        self.assertIn("CLEARED lnd has 0 peers", text)

    def test_events_are_sent_once(self):
        event = m.Alert("log:abc", "Backend: Abandoning Swap x", event=True)
        outcome, state = m.plan([event], {}, NOW, 6, 0)
        self.assertEqual(len(outcome["new"]), 1)
        outcome, state = m.plan([event], state, NOW + datetime.timedelta(
            hours=10), 6, 0)
        self.assertEqual(outcome["new"], [])
        # Forgotten after a week
        _, state = m.plan([], state, NOW + datetime.timedelta(days=8), 6, 0)
        self.assertEqual(state["events"], {})

    def test_heartbeat(self):
        outcome, _ = m.plan([], {"heartbeat": NOW.timestamp() - 25 * 3600},
                            NOW, 6, 24)
        self.assertTrue(outcome["heartbeat"])
        self.assertIn("Monitor running", m.message(outcome, 0)[1])
        outcome, _ = m.plan([], {"heartbeat": NOW.timestamp() - 3600}, NOW,
                            6, 24)
        self.assertIsNone(m.message(outcome, 0))
        outcome, _ = m.plan([], {}, NOW, 6, 0)
        self.assertFalse(outcome["heartbeat"])


class PayloadTest(unittest.TestCase):
    def test_kinds(self):
        body, headers = m.payload("discord", "T", "x", {})
        self.assertEqual(json.loads(body), {"content": "**T**\nx"})
        body, _ = m.payload("slack", "T", "x", {})
        self.assertEqual(json.loads(body), {"text": "*T*\nx"})
        body, _ = m.payload("telegram", "T", "x",
                            {"ALERT_TELEGRAM_CHAT_ID": "42"})
        self.assertEqual(json.loads(body)["chat_id"], "42")
        body, headers = m.payload("ntfy", "T", "x", {})
        self.assertEqual((body, headers["Title"]), (b"x", "T"))
        body, headers = m.payload("json", "T", "x", {})
        self.assertEqual(json.loads(body), {"title": "T", "text": "x"})
        self.assertEqual(headers["Content-Type"], "application/json")

    def test_discord_is_cut_to_its_limit(self):
        body, _ = m.payload("discord", "T", "x" * 5000, {})
        self.assertLessEqual(len(json.loads(body)["content"]), 2000)


class MainTest(unittest.TestCase):
    """main() end to end with a fake runner and a temporary state dir."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.deploy = os.path.join(self.dir, "deploy")
        self.root = os.path.join(self.dir, "srv")
        os.makedirs(self.deploy)
        os.makedirs(self.root)
        self.write_env("")
        self.outputs = healthy()
        self.sent = []

    def write_env(self, extra):
        with open(os.path.join(self.deploy, ".env"), "w") as f:
            f.write(f"LFSWAP_ROOT={self.root}\nNETWORK=mainnet\n"
                    "MONITOR_HEARTBEAT_HOURS=0\n" + extra)

    def main(self, *argv, fail_send=False, uptime=10**6):
        outputs = self.outputs

        def fake_send(env, title, text):
            if fail_send:
                raise RuntimeError("webhook down")
            if not env.get("ALERT_WEBHOOK_URL"):
                return False
            self.sent.append((title, text))
            return True

        with mock.patch.object(m, "DEPLOY", self.deploy), \
                mock.patch.object(m, "Runner",
                                  lambda deploy: FakeRunner(outputs)), \
                mock.patch.object(m, "send", fake_send), \
                mock.patch.object(m, "uptime_seconds", lambda: uptime), \
                mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            return m.main(list(argv))

    def state(self):
        with open(os.path.join(self.root, "monitor", "state.json")) as f:
            return json.load(f)

    def test_alerts_are_sent_once_and_state_kept(self):
        self.write_env("ALERT_WEBHOOK_URL=https://example.invalid/hook\n")
        self.outputs[("lnd", "getinfo")] = json.dumps(
            {"synced_to_chain": True, "num_peers": 0, "block_height": 976000})
        self.assertEqual(self.main(), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("lnd has 0 peers", self.sent[0][1])
        self.assertIn("lnd:peers", self.state()["active"])
        self.assertEqual(self.main(), 0)
        self.assertEqual(len(self.sent), 1)

    def test_alerts_wait_until_the_host_has_been_up_a_while(self):
        self.write_env("ALERT_WEBHOOK_URL=https://example.invalid/hook\n")
        self.outputs[("lnd", "getinfo")] = json.dumps(
            {"synced_to_chain": True, "num_peers": 0, "block_height": 976000})
        self.assertEqual(self.main(uptime=300), 0)
        self.assertEqual(self.sent, [])
        # The boot's log lines are skipped, not read later
        self.assertIn("logs_since", self.state())
        self.assertEqual(self.main(uptime=16 * 60), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("lnd has 0 peers", self.sent[0][1])

    def test_a_failed_send_is_retried_next_run(self):
        self.write_env("ALERT_WEBHOOK_URL=https://example.invalid/hook\n")
        self.outputs[("lnd", "getinfo")] = json.dumps(
            {"synced_to_chain": True, "num_peers": 0, "block_height": 976000})
        self.assertEqual(self.main(fail_send=True), 1)
        self.assertFalse(os.path.exists(
            os.path.join(self.root, "monitor", "state.json")))
        self.assertEqual(self.main(), 0)
        self.assertEqual(len(self.sent), 1)

    def test_the_heartbeat_is_logged_once_a_day_without_a_webhook(self):
        self.write_env("MONITOR_HEARTBEAT_HOURS=24\n")
        self.assertEqual(self.main(), 0)
        first = self.state()["heartbeat"]
        self.assertEqual(self.main(), 0)
        self.assertEqual(self.state()["heartbeat"], first)
        self.assertEqual(self.sent, [])

    def test_dry_run_keeps_no_state(self):
        self.assertEqual(self.main("--dry-run"), 0)
        self.assertFalse(os.path.exists(os.path.join(self.root, "monitor")))

    def test_a_migrated_host_is_not_watched(self):
        with open(os.path.join(self.root, "MIGRATED"), "w") as f:
            f.write("moved")
        self.write_env("ALERT_WEBHOOK_URL=https://example.invalid/hook\n")
        self.outputs[("ps",)] = ""
        self.assertEqual(self.main(), 0)
        self.assertEqual(self.sent, [])

    def test_the_state_dir_is_private(self):
        self.main()
        mode = os.stat(os.path.join(self.root, "monitor")).st_mode & 0o777
        self.assertEqual(mode, 0o700)


class SendTest(unittest.TestCase):
    def test_send_posts_to_the_webhook(self):
        import http.server
        import threading

        received = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers["Content-Length"])
                received.append((self.headers["Content-Type"],
                                 self.rfile.read(length)))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.handle_request)
        thread.start()
        try:
            env = {"ALERT_WEBHOOK_URL":
                   f"http://127.0.0.1:{server.server_port}/hook",
                   "ALERT_WEBHOOK_KIND": "slack"}
            self.assertTrue(m.send(env, "T", "x"))
        finally:
            thread.join(5)
            server.server_close()
        self.assertEqual(received[0][0], "application/json")
        self.assertEqual(json.loads(received[0][1]), {"text": "*T*\nx"})

    def test_a_long_message_goes_whole_in_pieces(self):
        import http.server
        import threading

        received = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers["Content-Length"])
                received.append(json.loads(self.rfile.read(length)))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        lines = [f"NEW log:{i} " + "x" * 390 for i in range(25)]
        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            env = {"ALERT_WEBHOOK_URL":
                   f"http://127.0.0.1:{server.server_port}/bot/sendMessage",
                   "ALERT_WEBHOOK_KIND": "telegram",
                   "ALERT_TELEGRAM_CHAT_ID": "1"}
            self.assertTrue(m.send(env, "Title", "\n".join(lines)))
        finally:
            server.shutdown()
            server.server_close()
        self.assertGreater(len(received), 1)
        self.assertTrue(all(len(r["text"]) <= 4000 for r in received))
        self.assertTrue(received[0]["text"].startswith(
            f"Title (1/{len(received)})\n"))
        delivered = "\n".join(r["text"].split("\n", 1)[1] for r in received)
        self.assertEqual(delivered, "\n".join(lines))

    def test_split_text(self):
        self.assertEqual(m.split_text("a\nb\nc", 3), ["a\nb", "c"])
        self.assertEqual(m.split_text("abcdefg", 3), ["abc", "def", "g"])
        self.assertEqual(m.split_text("", 3), [""])

    def test_no_url_sends_nothing(self):
        self.assertFalse(m.send({}, "T", "x"))


if __name__ == "__main__":
    unittest.main()


class FloodTest(unittest.TestCase):
    def test_a_burst_of_one_warning_is_one_alert(self):
        outputs = healthy()
        outputs[("logs", "boltz")] = "".join(
            f"2026-12-02T02:18:{i % 60:02d}.{i:06d}Z  WARN boltzr::chain: "
            f"BTC transaction stream lagged behind by {i} messages\n"
            for i in range(2500))
        alerts, _ = run(outputs)
        logs = [a for k, a in alerts.items() if k.startswith("log:")]
        self.assertEqual(len(logs), 1)
        self.assertIn("(and 2499 more like it)", logs[0].text)

    def test_different_warnings_are_separate_alerts(self):
        outputs = healthy()
        outputs[("logs", "boltz")] = (
            "a: stream lagged behind by 4 messages\n"
            "b: Claim of Swap x failed\n"
            "c: stream lagged behind by 5 messages\n")
        alerts, _ = run(outputs)
        self.assertEqual(len([k for k in alerts if k.startswith("log:")]), 2)

    def test_a_message_lists_25_lines_at_most(self):
        outcome = {"new": [m.Alert(f"k{i}", f"alert {i}") for i in range(100)],
                   "repeated": [], "cleared": [], "heartbeat": False}
        _, text = m.message(outcome, 100)
        self.assertEqual(len(text.splitlines()), 26)
        self.assertIn("and 75 more", text)
        _, full = m.message(outcome, 100, max_lines=None)
        self.assertEqual(len(full.splitlines()), 100)

    def test_one_run_sends_three_chat_messages_at_most(self):
        sent = []

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def urlopen(request, timeout):
            sent.append(request)
            return Response()

        env = {"ALERT_WEBHOOK_URL": "https://example.invalid/bot/sendMessage",
               "ALERT_WEBHOOK_KIND": "telegram",
               "ALERT_TELEGRAM_CHAT_ID": "1"}
        with mock.patch.object(m.urllib.request, "urlopen", urlopen):
            m.send(env, "title", "x" * 50_000)
        self.assertEqual(len(sent), 3)


class SidecarTest(unittest.TestCase):
    URL = "http://127.0.0.1:9005/v2/swap/submarine/stats/BTC/BTC"

    def test_a_sidecar_that_does_not_answer_is_noticed(self):
        outputs = healthy()
        outputs[("answers", self.URL)] = False
        alerts, _ = run(outputs)
        self.assertIn("api:sidecar", alerts)

    def test_a_sidecar_that_answers_says_nothing(self):
        alerts, _ = run(healthy())
        self.assertNotIn("api:sidecar", alerts)


class CompactionRoomTest(unittest.TestCase):
    CHAINSTATE = "/srv/lfswap/knots/data/chainstate"

    def test_too_little_room_to_compact(self):
        gib = 2**30
        files = {GRAPH_META: json.dumps({"version": 3, "checkedAt": "2026-10-07T11:55:00Z"}),
                 self.CHAINSTATE: 11 * gib}
        alerts, _ = run(files=files, disk=(40 * gib, 30 * gib, 10 * gib))
        self.assertIn("may need as much again", alerts["host:compaction"].text)
        self.assertNotIn("host:disk", alerts)
        alerts, _ = run(files=dict(files), disk=(40 * gib, 26 * gib, 14 * gib))
        self.assertNotIn("host:compaction", alerts)


class JobsTest(unittest.TestCase):
    def alerts(self, files, env):
        runner = FakeRunner({}, files=files)
        monitor = m.Monitor(runner, env, NOW)
        monitor.check_jobs("/srv/lfswap")
        return {a.key: a for a in monitor.alerts}

    def test_a_job_that_stopped_working_is_noticed(self):
        now = NOW.timestamp()
        alerts = self.alerts({
            "/srv/lfswap/retention/last-success:mtime": now - 3 * 86400,
            m.TAG_KEY_FILE + ":mtime": now - 30 * 3600,
            "/srv/lfswap/rebalance/state.json": '{"blocked": "ab12"}',
        }, {"RETENTION_MODE": "on"})
        self.assertIn("3.0 days", alerts["jobs:retention"].text)
        self.assertIn("30 hours", alerts["jobs:log-key"].text)
        self.assertIn("ab12", alerts["jobs:rebalance-blocked"].text)

    def test_jobs_that_work_say_nothing(self):
        now = NOW.timestamp()
        alerts = self.alerts({
            "/srv/lfswap/retention/last-success:mtime": now - 86400,
            m.TAG_KEY_FILE + ":mtime": now - 3600,
            "/srv/lfswap/rebalance/state.json": '{"moves": []}',
        }, {"RETENTION_MODE": "on"})
        self.assertEqual(alerts, {})
        # Retention off: its file is not looked for
        self.assertEqual(self.alerts({}, {}), {})
