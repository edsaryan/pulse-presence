#!/usr/bin/env python3
"""pulse-presence: room-level "is this person here?" from a Bluetooth heart-rate strap heard by an ESP32 on USB.

The ESP32 (see esphome/pulse-presence.yaml) passively listens for the strap's heart-rate broadcast and prints one status line
every two seconds over USB serial. This program reads those lines, smooths the signal, applies hysteresis and timing so a flicker
never triggers anything, and emits four events:

    arrived        the strap became strong and stayed strong
    left           the strap stayed weak or silent for leave_hold_s
    away_soft      the strap has been weak/silent for soft_hold_s (a short "probably gone" signal, e.g. to turn lights off)
    returned_soft  the signal came back after an away_soft action ran (undo what away_soft did)

and two about the sensor itself, so a broken board never fails silently:

    sensor_down    the board has sent nothing for sensor_down_after_s (unplugged, USB glitch, crashed)
    sensor_up      the board is talking again after a sensor_down

Each event can run commands or call URLs (the "actions" section of the config). Nothing else is built in: no lights, no cloud.

It is deliberately defensive, because every failure mode below really happened:
  * USB glitch / hub reset         -> the serial port is reopened, and a dead sensor never counts as "person left"
  * restart of this program        -> the previous state is restored, so a restart is never an "arrival"
  * weak but present signal        -> a short weak patch (couch, bathroom) is not an absence ("real_absence" flag on arrivals)
  * stalled Bluetooth scanner      -> the board is reset once per stall episode
  * person at the keyboard         -> optional activity veto (macOS keyboard/mouse idle time, or any file you touch)

DEFAULT IS A DRY RUN: it prints what it WOULD do. Add --live to really run the actions.

    python3 pulse_presence.py --config config.json --calibrate     live signal readout for walking around (about 60 s)
    python3 pulse_presence.py --config config.json                 dry run
    python3 pulse_presence.py --config config.json --live          run the actions
    python3 pulse_presence.py --config config.json --health        exit 0 if the running listener and its sensor are fine

Guest mode: create the file  <run_dir>/guest_mode  to suppress every action (delete it to resume).
MIT licence. Not affiliated with WHOOP or any strap maker; it uses the standard Bluetooth Heart Rate service only.
"""
import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime

DEFAULTS = {
    "serial_port": "/dev/ttyUSB0",        # macOS: /dev/cu.usbserial-XXXX or /dev/cu.usbmodemXXXX. Only one program may hold the port.
    "run_dir": "./run",                   # status, state, minute log and guest_mode live here
    "poll_seconds": 2.0,
    "serial_stale_s": 8,                  # no status line for this long = "strap not heard"
    "arrive_dbm": -80,                    # smoothed signal stronger than this counts as "near"   (tune with --calibrate)
    "leave_dbm": -88,                     # smoothed signal weaker than this (or silence) counts as "away"
    "arrive_hold_s": 6,                   # must stay near this long before "arrived"
    "soft_hold_s": 120,                   # away this long -> "away_soft"
    "leave_hold_s": 240,                  # away this long -> "left"
    "return_hold_s": 20,                  # signal back for this long after away_soft -> "returned_soft"
    "smooth_window": 5,                   # median over the last N polls
    "min_real_absence_s": 600,            # an absence shorter than this is flagged real_absence=false on the next arrival
    "arrive_cooldown_s": 600,             # an arrival within this long of the previous accepted one is suppressed (cooldown)
    "quiet_hours": None,                  # e.g. ["23:00", "07:00"]: arrivals in this window are suppressed
    "startup_grace_s": 45,                # an arrival this soon after the program starts is suppressed (you were already here)
    "activity": {"macos_hid_idle": False, "files": [], "veto_s": 150},   # recent activity means "here": never away
    "scan_stall_s": 120,                  # board alive but no advertisement from ANY device for this long = scanner stalled
    "scan_reset_cooldown_s": 600,
    "sensor_down_after_s": 60,            # board silent this long -> "sensor_down" event (a reconnect takes a few seconds)
    "health_max_age_s": 30,               # --health: the status file must be fresher than this (the listener rewrites it every poll)
    "actions": {},                        # see config.example.json
}


