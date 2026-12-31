#!/usr/bin/env python3
"""netwatch - log every device that joins the home network, and flag strangers.

`netwatch run` is the monitor (needs root or CAP_NET_RAW, normally started by
systemd). It finds devices two ways:

  * actively:  an ARP request to every address on the subnet, once a minute
  * passively: listening for the ARP, DHCP and mDNS traffic a device broadcasts
               when it joins, which catches visitors between two scans

Everything is kept in a local SQLite file. The other commands only read or
label what is in it. Nothing leaves the local network unless you switch on phone
alerts (`netwatch alerts on`), which send a short message through ntfy.

Python 3.9+, standard library only. The monitor is Linux only (AF_PACKET).
"""
from __future__ import annotations

import argparse
import csv
import ctypes
import datetime as dt
import http.client
import ipaddress
import json
import os
import queue
import re
import secrets
import select
import signal
import socket
import sqlite3
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_DB = "/var/lib/netwatch/netwatch.db"
VENDOR_DIRS = ("/var/lib/ieee-data", "/usr/share/ieee-data")
VENDOR_FILES = ("oui.csv", "mam.csv", "oui36.csv")

SCAN_EVERY = 60          # seconds between ARP sweeps
OFFLINE_AFTER = 15 * 60  # silence before a device counts as disconnected;
                         # sleeping phones are often quiet for several minutes
ASK_NAMES_EVERY = 10 * 60
MAX_HOSTS = 1024         # largest subnet that is swept in full
CLOCK_JUMP = 60

NTFY_SERVER = "https://ntfy.sh"
ALERT_DELAY = 90         # let a new device say what it is before alerting
ALERT_GAP = 10 * 60      # at most one alert per 10 minutes, covering everything
                         # new since; keeps within ntfy.sh's 250 messages a day
ALERT_RETRY = 2 * 60

ETH_ARP, ETH_IP = 0x0806, 0x0800
BROADCAST = b"\xff" * 6
MDNS_GROUP, MDNS_PORT = "224.0.0.251", 5353

# Where a hostname came from; a better source replaces a worse one.
FROM_ROUTER, FROM_DHCP, FROM_MDNS = 1, 2, 3


# --------------------------------------------------------------- identification

# mDNS service -> what a device offering it usually is. First match wins.
SERVICE_HINTS = (
    ("_googlecast", "Chromecast / Google Cast device"),
    ("_androidtvremote2", "Android TV"),
    ("_amzn-wplay", "Amazon Fire TV / Echo"),
    ("_sonos", "Sonos speaker"),
    ("_ipp", "Printer"),
    ("_ipps", "Printer"),
    ("_printer", "Printer"),
    ("_pdl-datastream", "Printer"),
    ("_apple-mobdev2", "iPhone / iPad"),
    ("_hap", "HomeKit accessory"),
    ("_matter", "Matter smart-home device"),
    ("_spotify-connect", "Spotify Connect speaker"),
    ("_airplay", "AirPlay device (Apple TV, HomePod, Mac, TV or speaker)"),
    ("_raop", "AirPlay device (Apple TV, HomePod, Mac, TV or speaker)"),
    ("_companion-link", "Apple device"),
    ("_smb", "Computer or NAS"),
    ("_workstation", "Linux computer"),
)
MODEL_HINTS = (
    (r"^iphone", "iPhone"), (r"^ipad", "iPad"), (r"^watch\d", "Apple Watch"),
    (r"^macbook|^imac|^macmini|^macpro|^mac\d", "Mac"),
    (r"^appletv", "Apple TV"), (r"^audioaccessory", "HomePod"),
)
HOSTNAME_HINTS = (
    (r"iphone", "iPhone"), (r"ipad", "iPad"),
    (r"macbook|imac|mac-?mini", "Mac"),
    (r"^(desktop|laptop)-[a-z0-9]{7}$", "Windows PC"),
    (r"^(android|galaxy|pixel)", "Android device"),
    (r"^raspberrypi", "Raspberry Pi"),
    (r"^esp[_-]", "Smart-home gadget (ESP chip)"),
)
DHCP_HINTS = (
    (r"^msft", "Windows PC"), (r"^android-dhcp", "Android device"),
    (r"^udhcp", "Embedded Linux device"), (r"^dhcpcd", "Linux device"),
)


def clean(text, limit=80):
    """Make a name safe to print. Devices choose their own names, so a hostile
    one could otherwise put terminal escape codes into the log."""
    text = "".join(c if c.isprintable() else " " for c in str(text or ""))
    return " ".join(text.split())[:limit]


def is_random_mac(mac):
    """Locally administered address: made up by the device, not by a maker."""
    return bool(int(mac[:2], 16) & 2)


def guess_type(hostname="", services="", model="", dhcp_class=""):
    """Best guess at the kind of device, or '' when there is no real clue."""
    def first(hints, value):
        return next((label for pattern, label in hints
                     if re.search(pattern, value or "", re.I)), "")

    offered = set((services or "").split())
    by_service = next((label for service, label in SERVICE_HINTS if service in offered), "")
    return (first(MODEL_HINTS, model) or first(HOSTNAME_HINTS, hostname)
            or by_service or first(DHCP_HINTS, dhcp_class))


