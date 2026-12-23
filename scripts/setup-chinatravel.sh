#!/usr/bin/env bash
# One-time (idempotent) setup for the official ChinaTravel (ICLR 2026) Wuhan benchmark evaluation.
#
#   bash scripts/setup-chinatravel.sh
#   ../ChinaTravel/.venv/bin/python -u server/eval/chinatravel_wuhan_eval.py
#
# Creates ../ChinaTravel (sibling of this repo) with: the upstream evaluator, the Chinese
# human/medium query CSVs, the Chinese sandbox database and a dedicated virtualenv.
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORKSPACE_ROOT="$(cd "$PROJECT_ROOT/../.." && pwd)"
CT_ROOT="$WORKSPACE_ROOT/ChinaTravel"
HF="https://huggingface.co/datasets/LAMDA-NeSy"

if [ ! -d "$CT_ROOT/.git" ]; then
  git clone --depth 1 https://github.com/LAMDA-NeSy/ChinaTravel.git "$CT_ROOT"
fi

mkdir -p "$CT_ROOT/data_hf"
for split in human medium easy; do
  [ -s "$CT_ROOT/data_hf/$split.csv" ] || curl -fsSL "$HF/ChinaTravel/resolve/main/$split.csv" -o "$CT_ROOT/data_hf/$split.csv"
done

if [ ! -d "$CT_ROOT/chinatravel/environment/database/attractions/wuhan" ]; then
  curl -fsSL "$HF/ChinaTravel-Sandbox/resolve/main/raw/ChinaTravel_sandbox_zh.zip" -o "$CT_ROOT/data_hf/ChinaTravel_sandbox_zh.zip"
  unzip -q -o "$CT_ROOT/data_hf/ChinaTravel_sandbox_zh.zip" -d "$CT_ROOT/chinatravel/environment/"
fi

if [ ! -x "$CT_ROOT/.venv/bin/python" ]; then
  python3 -m venv "$CT_ROOT/.venv"
fi
"$CT_ROOT/.venv/bin/pip" install -q geopy numpy pandas jsonschema tqdm openai json_repair fuzzywuzzy func_timeout python-Levenshtein httpx

echo "ChinaTravel ready at $CT_ROOT"
echo "Run: $CT_ROOT/.venv/bin/python -u $PROJECT_ROOT/server/eval/chinatravel_wuhan_eval.py"