# --------------------------------------------------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------------------------------------------------
def load_conf(path):
    conf = json.loads(json.dumps(DEFAULTS))
    if path:
        if not os.path.exists(path):
            sys.exit(f"config file not found: {path}\n(copy config.example.json to config.json and edit it)")
        try:
            with open(path) as f:
                user = json.load(f)
        except json.JSONDecodeError as ex:
            sys.exit(f"{path} is not valid JSON: {ex}")
        for k, v in user.items():
            if k == "activity" and isinstance(v, dict):
                conf["activity"].update(v)
            else:
                conf[k] = v
    conf["run_dir"] = os.path.abspath(os.path.expanduser(conf["run_dir"]))
    return conf


def in_hours(window, now_dt):
    """window is None or ["HH:MM", "HH:MM"] (may wrap midnight)."""
    if not window:
        return True
    hm = now_dt.strftime("%H:%M")
    a, b = window
    return (a <= hm or hm < b) if a > b else (a <= hm < b)


def in_quiet_hours(conf, now_dt=None):
    q = conf.get("quiet_hours")
    return bool(q) and in_hours(q, now_dt or datetime.now())


# --------------------------------------------------------------------------------------------------------------------
# the state machine (pure: no I/O, tested on synthetic data)
# --------------------------------------------------------------------------------------------------------------------
class Decider:
    def __init__(self, conf):
        self.c = conf
        self.window = []
        self.state = "away"              # away | near
        self.since = None                # when the current "away-ish" or "near-ish" candidate condition started
        self.last_arrival = -1e12
        self.t_start = None
        self.soft_fired = False
        self.ret_since = None
        self.away_run_start = None       # start of the current stretch of away-grade signal
        self.last_away_len = None        # length of the most recent completed stretch
        self.last_away_end = None

    # ---- persistence across restarts
    def export_state(self):
        return {"state": self.state, "away_run_start": self.away_run_start, "last_away_len": self.last_away_len,
                "last_away_end": self.last_away_end, "soft_fired": self.soft_fired, "saved": time.time()}

    def import_state(self, d, now, max_age_s=900):
        """Restore after a restart so a restart is never an arrival. Ignored if the saved state is older than max_age_s."""
        try:
            if now - float(d.get("saved", 0)) > max_age_s:
                return False
            self.state = d["state"] if d.get("state") in ("near", "away") else "away"
            self.away_run_start, self.last_away_len = d.get("away_run_start"), d.get("last_away_len")
            self.last_away_end, self.soft_fired = d.get("last_away_end"), bool(d.get("soft_fired"))
            self.t_start = None
            return True
        except Exception:
            return False

    def hold(self):
        """The sensor itself is down: forget pending timers and the stale window. Unknown is not absent."""
        self.window, self.since, self.ret_since, self.away_run_start = [], None, None, None

    def real_absence(self, now):
        """Was the stretch of away-grade signal just before this arrival long enough, and recent enough, to be a real absence?"""
        if self.last_away_len is None or self.last_away_end is None:
            return False
        return self.last_away_len >= self.c["min_real_absence_s"] and now - self.last_away_end <= 300

    def smooth(self, rssi):
        self.window.append(rssi if rssi is not None else -127.0)   # silence is a very weak reading, so the median falls with it
        self.window = self.window[-int(self.c["smooth_window"]):]
        return statistics.median(self.window)

    def update(self, rssi, now, guest=False, quiet=False, active=False):
        """Feed one reading. Returns (events, smoothed_dbm). Event strings: arrived, left, away_soft, returned_soft, and
        flags 'suppressed:startup|guest-mode|quiet-hours|cooldown' and 'short-absence' attached to an arrival."""
        s = self.smooth(rssi)
        ev = []
        if self.t_start is None:
            self.t_start = now
        near = s >= self.c["arrive_dbm"]
        away = s <= self.c["leave_dbm"] and not active      # recent activity proves the person is here
        if away:
            if self.away_run_start is None:
                self.away_run_start = now
        elif self.away_run_start is not None:
            self.last_away_len, self.last_away_end, self.away_run_start = now - self.away_run_start, now, None

        if self.state == "away":
            if near:
                self.since = self.since or now
                if now - self.since >= self.c["arrive_hold_s"]:
                    self.state, self.since, self.soft_fired = "near", None, False
                    ev.append("arrived")
                    if not self.real_absence(now):
                        ev.append("short-absence")
                    if now - self.t_start < self.c["startup_grace_s"]:
                        ev.append("suppressed:startup")
                    elif guest:
                        ev.append("suppressed:guest-mode")
                    elif quiet:
                        ev.append("suppressed:quiet-hours")
                    elif now - self.last_arrival < self.c["arrive_cooldown_s"]:
                        ev.append("suppressed:cooldown")
                    else:
                        self.last_arrival = now
            else:
                self.since = None
        else:  # near
            if away:
                self.ret_since = None
                self.since = self.since or now
                if not self.soft_fired and now - self.since >= self.c["soft_hold_s"]:
                    self.soft_fired = True
                    ev.append("away_soft")
                    if guest:
                        ev.append("suppressed:guest-mode")
                if now - self.since >= self.c["leave_hold_s"]:
                    self.state, self.since, self.soft_fired = "away", None, False
                    ev.append("left")
                    if guest:
                        ev.append("suppressed:guest-mode")
            else:
                self.since = None
                if self.soft_fired:                       # the soft-away alarm was false and the signal is back
                    self.ret_since = self.ret_since or now
                    if now - self.ret_since >= self.c["return_hold_s"]:
                        ev.append("returned_soft")
                        if guest:
                            ev.append("suppressed:guest-mode")
                        self.soft_fired, self.ret_since = False, None
                else:
                    self.ret_since = None
        return ev, s