def load_vendors():
    """MAC prefix -> manufacturer, from Debian's copy of the IEEE registry."""
    vendors = {}
    for name in VENDOR_FILES:
        path = next((p for p in (Path(d, name) for d in VENDOR_DIRS) if p.is_file()), None)
        if path is None:
            continue
        with open(path, newline="", encoding="utf-8", errors="replace") as f:
            for row in csv.reader(f):
                if len(row) >= 3 and row[0] != "Registry":
                    vendors[row[1].upper()] = clean(row[2], 60)
    return vendors


def vendor_of(mac, vendors):
    if is_random_mac(mac):
        return ""
    digits = mac.replace(":", "").upper()
    # Longest prefix first: small blocks are carved out of bigger ones.
    return next((vendors[digits[:n]] for n in (9, 7, 6) if digits[:n] in vendors), "")


def what_is_it(row):
    """(short description, supporting details) for a device row."""
    guess = guess_type(row["hostname"], row["services"], row["model"], row["dhcp_class"])
    maker = row["vendor"] or ("randomised address" if is_random_mac(row["mac"])
                              else "unregistered or unlisted maker")
    title = row["name"] or guess or row["hostname"] or row["vendor"] or "Unidentified device"
    details = []
    for item in (guess, row["hostname"], row["model"], maker):
        if item and item != title and item not in details:
            details.append(item)
    return title, ", ".join(details)


# -------------------------------------------------------------------- database

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    mac TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',          -- the label you gave it
    known INTEGER NOT NULL DEFAULT 0,
    online INTEGER NOT NULL DEFAULT 0,
    ip TEXT NOT NULL DEFAULT '',
    vendor TEXT NOT NULL DEFAULT '',
    hostname TEXT NOT NULL DEFAULT '',
    hostname_source INTEGER NOT NULL DEFAULT 0,
    model TEXT NOT NULL DEFAULT '',
    services TEXT NOT NULL DEFAULT '',
    dhcp_class TEXT NOT NULL DEFAULT '',
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS addresses (mac TEXT, ip TEXT, first_seen REAL, PRIMARY KEY (mac, ip));
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    mac TEXT NOT NULL DEFAULT '',           -- empty for events about the monitor
    event TEXT NOT NULL,
    ip TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value REAL);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS pending_alerts (mac TEXT PRIMARY KEY, queued REAL);
