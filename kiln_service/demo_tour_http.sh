#!/usr/bin/env bash
# 巡展预订 HTTP 全流程演示（需要 curl 与 python3）。
# 用法：bash demo_tour_http.sh [port]
# 自动起停 run_tour_server.py；关键步骤校验 HTTP 状态码，失败即非零退出。
set -euo pipefail

PORT="${1:-8090}"
BASE="http://127.0.0.1:${PORT}"
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TMP="$(mktemp -d)"
trap 'kill "$SERVER_PID" 2>/dev/null || true; rm -rf "$TMP"' EXIT

python3 -I "$DIR/run_tour_server.py" --port "$PORT" >"$TMP/server.log" 2>&1 &
SERVER_PID=$!

for _ in $(seq 1 50); do
  curl -s "$BASE/api/tour/health" >/dev/null 2>&1 && break
  sleep 0.1
done

pp() { python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin), ensure_ascii=False, indent=2))'; }

# request METHOD PATH [JSON_BODY]  -> 输出 body 到 $TMP/body，状态码到 stdout
req() {
  local method="$1" path="$2" body="${3:-}"
  if [ -n "$body" ]; then
    curl -s -X "$method" "$BASE$path" -H 'Content-Type: application/json' \
      -d "$body" -o "$TMP/body" -w '%{http_code}'
  else
    curl -s -X "$method" "$BASE$path" -o "$TMP/body" -w '%{http_code}'
  fi
}

# expect_status EXPECTED （读取最近一次 $TMP/body 与状态码文件 $TMP/code）
expect() {
  local expected="$1" actual
  actual="$(cat "$TMP/code")"
  if [ "$actual" != "$expected" ]; then
    echo "!! 期望 HTTP $expected，实际 $actual：" >&2
    cat "$TMP/body" >&2
    echo "--- server log ---" >&2
    tail -20 "$TMP/server.log" >&2
    exit 1
  fi
}

step() { echo; echo "### $*"; }

step "1) 健康检查与模拟世界概览（时钟/调拨/器物初始库位与可调拨时刻）"
req GET /api/tour/health > "$TMP/code"; expect 200; cat "$TMP/body" | pp
req GET /api/tour/state > "$TMP/code"; expect 200
python3 - "$TMP/body" <<'PY'
import json, sys
s = json.load(open(sys.argv[1]))
print(f"world={s['world_id']} now={s['now']} venues={[v['venue_id'] for v in s['venues']]}")
print("transfer V1->V2 =", s["transfer_minutes"]["V1->V2"], " V1->V3 =", s["transfer_minutes"]["V1->V3"])
print("T08:", {k: s["artifacts"][7][k] for k in ("artifact_id","initial_venue","transfer_ready_at","artifact_loan_min_level","measured_level")})
PY

step "2) 受理 BK-D1（V1 1100-1200，两展位）与 BK-D2（V1 1200 同馆接续 T01）"
req POST /api/tour/bookings '{
  "booking_id":"BK-D1","venue":"V1","pickup_at":1100,"due_at":1200,
  "booths":[
    {"booth_id":"A","acceptable":["T01","T14"],"min_grade":2},
    {"booth_id":"B","acceptable":["T02"],"min_grade":2}
  ]}' > "$TMP/code"; expect 201
cat "$TMP/body" | pp
req POST /api/tour/bookings '{
  "booking_id":"BK-D2","venue":"V1","pickup_at":1200,"due_at":1300,
  "booths":[{"booth_id":"A","acceptable":["T01"],"min_grade":2}]}' > "$TMP/code"; expect 201
python3 - "$TMP/body" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["booking"]["complete"] and d["booking"]["assignment"] == {"A": "T01"}, d
log = d["booking"]["booths"][0]["logistics"]
assert log["arrival_at"] == 1200 and log["logistics_ok"], log
print("BK-D2 接续安排 OK：T01 上段 V1@1200（BK-D1 应还）-> 到达", log["arrival_at"])
PY

step "3) 受理闸门：同一时刻争用 T01 的 BK-D3 被拒（409 BOOKING_NOT_FEASIBLE）"
req POST /api/tour/bookings '{
  "booking_id":"BK-D3","venue":"V1","pickup_at":1200,"due_at":1300,
  "booths":[{"booth_id":"A","acceptable":["T01"],"min_grade":2}]}' > "$TMP/code"
expect 409
python3 - "$TMP/body" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["error"] == "BOOKING_NOT_FEASIBLE", d
print("拒绝原因：", d["detail"])
print("would_complete =", d["would_complete"], " previously_complete =", d["previously_complete"])
PY

step "4) 参数校验：取件早于当前时钟 → 400 PICKUP_BEFORE_NOW"
req POST /api/tour/bookings '{
  "booking_id":"BK-BAD","venue":"V1","pickup_at":999,"due_at":1200,
  "booths":[{"booth_id":"A","acceptable":["T01"],"min_grade":2}]}' > "$TMP/code"
