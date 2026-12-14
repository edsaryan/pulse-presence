#!/usr/bin/env bash
# Example action for pulse-presence: switch one Home Assistant light on arrival and off on departure.
#
# Wire it up in config.json:
#   "arrived":       [{ "run": ["/path/to/pulse-presence/examples/lights.sh", "on"] }],
#   "away_soft":     [{ "run": ["/path/to/pulse-presence/examples/lights.sh", "off"] }],
#   "returned_soft": [{ "run": ["/path/to/pulse-presence/examples/lights.sh", "on"] }],
#   "left":          [{ "run": ["/path/to/pulse-presence/examples/lights.sh", "off"] }]
#
# Settings (environment variables, or edit the defaults below):
#   HA_URL     your Home Assistant address           default http://homeassistant.local:8123
#   HA_LIGHT   the light's entity id                 default light.office
#   HA_TOKEN   a long-lived access token (HA: your profile > Security). Keep it out of this file and out of git:
#              by default it is read from ~/.config/pulse-presence/ha-token
#
# Exit codes, as pulse-presence expects them:
#   0  the light was switched
#   3  nothing to do: it was already in the wanted state. After an away_soft this means "I did not switch anything off",
#      so pulse-presence will not switch the light back on at returned_soft (it never touches a light it did not change).
#   1  anything else went wrong
set -euo pipefail

want="${1:-}"
if [[ "$want" != "on" && "$want" != "off" ]]; then
  echo "usage: $0 on|off" >&2
  exit 1
fi

HA_URL="${HA_URL:-http://homeassistant.local:8123}"
HA_LIGHT="${HA_LIGHT:-light.office}"
HA_TOKEN="${HA_TOKEN:-$(cat ~/.config/pulse-presence/ha-token 2>/dev/null || true)}"
if [[ -z "$HA_TOKEN" ]]; then
  echo "no token: set HA_TOKEN or put it in ~/.config/pulse-presence/ha-token" >&2
  exit 1
fi

ha() {  # ha METHOD PATH [JSON-BODY]: call the Home Assistant REST API, fail on any HTTP error
  curl -fsS --max-time 10 -X "$1" -H "Authorization: Bearer $HA_TOKEN" -H "Content-Type: application/json" \
       ${3:+--data "$3"} "$HA_URL$2"
}

# Ask for the light's current state; the reply contains "state": "on" or "state": "off".
now=$(ha GET "/api/states/$HA_LIGHT" | grep -o '"state": *"[a-z]*"' | head -1 | grep -o '[a-z]*"$' | tr -d '"')
if [[ "$now" == "$want" ]]; then
  echo "$HA_LIGHT is already $want (event: ${PULSE_EVENT:-manual})"
  exit 3
fi

ha POST "/api/services/light/turn_$want" "{\"entity_id\": \"$HA_LIGHT\"}" > /dev/null
echo "$HA_LIGHT switched $want (event: ${PULSE_EVENT:-manual}, signal: ${PULSE_RSSI:-?} dBm)"
