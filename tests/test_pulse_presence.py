#!/usr/bin/env python3
"""Synthetic tests: no hardware, no network, no real data.   python3 tests/test_pulse_presence.py"""
import os
import sys
import time
import tempfile
import types
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import pulse_presence as p

conf = p.load_conf(None)
conf.update(poll_seconds=2.0, smooth_window=5, arrive_hold_s=6, soft_hold_s=120, leave_hold_s=240, arrive_cooldown_s=600,
            quiet_hours=None, startup_grace_s=0, min_real_absence_s=600, return_hold_s=20)

ok = True


def check(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name)
    ok &= bool(cond)


def run(readings, start=0.0, step=2.0, d=None, **kw):
    d = d or p.Decider(conf)
    out, t = [], start
    for r in readings:
        ev, _ = d.update(r, t, **kw)
        out += ev
        t += step
    return out, d, t


# ---- configuration ---------------------------------------------------------------------------------------------------
def exits(fn):
    try:
        fn()
    except SystemExit as ex:
        return str(ex.code)
    return None


check("a missing config file stops with a clear message", "not found" in (exits(lambda: p.load_conf("no-such-file.json")) or ""))
with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as bad:
    bad.write("{ not json")
check("a broken config file stops with a clear message", "not valid JSON" in (exits(lambda: p.load_conf(bad.name)) or ""))
os.unlink(bad.name)

# ---- arrival and departure ---------------------------------------------------------------------------------------
ev, d, t = run([-60] * 10)
check("strong signal: arrived once, no suppression flags", ev.count("arrived") == 1 and not any(e.startswith("suppressed") for e in ev))
ev, _, _ = run([-95, -95, -95, -60, -95, -95, -95, -95])
check("a short blip does not arrive", "arrived" not in ev)
ev, _, _ = run([-85] * 30)
check("a weak signal does not arrive", "arrived" not in ev)
ev, d, t = run([-60] * 10)
ev2, d, t = run([None] * 55, start=t, d=d)
check("after under 2 minutes of silence: no events", not ev2)
ev3, d, t = run([None] * 10, start=t, d=d)
check("after 2 minutes: away_soft", "away_soft" in ev3 and "left" not in ev3)
ev4, d, t = run([None] * 70, start=t, d=d)
check("after 4 minutes: left", "left" in ev4 and ev4.count("away_soft") == 0)
ev, d, t = run([-60] * 10)
ev2, d, t = run([None] * 5 + [-60] * 10, start=t, d=d)
check("a brief dropout while present is ignored", not ev2)

# ---- suppression flags ---------------------------------------------------------------------------------------------
ev, _, _ = run([-60] * 10, guest=True)
check("guest mode flags the arrival", "arrived" in ev and "suppressed:guest-mode" in ev)
ev, _, _ = run([-60] * 10, quiet=True)
check("quiet hours flag the arrival", "suppressed:quiet-hours" in ev)
ev, d, t = run([-60] * 10)
_, d, t = run([None] * 130, start=t, d=d)
ev2, d, t = run([-60] * 10, start=t, d=d)
check("a second arrival inside the cooldown is flagged", "arrived" in ev2 and "suppressed:cooldown" in ev2)
c2 = dict(conf, startup_grace_s=45)
ev, _, _ = run([-60] * 10, d=p.Decider(c2))
check("arrival right after program start is flagged (you were already here)", "suppressed:startup" in ev)

# ---- real vs short absence --------------------------------------------------------------------------------------------
ev, d, t = run([-60] * 10)
_, d, t = run([None] * 130, start=t, d=d)                      # about 4.5 minutes of silence
ev, d, t = run([-60] * 10, start=t, d=d)
check("a 4-minute absence is flagged short-absence", "arrived" in ev and "short-absence" in ev)
ev, d, t = run([-60] * 10)
_, d, t = run([None] * 400, start=t, d=d)                      # 13 minutes of silence
ev, d, t = run([-60] * 10, start=t, d=d)
check("a 13-minute absence is a real absence", "arrived" in ev and "short-absence" not in ev)