expect 400
python3 - "$TMP/body" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["error"] == "PICKUP_BEFORE_NOW", d
print(d["error"], "-", d["detail"])
PY

step "5) 时钟推进到 1100（只向前），BK-D1 整套交接，逐件生成凭证"
req POST /api/tour/clock/advance '{"to":1100}' > "$TMP/code"; expect 200
python3 - "$TMP/body" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["expired_bookings"] == [], d
print("clock ->", d["clock"], "expired:", d["expired_bookings"])
PY
req POST /api/tour/bookings/BK-D1/handover '{}' > "$TMP/code"; expect 201
cat "$TMP/body" | pp
LID="$(python3 - "$TMP/body" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
loan = next(l for l in d["loans"] if l["artifact_id"] == "T01")
print(loan["loan_id"])
PY
)"
echo "T01 凭证号：$LID"

step "6) 实测订正 T01 降级为 1 → 重排 BK-D2 缺件，并对原凭证开追查"
req POST /api/tour/corrections '{
  "artifact_id":"T01","kind":"set","value":1,"reason":"HTTP 演示：实测降级"}' > "$TMP/code"; expect 201
python3 - "$TMP/body" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert len(d["traces_created"]) == 1, d
print("订正 seq", d["correction"]["seq"], "新等级", d["artifact"]["measured_level"],
      "追查", [(t["loan_id"][:14], t["frozen_level"], "->", t["new_level"]) for t in d["traces_created"]])
PY
req GET "/api/tour/loans/$LID/traces" > "$TMP/code"; expect 200
python3 - "$TMP/body" <<'PY'
import json, sys
ts = json.load(open(sys.argv[1]))["traces"]
assert len(ts) == 1 and ts[0]["correction_seq"] == 1, ts
print("凭证追查单：", ts[0]["trace_id"], ts[0]["reason"])
PY
req GET /api/tour/bookings/BK-D2 > "$TMP/code"; expect 200
python3 - "$TMP/body" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert not d["complete"], d
print("BK-D2 当前缺件：", [(s["booth_id"], s["code"]) for s in d["shortages"]])
PY

step "7) 复校恢复 T01=3 → BK-D2 重新配齐；同一时刻先归还 T01 再交接 BK-D2"
req POST /api/tour/corrections '{"artifact_id":"T01","kind":"set","value":3,"reason":"复校恢复"}' > "$TMP/code"; expect 201
req POST /api/tour/returns '{"artifact_id":"T01"}' > "$TMP/code"; expect 200
python3 - "$TMP/body" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["loan"]["returned"] and d["loan"]["returned_at"] == 1100, d
print("T01 已于时刻", d["loan"]["returned_at"], "在", d["loan"]["return_venue"], "实际归还")
PY
# 重复归还必须 409 且不重复释放
req POST /api/tour/returns '{"artifact_id":"T01"}' > "$TMP/code"; expect 409
python3 - "$TMP/body" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["error"] == "ALREADY_RETURNED", d
print("重复归还拦截：", d["error"])
PY
req POST /api/tour/clock/advance '{"to":1200}' > "$TMP/code"; expect 200
req POST /api/tour/bookings/BK-D2/handover '{}' > "$TMP/code"; expect 201
python3 - "$TMP/body" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert len(d["loans"]) == 1 and d["loans"][0]["artifact_id"] == "T01", d
print("BK-D2 交接成功，新凭证", d["loans"][0]["loan_id"], "冻结等级", d["loans"][0]["frozen_level"])
PY
# 重复交接必须 409
req POST /api/tour/bookings/BK-D2/handover '{}' > "$TMP/code"; expect 409
python3 - "$TMP/body" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["error"] == "ALREADY_HANDED_OVER", d
print("重复交接拦截：", d["error"])
PY

step "8) 查单与全局处理顺序流水"
req GET /api/tour/bookings > "$TMP/code"; expect 200
python3 - "$TMP/body" <<'PY'
import json, sys
for b in json.load(open(sys.argv[1]))["bookings"]:
    print(f"  {b['booking_id']}: {b['status']} complete={b['complete']} assignment={b['assignment']}")
PY
req GET /api/tour/events > "$TMP/code"; expect 200
python3 - "$TMP/body" <<'PY'
import json, sys
ev = json.load(open(sys.argv[1]))["events"]
print("处理顺序（序号/时刻/类型）：")
for e in ev:
    print(f"  #{e['seq']:>2} @{e['clock']:<5} {e['type']}")
seqs = [e["seq"] for e in ev]
assert seqs == list(range(1, len(seqs) + 1)), "事件序号不连续"
print("事件序号连续可解释：", len(ev), "条")
PY

echo
echo "✅ demo_tour_http 全流程通过（服务日志：$TMP/server.log）"
