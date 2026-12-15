# pulse-presence

[![tests](https://github.com/edsaryan/pulse-presence/actions/workflows/ci.yml/badge.svg)](https://github.com/edsaryan/pulse-presence/actions/workflows/ci.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)
![ESPHome](https://img.shields.io/badge/firmware-ESPHome-000000.svg)

**Room-level "is this person here?" from the Bluetooth heart-rate strap they already wear, heard by a $10 ESP32 on a USB cable.**

No cameras, no cloud, no phone app, no Wi-Fi on the sensor. The strap broadcasts its heart rate over Bluetooth; the ESP32 passively
listens (it never connects, so the strap's phone sync is unaffected) and reports signal strength over USB serial. A small Python
program turns that into four clean events (`arrived`, `left`, `away_soft`, `returned_soft`) that run **your** commands or webhooks:
lights, a Home Assistant automation, a shell script, anything.

```mermaid
flowchart LR
    strap["Heart-rate strap<br/><i>broadcasting HR</i>"]
    esp["ESP32<br/><i>passive Bluetooth scan</i>"]
    py["pulse_presence.py<br/><i>smoothing · hysteresis<br/>restart-proof state</i>"]
    act["Your script<br/>or webhook"]
    strap -. Bluetooth LE .-> esp
    esp -- USB serial --> py
    py -- "arrived · left<br/>away_soft · returned_soft" --> act
```

Why a strap and not a phone or a motion sensor? It is *you*, specifically, it works through walls at room level, it does not
need you to move (a motion sensor turns your lights off while you sit watching a film), and a phone's Bluetooth address
is randomised while a strap's is stable.

> Not affiliated with, endorsed by or sponsored by WHOOP or any other strap maker. It uses only the standard Bluetooth Heart Rate
> service, no reverse engineering and no vendor API. "WHOOP" is a trademark of its owner and is named here only to say what it works with.

## What it's for

It started as a way to switch lights and wake a desk robot. The four events are good for:

- **Lights.** On when you walk into the room, off a couple of minutes after you leave, and back on by themselves if you
  only stepped out for a coffee (`arrived`, `away_soft`, `returned_soft`).
- **Waking a robot or starting a program.** `arrived` launches it, so it is ready (and can say hello) when you sit down.
- **Lock the computer** when you walk away from the desk (`away_soft`).
- **Heating or a fan** that only runs while you're in the room (`arrived`, `left`).
- **Pause music or a film** when you step out, and resume it when you're back (`away_soft`, `returned_soft`).
- **A desk-time log:** a script that appends a line to a CSV file on every `arrived` and `left`.
- **More than one room:** run a second board with its own config and `run_dir`, for example one next to a home treadmill
  that switches on the fan and your workout playlist when you step into the gym corner.

Please don't use it for locks, alarms or anything that has to be secure: see [Limits](#limits-please-read).

## What you need

- A strap or watch that **broadcasts** heart rate over Bluetooth LE. WHOOP does this when *Heart Rate Broadcast* is enabled in its app;
  most chest straps and many watches have an equivalent.
- An **ESP32** board with a USB-to-UART bridge. Tested on an ESP32-S3-DevKitC-1 clone; a classic ESP32 works with a one-line change.
- A computer that stays on near the board (Mac mini, Raspberry Pi, a home server) running Python 3.10+ and `pyserial`.
- A USB cable. **Plug the board straight into the computer, not into a shared hub** (see Troubleshooting).

## Quick start

1. **Flash the board** (needs [ESPHome](https://esphome.io)):
   ```
   cd esphome
   cp secrets.yaml.example secrets.yaml        # leave the placeholder address for now
   esphome run pulse-presence.yaml             # choose the USB port
   ```
   With the strap on and broadcasting, watch the log for a line like `ble-heart  AA:BB:...  name='...'  rssi=-62 dBm  heart-rate-service=yes`.
   Put that address in `secrets.yaml` as `strap_mac` and run the same command again.
2. **Check the status line** (115200 baud on the board's USB port): `PRES present=1 rssi=-67 adv=1130 up=12` every two seconds.
3. **Install and configure the listener:**
   ```
   pip install -r requirements.txt
   cp config.example.json config.json          # set serial_port and your actions
   python3 pulse_presence.py --config config.json --calibrate
   ```
   Walk to the places that matter (your chair, the door, the next room) and note the readings. Put `arrive_dbm` about 5 dB below your usual spot
   and `leave_dbm` about 10 dB below that.
4. **Dry run first**, then go live:
   ```
   python3 pulse_presence.py --config config.json            # prints what it WOULD do
   python3 pulse_presence.py --config config.json --live     # runs your actions
   ```
5. Run it as a service: see [docs/run-as-a-service.md](docs/run-as-a-service.md).

## Events and actions

| event | when |
|---|---|
| `arrived` | the smoothed signal is stronger than `arrive_dbm` for `arrive_hold_s` |
| `away_soft` | weaker than `leave_dbm` (or silent) for `soft_hold_s`: "probably gone", cheap and undoable (lights off) |
| `returned_soft` | the signal is back for `return_hold_s` after an `away_soft` action ran: undo it |
| `left` | weaker than `leave_dbm` for `leave_hold_s`: properly gone |
| `sensor_down` | the board has sent nothing for `sensor_down_after_s` (default 60): unplugged, USB trouble, crashed |
| `sensor_up` | the board is talking again after a `sensor_down` |

`sensor_down` and `sensor_up` are about the sensor, not about you: use them for a notification, so a broken board never fails
silently. Guest mode does not mute them.

Each event lists actions in `config.json`. An action is either `{"run": ["cmd", "arg"]}` or `{"url": "http://...", "method": "POST"}`.
Per-action options: `"hours": ["15:30","08:00"]` (only then; may wrap midnight), `"cooldown_s": 120`, `"require_real_absence": true`.
[`examples/lights.sh`](examples/lights.sh) is a ready-to-copy action that switches a Home Assistant light.

Commands get `PULSE_EVENT`, `PULSE_RSSI`, `PULSE_REAL_ABSENCE` (on `arrived` only: `1` after a genuine absence of at least `min_real_absence_s`, else `0`; empty for other events) and
`PULSE_FLAGS` in their environment. A command that exits with code **3** means "I had nothing to do" (for example the lights were already off),
and then `returned_soft` is not armed, so the program will not switch on lights it never switched off.

An `arrived` carrying any `suppressed:*` flag runs nothing: `startup` (it was already here when the program started),
`guest-mode`, `quiet-hours`, `cooldown`.
Create `<run_dir>/guest_mode` to suppress every action (a visitor is over, a film night).

## Why it is built this way (every item below really happened)

- **A dead sensor is not an absence.** A USB hub reset silenced the board and the system turned the lights off on someone sitting at
  the desk. Now the serial port is reopened automatically, and while the board is silent the state machine freezes and cancels pending timers.
- **A dead sensor should not be a secret either.** Freezing is safe but silent, so a broken board went unnoticed for an afternoon.
  Now it raises `sensor_down`, and `--health` lets anything outside check on the listener (see [docs/run-as-a-service.md](docs/run-as-a-service.md)).
- **A restart is not an arrival.** The previous state is saved and restored (if under 15 minutes old). A restart used to look like someone
  walking in, and switched the lights on during a film.
- **A weak signal is not a departure.** Bodies, blankets and antenna angles can cost 15 dB or more at three feet. An arrival only counts as a *real*
  one (`PULSE_REAL_ABSENCE=1`) after a stretch of really-gone signal lasting `min_real_absence_s`.
- **Silence while at the keyboard is not absence.** Optional activity veto: macOS keyboard/mouse idle time, or the modification time of any
  file you touch from elsewhere.
- **A stalled scanner.** The firmware counts every Bluetooth advertisement from any device. If the board is alive but that counter freezes
  for `scan_stall_s`, the program resets it once per stall episode (a radio-quiet empty house can look stalled, so it never loops).
- **No Wi-Fi on the board.** A board retrying a network it cannot join (guest networks isolate clients) competes with its own Bluetooth radio.

A one-line-per-minute diagnostics file (`presence_minutes.csv`: readings heard, signal range, board lines, reboots) lets you explain a
dropout after the fact. It contains only numbers.

## Troubleshooting

- **Weak signal even three feet away.** Try wrist toward the board, board antenna end facing the room, board on a shelf not behind a computer
  or a metal case. Read the live numbers with `--calibrate` while you move.
- **Random "silence".** Check `presence_minutes.csv` and your OS log for USB errors on the board's port; move it off the hub.
- **"Resource busy".** Only one program may hold the serial port; stop the listener before flashing.
- **Opening the serial port resets the board.** Expected, harmless.
- **Linux:** the port is usually `/dev/ttyUSB0` or `/dev/ttyACM0`; add yourself to the `dialout` group. (The macOS-only idle-time veto is simply unavailable.)

## Limits (please read)

It identifies only the person wearing the strap, at **room** level, not an exact position. It is a convenience tool, **not a security system**:
anyone can take the strap off or leave it behind. If you also want to detect people who do not wear one, pair it with a motion or mmWave sensor.

## Privacy and ethics

Presence data about people is personal data. Everything here stays on your machine, but use it on yourself, or with the clear agreement of
the people involved. Use the guest mode when visitors are in the house. Do not track someone who has not agreed.

## Tests

```
python3 tests/test_pulse_presence.py     # synthetic data and a fake serial port; no hardware needed
```

CI runs the tests on Python 3.10 and 3.13. Tested by hand with ESPHome 2026.11 and an ESP32-S3 clone on macOS. Linux is expected to work but is untested.

## Licence

MIT, see [LICENSE](LICENSE).
