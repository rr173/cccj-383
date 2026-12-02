#!/usr/bin/env bash
# 模拟保证金结算 HTTP 全流程演示（需要 curl 与 python3）。
# 用法：bash demo_deposit_http.sh [port]
#
# 自动起停 run_tour_server.py（带 deposit_demo.json 与独立数据目录），
# 关键步骤校验 HTTP 状态码与整数金额分担/结算结果；中途还会重启服务，
# 验证同一本地数据目录下资金、巡展、验收与请求记录恢复一致。
# 失败即非零退出。所有金额均为整数模拟单位，不接真实支付。
set -euo pipefail

PORT="${1:-8091}"
BASE="http://127.0.0.1:${PORT}"
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TMP="$(mktemp -d)"
DATA="$TMP/data"
SERVER_PID=""
trap 'if [ -n "$SERVER_PID" ]; then kill "$SERVER_PID" 2>/dev/null || true; wait "$SERVER_PID" 2>/dev/null || true; fi; rm -rf "$TMP"' EXIT

start_server() {
  python3 -I "$DIR/run_tour_server.py" --port "$PORT" \
    --deposit-config "$DIR/deposit_demo.json" --data-dir "$DATA" \
    >"$TMP/server.log" 2>&1 &
  SERVER_PID=$!
  for _ in $(seq 1 50); do
    curl -s "$BASE/api/tour/health" >/dev/null 2>&1 && return 0
    sleep 0.1
  done
  echo "!! 服务启动失败，日志：" >&2; tail -30 "$TMP/server.log" >&2; exit 1
}

stop_server() {
  kill "$SERVER_PID" 2>/dev/null || true
  wait "$SERVER_PID" 2>/dev/null || true
  SERVER_PID=""
}

start_server

pp() { python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin), ensure_ascii=False, indent=2))'; }

# request METHOD PATH [JSON_BODY] -> HTTP 状态码写入 $TMP/code，响应体写入 $TMP/body
req() {
  local method="$1" path="$2" body="${3:-}"
  if [ -n "$body" ]; then
    curl -s -X "$method" "$BASE$path" -H 'Content-Type: application/json' \
      -d "$body" -o "$TMP/body" -w '%{http_code}'
  else
    curl -s -X "$method" "$BASE$path" -o "$TMP/body" -w '%{http_code}'
  fi > "$TMP/code"
}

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

step "1) 保证金配置与模拟账户初始余额（F-V1 展馆 / F-SP 赞助方，各 200000）"
req GET /api/tour/deposit/config; expect 200
python3 - "$TMP/body" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
assert cfg["enabled"] and len(cfg["deposit_rules"]) == 14, cfg
print("出资方:", [(f["funder_id"], f["name"], f["initial_balance"]) for f in cfg["funders"]])
print("示例规则 T01:", next(r for r in cfg["deposit_rules"] if r["artifact_id"] == "T01"))
PY
req GET /api/tour/deposit/accounts; expect 200
python3 - "$TMP/body" <<'PY'
import json, sys
for a in json.load(open(sys.argv[1]))["accounts"]:
    print(f"  {a['funder_id']}: 初始 {a['initial_balance']} 可用 {a['available_balance']} 占用 {a['occupied_amount']}")
PY

step "2) 受理 BK-DEP-1（V1 1100-1200；展位 B01→T01、B02→T02）"
req POST /api/tour/bookings '{
  "booking_id":"BK-DEP-1","venue":"V1","pickup_at":1100,"due_at":1200,
  "booths":[
    {"booth_id":"B01","acceptable":["T01"],"min_grade":2},
    {"booth_id":"B02","acceptable":["T02"],"min_grade":2}
  ]}'; expect 201
python3 - "$TMP/body" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["booking"]["assignment"] == {"B01": "T01", "B02": "T02"}, d
print("方案:", d["booking"]["assignment"])
PY