"""


def open_db(path, create=False):
    if not create and not os.path.exists(path):
        sys.exit(f"No log at {path}. Is the monitor running? (systemctl status netwatch)")
    try:
        db = sqlite3.connect(path, timeout=15)
        db.row_factory = sqlite3.Row
        if create:
            db.executescript(SCHEMA)
        else:
            db.execute("SELECT 1 FROM devices LIMIT 1")
    except sqlite3.Error as e:
        sys.exit(f"Cannot open {path}: {e}. Run as the user netwatch was installed for, or with sudo.")
    return db


class Store:
    """The monitor's view of the log: turns sightings into log entries."""

    def __init__(self, db, vendors, offline_after=OFFLINE_AFTER):
        self.db, self.vendors, self.offline_after = db, vendors, offline_after
        self.online = {}       # mac -> [monotonic, wall] time of last sighting
        self.addresses = {(r["mac"], r["ip"]) for r in db.execute("SELECT mac, ip FROM addresses")}
        self.current_ip = {r["mac"]: r["ip"] for r in db.execute("SELECT mac, ip FROM devices")}
        self.clock_offset = time.time() - time.monotonic()
        with db:               # makers may have been added to the registry since
            for r in db.execute("SELECT mac FROM devices WHERE vendor = ''").fetchall():
                db.execute("UPDATE devices SET vendor = ? WHERE mac = ?",
                           (vendor_of(r["mac"], vendors), r["mac"]))

    def event(self, event, mac="", ip="", detail="", ts=None):
        self.db.execute("INSERT INTO events (ts, mac, event, ip, detail) VALUES (?,?,?,?,?)",
                        (ts or time.time(), mac, event, ip, detail))
        if not mac:
            print(f"{event}: {detail}", flush=True)

    def start(self, detail):
        """Resume after a restart, recording any period nobody was watching."""
        now, mono = time.time(), time.monotonic()
        row = self.db.execute("SELECT value FROM meta WHERE key = 'heartbeat'").fetchone()
        gap = now - row["value"] if row else 0
        with self.db:
            if gap > 2 * SCAN_EVERY:
                detail += f"; NOT watching from {stamp(row['value'])} until now"
            for r in self.db.execute("SELECT mac, ip, last_seen FROM devices WHERE online").fetchall():
                if gap > self.offline_after:
                    self._disconnect(r["mac"], r["last_seen"], "monitor was not running")
                else:
                    self.online[r["mac"]] = [mono, r["last_seen"]]
            self.event("monitor started", detail=detail)
        self.flush()

    def seen(self, mac, ip=""):
        """A frame from this device just arrived. Returns True if it is new."""
        if mac == "00:00:00:00:00:00" or int(mac[:2], 16) & 1:
            return False       # not a device: empty or multicast address
        ip = "" if ip == "0.0.0.0" else ip
        now, new = time.time(), False
        was_online = mac in self.online
        self.online[mac] = [time.monotonic(), now]
        fresh_ip = ip and (mac, ip) not in self.addresses
        moved = ip and self.current_ip.get(mac) != ip
        if was_online and not moved:
            return False       # the usual case: nothing to write
        with self.db:
            if mac not in self.current_ip:
                new = True
                self.current_ip[mac] = ip
                self.db.execute("INSERT INTO devices (mac, vendor, online, ip, first_seen, last_seen)"
                                " VALUES (?,?,1,?,?,?)",
                                (mac, vendor_of(mac, self.vendors), ip, now, now))
                self.event("new device", mac, ip)
                if alert_target(self.db):
                    self.db.execute("INSERT OR IGNORE INTO pending_alerts VALUES (?,?)", (mac, now))
            elif not was_online:
                self.db.execute("UPDATE devices SET online = 1, last_seen = ? WHERE mac = ?", (now, mac))
                self.event("connected", mac, ip or self.current_ip[mac])
            elif not self.current_ip[mac]:     # first noticed before it had one
                self.db.execute("UPDATE events SET ip = ? WHERE mac = ? AND ip = ''", (ip, mac))
            elif fresh_ip:     # an address it had before is not worth an entry
                self.event("new address", mac, ip, f"was {self.current_ip[mac]}")
            if ip:
                self.current_ip[mac] = ip
                self.db.execute("UPDATE devices SET ip = ? WHERE mac = ?", (ip, mac))
            if fresh_ip:
                self.addresses.add((mac, ip))
                self.db.execute("INSERT OR IGNORE INTO addresses VALUES (?,?,?)", (mac, ip, now))
        return new

    def learn(self, mac, hostname="", source=0, services=(), model="", dhcp_class=""):
        """Add clues about what a device is."""
        row = self.db.execute("SELECT * FROM devices WHERE mac = ?", (mac,)).fetchone()
        if row is None:
            return
        update = {}
        hostname = clean(hostname, 64)
        if hostname and source >= row["hostname_source"] and hostname != row["hostname"]:
            update.update(hostname=hostname, hostname_source=source)
        if model and clean(model) != row["model"]:
            update["model"] = clean(model)
        if dhcp_class and clean(dhcp_class) != row["dhcp_class"]:
            update["dhcp_class"] = clean(dhcp_class)
        merged = " ".join(sorted(set(row["services"].split()) | set(services))[:40])
        if merged != row["services"]:
            update["services"] = merged
        if update:
            with self.db:
                self.db.execute(f"UPDATE devices SET {', '.join(k + ' = ?' for k in update)} WHERE mac = ?",
                                (*update.values(), mac))

    def _disconnect(self, mac, last_seen, detail=""):
        self.db.execute("UPDATE devices SET online = 0, last_seen = ? WHERE mac = ?", (last_seen, mac))
        self.event("disconnected", mac, self.current_ip.get(mac, ""), detail, ts=last_seen)

    def expire(self):
        """Log devices that have gone quiet, dated to when they were last heard."""
        cutoff = time.monotonic() - self.offline_after
        with self.db:
            for mac, (mono, wall) in list(self.online.items()):
                if mono < cutoff:
                    del self.online[mac]
                    self._disconnect(mac, wall)

    def pause_over(self):
        """The Pi itself was offline: do not blame the other devices for it."""
        for times in self.online.values():
            times[0] = time.monotonic()

    def flush(self):
        """Save last-seen times. Batched to spare the SD card."""
        now = time.time()
        offset = now - time.monotonic()
        with self.db:
            if abs(offset - self.clock_offset) > CLOCK_JUMP:
                self.event("monitor clock corrected",
                           detail=f"by {offset - self.clock_offset:+.0f}s; entries since the "
                                  "last start carry the uncorrected time")
            self.db.executemany("UPDATE devices SET last_seen = ? WHERE mac = ?",
                                [(wall, mac) for mac, (_, wall) in self.online.items()])
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('heartbeat', ?)", (now,))
        self.clock_offset = offset


# ---------------------------------------------------------------- phone alerts

def alert_target(db):
    """(server, topic) to send alerts to, or None when they are off."""
    settings = {r["key"]: r["value"] for r in db.execute("SELECT * FROM settings")}
    return (settings["ntfy_server"], settings["ntfy_topic"]) if "ntfy_topic" in settings else None