# ---- the signal comes back after a false soft-away ----------------------------------------------------------------------
ev, d, t = run([-60] * 10)
ev, d, t = run([None] * 70, start=t, d=d)
check("soft away fired", "away_soft" in ev)
ev, d, t = run([-62] * 15, start=t, d=d)
check("returned_soft when the signal comes back before 'left'", "returned_soft" in ev and "left" not in ev)

# ---- activity veto --------------------------------------------------------------------------------------------------------------
ev, d, t = run([-60] * 10)
ev2, d, t = run([None] * 200, start=t, d=d, active=True)
check("silence while active never means away", not ev2 and d.state == "near")
ev3, d, t = run([None] * 70, start=t, d=d, active=False)
check("away_soft after activity stops and the hold passes", "away_soft" in ev3)

# ---- sensor down / restart --------------------------------------------------------------------------------------------------------
ev, d, t = run([-60] * 10)
_, d, t = run([None] * 40, start=t, d=d)
d.hold()
ev, d, t = run([None] * 40, start=t, d=d)
check("a dead sensor cancels pending away timers", "away_soft" not in ev and d.state == "near")
ev, d, t = run([-60] * 10)
saved = d.export_state()
d2 = p.Decider(conf)
check("state is restored after a restart", d2.import_state(saved, saved["saved"] + 60) and d2.state == "near")
ev, _, _ = run([-84] * 60 + [-79] * 20, d=d2)
check("restart then a weak signal improving: no arrival", "arrived" not in ev)
check("a stale saved state is ignored", not p.Decider(conf).import_state(saved, saved["saved"] + 5000))

# ---- actions ---------------------------------------------------------------------------------------------------------------------------
ac = dict(conf, actions={
    "arrived": [{"run": ["x"], "require_real_absence": True}, {"run": ["y"], "hours": ["15:30", "08:00"]}, {"run": ["z"], "cooldown_s": 100}],
    "away_soft": [{"run": ["off"]}], "returned_soft": [{"run": ["on"]}]})
noon, evening = datetime(2026, 1, 1, 12, 0), datetime(2026, 1, 1, 19, 0)
sel = lambda ev, fl, dt, last=None, armed=False: [i for i, _ in p.select_actions(ac, ev, fl, dt, 1000.0, last or {}, armed)]
check("real absence at noon: x and z run, y (dark hours only) does not", sel("arrived", [], noon) == [0, 2])
check("short absence: x skipped", sel("arrived", ["short-absence"], evening) == [1, 2])
check("any suppressed flag runs nothing", sel("arrived", ["suppressed:cooldown"], evening) == [])
check("per-action cooldown", sel("arrived", [], noon, {("arrived", 2): 950.0}) == [0])
check("returned_soft needs an away_soft action to have run", sel("returned_soft", [], noon, armed=False) == [] and sel("returned_soft", [], noon, armed=True) == [0])

def env_for(event, flags):
    """The environment run_action would hand a command, captured with a fake subprocess.run."""
    seen = {}
    with mock.patch.object(p.subprocess, "run", lambda *a, **kw: seen.update(kw["env"]) or types.SimpleNamespace(returncode=0)):
        p.run_action({"run": ["x"]}, event, -60.0, flags)
    return seen


check("PULSE_REAL_ABSENCE is 1 on a real arrival", env_for("arrived", [])["PULSE_REAL_ABSENCE"] == "1")
check("PULSE_REAL_ABSENCE is 0 on a short-absence arrival", env_for("arrived", ["short-absence"])["PULSE_REAL_ABSENCE"] == "0")
check("PULSE_REAL_ABSENCE is empty on other events", env_for("left", [])["PULSE_REAL_ABSENCE"] == "")
check("hours window wraps midnight", p.in_hours(["23:00", "07:00"], datetime(2026, 1, 1, 2, 0)) and not p.in_hours(["23:00", "07:00"], noon))