step "3) 交接前授权：F-SP 上限 1500（请求号 REQ-AUTH-1）、F-V1 上限 2000（REQ-AUTH-2）"
req POST /api/tour/deposit/authorize '{"request_id":"REQ-AUTH-1","booking_id":"BK-DEP-1","funder_id":"F-SP","cap":1500}'; expect 201
cat "$TMP/body" | pp
req POST /api/tour/deposit/authorize '{"request_id":"REQ-AUTH-2","booking_id":"BK-DEP-1","funder_id":"F-V1","cap":2000}'; expect 201
# 同请求号重送 → 原结果
req POST /api/tour/deposit/authorize '{"request_id":"REQ-AUTH-1","booking_id":"BK-DEP-1","funder_id":"F-SP","cap":1500}'; expect 201
python3 - "$TMP/body" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["authorization"]["request_id"] == "REQ-AUTH-1" and d["authorization"]["cap"] == 1500
print("重送 REQ-AUTH-1 返回原授权结果：cap=1500 seq=", d["authorization"]["event_seq"])
PY
# 同请求号改内容 → 409
req POST /api/tour/deposit/authorize '{"request_id":"REQ-AUTH-1","booking_id":"BK-DEP-1","funder_id":"F-SP","cap":999}'; expect 409
python3 - "$TMP/body" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["error"] == "REQUEST_ID_CONFLICT", d
print("同号改内容被拒绝：", d["error"])
PY

step "4) 时钟到 1100，整套交接（REQ-HO-1）：按展位 ID、出资方 ID 顺序分担并固定明细"
req POST /api/tour/clock/advance '{"to":1100}'; expect 200
req POST /api/tour/bookings/BK-DEP-1/handover '{"request_id":"REQ-HO-1"}'; expect 201
python3 - "$TMP/body" "$TMP" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
tmp = sys.argv[2]
loans = {l["artifact_id"]: l for l in d["loans"]}
assert set(loans) == {"T01", "T02"}, d
a1 = [(a["funder_id"], a["reserved_amount"]) for a in loans["T01"]["deposit"]["allocations"]]
a2 = [(a["funder_id"], a["reserved_amount"]) for a in loans["T02"]["deposit"]["allocations"]]
assert a1 == [("F-SP", 1200)], a1          # B01 T01 押金 1200
assert a2 == [("F-SP", 300), ("F-V1", 600)], a2  # B02 T02 押金 900：F-SP 授权剩 300，余 F-V1
print("T01 押金 1200 分担:", a1)
print("T02 押金 900 分担:", a2)
open(f"{tmp}/lid_t01", "w").write(loans["T01"]["loan_id"])
open(f"{tmp}/lid_t02", "w").write(loans["T02"]["loan_id"])
# 同请求号重送交接 → 同一批凭证号
PY
LID_T01="$(cat "$TMP/lid_t01")"; LID_T02="$(cat "$TMP/lid_t02")"
req POST /api/tour/bookings/BK-DEP-1/handover '{"request_id":"REQ-HO-1"}'; expect 201
python3 - "$TMP/body" "$LID_T01" "$LID_T02" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
ids = {l["artifact_id"]: l["loan_id"] for l in d["loans"]}
assert ids["T01"] == sys.argv[2] and ids["T02"] == sys.argv[3], ids
print("重送 REQ-HO-1 返回同一批凭证：", ids)
PY
req GET /api/tour/deposit/accounts; expect 200
python3 - "$TMP/body" <<'PY'
import json, sys
acc = {a["funder_id"]: a for a in json.load(open(sys.argv[1]))["accounts"]}
assert (acc["F-SP"]["available_balance"], acc["F-SP"]["occupied_amount"]) == (198500, 1500), acc["F-SP"]
assert (acc["F-V1"]["available_balance"], acc["F-V1"]["occupied_amount"]) == (199400, 600), acc["F-V1"]
for fid, a in acc.items():
    assert a["conservation_ok"], a
    print(f"  {fid}: 可用 {a['available_balance']} 占用 {a['occupied_amount']} 累计赔付 {a['deducted_total']}")
PY

step "5) BK-DEP-2（T03 押 1800）：授权 500 后撤销 → 凑不齐整套被拒；改由 F-V1 授权后成功"
req POST /api/tour/bookings '{
  "booking_id":"BK-DEP-2","venue":"V1","pickup_at":1201,"due_at":1300,
  "booths":[{"booth_id":"B01","acceptable":["T03"],"min_grade":3}]}'; expect 201