def send_ntfy(server, topic, title, message):
    """Send one notification. Returns '' on success, or what went wrong."""
    body = json.dumps({"topic": topic, "title": title, "message": message,
                       "priority": 4, "tags": ["warning"]}).encode()
    try:
        request = urllib.request.Request(server + "/", body, {"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=20) as response:
            # Any web page can answer 200; only ntfy answers with the message.
            if json.loads(response.read(65536)).get("event") == "message":
                return ""
        return "the server did not accept the message"
    except urllib.error.HTTPError as e:
        return f"the server answered {e.code} {e.reason}"
    except (OSError, http.client.HTTPException, ValueError, AttributeError) as e:
        return clean(getattr(e, "reason", None) or e, 200) or type(e).__name__


def alert_text(rows):
    title = ("Unknown device on your network" if len(rows) == 1
             else f"{len(rows)} unknown devices on your network")
    lines = []
    for r in rows[:5]:
        what, details = what_is_it(r)
        joined = dt.datetime.fromtimestamp(r["first_seen"]).strftime("%a %H:%M")
        lines.append(f"{what} ({details or 'no details'}), {r['ip'] or 'no IP yet'}, joined {joined}")
    if len(rows) > 5:
        lines.append(f"...and {len(rows) - 5} more")
    return title, "\n".join([*lines, "If you recognise it, run: netwatch review"])


class Alerter:
    """Sends the alerts queued by Store. The queue is in the database, so an
    alert survives a restart or an internet outage and goes out afterwards."""

    def __init__(self, db, delay=ALERT_DELAY, gap=ALERT_GAP, retry=ALERT_RETRY):
        self.db, self.delay, self.gap, self.retry = db, delay, gap, retry
        self.results = queue.Queue()
        self.sending, self.not_before, self.failing = [], 0.0, False

    def tick(self, store):
        """Called every few seconds. Never blocks: sending is done in a thread."""
        if self.sending:
            try:
                error = self.results.get_nowait()
            except queue.Empty:
                return
            self._sent(store, error)
        if time.monotonic() < self.not_before:
            return
        target = alert_target(self.db)
        if not target:
            return
        rows = self.db.execute("SELECT d.*, p.queued FROM pending_alerts p JOIN devices d USING (mac)"
                               " WHERE NOT d.known ORDER BY p.queued").fetchall()
        # abs(): the Pi's clock can be set back after boot
        if not any(abs(time.time() - r["queued"]) >= self.delay for r in rows):
            return
        self.sending = [(r["mac"], r["ip"]) for r in rows]
        message = alert_text(rows)
        threading.Thread(target=lambda: self.results.put(send_ntfy(*target, *message)),
                         daemon=True).start()

    def _sent(self, store, error):
        self.not_before = time.monotonic() + (self.retry if error else self.gap)
        with self.db:
            if error and not self.failing:
                store.event("alert failed", detail=f"{error}; will keep trying")
            if not error:
                for mac, ip in self.sending:
                    self.db.execute("DELETE FROM pending_alerts WHERE mac = ?", (mac,))
                    store.event("alert sent", mac, ip)
        self.failing, self.sending = bool(error), []


# --------------------------------------------------------------------- packets

def mac_str(raw):
    return ":".join(f"{b:02x}" for b in raw)


def arp_request(my_mac, my_ip, target_ip, to=BROADCAST):
    return (to + my_mac + struct.pack("!H", ETH_ARP)
            + struct.pack("!HHBBH", 1, ETH_IP, 6, 4, 1)
            + my_mac + socket.inet_aton(my_ip)
            + (b"\0" * 6 if to == BROADCAST else to) + socket.inet_aton(target_ip))


def parse_arp(frame):
    """(sender MAC, sender IP) or None. Requests identify a device too."""
    if len(frame) < 42 or frame[14:20] != b"\x00\x01\x08\x00\x06\x04":
        return None
    return mac_str(frame[22:28]), socket.inet_ntoa(frame[28:32])


def parse_udp(frame):
    """(source IP, source port, payload) from an Ethernet/IPv4/UDP frame."""
    if len(frame) < 42:
        raise ValueError("truncated")
    start = 14 + (frame[14] & 0x0F) * 4
    sport, _, length = struct.unpack_from("!HHH", frame, start)
    return socket.inet_ntoa(frame[26:30]), sport, frame[start + 8:start + length]


def parse_dhcp(data):
    """(client MAC, hostname, vendor class) from a client's DHCP message."""
    if len(data) < 240 or data[0] != 1 or data[2] != 6 or data[236:240] != b"\x63\x82\x53\x63":
        return None
    options, i = {}, 240
    while i + 1 < len(data) and data[i] != 255:
        if data[i] == 0:
            i += 1
            continue
        options[data[i]] = data[i + 2:i + 2 + data[i + 1]]
        i += 2 + data[i + 1]
    if options.get(53) == b"\x07":     # a release: it is leaving, not joining
        return None
    text = {k: options.get(k, b"").decode("utf-8", "replace").strip("\0") for k in (12, 60)}
    return mac_str(data[28:34]), text[12], text[60]


def read_name(data, pos):
    """Decode a possibly compressed DNS name. Returns (name, next position)."""
    labels, end, hops = [], None, 0
    while True:
        size = data[pos]
        if size & 0xC0 == 0xC0:
            end = end if end is not None else pos + 2
            pos = struct.unpack_from("!H", data, pos)[0] & 0x3FFF
            hops += 1
            if hops > 20:
                raise ValueError("compression loop")
        elif size == 0:
            return ".".join(labels), end if end is not None else pos + 1
        else:
            labels.append(data[pos + 1:pos + 1 + size].decode("utf-8", "replace"))
            pos += 1 + size


def parse_mdns(data, src_ip):
    """What an mDNS response says about its sender: hostname, services, model.

    An Apple TV or HomePod answers on behalf of sleeping Macs, so a response
    whose address record is for some other IP says nothing about the sender.
    """
    _, flags, questions, *counts = struct.unpack_from("!6H", data)
    if not flags & 0x8000:
        return None
    pos, services, hosts, model, hostname = 12, set(), {}, "", ""
    for _ in range(questions):
        pos = read_name(data, pos)[1] + 4
    for _ in range(sum(counts)):
        owner, pos = read_name(data, pos)
        rtype, _, _, size = struct.unpack_from("!HHIH", data, pos)
        pos += 10
        body = data[pos:pos + size]
        if len(body) != size:
            raise ValueError("truncated")
        service = re.search(r"(?:^|\.)(_[a-z0-9-]+)\._(?:tcp|udp)\.local$", owner, re.I)
        if service and rtype in (12, 16, 33):
            services.add(service.group(1).lower())
        if rtype == 1 and size == 4:
            hosts[socket.inet_ntoa(body)] = owner
        elif rtype == 12 and owner == reverse_name(src_ip):
            hostname = read_name(data, pos)[0]
        elif rtype == 16:
            i = 0
            while i < len(body):
                key, _, value = body[i + 1:i + 1 + body[i]].decode("utf-8", "replace").partition("=")
                if key.lower() in ("md", "model", "ty") and value:
                    model = value
                i += 1 + body[i]
        pos += size
    if hosts and src_ip not in hosts:
        return None
    hostname = hosts.get(src_ip, hostname)
    services -= {"_services", "_dns-sd", "_sub", "_device-info"}
    return re.sub(r"\.local$", "", hostname), services, model


def reverse_name(ip):
    return ".".join(reversed(ip.split("."))) + ".in-addr.arpa"


def mdns_query(names):
    out = struct.pack("!6H", 0, 0, len(names), 0, 0, 0)
    for name in names:
        for label in name.split("."):
            out += bytes([len(label)]) + label.encode()
        out += b"\0" + struct.pack("!HH", 12, 1)    # PTR, IN
    return out


# --------------------------------------------------------------------- monitor

class NetworkDown(Exception):
    pass


def default_interface():
    """The interface that leads to the router."""
    routes = []
    for line in Path("/proc/net/route").read_text().splitlines()[1:]:
        field = line.split()
        if field[1] == "00000000" and int(field[3], 16) & 1:
            routes.append((int(field[6]), field[0]))
    if not routes:
        raise NetworkDown("no default route")
    return min(routes)[1]


def interface_info(iface):
    """(MAC bytes, IPv4 interface) of a network interface that is up."""
    import fcntl
    try:
        base = Path("/sys/class/net", iface)
        if (base / "carrier").read_text().strip() != "1":
            raise NetworkDown(f"{iface} has no link")
        mac = bytes.fromhex((base / "address").read_text().strip().replace(":", ""))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            request = struct.pack("256s", iface.encode()[:15])
            ip, mask = (socket.inet_ntoa(fcntl.ioctl(s, code, request)[20:24])
                        for code in (0x8915, 0x891B))     # SIOCGIFADDR, SIOCGIFNETMASK
    except OSError as e:
        raise NetworkDown(f"{iface}: {e.strerror}") from e
    return mac, ipaddress.ip_interface(f"{ip}/{mask}")


# Kernel-side filter, so the Pi does not have to look at all its own traffic:
# unfragmented IPv4 UDP, from port 68 (DHCP client) or to/from 5353 (mDNS).
UDP_FILTER = (
    (0x30, 0, 0, 23), (0x15, 0, 8, 17),
    (0x28, 0, 0, 20), (0x45, 6, 0, 0x1FFF),
    (0xB1, 0, 0, 14),
    (0x48, 0, 0, 14), (0x15, 4, 0, 68), (0x15, 3, 0, MDNS_PORT),
    (0x48, 0, 0, 16), (0x15, 1, 0, MDNS_PORT),
    (0x06, 0, 0, 0), (0x06, 0, 0, 0x40000),
)


def packet_socket(iface, ethertype, bpf=()):
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, 0)
    if bpf:
        code = ctypes.create_string_buffer(b"".join(struct.pack("HBBI", *op) for op in bpf))
        program = struct.pack("HP", len(bpf), ctypes.addressof(code))
        s.setsockopt(socket.SOL_SOCKET, 26, program)      # SO_ATTACH_FILTER
    s.bind((iface, ethertype))
    s.setblocking(False)
    return s


class Monitor:
    def __init__(self, store, alerter, iface, scan_every=SCAN_EVERY):
        self.store, self.alerter = store, alerter
        self.iface, self.scan_every = iface, scan_every
        self.my_mac, self.net = interface_info(iface)
        self.arp = packet_socket(iface, ETH_ARP)
        self.udp = packet_socket(iface, ETH_IP, UDP_FILTER)
        self.mdns = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.next_names = 0.0
        self.lookups, self.answers = queue.Queue(), queue.Queue()
        threading.Thread(target=self._router_lookups, daemon=True).start()

    def close(self):
        for s in (self.arp, self.udp, self.mdns):
            s.close()
        self.lookups.put(None)

    def _router_lookups(self):
        """Ask the local DNS server (usually the router) for names. In a thread
        because a lookup can take many seconds to fail."""
        while True:
            item = self.lookups.get()
            if item is None:
                return
            mac, ip = item
            try:
                self.answers.put((mac, socket.gethostbyaddr(ip)[0].split(".")[0]))
            except OSError:
                pass

    def loop(self):
        while True:
            started = time.monotonic()
            self.scan()
            self.store.expire()
            self.store.flush()
            while (left := started + self.scan_every - time.monotonic()) > 0:
                self.listen(min(left, 5))
                self.alerter.tick(self.store)

    def scan(self):
        self.my_mac, self.net = interface_info(self.iface)     # may change with DHCP
        me, my_ip = mac_str(self.my_mac), str(self.net.ip)
        if self.store.seen(me, my_ip):
            with self.store.db:
                self.store.db.execute("UPDATE devices SET known = 1, name = ? WHERE mac = ?",
                                      (f"{clean(socket.gethostname())} (this monitor)", me))
        network = self.net.network
        if network.num_addresses > MAX_HOSTS:
            network = ipaddress.ip_network(f"{my_ip}/24", strict=False)
        for ip in network.hosts():
            if ip != self.net.ip:
                self.send_arp(str(ip))
        # Phones asleep on Wi-Fi miss broadcasts, so also ask quiet ones directly.
        quiet = time.monotonic() - self.scan_every
        for mac, (mono, _) in list(self.store.online.items()):
            if mono < quiet and self.store.current_ip.get(mac):
                self.send_arp(self.store.current_ip[mac], bytes.fromhex(mac.replace(":", "")))
        if time.monotonic() >= self.next_names:
            self.next_names = time.monotonic() + ASK_NAMES_EVERY
            self.ask_names()

    def send_arp(self, ip, to=BROADCAST):
        try:
            self.arp.send(arp_request(self.my_mac, str(self.net.ip), ip, to))
        except (BlockingIOError, InterruptedError):
            pass               # queue full: the next sweep will get it
        self.listen(0.002)     # spaces the requests out while collecting replies

    def ask_names(self):
        """Ask devices what they are called and which services they offer."""
        try:
            group = socket.inet_aton(MDNS_GROUP) + self.net.ip.packed
            try:
                self.mdns.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, group)
            except OSError:
                pass           # already a member
            self.mdns.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, self.net.ip.packed)
            names = [f"{service}._tcp.local" for service, _ in SERVICE_HINTS]
            nameless = self.store.db.execute(
                "SELECT mac, ip FROM devices WHERE online AND ip != '' AND hostname_source < ?",
                (FROM_MDNS,)).fetchall()
            names += [reverse_name(r["ip"]) for r in nameless]
            for i in range(0, len(names), 20):
                self.mdns.sendto(mdns_query(names[i:i + 20]), (MDNS_GROUP, MDNS_PORT))
            for r in nameless:
                self.lookups.put((r["mac"], r["ip"]))
        except OSError as e:
            print(f"name query failed: {e}", flush=True)

    def listen(self, timeout):
        """Handle whatever arrives within `timeout` seconds."""
        for s in select.select([self.arp, self.udp], [], [], timeout)[0]:
            for _ in range(200):
                try:
                    frame, address = s.recvfrom(4096)
                except BlockingIOError:
                    break
                if address[2] == socket.PACKET_OUTGOING:
                    continue
                try:
                    self.handle(frame, s is self.arp)
                except (IndexError, ValueError, struct.error):
                    pass       # malformed packet
        while not self.answers.empty():
            mac, hostname = self.answers.get()
            self.store.learn(mac, hostname, FROM_ROUTER)

    def handle(self, frame, is_arp):
        if is_arp:
            sender = parse_arp(frame)
            if sender and self.store.seen(*sender):
                self.next_names = min(self.next_names, time.monotonic() + 5)
            return
        ip, port, data = parse_udp(frame)
        if port == 68:
            client = parse_dhcp(data)
            if client:
                mac, hostname, dhcp_class = client
                self.store.seen(mac)
                self.store.learn(mac, hostname, FROM_DHCP, dhcp_class=dhcp_class)
        elif ipaddress.ip_address(ip) in self.net.network:
            mac = mac_str(frame[6:12])
            self.store.seen(mac, ip)
            found = parse_mdns(data, ip)
            if found:
                self.store.learn(mac, found[0], FROM_MDNS, found[1], found[2])