# --------------------------------------------------------------------------------------------------------------------
# actions
# --------------------------------------------------------------------------------------------------------------------
def select_actions(conf, event, flags, now_dt, now_ts, last_run, soft_armed):
    """Which configured actions should run for this event? Pure function (tested).
    Per-action options: "hours": ["HH:MM","HH:MM"], "cooldown_s": N, "require_real_absence": true.
    Events carrying any 'suppressed:*' flag run nothing. returned_soft only runs if an away_soft action actually ran."""
    if any(f.startswith("suppressed:") for f in flags):
        return []
    if event == "returned_soft" and not soft_armed:
        return []
    out = []
    for i, act in enumerate(conf.get("actions", {}).get(event, [])):
        if act.get("require_real_absence") and "short-absence" in flags:
            continue
        if not in_hours(act.get("hours"), now_dt):
            continue
        if now_ts - last_run.get((event, i), -1e12) < act.get("cooldown_s", 0):
            continue
        out.append((i, act))
    return out


def run_action(act, event, rssi, flags):
    """Run one action. Returns a short result string and an exit-style code (0 ok, 3 'nothing to do', other = failure)."""
    # real absence only means something for an arrival; other events get an empty value
    real = ("0" if "short-absence" in flags else "1") if event == "arrived" else ""
    env = dict(os.environ, PULSE_EVENT=event, PULSE_RSSI="" if rssi is None else f"{rssi:.0f}",
               PULSE_REAL_ABSENCE=real, PULSE_FLAGS=",".join(flags))
    if "run" in act:
        r = subprocess.run(act["run"], capture_output=True, text=True, timeout=act.get("timeout_s", 30), env=env)
        return f"exit {r.returncode}", r.returncode
    if "url" in act:
        body = json.dumps(dict(act.get("json", {}), event=event)).encode()
        req = urllib.request.Request(act["url"], data=body, method=act.get("method", "POST"),
                                     headers=dict({"Content-Type": "application/json"}, **act.get("headers", {})))
        with urllib.request.urlopen(req, timeout=act.get("timeout_s", 10)) as resp:
            return f"HTTP {resp.status}", 0
    return "no 'run' or 'url' in action", 1


