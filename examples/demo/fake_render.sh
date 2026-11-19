#!/usr/bin/env bash
set -euo pipefail

SHOT=""
OUT=""
STEPS=6
STEP_SECONDS=3
while [ $# -gt 0 ]; do
  case "$1" in
    --only) SHOT="$2"; shift 2 ;;
    --out) OUT="$2"; shift 2 ;;
    --steps) STEPS="$2"; shift 2 ;;
    --step-seconds) STEP_SECONDS="$2"; shift 2 ;;
    --dry-run) echo "DRY RUN $SHOT"; exit 0 ;;
    *) shift ;;
  esac
done

mkdir -p "$OUT"
echo "== load_model =="
sleep 1
echo "== joint_denoise =="
for i in $(seq 1 "$STEPS"); do
  sleep "$STEP_SECONDS"
  echo "step $i/$STEPS: ${STEP_SECONDS}.0s"
done
echo "== decode =="
sleep 1
printf 'fake video for %s\n' "$SHOT" > "$OUT/$SHOT.mp4"
cat > "$OUT/$SHOT.qc.json" <<JSON
{"output": "$OUT/$SHOT.mp4", "decode_ok": true,
 "output_probe": {"streams": [{"codec_type": "video", "width": 1920, "height": 1080, "codec_name": "h264", "r_frame_rate": "24/1"}],
                  "format": {"duration": "5.000"}}}
JSON
echo "done: $OUT/$SHOT.mp4"
