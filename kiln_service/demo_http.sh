#!/usr/bin/env bash
# 本地 HTTP 全流程演示（需要 curl）。
# 用法：bash demo_http.sh [port]
set -euo pipefail

PORT="${1:-8080}"
BASE="http://127.0.0.1:${PORT}"
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

python3 -I "$DIR/run_server.py" --port "$PORT" >/tmp/kiln_demo_server.log 2>&1 &
SERVER_PID=$!
trap 'kill "$SERVER_PID" 2>/dev/null || true' EXIT

# 等端口就绪
for _ in $(seq 1 50); do
  curl -s "$BASE/api/kiln" >/dev/null 2>&1 && break
  sleep 0.1
done

jq_pretty() { python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin), ensure_ascii=False, indent=2))'; }

echo "### 1) 炉次概览"
curl -s "$BASE/api/kiln" | jq_pretty | head -20
echo
echo "### 2) 排程与未入选解释"
curl -s "$BASE/api/schedule" | jq_pretty
echo
echo "### 3) 确认 P1 最终摆位"
curl -s -X POST "$BASE/api/confirmations" -H 'Content-Type: application/json' \
  -d '{"piece_id":"P1","placement_id":"P1-o0-a1"}' | jq_pretty
echo
echo "### 4) 登记两格 TA 见证"
curl -s -X POST "$BASE/api/witness" -H 'Content-Type: application/json' \
  -d '{"cell":[0,0],"witness_type":"TA","sample_id":"S-0-0","reading":90}' | jq_pretty
curl -s -X POST "$BASE/api/witness" -H 'Content-Type: application/json' \
  -d '{"cell":[1,0],"witness_type":"TA","sample_id":"S-1-0","reading":82}' | jq_pretty
echo
echo "### 5) 实际分级"
curl -s "$BASE/api/pieces/P1/grade" | jq_pretty
echo
echo "### 6) 外借并冻结等级"
LOAN=$(curl -s -X POST "$BASE/api/loans" -H 'Content-Type: application/json' -d '{"piece_id":"P1"}')
echo "$LOAN" | jq_pretty
LID=$(echo "$LOAN" | python3 -c 'import json,sys; print(json.load(sys.stdin)["loan_id"])')
echo
echo "### 7) 有号订正（TA -25）触发追查"
curl -s -X POST "$BASE/api/corrections" -H 'Content-Type: application/json' \
  -d '{"witness_type":"TA","kind":"delta","value":-25,"reason":"校片失准1号"}' | jq_pretty
echo
echo "### 8) 追查查询 $LID"
curl -s "$BASE/api/loans/$LID/traces" | jq_pretty
