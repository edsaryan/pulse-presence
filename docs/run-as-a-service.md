# Running pulse-presence as a service

Always run `--live` only after a dry run has printed the events you expect.

## macOS (launchd), tested

Save as `~/Library/LaunchAgents/com.example.pulse-presence.plist`, adjusting the three paths:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.example.pulse-presence</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>-u</string>
    <string>/path/to/pulse-presence/pulse_presence.py</string>
    <string>--config</string><string>/path/to/pulse-presence/config.json</string>
    <string>--live</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/path/to/pulse-presence/run/listener.log</string>
  <key>StandardErrorPath</key><string>/path/to/pulse-presence/run/listener.log</string>
</dict>
</plist>
```

```
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.pulse-presence.plist
launchctl kickstart -k gui/$(id -u)/com.example.pulse-presence      # restart
launchctl bootout gui/$(id -u)/com.example.pulse-presence           # stop (do this before flashing the board)
```

Notes:
- The interpreter must have `pyserial` (`pip3 install pyserial` for that interpreter, or point at a virtualenv's `python`).
- A background service does not get some macOS permissions (Bluetooth, Apple Events). If your *actions* need them, run those
  actions through something that holds the permission and call it by URL.
- A restart is safe: the previous state is restored, so it is not mistaken for an arrival.

## Health checks

`<run_dir>/presence_status.json` is rewritten every poll. Besides the presence state it says whether the sensor is fine
(`"sensor": "ok"` or `"down"`), how long the board has been silent, and how many reconnects, scanner resets and board reboots there were.

To check it from outside, for example from cron or a monitoring tool:

```
python3 pulse_presence.py --config config.json --health     # prints one line; exit 0 = fine, 1 = problem
```

It does not open the serial port, so it is safe to run next to the live listener. It reports a problem when the sensor is down, or when
the status file is older than `health_max_age_s` (default 30 s), which means the listener itself has stopped: a program cannot announce
its own crash, so the freshness of its file is the test. A crontab line that notifies you every 5 minutes while something is wrong:

```
*/5 * * * * /usr/bin/python3 /path/to/pulse_presence.py --config /path/to/config.json --health >/dev/null || /path/to/notify.sh
```

## Linux (systemd), untested

```ini
[Unit]
Description=pulse-presence
After=network.target

[Service]
ExecStart=/usr/bin/python3 -u /opt/pulse-presence/pulse_presence.py --config /opt/pulse-presence/config.json --live
Restart=always
User=youruser
SupplementaryGroups=dialout

[Install]
WantedBy=multi-user.target
```

## Examples of actions

- Home Assistant: create a webhook automation and use `{"url": "http://homeassistant.local:8123/api/webhook/pulse-arrived"}`.
- A shell script that switches lights and uses exit code 3 when they were already in the wanted state:
  see [examples/lights.sh](../examples/lights.sh).
- MQTT: `{"run": ["mosquitto_pub", "-h", "broker", "-t", "home/presence/me", "-m", "arrived"]}` (needs `mosquitto-clients`).