def cmd_run(args):
    if not hasattr(socket, "AF_PACKET"):
        sys.exit("The monitor only runs on Linux. Install it on the Raspberry Pi.")
    os.umask(0o077)            # the log is private to its owner
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    store = Store(open_db(args.db, create=True), load_vendors(), args.offline_after)
    if not store.vendors:
        print("warning: no maker list; install the ieee-data package", flush=True)
    alerter = Alerter(store.db, args.alert_delay)
    started, down = False, ""
    try:
        while True:
            monitor = None
            try:
                monitor = Monitor(store, alerter, args.interface or default_interface(), args.scan_every)
                where = f"{monitor.net.network} on {monitor.iface}"
                if not started:
                    store.start(f"watching {where}")
                    started = True
                elif down:
                    store.pause_over()
                    with store.db:
                        store.event("monitor back online", detail=f"watching {where}")
                down = ""
                monitor.loop()
            except PermissionError:
                sys.exit("Needs raw network access: run with sudo, or through the systemd service.")
            except (NetworkDown, OSError) as e:
                if not down:
                    down = str(e) or "network error"
                    if started:
                        with store.db:
                            store.event("monitor offline", detail=f"NOT watching: {down}")
                    else:
                        print(f"waiting for the network: {down}", flush=True)
                time.sleep(5)
            finally:
                if monitor:
                    monitor.close()
    except (KeyboardInterrupt, SystemExit) as e:
        if started:
            store.flush()
            with store.db:
                store.event("monitor stopped", detail="NOT watching from here on")
        if isinstance(e, SystemExit):
            raise