req POST /api/tour/deposit/authorize '{"request_id":"REQ-AUTH-3","booking_id":"BK-DEP-2","funder_id":"F-SP","cap":500}'; expect 201
req POST /api/tour/deposit/revoke '{"request_id":"REQ-REV-1","booking_id":"BK-DEP-2","funder_id":"F-SP"}'; expect 201
req POST /api/tour/clock/advance '{"to":1201}'; expect 200
req POST /api/tour/bookings/BK-DEP-2/handover '{"request_id":"REQ-HO-FAIL"}'; expect 409
python3 - "$TMP/body" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["error"] == "DEPOSIT_FUNDING_INSUFFICIENT", d
f = d["failures"][0]
assert f["uncovered_amount"] == 1800 and f["artifact_id"] == "T03", f
print("凑不齐拦截：", d["error"], "展位", f["booth_id"], "缺口", f["uncovered_amount"])
PY
req GET /api/tour/deposit/loans; expect 200
python3 - "$TMP/body" <<'PY'
import json, sys
loans = json.load(open(sys.argv[1]))["loans"]
assert len(loans) == 2, loans  # 失败整套未发证、未占款
print("失败后保证金凭证仍为 2 张")
PY
req GET /api/tour/deposit/accounts; expect 200
python3 - "$TMP/body" <<'PY'
import json, sys
acc = {a["funder_id"]: a for a in json.load(open(sys.argv[1]))["accounts"]}
assert acc["F-SP"]["occupied_amount"] == 1500 and acc["F-V1"]["occupied_amount"] == 600
print("失败交接未占用任何新资金：F-SP 占用 1500、F-V1 占用 600")
PY
req POST /api/tour/deposit/authorize '{"request_id":"REQ-AUTH-4","booking_id":"BK-DEP-2","funder_id":"F-V1","cap":1800}'; expect 201
req POST /api/tour/bookings/BK-DEP-2/handover '{"request_id":"REQ-HO-2"}'; expect 201
python3 - "$TMP/body" "$TMP" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
loan = d["loans"][0]
assert loan["artifact_id"] == "T03"
assert [(a["funder_id"], a["reserved_amount"]) for a in loan["deposit"]["allocations"]] == [("F-V1", 1800)]
open(f"{sys.argv[2]}/lid_t03", "w").write(loan["loan_id"])
print("BK-DEP-2 交接成功：T03 押金 1800 全部由 F-V1 分担", loan["loan_id"])
PY
LID_T03="$(cat "$TMP/lid_t03")"

step "6) 实物逐件归还（归还本身不动押金）；时钟 1201 → BK-DEP-1 两件各超时 1 单位，T03 未超时"
req POST /api/tour/returns '{"artifact_id":"T01","request_id":"REQ-RET-T01"}'; expect 200
req POST /api/tour/returns '{"artifact_id":"T02","request_id":"REQ-RET-T02"}'; expect 200
req POST /api/tour/returns '{"artifact_id":"T03","request_id":"REQ-RET-T03"}'; expect 200
req GET /api/tour/deposit/accounts; expect 200
python3 - "$TMP/body" <<'PY'
import json, sys
acc = {a["funder_id"]: a for a in json.load(open(sys.argv[1]))["accounts"]}
assert acc["F-SP"]["occupied_amount"] == 1500 and acc["F-V1"]["occupied_amount"] == 2400  # 600+1800
print("归还后占用额不变（押金未动）：F-SP", acc["F-SP"]["occupied_amount"], "F-V1", acc["F-V1"]["occupied_amount"])
PY

