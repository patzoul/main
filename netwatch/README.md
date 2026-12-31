# netwatch

Logs every device that connects to your home network, says what each one is,
and flags the ones you haven't marked as known. Runs on an always-on Raspberry
Pi and needs only Python's standard library.

> **This repository is public.** The log lives on the Pi, in
> `/var/lib/netwatch/`, and never belongs in here: it says which devices you own
> and when they (so probably you) are home. The same goes for CSV exports.

## Install

On the Pi, connected to the network you want to watch:

```bash
git clone https://github.com/patzoul/main.git
cd main/netwatch
sudo ./install.sh
```

At first *everything* is unknown. After about 15 minutes, name the devices you
recognise, and leave the rest flagged:

```bash
netwatch review
```

To update later: `git pull && sudo ./install.sh`. The log is kept.

## Use

| Command | Shows |
|---|---|
| `netwatch devices` | every device ever seen, unknown ones first |
| `netwatch log` | who connected and disconnected in the past 7 days |
| `netwatch log --unknown --since 24h` | only strangers, only the past day |
| `netwatch review` | walks through the unknown devices so you can name them |
| `netwatch known <mac or ip> <name>` | marks one device as known |
| `netwatch unknown <mac or ip>` | flags it again |

From Windows or a Mac, use SSH. With `--csv` you get a file for Excel:

```bash
ssh pi@raspberrypi netwatch log --unknown
ssh pi@raspberrypi netwatch log --since 30d --csv > network-log.csv
ssh -t pi@raspberrypi netwatch review
```

## How it works

Once a minute it sends an ARP request to every address on the subnet; a device
has to answer ARP to use IPv4. In between it listens for the ARP, DHCP and mDNS
messages devices broadcast when they join. A device is logged as disconnected
after 15 minutes of silence, dated to when it was last heard.

"What it is" is a guess from the manufacturer registered for its MAC address,
the name it gives itself, and the services it announces. Devices choose what
they announce, so read it as a hint, not proof.

Periods when the monitor was not watching are logged too, so a quiet stretch in
the log can be told apart from a blind one.

## What it cannot do

- **"Known" means a known MAC address.** Someone who copies the address of one of
  your devices looks like that device.
- **Phones that change their address look new.** iPhones, Android phones and some
  laptops can use a private Wi-Fi address. If one of yours keeps coming back as
  unknown, turn that off, or set it to fixed, for your home network.
- **It sees one network.** Guest Wi-Fi and VLANs are normally separate and
  invisible to it. So is a device that only uses IPv6 or stays completely silent.
- **It logs presence, not activity.** It does not see which sites or devices
  something talks to, and it does not block anything. To remove a stranger,
  change the Wi-Fi password or block it in the router.

## Troubleshooting

`systemctl status netwatch` and `journalctl -u netwatch` show whether it is
running. Uninstall with `sudo systemctl disable --now netwatch`, then remove
`/etc/systemd/system/netwatch.service`, `/usr/local/bin/netwatch` and, to erase
the log, `/var/lib/netwatch`.

Tests: `python3 -m unittest` in this folder.