# -------------------------------------------------------------------- commands

def stamp(ts):
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def parse_since(text):
    match = re.fullmatch(r"(\d+)([mhdw])", text)
    if match:
        return time.time() - int(match[1]) * {"m": 60, "h": 3600, "d": 86400, "w": 604800}[match[2]]
    try:
        return dt.datetime.fromisoformat(text).timestamp()
    except ValueError:
        raise argparse.ArgumentTypeError("use e.g. 90m, 24h, 7d or 2026-01-31") from None


def show(headers, rows, as_csv, unknown_column=None):
    if as_csv:
        writer = csv.writer(sys.stdout, lineterminator="\n")
        writer.writerow(headers)
        for row in rows:       # stop a device name from running as a formula in Excel
            writer.writerow(["'" + c if c[:1] in tuple("=+-@") else c for c in row])
        return
    widths = [max(len(r[i]) for r in [headers, *rows]) for i in range(len(headers))]
    for n, row in enumerate([headers, *rows]):
        line = "  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip()
        if n and sys.stdout.isatty() and row[unknown_column] == "UNKNOWN":
            line = f"\033[1;31m{line}\033[0m"
        print(line)


def cmd_devices(args):
    db = open_db(args.db)
    rows = []
    for d in db.execute("SELECT * FROM devices WHERE known = 0 OR ? = 0"
                        " ORDER BY known, online DESC, last_seen DESC", (args.unknown,)):
        title, details = what_is_it(d)
        rows.append(["known" if d["known"] else "UNKNOWN", "online" if d["online"] else "offline",
                     title, d["ip"], d["mac"], stamp(d["first_seen"]), stamp(d["last_seen"]), details])
    show(["STATUS", "NOW", "DEVICE", "IP", "MAC", "FIRST SEEN", "LAST SEEN", "DETAILS"], rows, args.csv, 0)
    if not args.csv:
        strangers = sum(r[0] == "UNKNOWN" for r in rows)
        print(f"\n{len(rows)} device(s), {strangers} unknown."
              + (" Label them with: netwatch review" if strangers else ""))
        beat = db.execute("SELECT value FROM meta WHERE key = 'heartbeat'").fetchone()
        if beat is None or time.time() - beat["value"] > 5 * SCAN_EVERY:
            print("WARNING: the monitor is not watching the network right now"
                  + (f"; last update {stamp(beat['value'])}." if beat else "."))