step "7) 归还后验收登记损伤：T01 先 200 后 80（最后一次有效为准），T02 无损，T03 损伤 50"
req POST "/api/tour/deposit/loans/$LID_T01/inspections" '{"request_id":"REQ-INSP-1","damage_amount":200}'; expect 201
req POST "/api/tour/deposit/loans/$LID_T01/inspections" '{"request_id":"REQ-INSP-2","damage_amount":80}'; expect 201
req POST "/api/tour/deposit/loans/$LID_T01/inspections" '{"request_id":"REQ-INSP-2","damage_amount":80}'; expect 201
python3 - "$TMP/body" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["inspection"]["damage_amount"] == 80 and d["inspection"]["request_id"] == "REQ-INSP-2"
print("重送 REQ-INSP-2 返回同一验收结果：", d["inspection"]["inspection_id"])
PY
req POST "/api/tour/deposit/loans/$LID_T02/inspections" '{"request_id":"REQ-INSP-3","damage_amount":0}'; expect 201
req POST "/api/tour/deposit/loans/$LID_T03/inspections" '{"request_id":"REQ-INSP-4","damage_amount":50}'; expect 201

step "8) 财务逐张凭证结清：应赔/实扣分列，按原出资顺序扣款、余款退回原账户"
req POST "/api/tour/deposit/loans/$LID_T01/settle" '{"request_id":"REQ-ST-1"}'; expect 201
python3 - "$TMP/body" "$TMP" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))["settlement"]
assert (r["overdue_units"], r["late_fee_amount"], r["damage_amount"], r["claimed_amount"]) == (1, 60, 80, 140), r
assert (r["deducted_amount"], r["refunded_amount"]) == (140, 1060), r
assert [(l["funder_id"], l["reserved_amount"], l["deducted_amount"], l["refunded_amount"]) for l in r["lines"]] == [("F-SP", 1200, 140, 1060)], r
open(f"{sys.argv[2]}/st1_id", "w").write(r["settlement_id"])
print("T01 回执:", r["settlement_id"], "应赔 140（迟还60+损伤80）实扣 140 退 1060；F-SP 明细", r["lines"])
PY
req POST "/api/tour/deposit/loans/$LID_T02/settle" '{"request_id":"REQ-ST-2"}'; expect 201
python3 - "$TMP/body" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))["settlement"]
assert (r["overdue_units"], r["late_fee_amount"], r["damage_amount"], r["claimed_amount"]) == (1, 45, 0, 45), r
assert (r["deducted_amount"], r["refunded_amount"]) == (45, 855), r
assert [(l["funder_id"], l["deducted_amount"], l["refunded_amount"]) for l in r["lines"]] == [("F-SP", 45, 255), ("F-V1", 0, 600)], r
print("T02 回执: 应赔 45 实扣 45 退 855；扣款顺序 F-SP→F-V1：", [(l["funder_id"], l["deducted_amount"], l["refunded_amount"]) for l in r["lines"]])
PY
req POST "/api/tour/deposit/loans/$LID_T03/settle" '{"request_id":"REQ-ST-3"}'; expect 201
python3 - "$TMP/body" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))["settlement"]
assert (r["overdue_units"], r["late_fee_amount"], r["damage_amount"], r["claimed_amount"]) == (0, 0, 50, 50), r
assert (r["deducted_amount"], r["refunded_amount"]) == (50, 1750), r
assert [(l["funder_id"], l["deducted_amount"], l["refunded_amount"]) for l in r["lines"]] == [("F-V1", 50, 1750)], r
print("T03 回执: 准点归还无迟还费；损伤 50 实扣 50 退 1750（F-V1）")
PY
req GET /api/tour/deposit/accounts; expect 200
python3 - "$TMP/body" <<'PY'
import json, sys
acc = {a["funder_id"]: a for a in json.load(open(sys.argv[1]))["accounts"]}
assert (acc["F-SP"]["available_balance"], acc["F-SP"]["occupied_amount"], acc["F-SP"]["deducted_total"]) == (199815, 0, 185), acc["F-SP"]
# F-V1 承担 T02 份额 600（无损全额退回）与 T03 份额 1800（实扣损伤 50、退 1750）；
# 全部释放后 可用 = 初始 200000 - 累计实扣 50 = 199950。
assert (acc["F-V1"]["available_balance"], acc["F-V1"]["occupied_amount"], acc["F-V1"]["deducted_total"]) == (199950, 0, 50), acc["F-V1"]
for fid, a in acc.items():
    assert a["conservation_ok"], a
    print(f"  {fid}: 可用 {a['available_balance']} 占用 {a['occupied_amount']} 累计实扣 {a['deducted_total']}（守恒 OK）")