# ---- scanner watchdog ----------------------------------------------------------------------------------------------------------------------
S = p.scanner_stalled
check("scanner healthy: no reset", not S(1000, True, True, 995, 0, 120, 600))
check("scanner stalled for 2 minutes: reset", S(1000, True, True, 800, 0, 120, 600))
check("reset only once per cooldown", not S(1000, True, True, 800, 700, 120, 600))
check("board silent: not this watchdog's job", not S(1000, False, True, 800, 0, 120, 600))
check("firmware without the counter: never reset", not S(1000, True, False, 0, 0, 120, 600))

# ---- sensor health ----------------------------------------------------------------------------------------------------------------
def watch_run(silences, w=None):
    """Feed a list of 'seconds the board has been silent' readings; return the events and the watch."""
    w = w or p.SensorWatch(down_after_s=60)
    return [e for s in silences for e in w.update(s)], w


ev, _ = watch_run([0, 2, 4, 2, 0])
check("a talking board: no sensor events", ev == [])
ev, _ = watch_run([0, 10, 20, 30, 0])
check("a short silence (USB reconnect) fires nothing", ev == [])
ev, w = watch_run([0, 30, 59, 60, 62, 120, 300])
check("a long silence fires sensor_down exactly once", ev == ["sensor_down"] and w.down)
ev, w = watch_run([1, 0, 2], w)
check("data again after sensor_down fires sensor_up exactly once", ev == ["sensor_up"] and not w.down)
ev, _ = watch_run([0, 60, 62, 64, 66, 68, 70])
check("a silence that keeps growing never flaps", ev == ["sensor_down"])
ev, _ = watch_run([0, 6, 7, 8, 9, 0, 1, 2], p.SensorWatch(down_after_s=6))
check("a very short down_after_s still fires once each way (no flapping)", ev == ["sensor_down", "sensor_up"])

H = p.health_check
check("health: fresh status, sensor ok", H({"updated": 1000, "state": "near", "sensor": "ok"}, 1010, 30)[0])
check("health: stale status means the listener stopped", "not running" in H({"updated": 1000, "sensor": "ok"}, 1100, 30)[1])
check("health: sensor down is not ok", not H({"updated": 1000, "sensor": "down", "sensor_silent_s": 90}, 1010, 30)[0])
check("health: no status file is not ok", not H(None, 1010, 30)[0])

# ---- serial parsing and reconnect (fake serial port) ----------------------------------------------------------------------------------------
state = {"mode": "good", "opens": 0}


class FakeSerial:
    def __init__(self, port, baud, timeout=1):
        state["opens"] += 1
        if state["mode"] == "gone":
            raise OSError("no such device")
        self.n = 0

    def setDTR(self, v): pass
    def setRTS(self, v): pass
    def close(self): pass

    def read(self, n):
        if state["mode"] == "dead":
            raise OSError("Device not configured")
        time.sleep(0.2)
        self.n += 1
        return b"PRES present=1 rssi=-66 adv=%d up=%d\n" % (self.n * 50, self.n)


src = p.SerialSource("/dev/fake", serial_module=types.SimpleNamespace(Serial=FakeSerial))
time.sleep(0.8)
check("serial line parsed", src.rssi(8) == -66.0 and src.adv and src.link_ok())
state["mode"] = "dead"
time.sleep(0.8)
check("a dead port is reported as sensor-down", not src.link_ok(0.5))
state["mode"] = "good"
time.sleep(4.5)
check("the port is reopened by itself and data flows again", src.reconnects >= 1 and src.link_ok() and src.rssi(8) == -66.0)
before = src.last_data
src._open()
check("reopening the port is not data: the silence clock keeps running", src.last_data == before and src.last_line > before)
src._line("PRES present=0 rssi=-127 adv=5 up=3")
check("'not heard' parses to None", src.rssi(8) is None)

print("\nALL PASSED" if ok else "\nSOME FAILED")
sys.exit(0 if ok else 1)