def cmd_log(args):
    db = open_db(args.db)
    rows = []
    query = ("SELECT d.*, e.ts, e.event, e.mac AS emac, e.ip AS eip, e.detail FROM events e"
             " LEFT JOIN devices d ON d.mac = e.mac WHERE e.ts >= ?"
             " AND (? = 0 OR d.known = 0) ORDER BY e.ts DESC, e.id DESC LIMIT ?")
    for e in db.execute(query, (args.since, args.unknown, args.limit or -1)):
        if e["emac"]:
            title, details = what_is_it(e)
            details = "; ".join(x for x in (e["detail"], details) if x)
            status = "known" if e["known"] else "UNKNOWN"
        else:
            title, details, status = "-", e["detail"], "-"
        rows.append([stamp(e["ts"]), status, e["event"], title, e["eip"], e["emac"], details])
    show(["TIME", "STATUS", "EVENT", "DEVICE", "IP", "MAC", "DETAILS"], rows[::-1], args.csv, 1)


def find_device(db, text):
    if re.fullmatch(r"[\d.]+", text):
        rows = db.execute("SELECT * FROM devices WHERE online AND ip = ?", (text,)).fetchall()
    else:
        mac = text.lower().replace("-", ":")
        rows = db.execute("SELECT * FROM devices WHERE mac = ?", (mac,)).fetchall()
    if len(rows) != 1:
        sys.exit(f"{len(rows)} devices match {text}; use the MAC address from: netwatch devices")
    return rows[0]


def set_known(db, mac, known, name):
    with db:
        db.execute("UPDATE devices SET known = ?, name = ? WHERE mac = ?", (known, clean(name), mac))


def cmd_known(args):
    db = open_db(args.db)
    device = find_device(db, args.device)
    set_known(db, device["mac"], 1, " ".join(args.name))
    print(f"{device['mac']} is now known as {clean(' '.join(args.name))}")


def cmd_unknown(args):
    db = open_db(args.db)
    device = find_device(db, args.device)
    set_known(db, device["mac"], 0, "")
    print(f"{device['mac']} is now flagged as unknown")


