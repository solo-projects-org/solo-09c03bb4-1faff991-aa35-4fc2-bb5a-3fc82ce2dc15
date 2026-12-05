#!/usr/bin/env bash
# Backlog-review demo: first catch an overdue hour up, then re-report it with
# missing minutes, and finally reconstruct the backlog curve.
#
# Usage:
#   BASE=http://localhost:8000 bash examples/backlog_demo.sh
#
# The script only needs bash, curl and python3.  It records the real UTC second
# of every commit, waits for a fixed review window to elapse, then asks the API
# for the backlog and independently recomputes the expected total, so small
# scheduling jitter never makes the check misleading.
set -euo pipefail

BASE="${BASE:-http://localhost:8000}"
ROOM="${ROOM:-room-a}"

iso() { date -u -d "@$1" +%Y-%m-%dT%H:%M:%SZ; }
now() { date -u +%s; }

# Fixed 60-second review window starting now; due hours are the hour that just
# ended (already due, unreported) and the current one (not due yet).
T0=$(now)
T60=$((T0 + 60))
HOUR=$(( (T0 / 3600) * 3600 ))
DUE_START=$((HOUR - 3600))
DUE_END=$((HOUR + 3600))

echo "== room ${ROOM}; due hours [$(iso "$DUE_START"), $(iso "$DUE_END"))"
echo "== review window [$(iso "$T0"), $(iso "$T60"))"

# --- ~t = T0+10s: catch the overdue hour up completely (60 N minutes) ---------
sleep 10
curl -sS -X POST "${BASE}/archive/hours" -H 'Content-Type: application/json' -d "{
  \"cold_room\": \"${ROOM}\",
  \"hour_start\": \"$(iso "$DUE_START")\",
  \"statuses\": $(python3 -c "import json;print(json.dumps(['N']*60))")
}" >/dev/null
T_FILL=$(now)
echo "== full catch-up committed at $(iso "$T_FILL") (backlog 60 -> 0)"

# --- ~t = T0+30s: re-report the same hour, now with 5 missing minutes ---------
sleep 20
python3 - "$ROOM" "$(iso "$DUE_START")" <<'PY' > /tmp/backlog_demo_payload.json
import json, sys
room, hour = sys.argv[1], sys.argv[2]
print(json.dumps({"cold_room": room, "hour_start": hour,
                  "statuses": ["M"] * 5 + ["N"] * 55}))
PY
curl -sS -X POST "${BASE}/archive/hours" -H 'Content-Type: application/json' \
  -d @/tmp/backlog_demo_payload.json >/dev/null
rm -f /tmp/backlog_demo_payload.json
T_MISS=$(now)
echo "== re-report with 5 missing minutes committed at $(iso "$T_MISS") (0 -> 5)"

# --- wait until the review window has fully elapsed --------------------------
while [ "$(now)" -lt "$T60" ]; do sleep 1; done

# --- review -------------------------------------------------------------------
RESPONSE=$(curl -sS "${BASE}/review/backlog?cold_room=${ROOM}\
&due_start=$(iso "$DUE_START")&due_end=$(iso "$DUE_END")\
&review_start=${T0}&review_end=${T60}")
echo "$RESPONSE" | python3 -m json.tool

# Independent recomputation of the expected curve:
#   [T0,    T_FILL): 60 missing  (hour unreported)
#   [T_FILL,T_MISS):  0 missing  (fully caught up)
#   [T_MISS,T60):     5 missing  (degraded re-report)
echo "$RESPONSE" > /tmp/backlog_demo_response.json
python3 - /tmp/backlog_demo_response.json "$T0" "$T_FILL" "$T_MISS" "$T60" <<'PY'
import json, sys
with open(sys.argv[1]) as handle:
    body = json.load(handle)
t0, t_fill, t_miss, t60 = map(int, sys.argv[2:])
expected_total = 60 * (t_fill - t0) + 0 * (t_miss - t_fill) + 5 * (t60 - t_miss)
print(f"expected missing_minute_seconds = 60*{t_fill-t0} + "
      f"0*{t_miss-t_fill} + 5*{t60-t_miss} = {expected_total}")
print("expected peak_minutes = 60, first reached at the review start")
assert body["missing_minute_seconds"] == expected_total, body
assert body["peak_minutes"] == 60, body
assert body["peak_at"] is not None, body
print("checks: OK")
PY
rm -f /tmp/backlog_demo_response.json
