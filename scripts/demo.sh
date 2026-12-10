#!/usr/bin/env bash
# Terminal demo for the Night Watch explanation video.
# Run from the repo root: bash scripts/demo.sh
set -e
LIVE="${LIVE_URL:-https://night-watch-theta.vercel.app}"

banner() { printf '\n\033[1;35m== %s ==\033[0m\n' "$1"; }

banner "Night Watch - ByteCity AI Hackathon (RUET CSE Fest 2K27)"
echo "Live service: $LIVE"

banner "1. Health check"
curl -s -w '\nHTTP %{http_code}\n' --max-time 40 "$LIVE/health" || true

banner "2. One decision (Night 0, seq 1)"
EVENT=$(python - <<'PY'
import json
night = json.load(open("cases/night_0.json"))
print(json.dumps(night["deliveries"][0]["event"]))
PY
)
curl -s --max-time 40 -X POST "$LIVE/decide" -H 'Content-Type: application/json' -d "$EVENT" || true
echo

banner "3. Official Night 0 replay (exact expected bodies)"
python replay.py | tail -n 10

banner "4. Hand-checkable case (hold capacity, funds, analyst verdict)"
python replay.py cases/case_hold_capacity.json | tail -n 3

banner "5. Test suite"
python -m pytest -q 2>&1 | tail -n 2

banner "Done - deterministic rules, exact contract, order independent, deployed"
