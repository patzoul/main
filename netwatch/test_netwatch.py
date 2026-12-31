"""Run with: python3 -m unittest (from this folder). Needs no network or root."""
import contextlib
import io
import random
import struct
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import netwatch as nw

PHONE, TV = "da:a1:19:00:00:09", "18:b4:30:00:00:02"


def name(text):
    return b"".join(bytes([len(p)]) + p.encode() for p in text.split(".")) + b"\0"


def record(owner, rtype, body):
    return name(owner) + struct.pack("!HHIH", rtype, 1, 120, len(body)) + body


def response(*records):
    return struct.pack("!6H", 0, 0x8400, 0, len(records), 0, 0) + b"".join(records)


class StoreCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = str(Path(folder.name, "n.db"))
        self.db = nw.open_db(self.path, create=True)
        self.addCleanup(self.db.close)
        self.store = self.restart()

    def restart(self):
        store = nw.Store(self.db, {"18B430": "Nest Labs Inc."}, offline_after=900)
        store.start("test")
        return store

    def events(self, mac):
        return [(r["event"], r["ip"]) for r in
                self.db.execute("SELECT * FROM events WHERE mac = ? ORDER BY id", (mac,))]

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            nw.main(["--db", self.path, *args])
        return out.getvalue()


class StoreTest(StoreCase):
    def test_new_device_is_flagged_until_named(self):
        self.assertTrue(self.store.seen(PHONE, "10.0.0.5"))
        self.assertFalse(self.store.seen(PHONE, "10.0.0.5"))
        self.assertEqual(self.events(PHONE), [("new device", "10.0.0.5")])
        self.assertIn("UNKNOWN", self.run_cli("log", "--unknown"))
        self.run_cli("known", PHONE.upper().replace(":", "-"), "My", "phone")
        self.assertNotIn(PHONE, self.run_cli("log", "--unknown"))
        self.assertIn("My phone", self.run_cli("devices"))
        self.run_cli("unknown", "10.0.0.5")
        self.assertIn(PHONE, self.run_cli("devices", "--unknown"))

    def test_disconnect_is_dated_to_last_sighting(self):
        self.store.seen(PHONE, "10.0.0.5")
        self.store.online[PHONE] = [time.monotonic() - 1000, 12345.0]
        self.store.expire()
        row = self.db.execute("SELECT * FROM events WHERE event = 'disconnected'").fetchone()
        self.assertEqual((row["mac"], row["ts"]), (PHONE, 12345.0))
        self.store.seen(PHONE, "10.0.0.5")
        self.assertEqual(self.events(PHONE)[-1], ("connected", "10.0.0.5"))

    def test_address_arriving_later_and_flapping(self):
        self.store.seen(PHONE, "0.0.0.0")
        for ip in ("10.0.0.5", "10.0.0.6", "10.0.0.5", "10.0.0.6"):
            self.store.seen(PHONE, ip)
        self.assertEqual(self.events(PHONE), [("new device", "10.0.0.5"), ("new address", "10.0.0.6")])

    def test_time_without_monitoring_is_recorded(self):
        self.store.seen(PHONE, "10.0.0.5")
        with self.db:
            self.db.execute("UPDATE meta SET value = ?", (time.time() - 7200,))
        self.assertIn("not watching", self.run_cli("devices"))
        restarted = self.restart()
        self.assertEqual(self.events(PHONE)[-1][0], "disconnected")
        self.assertIn("NOT watching from", self.run_cli("log"))
        self.assertNotIn(PHONE, restarted.online)

    def test_short_restart_keeps_devices_connected(self):
        self.store.seen(PHONE, "10.0.0.5")
        self.assertIn(PHONE, self.restart().online)
        self.assertEqual(len(self.events(PHONE)), 1)

    def test_clock_correction_is_recorded(self):
        real = time.time()
        with mock.patch.object(nw.time, "time", lambda: real + 3600):
            self.store.flush()
        self.assertIn("monitor clock corrected", self.run_cli("log", "--csv"))

    def test_better_hostname_wins(self):
        self.store.seen(TV, "10.0.0.7")
        self.store.learn(TV, "Living-Room", nw.FROM_MDNS, {"_googlecast"})
        self.store.learn(TV, "unknown-host", nw.FROM_ROUTER)
        out = self.run_cli("devices")
        self.assertIn("Google Cast", out)
        self.assertIn("Living-Room, Nest Labs", out)

    def test_hostile_names_are_defused(self):
        self.store.seen(PHONE, "10.0.0.5")
        self.store.learn(PHONE, "=cmd|x\x1b[2J\n\u202e", nw.FROM_DHCP)
        self.assertIn(",'=cmd|x [2J,", self.run_cli("devices", "--csv"))

    def test_multicast_and_empty_macs_are_not_devices(self):
        self.store.seen("01:00:5e:00:00:fb", "10.0.0.5")
        self.store.seen("00:00:00:00:00:00", "10.0.0.5")
        self.assertEqual(self.store.online, {})