PY

step "9) 已结清结果固定：同请求号重放原回执；新结算/新验收被拒"
ST1_ID="$(cat "$TMP/st1_id")"
req POST "/api/tour/deposit/loans/$LID_T01/settle" '{"request_id":"REQ-ST-1"}'; expect 201
python3 - "$TMP/body" "$ST1_ID" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))["settlement"]
assert r["settlement_id"] == sys.argv[2], (r["settlement_id"], sys.argv[2])
print("重送 REQ-ST-1 返回原结算回执：", r["settlement_id"])
PY
req POST "/api/tour/deposit/loans/$LID_T01/settle" '{"request_id":"REQ-ST-1-NEW"}'; expect 409
python3 - "$TMP/body" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["error"] == "LOAN_ALREADY_SETTLED", d
print("重复结清拦截：", d["error"], "原回执", d["settlement"]["settlement_id"])
PY
req POST "/api/tour/deposit/loans/$LID_T01/inspections" '{"request_id":"REQ-INSP-NEW","damage_amount":1}'; expect 409
python3 - "$TMP/body" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["error"] == "LOAN_SETTLED", d
print("结清后验收锁定：", d["error"])
PY
req GET /api/tour/events; expect 200
python3 - "$TMP/body" <<'PY'
import json, sys
ev = json.load(open(sys.argv[1]))["events"]
seqs = [e["seq"] for e in ev]
assert seqs == list(range(1, len(seqs) + 1)), "事件序号不连续"
dep_types = [e["type"] for e in ev if e["type"].startswith(("AUTHORIZATION", "DEPOSIT", "INSPECTION"))]
print("处理顺序流水共", len(ev), "条，序号连续；保证金相关事件：", dep_types)
PY

step "10) 重启服务（同一本地数据目录）：资金/巡展/验收/请求记录全部恢复，重放仍返回原回执"
stop_server
start_server
req GET /api/tour/deposit/accounts; expect 200
python3 - "$TMP/body" <<'PY'
import json, sys
acc = {a["funder_id"]: a for a in json.load(open(sys.argv[1]))["accounts"]}
assert (acc["F-SP"]["available_balance"], acc["F-SP"]["occupied_amount"], acc["F-SP"]["deducted_total"]) == (199815, 0, 185), acc["F-SP"]
assert (acc["F-V1"]["available_balance"], acc["F-V1"]["occupied_amount"], acc["F-V1"]["deducted_total"]) == (199950, 0, 50), acc["F-V1"]
print("重启后账户余额/占用/累计扣款与重启前完全一致")
PY
req GET /api/tour/deposit/loans; expect 200
python3 - "$TMP/body" <<'PY'
import json, sys
loans = json.load(open(sys.argv[1]))["loans"]
assert len(loans) == 3 and all(l["settled"] for l in loans), loans
print("重启后 3 张凭证均为已结清：", [(l["loan_id"][:14], l["settlement_id"][:14]) for l in loans])
PY
req POST "/api/tour/deposit/loans/$LID_T01/settle" '{"request_id":"REQ-ST-1"}'; expect 201
python3 - "$TMP/body" "$ST1_ID" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))["settlement"]
assert r["settlement_id"] == sys.argv[2], (r["settlement_id"], sys.argv[2])
print("重启后同请求号重放仍返回原结算回执：", r["settlement_id"])
PY
req GET /api/tour/events; expect 200
python3 - "$TMP/body" <<'PY'
import json, sys
ev = json.load(open(sys.argv[1]))["events"]
seqs = [e["seq"] for e in ev]
assert seqs == list(range(1, len(seqs) + 1)), "重启后事件序号不连续"
print("重启后事件流水", len(ev), "条，序号仍连续")
PY

echo
echo "✅ demo_deposit_http 全流程通过（含同数据目录重启恢复；服务日志：$TMP/server.log）"
