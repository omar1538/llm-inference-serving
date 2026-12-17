#!/usr/bin/env bash
# Benchmarks the Docker Compose stack: for each llama-server thread count,
# restart the model server, time the first request (cold start) against a warm
# one, warm up, then run locustfile.py at several user counts.
#
#   loadtest/compose_bench.sh                 # threads "2 6", users "1 2 4 8 16"
#   THREADS="6" USERS="4" DURATION=1m loadtest/compose_bench.sh
#
# Results go to loadtest/results/compose/t<threads>-u<users>.{json,html,_stats.csv}
# and loadtest/results/compose/coldstart.csv.
set -euo pipefail

cd "$(dirname "$0")/.."
THREADS=${THREADS:-"2 6"}
USERS=${USERS:-"1 2 4 8 16"}
DURATION=${DURATION:-2m}
HOST=${HOST:-http://localhost:8000}
export LLM_API_KEY=${LLM_API_KEY:-change-me}
OUT=loadtest/results/compose
mkdir -p "$OUT"

if [ -x .venv/bin/locust ]; then LOCUST=.venv/bin/locust; else LOCUST=.venv/Scripts/locust; fi

ask() { # ask <prompt> <max_tokens> -> prints total seconds
  curl -s -o /dev/null -w '%{time_total}' "$HOST/v1/chat/completions" \
    -H "Authorization: Bearer $LLM_API_KEY" -H "Content-Type: application/json" \
    -d "{\"messages\":[{\"role\":\"user\",\"content\":\"$1\"}],\"max_tokens\":$2}"
}

[ -f "$OUT/coldstart.csv" ] || echo "threads,first_request_s,warm_request_s" > "$OUT/coldstart.csv"

for t in $THREADS; do
  echo "=== LLAMA_THREADS=$t: restarting llama-server"
  (cd deploy/compose && LLAMA_THREADS=$t docker compose up -d --force-recreate llama gateway >/dev/null 2>&1)
  until curl -sf "$HOST/readyz" >/dev/null; do sleep 2; done

  # Same prompt size, one output token: measures loading + reading the prompt.
  cold=$(ask "Explain what a load balancer does in three sentences." 1)
  warm=$(ask "Explain what a database index is to a beginner, briefly." 1)
  echo "$t,$cold,$warm" >> "$OUT/coldstart.csv"
  echo "    first request ${cold}s, warm request ${warm}s"

  for _ in 1 2 3; do ask "Write two sentences about the sea." 32 >/dev/null; done

  for u in $USERS; do
    echo "--- threads=$t users=$u ($DURATION)"
    SUMMARY_FILE="$OUT/t$t-u$u.json" "$LOCUST" -f loadtest/locustfile.py --host "$HOST" \
      --headless -u "$u" -r "$u" -t "$DURATION" --only-summary --exit-code-on-error 0 \
      --csv "$OUT/t$t-u$u" --html "$OUT/t$t-u$u.html" >/dev/null 2>&1
    tr -d '\n ' < "$OUT/t$t-u$u.json"; echo
  done
done