class AlertTest(StoreCase):
    def setUp(self):
        super().setUp()
        self.sent, self.error = [], ""
        patch = mock.patch.object(nw, "send_ntfy", self.fake_send)
        patch.start()
        self.addCleanup(patch.stop)
        self.alerter = nw.Alerter(self.db, delay=0)

    def fake_send(self, server, topic, title, message):
        self.sent.append((title, message))
        return self.error

    def tick(self):
        """Send whatever is due and wait for the outcome to be recorded."""
        self.alerter.not_before = 0                 # skip the pause between alerts
        self.alerter.tick(self.store)
        for _ in range(200):
            if not self.alerter.sending or not self.alerter.results.empty():
                break
            time.sleep(0.01)
        self.alerter.tick(self.store)

    def test_off_by_default(self):
        self.store.seen(PHONE, "10.0.0.5")
        self.tick()
        self.run_cli("alerts", "on")                # and not retroactive
        self.tick()
        self.assertEqual(self.sent, [])

    def test_one_alert_per_new_device(self):
        self.run_cli("alerts", "on")
        self.store.seen(PHONE, "10.0.0.5")
        self.store.learn(PHONE, "kates-iphone", nw.FROM_DHCP)
        self.tick()
        self.tick()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], "Unknown device on your network")
        self.assertIn("iPhone (kates-iphone, randomised address), 10.0.0.5", self.sent[0][1])
        self.assertEqual(self.events(PHONE)[-1], ("alert sent", "10.0.0.5"))

    def test_waits_for_the_device_to_identify_itself(self):
        self.run_cli("alerts", "on")
        self.alerter.delay = 90
        self.store.seen(PHONE, "10.0.0.5")
        self.tick()
        self.assertEqual(self.sent, [])
        with self.db:
            self.db.execute("UPDATE pending_alerts SET queued = queued - 91")
        self.tick()
        self.assertEqual(len(self.sent), 1)

    def test_no_alert_if_named_in_time(self):
        self.run_cli("alerts", "on")
        self.store.seen(PHONE, "10.0.0.5")
        self.run_cli("known", PHONE, "Mine")
        self.tick()
        self.assertEqual(self.sent, [])

    def test_failure_is_logged_once_and_retried_even_after_restart(self):
        self.run_cli("alerts", "on")
        self.store.seen(PHONE, "10.0.0.5")
        self.error = "no internet"
        self.tick()
        self.tick()
        self.assertEqual(self.run_cli("log", "--csv").count("alert failed"), 1)
        self.error = ""
        self.alerter = nw.Alerter(self.db, delay=0)
        self.tick()
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(self.events(PHONE)[-1][0], "alert sent")

    def test_flood_becomes_one_short_message(self):
        self.run_cli("alerts", "on")
        for i in range(100):
            self.store.seen(f"da:a1:19:00:01:{i:02x}", f"10.0.0.{i + 1}")
        self.tick()
        self.assertEqual(self.sent[0][0], "100 unknown devices on your network")
        self.assertIn("...and 95 more", self.sent[0][1])
        self.assertEqual(len(self.sent), 1)

    def test_topic_is_kept_until_switched_off(self):
        self.run_cli("alerts", "on")
        first = nw.alert_target(self.db)[1]
        self.run_cli("alerts", "on", "--server", "http://pi.lan:8080/")
        self.assertEqual(nw.alert_target(self.db), ("http://pi.lan:8080", first))
        self.run_cli("alerts", "off")
        self.assertIsNone(nw.alert_target(self.db))
        self.run_cli("alerts", "on")
        self.assertNotEqual(nw.alert_target(self.db)[1], first)