def do_actions(conf, ev, flags, rssi, live, last_run, soft_armed):
    """Select and run (or, in a dry run, print) the actions for one event. Returns True if any action did something (exit 0)."""
    ran_any = False
    for i, act in select_actions(conf, ev, flags, datetime.now(), time.time(), last_run, soft_armed):
        if not live:
            log(f"  (dry run) would run action {ev}[{i}]: {act.get('run') or act.get('url')}")
            continue
        try:
            result, code = run_action(act, ev, rssi, flags)
        except Exception as ex:
            result, code = type(ex).__name__, 1
        log(f"  action {ev}[{i}] -> {result}")
        last_run[(ev, i)] = time.time()
        if code == 0:
            ran_any = True                 # code 3 means "nothing to do" and does not arm returned_soft
    return ran_any


# --------------------------------------------------------------------------------------------------------------------
# serial source: robust against USB glitches
# --------------------------------------------------------------------------------------------------------------------
class SerialSource:
    """Reads 'PRES present=<0|1> rssi=<dBm> adv=<n> up=<s>' lines from the board in a background thread, and reopens the
    port if it errors or goes silent. Opening the port resets the board; that is harmless."""

    RX = re.compile(r"PRES present=(\d) rssi=(-?\d+)(?: adv=(\d+) up=(\d+))?")
    BOOT_RX = re.compile(r"ESP-ROM|ESPHome version|rst:0x|Booting")

    def __init__(self, port, serial_module=None):
        if serial_module is None:
            try:
                import serial as serial_module
            except ImportError:
                sys.exit("pyserial is required:  pip install pyserial")
        self.port, self.serial_mod = port, serial_module
        self.ser = None
        self.latest, self.stamp = None, 0.0
        self.adv, self.adv_rise, self.up = None, time.time(), None
        self.lines, self.boots, self.reconnects, self.resets = 0, 0, 0, 0
        self.last_line, self.last_reset = time.time(), 0.0
        self.last_data = time.time()          # like last_line, but reopening the port does not move it: only real data does
        self._open()
        threading.Thread(target=self._run, daemon=True).start()

    def _open(self):
        try:
            if self.ser is not None:
                try:
                    self.ser.close()
                except Exception:
                    pass
            self.ser = self.serial_mod.Serial(self.port, 115200, timeout=1)
            try:
                self.ser.setDTR(False)        # try not to reset the board when the port opens (not all adapters allow it)
                self.ser.setRTS(False)
            except Exception:
                pass
            self.last_line = time.time()
            return True
        except Exception:
            self.ser = None
            return False

    def _run(self):
        buf = b""
        while True:
            if self.ser is None or time.time() - self.last_line > 20:     # dead or silent port: try again every few seconds
                time.sleep(3)
                if self._open():
                    self.reconnects += 1
                    log(f"board: serial link was silent, reopened the port (#{self.reconnects})")
                    buf = b""
                continue
            try:
                buf += self.ser.read(256)
            except Exception:
                self.ser = None
                continue
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                self._line(line.decode("utf-8", "ignore"))

    def _line(self, text):
        self.lines += 1
        self.last_line = self.last_data = time.time()
        if self.BOOT_RX.search(text):
            self.boots += 1
        m = self.RX.search(text)
        if m:
            present, rssi = int(m.group(1)), float(m.group(2))
            self.latest = rssi if (present and rssi > -126) else None
            self.stamp = time.time()
            if m.group(3) is not None:
                adv, self.up = int(m.group(3)), int(m.group(4))
                if self.adv is None or adv != self.adv:            # the counter moved (or the board rebooted)
                    self.adv_rise = time.time()
                self.adv = adv

    def rssi(self, stale_s):
        """Current reading in dBm, or None when the strap is not being heard."""
        return None if time.time() - self.stamp > stale_s else self.latest

    def link_ok(self, max_silence_s=20.0):
        """False means the SENSOR is down (USB glitch, unplugged): says nothing about the person."""
        return self.ser is not None and time.time() - self.last_line < max_silence_s

    def reset_board(self):
        """Pulse the reset line (RTS), the same thing opening the port does."""
        self.ser.setDTR(False)
        self.ser.setRTS(True)
        time.sleep(0.15)
        self.ser.setRTS(False)
        self.last_reset, self.adv_rise = time.time(), time.time()
        self.resets += 1


