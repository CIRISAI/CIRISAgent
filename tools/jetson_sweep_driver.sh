#!/usr/bin/env bash
# Sequential JSON-reliability sweep driver for the Jetson.
# Owns the GPU: drops page cache + warms each model before sweeping it.
set -u
cd /home/emoore/CIRISAgent
export PYTHONPATH=/home/emoore/CIRISAgent

OUT=/tmp/jetson_sweep
mkdir -p "$OUT"
FAILLOG="$OUT/failcaps.jsonl"
touch "$FAILLOG"
SCHEMAS="DSDMAResult,EthicalDMAResult,ASPDMALLMResult,CSDMAResult"
MODES="json,json_schema,tools"
N="${1:-10}"

MODELS=(qwen3:1.7b-64k granite4:3b-h-64k nemotron-3-nano:4b-64k gemma4:e2b-64k granite4:7b-a1b-h-64k)

warm() {
  local m="$1"
  echo "[driver] drop_caches before $m ..."
  ssh jetson.local 'sudo sh -c "sync; echo 3 > /proc/sys/vm/drop_caches"' 2>&1 | sed 's/^/[ssh] /'
  echo "[driver] warming $m (cold load can take 1-4 min) ..."
  curl -s --max-time 250 http://jetson.local:11434/v1/chat/completions \
    -H 'Content-Type: application/json' \
    -d "{\"model\":\"$m\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}],\"max_tokens\":4}" \
    -o /dev/null -w "[driver] warm http=%{http_code} time=%{time_total}s\n"
}

for m in "${MODELS[@]}"; do
  logf="$OUT/${m//[:\/]/_}.log"
  if grep -q '^SUMMARY' "$logf" 2>/dev/null; then
    echo "[driver] SKIP $m (already complete)"
    continue
  fi
  echo "===================================================================="
  echo "[driver] MODEL $m  ($(date -u +%H:%M:%S)Z)"
  echo "===================================================================="
  warm "$m"
  python3 tools/jetson_json_sweep.py \
    --model "$m" --modes "$MODES" --schemas "$SCHEMAS" --n "$N" \
    --debug-fails "$FAILLOG" 2>&1 | tee "$logf"
  echo "[driver] done $m ($(date -u +%H:%M:%S)Z)"
done
echo "[driver] ALL MODELS COMPLETE ($(date -u +%H:%M:%S)Z)"
grep -h '^SUMMARY' "$OUT"/*.log | sort -t$'\t' -k4 -nr > "$OUT/summary.tsv"
echo "[driver] summary written to $OUT/summary.tsv"