def cmd_review(args):
    db = open_db(args.db)
    devices = db.execute("SELECT * FROM devices WHERE known = 0 ORDER BY online DESC, last_seen DESC").fetchall()
    print(f"{len(devices)} unknown device(s). Type a name to mark one as known,"
          " or press Enter to leave it flagged. Ctrl+C stops.\n")
    try:
        for d in devices:
            title, details = what_is_it(d)
            print(f"{title}  ({details})\n  {d['mac']}  {d['ip'] or 'no IP seen'}  "
                  f"{'online now' if d['online'] else 'offline'}, "
                  f"first {stamp(d['first_seen'])}, last {stamp(d['last_seen'])}")
            name = clean(input("  name: "))
            if name:
                set_known(db, d["mac"], 1, name)
            print()
    except (KeyboardInterrupt, EOFError):
        print()


def cmd_alerts(args):
    db = open_db(args.db)
    db.executescript(SCHEMA)       # the log may date from before alerts existed
    target = alert_target(db)
    if args.action == "on":
        server = (args.server or (target[0] if target else NTFY_SERVER)).rstrip("/")
        if not re.match(r"https?://[^/]", server):
            sys.exit("The server must be a URL such as https://ntfy.sh")
        # Anyone who knows the topic can read the alerts, so it has to be unguessable.
        topic = target[1] if target else "netwatch-" + "".join(
            secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(16))
        with db:
            db.executemany("INSERT OR REPLACE INTO settings VALUES (?,?)",
                           [("ntfy_server", server), ("ntfy_topic", topic)])
        print("Phone alerts are on.\n\n"
              "1. Install the ntfy app on your phone (App Store, Google Play or F-Droid).\n"
              "2. In the app, subscribe to this topic"
              + ("" if server == NTFY_SERVER else f" on the server {server}")
              + f":\n\n     {topic}\n\n"
              "3. Check that it works: netwatch alerts test\n\n"
              "Treat the topic like a password: whoever knows it can read your alerts.")
        waiting = db.execute("SELECT COUNT(*) FROM devices WHERE known = 0").fetchone()[0]
        if waiting:
            print(f"\n{waiting} unknown device(s) already in the log will not trigger an alert."
                  " Check them with: netwatch review")
    elif args.action == "off":
        with db:
            db.execute("DELETE FROM settings WHERE key LIKE 'ntfy_%'")
            db.execute("DELETE FROM pending_alerts")
        print("Phone alerts are off. Turning them on again will create a new topic.")
    elif not target:
        sys.exit("Phone alerts are off. Turn them on with: netwatch alerts on")
    elif args.action == "test":
        error = send_ntfy(*target, "netwatch test", "Phone alerts are working.")
        sys.exit(f"Could not send: {error}" if error else print("Sent. It should reach your phone shortly."))
    else:
        print(f"Phone alerts are on.\nServer: {target[0]}\nTopic:  {target[1]}")
        count = db.execute("SELECT COUNT(*) FROM pending_alerts JOIN devices USING (mac)"
                           " WHERE NOT known").fetchone()[0]
        if count:
            print(f"{count} device(s) waiting to be sent.")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="netwatch", description=__doc__.split("\n")[0])
    parser.add_argument("--db", default=os.environ.get("NETWATCH_DB", DEFAULT_DB), help="log file")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("devices", help="every device seen so far, unknown ones first")
    p.add_argument("--unknown", action="store_true", help="only unknown devices")
    p.add_argument("--csv", action="store_true", help="CSV output, for Excel")
    p.set_defaults(func=cmd_devices)

    p = sub.add_parser("log", help="who connected and disconnected, and when")
    p.add_argument("--unknown", action="store_true", help="only unknown devices")
    p.add_argument("--since", type=parse_since, default="7d", help="90m, 24h, 7d (default) or a date")
    p.add_argument("--limit", type=int, default=0, help="only the most recent N entries")
    p.add_argument("--csv", action="store_true", help="CSV output, for Excel")
    p.set_defaults(func=cmd_log)

    p = sub.add_parser("review", help="go through the unknown devices and name yours")
    p.set_defaults(func=cmd_review)

    p = sub.add_parser("known", help="mark one device as known")
    p.add_argument("device", help="MAC address, or IP address of an online device")
    p.add_argument("name", nargs="+")
    p.set_defaults(func=cmd_known)

    p = sub.add_parser("unknown", help="flag a device as unknown again")
    p.add_argument("device", help="MAC address, or IP address of an online device")
    p.set_defaults(func=cmd_unknown)

    p = sub.add_parser("alerts", help="phone alerts for new unknown devices")
    p.add_argument("action", nargs="?", choices=["status", "on", "test", "off"], default="status")
    p.add_argument("--server", help=f"your own ntfy server (default: {NTFY_SERVER})")
    p.set_defaults(func=cmd_alerts)

    p = sub.add_parser("run", help="the monitor itself (normally run by systemd)")
    p.add_argument("--interface", help="network interface (default: the one with the default route)")
    p.add_argument("--scan-every", type=int, default=SCAN_EVERY, metavar="SECONDS")
    p.add_argument("--offline-after", type=int, default=OFFLINE_AFTER, metavar="SECONDS")
    p.add_argument("--alert-delay", type=int, default=ALERT_DELAY, metavar="SECONDS")
    p.set_defaults(func=cmd_run)

    args = parser.parse_args(argv)
    try:
        args.func(args)
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


if __name__ == "__main__":
    main()