def scanner_stalled(now, board_alive, adv_known, adv_rise, last_reset, stall_s, cooldown_s):
    """True when the board is talking but has heard no advertisement from ANY device for stall_s and a reset is allowed.
    A quiet strap alone never triggers it: other people's phones and TVs keep the counter moving. (An empty, radio-quiet house
    can look stalled too, so callers reset at most once per stall episode.)"""
    return bool(board_alive and adv_known and now - adv_rise >= stall_s and now - last_reset >= cooldown_s)


class SensorWatch:
    """Turns "how long has the board been silent?" into sensor_down / sensor_up events. Pure: no I/O, tested with fake numbers.

    sensor_down fires once, after down_after_s of silence. sensor_up fires once, when data flows again after a sensor_down.
    A short silence (a USB reconnect) fires nothing at all."""

    def __init__(self, down_after_s):
        self.down_after_s = down_after_s      # this much silence means the sensor is down
        self.down = False                     # True between a sensor_down and the next sensor_up
        self.last_silence = 0.0

    def update(self, silence_s):
        # The silence clock only ever goes DOWN when the board sends data, so "shorter than last time" means "talking again".
        # No threshold needed, which keeps it from flapping whatever down_after_s is set to.
        data_arrived = silence_s < self.last_silence
        self.last_silence = silence_s
        if not self.down and silence_s >= self.down_after_s:
            self.down = True
            return ["sensor_down"]
        if self.down and data_arrived:
            self.down = False
            return ["sensor_up"]
        return []


def health_check(status, now, max_age_s):
    """Judge a presence_status.json written by a running listener. Returns (ok, message). Pure (tested).
    A stale file means the listener itself has stopped: it cannot report its own death, so freshness is the check."""
    if status is None:
        return False, "no status file: is the listener running, with the same run_dir?"
    age = now - status.get("updated", 0)
    if age > max_age_s:
        return False, f"listener not running: status file last updated {age:.0f} s ago"
    if status.get("sensor") == "down":
        return False, f"sensor down: no data from the board for {status.get('sensor_silent_s', '?')} s"
    return True, f"ok: state {status.get('state')}, sensor {status.get('sensor', 'unknown')}"


# --------------------------------------------------------------------------------------------------------------------
# activity veto
# --------------------------------------------------------------------------------------------------------------------
_act_cache = {"at": 0.0, "val": None}


def activity_age(conf):
    """Seconds since the last sign of activity (macOS keyboard/mouse idle time, or mtime of any configured file). None = unknown."""
    cfg = conf.get("activity", {})
    if time.time() - _act_cache["at"] < 5.0:
        return _act_cache["val"]
    ages = []
    if cfg.get("macos_hid_idle"):
        try:
            out = subprocess.run(["ioreg", "-c", "IOHIDSystem"], capture_output=True, text=True, timeout=4).stdout
            m = re.search(r'"HIDIdleTime" = (\d+)', out)
            if m:
                ages.append(int(m.group(1)) / 1e9)
        except Exception:
            pass
    for f in cfg.get("files", []):
        try:
            ages.append(time.time() - os.path.getmtime(os.path.expanduser(f)))
        except OSError:
            pass
    _act_cache.update(at=time.time(), val=(min(ages) if ages else None))
    return _act_cache["val"]