class PacketTest(unittest.TestCase):
    def test_arp_round_trip(self):
        frame = nw.arp_request(bytes.fromhex(TV.replace(":", "")), "10.0.0.7", "10.0.0.1")
        self.assertEqual(nw.parse_arp(frame), (TV, "10.0.0.7"))

    def test_mdns(self):
        packet = response(
            record("_ipp._tcp.local", 12, name("Office._ipp._tcp.local")),
            record("Office._ipp._tcp.local", 16, b"\x0fty=LaserJet 400"),
            record("printer.local", 1, bytes([10, 0, 0, 8])))
        self.assertEqual(nw.parse_mdns(packet, "10.0.0.8"), ("printer", {"_ipp"}, "LaserJet 400"))
        self.assertIsNone(nw.parse_mdns(packet, "10.0.0.9"))   # answering for another device
        reverse = response(record(nw.reverse_name("10.0.0.8"), 12, name("kate-mac.local")))
        self.assertEqual(nw.parse_mdns(reverse, "10.0.0.8")[0], "kate-mac")
        self.assertIsNone(nw.parse_mdns(nw.mdns_query(["_ipp._tcp.local"]), "10.0.0.8"))

    def test_truncated_packets_are_rejected(self):
        packet = response(record("printer.local", 1, bytes([10, 0, 0, 8])))
        for size in range(len(packet)):
            with self.assertRaises((IndexError, ValueError, struct.error)):
                nw.parse_mdns(packet[:size], "10.0.0.8")

    def test_garbage_only_raises_expected_errors(self):
        rng = random.Random(1)
        for _ in range(20000):
            junk = rng.randbytes(rng.randrange(80))
            for parse in (nw.parse_arp, nw.parse_udp, nw.parse_dhcp, lambda d: nw.parse_mdns(
                    struct.pack("!6H", 0, 0x8400, 0, 3, 0, 0) + d, "10.0.0.8")):
                try:
                    parse(junk)
                except (IndexError, ValueError, struct.error):
                    pass


class IdentifyTest(unittest.TestCase):
    def test_guesses(self):
        self.assertEqual(nw.guess_type(hostname="DESKTOP-4K2J9QX"), "Windows PC")
        self.assertEqual(nw.guess_type(model="MacBookPro18,3", services="_airplay"), "Mac")
        self.assertEqual(nw.guess_type(dhcp_class="MSFT 5.0"), "Windows PC")
        self.assertEqual(nw.guess_type(hostname="something"), "")

    def test_vendor_uses_longest_prefix_and_skips_random_macs(self):
        vendors = {"70B3D5": "IEEE", "70B3D5F2F": "Teleplatforms", "DAA119": "Wrong"}
        self.assertEqual(nw.vendor_of("70:b3:d5:f2:f0:01", vendors), "Teleplatforms")
        self.assertEqual(nw.vendor_of("70:b3:d5:00:00:01", vendors), "IEEE")
        self.assertEqual(nw.vendor_of(PHONE, vendors), "")


if __name__ == "__main__":
    unittest.main()
