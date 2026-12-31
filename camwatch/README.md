# camwatch

Records home cameras on a Raspberry Pi and keeps only the clips with something
relevant in them: people, vehicles and pets by default. Made for Wyze Cam v3
without a subscription, but any camera with an RTSP stream should work.

> **This repository is public.** Camera passwords live in `/etc/camwatch.ini` and
> footage in the folder you choose, both on the Pi. Neither belongs in here.

**Status:** tested on a PC with simulated cameras. Not yet tried on a Raspberry
Pi 3 or with a real Wyze camera; `camwatch test` checks both.

## Prepare each camera

1. Update the Wyze app (3.9 or later) and the camera's firmware (4.36.16 or later).
2. In the camera's live view: Settings > Advanced Settings > RTSP. Switch it on and
   choose a login. Leave the camera's sound on; without it there is reportedly
   no video.
3. Give the camera a fixed IP address in your router.

## Install

Connect a USB drive to the Pi for the clips: constant recording wears out SD
cards. It has to be mounted at the same place after every start (an
`/etc/fstab` entry), and you have to be able to write to it. Then:

```bash
git clone https://github.com/patzoul/main.git
cd main/camwatch
sudo ./install.sh
mkdir /mnt/usb/camwatch      # wherever your drive is
nano /etc/camwatch.ini       # that folder, and your cameras
camwatch test
```

`camwatch test` says for each camera whether video arrives, and whether the Pi is
fast enough. If so, start it. From then on it also starts with the Pi:

```bash
sudo systemctl enable --now camwatch
```

To update later: `git pull && sudo ./install.sh`. Settings and clips are kept.

## Use

| Folder | Contains | Kept |
|---|---|---|
| `events/<date>/` | relevant clips, named by time, camera and what was seen, with a picture | 30 days |
| `rejected/<date>/` | clips where something else moved | 2 days |
| `incoming/` | being recorded, or waiting to be sorted | minutes |

Clips without any movement are deleted at once. When the drive is nearly full,
rejected and waiting clips go first; events are never deleted early.

**Look through `rejected` during the first days.** If something relevant is in
there, lower `confidence`. If `events` has too much, raise it, leave out what you
don't need from `keep`, or use `ignore` for a street or tree. Restart afterwards:
`sudo systemctl restart camwatch`.

Copy the events to Windows or a Mac, for example into a OneDrive folder:

```bash
scp -r pi@raspberrypi:/mnt/usb/camwatch/events .
```

`camwatch check clip.mp4` says what would happen to a clip, without touching it.

## How it works

ffmpeg saves each camera's stream as it is, in one-minute clips. About one frame
per second is compared with the previous one. Only if something moved, a small
neural network (YOLOX-Nano) looks for relevant objects, and they only count where
the movement was. So a parked car does not make every clip relevant.

## What it cannot do

- **It misses things.** Small, distant, dark or half-hidden objects, and anything
  in view for less than a second or so. Do not rely on it as your only security.
- **It does not know who someone is**, and has no class for packages.
- **No live alerts.** A clip is sorted a minute or more after it happened.
- **Shadows moving across a parked car** can make a clip relevant.
- Sound is off by default (`audio = yes` records it). Recording conversations, or
  areas outside your home, is restricted by law in many places.
- Someone logged in to the Pi can see the camera login in the process list.

## Troubleshooting

`systemctl status camwatch` and `journalctl -u camwatch` show what it is doing.
If a camera refuses the login, wait a few minutes: it blocks new attempts for a
while. If the RTSP menu shows an error, switch RTSP off, restart the camera and
set it up again.

Uninstall with `sudo systemctl disable --now camwatch`, then remove
`/etc/systemd/system/camwatch.service`, `/usr/local/bin/camwatch`,
`/usr/local/share/camwatch`, `/etc/camwatch.ini` and your clips.

Tests: `python3 -m unittest` in this folder.