# --------------------------------------------------------------------------------------------------------------------
# bookkeeping files
# --------------------------------------------------------------------------------------------------------------------
class MinuteLog:
    """One line per minute in <run_dir>/presence_minutes.csv: polls, heard, signal range, board lines, reboots, active polls.
    Numbers only; it exists so a dropout can be explained afterwards instead of guessed at."""

    def __init__(self, run_dir, serial_getter):
        self.path = os.path.join(run_dir, "presence_minutes.csv")
        self.get_serial = serial_getter
        self.minute, self.n, self.heard, self.vals, self.act = None, 0, 0, [], 0
        self.lines0, self.boots0 = 0, 0
        if not os.path.exists(self.path):
            open(self.path, "w").write("time,polls,heard,min_dbm,median_dbm,max_dbm,board_lines,boots,active_polls\n")

    def add(self, now, rssi, active):
        m = int(now // 60)
        if self.minute is None:
            self.minute = m
        if m != self.minute:
            self.flush()
            self.minute = m
        self.n += 1
        self.act += bool(active)
        if rssi is not None:
            self.heard += 1
            self.vals.append(rssi)

    def flush(self):
        ser = self.get_serial()
        lines, boots = (ser.lines, ser.boots) if ser else (0, 0)
        v = sorted(self.vals)
        row = [datetime.fromtimestamp(self.minute * 60).strftime("%Y-%m-%d %H:%M"), self.n, self.heard,
               int(v[0]) if v else "", int(statistics.median(v)) if v else "", int(v[-1]) if v else "",
               lines - self.lines0, boots - self.boots0, self.act]
        try:
            with open(self.path, "a") as f:
                f.write(",".join(str(x) for x in row) + "\n")
        except OSError:
            pass
        self.lines0, self.boots0 = lines, boots
        self.n, self.heard, self.vals, self.act = 0, 0, [], 0


def write_json_atomic(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


# --------------------------------------------------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------------------------------------------------
def calibrate(conf, src, seconds=60):
    print(f"Calibration: walk between the places you care about for {seconds} s. Closer to 0 dBm = stronger.\n")
    vals, t0 = [], time.time()
    while time.time() - t0 < seconds:
        r = src.rssi(conf["serial_stale_s"])
        if r is None:
            print("  not heard")
        else:
            vals.append(r)
            print(f"  {r:6.1f} dBm  " + "#" * max(0, int(100 + r)))
        time.sleep(conf["poll_seconds"])
    if vals:
        print(f"\nheard {len(vals)} readings: min {min(vals):.0f}, median {statistics.median(vals):.0f}, max {max(vals):.0f} dBm")
        print("Suggestion: arrive_dbm about 5 dB below your usual spot's median; leave_dbm about 10 dB below that.")


def main():
    ap = argparse.ArgumentParser(description="pulse-presence: room presence from a Bluetooth heart-rate strap")
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--live", action="store_true", help="really run the actions (default: dry run)")
    ap.add_argument("--calibrate", action="store_true")
    ap.add_argument("--health", action="store_true",
                    help="check a running listener through its status file (does not open the serial port); exit 0 = ok")
    a = ap.parse_args()
    conf = load_conf(a.config)
    if a.health:
        try:
            with open(os.path.join(conf["run_dir"], "presence_status.json")) as f:
                status = json.load(f)
        except (OSError, ValueError):
            status = None
        ok, msg = health_check(status, time.time(), conf["health_max_age_s"])
        print(msg)
        return 0 if ok else 1
    os.makedirs(conf["run_dir"], exist_ok=True)
    src = SerialSource(conf["serial_port"])
    if a.calibrate:
        return calibrate(conf, src)

    d = Decider(conf)
    state_path = os.path.join(conf["run_dir"], "presence_state.json")
    try:
        if d.import_state(json.load(open(state_path)), time.time()):
            log(f"restored state '{d.state}' from the last run (a restart is not an arrival)")
    except Exception:
        pass
    minutes = MinuteLog(conf["run_dir"], lambda: src)
    last_saved, stall_reset_done, sensor_down_logged = 0.0, False, False
    last_run, soft_armed = {}, False
    watch = SensorWatch(conf["sensor_down_after_s"])
    status_path = os.path.join(conf["run_dir"], "presence_status.json")

    def write_status(**fields):
        silence = time.time() - src.last_data
        write_json_atomic(status_path, dict(
            fields, updated=int(time.time()), state=d.state, sensor="down" if watch.down else "ok",
            sensor_silent_s=int(silence), reconnects=src.reconnects, scanner_resets=src.resets, board_boots=src.boots))

    log(f"pulse-presence started ({'LIVE' if a.live else 'DRY RUN'}), port {conf['serial_port']}")

    while True:
        guest = os.path.exists(os.path.join(conf["run_dir"], "guest_mode"))

        # scanner watchdog: one reset per stall episode
        if src.adv_rise > src.last_reset:
            stall_reset_done = False
        if (not stall_reset_done and src.ser is not None and
                scanner_stalled(time.time(), time.time() - src.last_line < 10, src.adv is not None, src.adv_rise,
                                src.last_reset, conf["scan_stall_s"], conf["scan_reset_cooldown_s"])):
            stall_reset_done = True
            log(f"board: Bluetooth scanner stalled (no advertisements for {conf['scan_stall_s']} s), resetting it")
            try:
                src.reset_board()
            except Exception as ex:
                log(f"board reset FAILED: {type(ex).__name__}")

        # sensor health: alert once when the board goes quiet for a while, and once when it is back.
        # Not muted by guest mode: that is for visitors, not for hiding a broken sensor.
        for ev in watch.update(time.time() - src.last_data):
            log(f"{ev}   (board silent for {time.time() - src.last_data:.0f} s)" if ev == "sensor_down" else ev)
            do_actions(conf, ev, [], None, a.live, last_run, soft_armed)

        # a dead sensor freezes the state machine; it must never look like the person leaving
        if not src.link_ok():
            if d.state == "near" and not sensor_down_logged:
                log("board: no data from the sensor, holding state (this is not the person leaving)")
                sensor_down_logged = True
            d.hold()
            write_status(rssi_smoothed=None, rssi_raw=None, note="sensor-down")
            time.sleep(conf["poll_seconds"])
            continue
        if sensor_down_logged:
            log("board: sensor data is back")
            sensor_down_logged = False

        rssi = src.rssi(conf["serial_stale_s"])
        age = activity_age(conf)
        active = age is not None and age < conf["activity"].get("veto_s", 0)
        events, s = d.update(rssi, time.time(), guest=guest, quiet=in_quiet_hours(conf), active=active)
        minutes.add(time.time(), rssi, active)
        if time.time() - last_saved > 5:
            last_saved = time.time()
            try:
                write_json_atomic(state_path, d.export_state())
            except OSError:
                pass
        write_status(rssi_smoothed=s, rssi_raw=rssi, note=",".join(events) + (";active" if active else ""))

        names = [e for e in events if e in ("arrived", "left", "away_soft", "returned_soft")]
        flags = [e for e in events if e not in names]
        for ev in names:
            log(f"{ev}   (smoothed {s:.0f} dBm){'  ' + ','.join(flags) if flags else ''}")
            ran_any = do_actions(conf, ev, flags, rssi, a.live, last_run, soft_armed)
            if ev == "away_soft":
                soft_armed = ran_any
            elif ev in ("returned_soft", "arrived", "left"):
                soft_armed = False
        time.sleep(conf["poll_seconds"])


if __name__ == "__main__":
    sys.exit(main())
