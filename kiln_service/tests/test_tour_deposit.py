"""模拟保证金结算测试：配置校验、展位/出资方顺序分担、授权上限与撤销、
整套原子失败、结算数学与扣款顺序、验收最后有效、请求号幂等与冲突、
并发争用同一余额/凭证/验收、本地数据目录重启恢复与子进程崩溃原子性，
以及真实 HTTP 端到端。

全部整数金额、纯本地模拟账户，无外部依赖、无随机业务依赖
（凭证/回执 ID 含随机 hex，只做相等性比对）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kiln_svc.deposit import (  # noqa: E402
    DepositConfig,
    DepositRule,
    Funder,
    build_demo_deposit_config,
    load_deposit_config,
)
from kiln_svc.service import ApiError  # noqa: E402
from kiln_svc.tour_data import build_tour_world  # noqa: E402
from kiln_svc.tour_http import build_combined_server, build_tour_server  # noqa: E402
from kiln_svc.tour_service import TourService  # noqa: E402

DRIVER = Path(__file__).with_name("_deposit_crash_driver.py")
DEMO_CONFIG_PATH = ROOT / "deposit_demo.json"


# ----------------------------------------------------------------------
# 测试构造工具
# ----------------------------------------------------------------------
def make_config(funders=None, rules=None) -> DepositConfig:
    if funders is None:
        funders = (
            Funder("F-A", "甲馆", 10_000),
            Funder("F-B", "乙赞助方", 10_000),
            Funder("F-C", "丙出资方", 10_000),
        )
    if rules is None:
        rules = {
            "T01": DepositRule("T01", 1000, 10),
            "T02": DepositRule("T02", 600, 5),
        }
    return DepositConfig(funders=tuple(funders), rules=dict(rules))


def two_booth_booking(bid="BK-D", pickup=1100, due=1200):
    return {
        "booking_id": bid,
        "venue": "V1",
        "pickup_at": pickup,
        "due_at": due,
        "booths": [
            {"booth_id": "A1", "acceptable": ["T01"], "min_grade": 2},
            {"booth_id": "B1", "acceptable": ["T02"], "min_grade": 2},
        ],
    }


def code(exc: Exception) -> str | None:
    return getattr(exc, "code", None)


def build_handed_scenario():
    """标准可手算场景：两展位 A1→T01(押1000/费10)、B1→T02(押600/费5)；
    F-A 授权 1200、F-B 授权 500；时钟 1100 交接。
    返回 (svc, 凭证按器物索引)。"""
    svc = TourService(deposit_config=make_config())
    svc.submit_booking(two_booth_booking())
    svc.authorize_booking("BK-D", "F-A", 1200, request_id="AUTH-A")
    svc.authorize_booking("BK-D", "F-B", 500, request_id="AUTH-B")
    svc.advance_clock(to=1100)
    h = svc.handover("BK-D", request_id="HO-1")
    by_artifact = {l["artifact_id"]: l for l in h["loans"]}
    return svc, by_artifact


# ----------------------------------------------------------------------
# 配置
# ----------------------------------------------------------------------
class DepositConfigTests(unittest.TestCase):
    def test_shipped_demo_json_matches_builtin_and_covers_every_artifact(self):
        artifact_ids = list(build_tour_world().artifacts.keys())
        cfg = load_deposit_config(DEMO_CONFIG_PATH, artifact_ids=artifact_ids)
        self.assertEqual(cfg.canonical_json(), build_demo_deposit_config().canonical_json())
        self.assertEqual(set(cfg.rules), set(artifact_ids))
        self.assertEqual([f.funder_id for f in cfg.funders], ["F-V1", "F-SP"])
        # 关键场景数值可复现
        self.assertEqual((cfg.rules["T01"].deposit, cfg.rules["T01"].late_fee_per_unit), (1200, 60))
        self.assertEqual(cfg.funder("F-SP").initial_balance, 200_000)

    def test_config_validation(self):
        with self.assertRaises(ApiError) as cm:
            DepositConfig.from_dict({"funders": [], "deposits": {"T01": {"deposit": 1, "late_fee_per_unit": 1}}})
        self.assertEqual(code(cm.exception), "BAD_DEPOSIT_CONFIG")
        with self.assertRaises(ApiError) as cm:
            DepositConfig.from_dict(
                {"funders": [{"funder_id": "F1", "initial_balance": -5}],
                 "deposits": {"T01": {"deposit": 1, "late_fee_per_unit": 1}}}
            )
        self.assertEqual(code(cm.exception), "BAD_DEPOSIT_CONFIG")
        with self.assertRaises(ApiError) as cm:
            DepositConfig.from_dict(
                {"funders": [{"funder_id": "F1", "initial_balance": 1}],
                 "deposits": {"T01": {"deposit": "10", "late_fee_per_unit": 1}}}
            )
        self.assertEqual(code(cm.exception), "BAD_DEPOSIT_CONFIG")
        # 覆盖校验：缺件 / 多件
        with self.assertRaises(ApiError) as cm:
            DepositConfig.from_dict(
                {"funders": [{"funder_id": "F1", "initial_balance": 1}],
                 "deposits": {"T01": {"deposit": 1, "late_fee_per_unit": 1}}},
                artifact_ids=["T01", "T02"],
            )
            self.assertEqual(code(cm.exception), "BAD_DEPOSIT_CONFIG")
        with self.assertRaises(ApiError) as cm:
            DepositConfig.from_dict(
                {"funders": [{"funder_id": "F1", "initial_balance": 1}],
                 "deposits": {
                     "T01": {"deposit": 1, "late_fee_per_unit": 1},
                     "T99": {"deposit": 1, "late_fee_per_unit": 1}}},
                artifact_ids=["T01"],
            )
            self.assertEqual(code(cm.exception), "BAD_DEPOSIT_CONFIG")

    def test_load_missing_file(self):
        with self.assertRaises(ApiError) as cm:
            load_deposit_config(ROOT / "no-such-deposit-config.json")
        self.assertEqual(cm.exception.status, 400)
        self.assertEqual(code(cm.exception), "DEPOSIT_CONFIG_NOT_FOUND")

    def test_deposit_disabled_by_default(self):
        svc = TourService()
        self.assertIsNone(svc.deposit)
        view = svc.deposit_config_view()
        self.assertFalse(view["enabled"])
        with self.assertRaises(ApiError) as cm:
            svc.list_deposit_accounts()
        self.assertEqual(code(cm.exception), "DEPOSIT_NOT_ENABLED")
        with self.assertRaises(ApiError) as cm:
            svc.authorize_booking("BK", "F-A", 1)
        self.assertEqual(code(cm.exception), "DEPOSIT_NOT_ENABLED")


# ----------------------------------------------------------------------
# 分担算法与授权语义
# ----------------------------------------------------------------------
class AllocationTests(unittest.TestCase):
    def test_allocation_order_and_fixed_terms_match_hand_calculation(self):
        svc, by_artifact = build_handed_scenario()
        t01 = by_artifact["T01"]
        t02 = by_artifact["T02"]
        # 按展位 ID：A1(T01) 先于 B1(T02)；每件内按出资方 ID 顺序贪心分担。
        self.assertEqual([a["funder_id"] for a in t01["deposit"]["allocations"]], ["F-A"])
        self.assertEqual(t01["deposit"]["deposit"], 1000)
        self.assertEqual(t01["deposit"]["late_fee_per_unit"], 10)
        self.assertEqual(
            [(a["funder_id"], a["reserved_amount"]) for a in t01["deposit"]["allocations"]],
            [("F-A", 1000)],
        )
        self.assertEqual(
            [(a["funder_id"], a["reserved_amount"]) for a in t02["deposit"]["allocations"]],
            [("F-A", 200), ("F-B", 400)],
        )
        self.assertEqual(t02["deposit"]["reserved_total"], 600)
        # 账户：授权不预占，交接提交后才占款；F-A 整套授权 1200 恰好用满。
        accounts = {a["funder_id"]: a for a in svc.list_deposit_accounts()["accounts"]}
        self.assertEqual((accounts["F-A"]["available_balance"], accounts["F-A"]["occupied_amount"]), (8800, 1200))
        self.assertEqual((accounts["F-B"]["available_balance"], accounts["F-B"]["occupied_amount"]), (9600, 400))
        self.assertEqual((accounts["F-C"]["available_balance"], accounts["F-C"]["occupied_amount"]), (10000, 0))
        self.assertTrue(all(a["conservation_ok"] for a in accounts.values()))
        # 事件顺序：HANDOVER 先于 DEPOSIT_RESERVED，且序号连续。
        types = [e.type for e in svc.events]
        self.assertLess(types.index("HANDOVER"), types.index("DEPOSIT_RESERVED"))
        seqs = [e.seq for e in svc.events]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))
        # 条款已固定到凭证视图与 deposit 查询。
        detail = svc.get_deposit_loan(t01["loan_id"])
        self.assertEqual(detail["deposit_terms"]["allocations"][0]["reserved_amount"], 1000)
        booking_view = svc.deposit_booking_view("BK-D")
        self.assertEqual([v["booth_id"] for v in booking_view["vouchers"]], ["A1", "B1"])

    def test_authorization_does_not_occupy_balance(self):
        svc = TourService(deposit_config=make_config())
        svc.submit_booking(two_booth_booking(bid="BK-AUTH-0"))
        svc.authorize_booking("BK-AUTH-0", "F-A", 5000, request_id="A1")
        svc.authorize_booking("BK-AUTH-0", "F-B", 5000, request_id="A2")
        accounts = {a["funder_id"]: a for a in svc.list_deposit_accounts()["accounts"]}
        self.assertEqual(accounts["F-A"]["occupied_amount"], 0)
        self.assertEqual(accounts["F-A"]["available_balance"], 10_000)
        auths = svc.list_deposit_authorizations("BK-AUTH-0")["authorizations"]
        self.assertEqual({a["funder_id"]: a["status"] for a in auths},
                         {"F-A": "active", "F-B": "active"})

    def test_last_valid_authorization_wins_and_replay_keeps_original(self):
        svc = TourService(deposit_config=make_config())
        svc.submit_booking(
            {
                "booking_id": "BK-LAST", "venue": "V1", "pickup_at": 1100, "due_at": 1200,
                "booths": [{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}],
            }
        )
        first = svc.authorize_booking("BK-LAST", "F-A", 100, request_id="AUTH-OLD")
        self.assertEqual(first["authorization"]["cap"], 100)
        # 同号重送返回首次结果（历史视图 cap=100）。
        replay = svc.authorize_booking("BK-LAST", "F-A", 100, request_id="AUTH-OLD")
        self.assertEqual(replay, first)
        # 新请求号的后一次有效操作覆盖。
        svc.authorize_booking("BK-LAST", "F-A", 5000, request_id="AUTH-NEW")
        current = svc.list_deposit_authorizations("BK-LAST")["authorizations"][0]
        self.assertEqual(current["cap"], 5000)
        svc.advance_clock(to=1100)
        h = svc.handover("BK-LAST", request_id="HO-LAST")
        self.assertEqual(h["loans"][0]["deposit"]["allocations"],
                         [{"funder_id": "F-A", "funder_name": "甲馆", "reserved_amount": 1000}])

    def test_single_cap_applies_to_whole_set_across_booths(self):
        # F-A 整套授权仅 1000：T01 押金 1000 用满；T02 只能由 F-B 分担。
        cfg = make_config(funders=(
            Funder("F-A", "甲", 10_000), Funder("F-B", "乙", 10_000),
        ))
        svc = TourService(deposit_config=cfg)
        svc.submit_booking(two_booth_booking(bid="BK-CAP"))
        svc.authorize_booking("BK-CAP", "F-A", 1000, request_id="A-A")
        svc.authorize_booking("BK-CAP", "F-B", 10_000, request_id="A-B")
        svc.advance_clock(to=1100)
        h = svc.handover("BK-CAP", request_id="HO-CAP")
        by = {l["artifact_id"]: l for l in h["loans"]}
        self.assertEqual(
            [(a["funder_id"], a["reserved_amount"]) for a in by["T01"]["deposit"]["allocations"]],
            [("F-A", 1000)],
        )
        self.assertEqual(
            [(a["funder_id"], a["reserved_amount"]) for a in by["T02"]["deposit"]["allocations"]],
            [("F-B", 600)],
        )
        accounts = {a["funder_id"]: a for a in svc.list_deposit_accounts()["accounts"]}
        self.assertEqual(accounts["F-A"]["occupied_amount"], 1000)
        self.assertEqual(accounts["F-B"]["occupied_amount"], 600)

    def test_revoke_blocks_then_reauthorize_allows(self):
        svc = TourService(deposit_config=make_config())
        svc.submit_booking(
            {
                "booking_id": "BK-REV", "venue": "V1", "pickup_at": 1100, "due_at": 1200,
                "booths": [{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}],
            }
        )
        svc.authorize_booking("BK-REV", "F-A", 1000, request_id="A1")
        rev = svc.revoke_authorization("BK-REV", "F-A", request_id="R1")
        self.assertEqual(rev["authorization"]["status"], "revoked")
        self.assertIsNone(rev["authorization"]["cap"])
        svc.advance_clock(to=1100)
        with self.assertRaises(ApiError) as cm:
            svc.handover("BK-REV")
        self.assertEqual(code(cm.exception), "DEPOSIT_FUNDING_INSUFFICIENT")
        self.assertEqual(len(svc.loans), 0)
        # 撤销后重新授权（新请求号）→ 可交接。
        svc.authorize_booking("BK-REV", "F-A", 1000, request_id="A2")
        h = svc.handover("BK-REV", request_id="HO-REV")
        self.assertEqual(len(h["loans"]), 1)
        self.assertEqual(h["loans"][0]["deposit"]["allocations"][0]["reserved_amount"], 1000)

    def test_shortfall_aborts_whole_set_without_vouchers_or_occupation(self):
        svc = TourService(deposit_config=make_config())
        svc.submit_booking(
            {
                "booking_id": "BK-SHORT", "venue": "V1", "pickup_at": 1100, "due_at": 1200,
                "booths": [{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}],
            }
        )
        svc.authorize_booking("BK-SHORT", "F-A", 300, request_id="A-SHORT")
        svc.advance_clock(to=1100)
        with self.assertRaises(ApiError) as cm:
            svc.handover("BK-SHORT")
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(code(cm.exception), "DEPOSIT_FUNDING_INSUFFICIENT")
        failure = cm.exception.extra["failures"][0]
        self.assertEqual(failure["uncovered_amount"], 700)
        cand = next(c for c in failure["funder_candidates"] if c["funder_id"] == "F-A")
        self.assertEqual(cand["cap_remaining_for_booking"], 300)
        self.assertEqual(cand["available_balance"], 10_000)
        # 整套不动：无凭证、无占款、无交接事件、预订仍 pending。
        self.assertEqual(len(svc.loans), 0)
        self.assertEqual(svc.get_booking("BK-SHORT")["status"], "pending")
        self.assertFalse(any(e.type == "HANDOVER" for e in svc.events))
        accounts = {a["funder_id"]: a for a in svc.list_deposit_accounts()["accounts"]}
        self.assertTrue(all(a["occupied_amount"] == 0 for a in accounts.values()))
        self.assertTrue(all(a["available_balance"] == a["initial_balance"] for a in accounts.values()))

    def test_multi_booth_shortfall_after_first_voucher_still_aborts_all(self):
        # F-A 授权 1000 恰好够 T01；T02 无任何有效授权 → 第二件凑不齐，
        # 第一件的暂定分担也必须随整套回滚（规划纯计算 + 提交在全部规划之后）。
        cfg = make_config(funders=(Funder("F-A", "甲", 10_000),))
        svc = TourService(deposit_config=cfg)
        svc.submit_booking(two_booth_booking(bid="BK-MULTI"))
        svc.authorize_booking("BK-MULTI", "F-A", 1000, request_id="A-M")
        svc.advance_clock(to=1100)
        with self.assertRaises(ApiError) as cm:
            svc.handover("BK-MULTI")
        self.assertEqual(code(cm.exception), "DEPOSIT_FUNDING_INSUFFICIENT")
        self.assertEqual(cm.exception.extra["failures"][0]["booth_id"], "B1")
        self.assertEqual(len(svc.loans), 0)
        self.assertEqual(svc.list_deposit_accounts()["accounts"][0]["occupied_amount"], 0)

    def test_shared_account_supports_multiple_bookings_and_occupied_is_not_reusable(self):
        funder = Funder("F-X", "共用账户", 5_000)
        rules = {
            "T04": DepositRule("T04", 700, 35),   # V2
            "T10": DepositRule("T10", 1400, 70),  # V3
            "T05": DepositRule("T05", 1500, 75),  # V2
            "T01": DepositRule("T01", 1000, 10),  # V1
            "T02": DepositRule("T02", 600, 5),    # V1
        }
        svc = TourService(deposit_config=DepositConfig(funders=(funder,), rules=rules))
        specs = [
            ("MB-1", "T04", "V2"),
            ("MB-2", "T10", "V3"),
            ("MB-3", "T05", "V2"),
            ("MB-4", "T01", "V1"),
            ("MB-5", "T02", "V1"),
        ]
        for bid, aid, venue in specs:
            svc.submit_booking({
                "booking_id": bid, "venue": venue, "pickup_at": 1100, "due_at": 1200,
                "booths": [{"booth_id": "A", "acceptable": [aid], "min_grade": 1}],
            })
            # 每笔预订各自的授权上限（同一授权不占余额；上限按预订独立适用）。
            svc.authorize_booking(bid, "F-X", 10_000, request_id=f"AUTH-{bid}")
        svc.advance_clock(to=1100)
        # 余额 5000：依次占用 700+1400+1500+1000 = 4600（可用 400）；
        # 第五笔 T02 需 600，凑不齐 → 整套失败且不占款。
        for bid, aid, _ in specs[:4]:
            r = svc.handover(bid, request_id=f"HO-{bid}")
            self.assertEqual(len(r["loans"]), 1)
        with self.assertRaises(ApiError) as cm:
            svc.handover("MB-5", request_id="HO-MB-5")
        self.assertEqual(code(cm.exception), "DEPOSIT_FUNDING_INSUFFICIENT")
        acct = svc.list_deposit_accounts()["accounts"][0]
        self.assertEqual(acct["occupied_amount"], 4600)
        self.assertEqual(acct["available_balance"], 400)
        self.assertEqual(len(svc.loans), 4)
        self.assertTrue(acct["conservation_ok"])


# ----------------------------------------------------------------------
# 验收与结算
# ----------------------------------------------------------------------
class SettlementTests(unittest.TestCase):
    def setUp(self):
        self.svc, self.by = build_handed_scenario()
        self.t01 = self.by["T01"]
        self.t02 = self.by["T02"]

    def _return_both_at_1203(self):
        self.svc.advance_clock(to=1203)
        self.svc.confirm_return("T01", request_id="RET-T01")
        self.svc.confirm_return("T02", request_id="RET-T02")

    def test_settlement_math_deduction_order_and_refunds(self):
        self._return_both_at_1203()
        self.svc.register_inspection(self.t01["loan_id"], 70, request_id="INSP-T01")
        self.svc.register_inspection(self.t02["loan_id"], 0, request_id="INSP-T02")
        s1 = self.svc.settle_loan(self.t01["loan_id"], request_id="SET-T01")["settlement"]
        # T01：超时 1203-1200=3 单位 × 10 = 30；损伤 70 → 应赔 100；
        # 押金 1000，实扣 100；唯一原出资方 F-A 扣 100、退 900。
        self.assertEqual(
            {k: s1[k] for k in ("overdue_units", "late_fee_rate", "late_fee_amount",
                                "damage_amount", "claimed_amount", "deposit",
                                "deducted_amount", "refunded_amount")},
            {"overdue_units": 3, "late_fee_rate": 10, "late_fee_amount": 30,
             "damage_amount": 70, "claimed_amount": 100, "deposit": 1000,
             "deducted_amount": 100, "refunded_amount": 900},
        )
        self.assertEqual(
            [(l["funder_id"], l["reserved_amount"], l["deducted_amount"], l["refunded_amount"])
             for l in s1["lines"]],
            [("F-A", 1000, 100, 900)],
        )
        s2 = self.svc.settle_loan(self.t02["loan_id"], request_id="SET-T02")["settlement"]
        # T02：超时 3 × 5 = 15；无损 → 应赔 15；按原顺序 F-A(占200) 先扣 15 退 185，
        # F-B(占400) 扣 0 退 400。
        self.assertEqual(s2["claimed_amount"], 15)
        self.assertEqual(s2["deducted_amount"], 15)
        self.assertEqual(s2["refunded_amount"], 585)
        self.assertEqual(
            [(l["funder_id"], l["deducted_amount"], l["refunded_amount"]) for l in s2["lines"]],
            [("F-A", 15, 185), ("F-B", 0, 400)],
        )
        accounts = {a["funder_id"]: a for a in self.svc.list_deposit_accounts()["accounts"]}
        self.assertEqual((accounts["F-A"]["available_balance"],
                          accounts["F-A"]["occupied_amount"],
                          accounts["F-A"]["deducted_total"]), (9885, 0, 115))
        self.assertEqual((accounts["F-B"]["available_balance"],
                          accounts["F-B"]["occupied_amount"],
                          accounts["F-B"]["deducted_total"]), (10000, 0, 0))
        self.assertTrue(all(a["conservation_ok"] for a in accounts.values()))
        # 回执可经逐凭证查询读到。
        detail = self.svc.get_deposit_loan(self.t01["loan_id"])
        self.assertTrue(detail["settled"])
        self.assertEqual(detail["settlement"]["settlement_id"], s1["settlement_id"])

    def test_return_itself_does_not_move_deposit(self):
        accounts_before = self.svc.list_deposit_accounts()["accounts"]
        self.svc.advance_clock(to=1200)
        self.svc.confirm_return("T01", request_id="RET-1")
        accounts_after = self.svc.list_deposit_accounts()["accounts"]
        self.assertEqual(accounts_before, accounts_after)

    def test_overdue_units_boundary_exact_due_is_zero(self):
        svc = TourService(deposit_config=make_config(
            funders=(Funder("F-A", "甲", 10_000),),
            rules={"T10": DepositRule("T10", 200, 10)},
        ))
        svc.submit_booking({
            "booking_id": "BK-BOUND", "venue": "V3", "pickup_at": 1100, "due_at": 1200,
            "booths": [{"booth_id": "A", "acceptable": ["T10"], "min_grade": 1}],
        })
        svc.authorize_booking("BK-BOUND", "F-A", 200, request_id="A")
        svc.advance_clock(to=1100)
        h = svc.handover("BK-BOUND", request_id="H")
        lid = h["loans"][0]["loan_id"]
        svc.advance_clock(to=1200)  # 恰在应还时刻
        svc.confirm_return("T10", request_id="R")
        svc.register_inspection(lid, 0, request_id="I")
        s = svc.settle_loan(lid, request_id="S")["settlement"]
        self.assertEqual((s["overdue_units"], s["late_fee_amount"], s["claimed_amount"]), (0, 0, 0))
        self.assertEqual((s["deducted_amount"], s["refunded_amount"]), (0, 200))
        acct = svc.list_deposit_accounts()["accounts"][0]
        self.assertEqual(acct["available_balance"], 10_000)
        self.assertEqual(acct["occupied_amount"], 0)

    def test_inspection_last_valid_wins_but_history_kept(self):
        self._return_both_at_1203()
        lid = self.t01["loan_id"]
        i1 = self.svc.register_inspection(lid, 100, request_id="INSP-1")["inspection"]
        # 同请求号重送 → 原验收结果（同一 inspection_id）。
        replay = self.svc.register_inspection(lid, 100, request_id="INSP-1")["inspection"]
        self.assertEqual(replay["inspection_id"], i1["inspection_id"])
        i2 = self.svc.register_inspection(lid, 40, request_id="INSP-2")["inspection"]
        self.assertNotEqual(i2["inspection_id"], i1["inspection_id"])
        detail = self.svc.get_deposit_loan(lid)
        self.assertEqual([i["damage_amount"] for i in detail["inspections"]], [100, 40])
        self.assertEqual(detail["latest_inspection"]["damage_amount"], 40)
        self.svc.register_inspection(self.t02["loan_id"], 0, request_id="INSP-3")
        s = self.svc.settle_loan(lid, request_id="SET-LAST")["settlement"]
        # 迟还 30 + 最后有效损伤 40 = 70 应赔。
        self.assertEqual(s["damage_amount"], 40)
        self.assertEqual(s["claimed_amount"], 70)
        self.assertEqual(s["deducted_amount"], 70)

    def test_settle_requires_return_and_inspection(self):
        svc, by = build_handed_scenario()
        lid = by["T01"]["loan_id"]
        with self.assertRaises(ApiError) as cm:
            svc.register_inspection(lid, 10, request_id="I-early")
        self.assertEqual(code(cm.exception), "LOAN_NOT_RETURNED")
        with self.assertRaises(ApiError) as cm:
            svc.settle_loan(lid, request_id="S-early")
        self.assertEqual(code(cm.exception), "LOAN_NOT_RETURNED")
        svc.confirm_return("T01", request_id="R1")
        with self.assertRaises(ApiError) as cm:
            svc.settle_loan(lid, request_id="S-noinsp")
        self.assertEqual(code(cm.exception), "LOAN_NOT_INSPECTED")
        svc.register_inspection(lid, 0, request_id="I0")
        s = svc.settle_loan(lid, request_id="S-ok")
        self.assertEqual(s["settlement"]["deducted_amount"], 0)

    def test_settled_inspection_and_payout_are_fixed(self):
        self._return_both_at_1203()
        lid = self.t01["loan_id"]
        self.svc.register_inspection(lid, 80, request_id="I1")
        first = self.svc.settle_loan(lid, request_id="S1")
        sid = first["settlement"]["settlement_id"]
        # 新验收 / 新结算请求号 → 固定拦截。
        with self.assertRaises(ApiError) as cm:
            self.svc.register_inspection(lid, 1, request_id="I2")
        self.assertEqual(code(cm.exception), "LOAN_SETTLED")
        with self.assertRaises(ApiError) as cm:
            self.svc.settle_loan(lid, request_id="S2")
        self.assertEqual(code(cm.exception), "LOAN_ALREADY_SETTLED")
        self.assertEqual(cm.exception.extra["settlement"]["settlement_id"], sid)
        # 原请求号重送 → 原回执。
        replay = self.svc.settle_loan(lid, request_id="S1")
        self.assertEqual(replay["settlement"]["settlement_id"], sid)
        replay_insp = self.svc.register_inspection(lid, 80, request_id="I1")
        self.assertEqual(replay_insp["inspection"]["damage_amount"], 80)
        # 账户资金不再变化（重放不二次扣款）。
        acct = next(a for a in self.svc.list_deposit_accounts()["accounts"]
                    if a["funder_id"] == "F-A")
        self.assertEqual(acct["deducted_total"], 110)  # 迟还30+损伤80=110 ≤ 押金1000

    def test_later_borrow_has_independent_occupation_inspection_and_settlement(self):
        svc, by = build_handed_scenario()
        # 第一借次整套（T01+T02）：1200 应还时刻归还（超时 0）、无损、全额退回。
        svc.advance_clock(to=1200)
        svc.confirm_return("T01", request_id="R1")
        svc.confirm_return("T02", request_id="R-T02")
        l1 = by["T01"]["loan_id"]
        l_old_t02 = by["T02"]["loan_id"]
        svc.register_inspection(l1, 0, request_id="I1")
        svc.register_inspection(l_old_t02, 0, request_id="I-T02")
        s1 = svc.settle_loan(l1, request_id="S1")["settlement"]
        s1b = svc.settle_loan(l_old_t02, request_id="S-T02")["settlement"]
        self.assertEqual(s1["deducted_amount"], 0)
        self.assertEqual(s1b["deducted_amount"], 0)
        # 原整套结清后 F-A 账户回到初始（T01 份额 1000、T02 份额 200 均已退回）。
        acct_closed = next(a for a in svc.list_deposit_accounts()["accounts"]
                           if a["funder_id"] == "F-A")
        self.assertEqual((acct_closed["available_balance"], acct_closed["occupied_amount"],
                          acct_closed["deducted_total"]), (10000, 0, 0))
        # 库存按既有业务规则在归还馆/时刻重新可供；提交第二借次（同馆 1300 取件）。
        svc.submit_booking({
            "booking_id": "BK-NEXT", "venue": "V1", "pickup_at": 1300, "due_at": 1400,
            "booths": [{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}],
        })
        svc.authorize_booking("BK-NEXT", "F-A", 1000, request_id="AUTH-NEXT")
        svc.advance_clock(to=1300)
        h2 = svc.handover("BK-NEXT", request_id="HO-NEXT")
        l2 = h2["loans"][0]
        self.assertNotEqual(l2["loan_id"], l1)
        self.assertEqual(l2["deposit"]["allocations"][0]["reserved_amount"], 1000)
        acct_mid = next(a for a in svc.list_deposit_accounts()["accounts"]
                        if a["funder_id"] == "F-A")
        # 第二借次独立重新占 1000。
        self.assertEqual(acct_mid["occupied_amount"], 1000)
        self.assertEqual(acct_mid["available_balance"], 9000)
        # 第二借次：1400 准点归还、损伤 5 → 实扣 5、退 995。
        svc.advance_clock(to=1400)
        svc.confirm_return("T01", request_id="R2")
        svc.register_inspection(l2["loan_id"], 5, request_id="I2")
        s2 = svc.settle_loan(l2["loan_id"], request_id="S2")["settlement"]
        self.assertEqual((s2["overdue_units"], s2["damage_amount"],
                          s2["deducted_amount"], s2["refunded_amount"]), (0, 5, 5, 995))
        acct = next(a for a in svc.list_deposit_accounts()["accounts"]
                    if a["funder_id"] == "F-A")
        self.assertEqual((acct["available_balance"], acct["occupied_amount"],
                          acct["deducted_total"]), (9995, 0, 5))
        # 旧凭证回执固定不变；三个凭证各有独立回执。
        self.assertEqual(svc.get_deposit_loan(l1)["settlement"]["deducted_amount"], 0)
        self.assertEqual(len(svc.deposit.settlements), 3)


# ----------------------------------------------------------------------
# 请求号幂等与冲突（服务层）
# ----------------------------------------------------------------------
class IdempotencyTests(unittest.TestCase):
    def test_all_six_operations_replay_original_result(self):
        svc = TourService(deposit_config=make_config())
        svc.submit_booking(two_booth_booking(bid="BK-IDEM"))
        a1 = svc.authorize_booking("BK-IDEM", "F-A", 1200, request_id="RID-AUTH")
        self.assertEqual(svc.authorize_booking("BK-IDEM", "F-A", 1200, request_id="RID-AUTH"), a1)
        svc.authorize_booking("BK-IDEM", "F-B", 500, request_id="RID-AUTH-B")
        # 撤销同样带请求号且可重放原结果（对未参与分担的 F-C 撤销，不影响交接）。
        rv1 = svc.revoke_authorization("BK-IDEM", "F-C", request_id="RID-REVOKE")
        rv2 = svc.revoke_authorization("BK-IDEM", "F-C", request_id="RID-REVOKE")
        self.assertEqual(rv2, rv1)
        self.assertEqual(rv2["authorization"]["status"], "revoked")
        svc.advance_clock(to=1100)
        h1 = svc.handover("BK-IDEM", request_id="RID-HO")
        h2 = svc.handover("BK-IDEM", request_id="RID-HO")
        self.assertEqual([l["loan_id"] for l in h2["loans"]],
                         [l["loan_id"] for l in h1["loans"]])
        t01 = next(l for l in h1["loans"] if l["artifact_id"] == "T01")
        r1 = svc.confirm_return("T01", request_id="RID-RET")
        r2 = svc.confirm_return("T01", request_id="RID-RET")
        self.assertEqual(r2["loan"]["returned_at"], r1["loan"]["returned_at"])
        # T02 也归还以便结算。
        svc.confirm_return("T02", request_id="RID-RET-T02")
        i1 = svc.register_inspection(t01["loan_id"], 30, request_id="RID-INSP")
        i2 = svc.register_inspection(t01["loan_id"], 30, request_id="RID-INSP")
        self.assertEqual(i2["inspection"]["inspection_id"], i1["inspection"]["inspection_id"])
        svc.register_inspection(next(l for l in h1["loans"] if l["artifact_id"] == "T02")["loan_id"],
                                0, request_id="RID-INSP-T02")
        s1 = svc.settle_loan(t01["loan_id"], request_id="RID-SET")
        s2 = svc.settle_loan(t01["loan_id"], request_id="RID-SET")
        self.assertEqual(s2["settlement"]["settlement_id"], s1["settlement"]["settlement_id"])
        # 流水记录覆盖六类操作（授权/撤销/交接/归还/验收/结算）。
        ops = {r.operation for r in svc.requests.values()}
        self.assertEqual(ops, {"authorize", "revoke", "handover", "return", "inspect", "settle"})

    def test_same_request_id_changed_content_or_operation_rejected(self):
        svc = TourService(deposit_config=make_config())
        svc.submit_booking(
            {
                "booking_id": "BK-CONF", "venue": "V1", "pickup_at": 1100, "due_at": 1200,
                "booths": [{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}],
            }
        )
        # 同号改内容（cap 不同）。
        svc.authorize_booking("BK-CONF", "F-A", 100, request_id="DUP-1")
        with self.assertRaises(ApiError) as cm:
            svc.authorize_booking("BK-CONF", "F-A", 200, request_id="DUP-1")
        self.assertEqual(code(cm.exception), "REQUEST_ID_CONFLICT")
        # 同号改操作类型（授权号用于交接）。
        with self.assertRaises(ApiError) as cm:
            svc.handover("BK-CONF", request_id="DUP-1")
        self.assertEqual(code(cm.exception), "REQUEST_ID_CONFLICT")
        # 归还内容（venue）变化也算改内容。
        svc.advance_clock(to=1100)
        svc.authorize_booking("BK-CONF", "F-A", 1000, request_id="AUTH-OK")
        svc.handover("BK-CONF", request_id="HO-OK")
        lid = next(iter(svc.loans.values()))
        svc.confirm_return("T01", venue=None, request_id="RET-DUP")
        with self.assertRaises(ApiError) as cm:
            svc.confirm_return("T01", venue="V1", request_id="RET-DUP")
        self.assertEqual(code(cm.exception), "REQUEST_ID_CONFLICT")
        # 验收同号改损伤。
        svc.register_inspection(lid.loan_id, 1, request_id="INSP-DUP")
        with self.assertRaises(ApiError) as cm:
            svc.register_inspection(lid.loan_id, 2, request_id="INSP-DUP")
        self.assertEqual(code(cm.exception), "REQUEST_ID_CONFLICT")
        # 结算同号换凭证。
        svc.register_inspection(lid.loan_id, 1, request_id="INSP-OK")
        svc.settle_loan(lid.loan_id, request_id="SET-DUP")
        with self.assertRaises(ApiError) as cm:
            svc.settle_loan("LOAN-NOPE", request_id="SET-DUP")
        self.assertEqual(code(cm.exception), "REQUEST_ID_CONFLICT")

    def test_bad_request_id_shape(self):
        svc = TourService(deposit_config=make_config())
        with self.assertRaises(ApiError) as cm:
            svc.authorize_booking("BK", "F-A", 1, request_id=123)  # type: ignore[arg-type]
        self.assertEqual(code(cm.exception), "BAD_REQUEST_ID")

    def test_failed_request_result_is_cached_and_replayed(self):
        svc, by = build_handed_scenario()
        lid = by["T01"]["loan_id"]
        # 未归还即结算（带请求号）→ 原失败被流水记录。
        with self.assertRaises(ApiError) as cm:
            svc.settle_loan(lid, request_id="SET-EARLY")
        self.assertEqual(code(cm.exception), "LOAN_NOT_RETURNED")
        # 之后完成归还与验收；同请求号重送仍返回原业务失败，而不是新状态下的成功。
        svc.advance_clock(to=1200)
        svc.confirm_return("T01", request_id="R-LATE")
        svc.register_inspection(lid, 0, request_id="I-LATE")
        with self.assertRaises(ApiError) as cm2:
            svc.settle_loan(lid, request_id="SET-EARLY")
        self.assertEqual(code(cm2.exception), "LOAN_NOT_RETURNED")
        # 新请求号的结算正常成功。
        ok = svc.settle_loan(lid, request_id="SET-OK")
        self.assertEqual(ok["settlement"]["deducted_amount"], 0)


# ----------------------------------------------------------------------
# 持久化与崩溃恢复
# ----------------------------------------------------------------------
class PersistenceTests(unittest.TestCase):
    def test_restart_from_data_dir_preserves_all_records_and_replays(self):
        with tempfile.TemporaryDirectory(prefix="kiln-deposit-") as data_dir:
            cfg = build_demo_deposit_config()
            svc1 = TourService(deposit_config=cfg, data_dir=data_dir)
            svc1.submit_booking({
                "booking_id": "BK-PERSIST", "venue": "V1", "pickup_at": 1100, "due_at": 1200,
                "booths": [{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}],
            })
            svc1.authorize_booking("BK-PERSIST", "F-SP", 2000, request_id="P-AUTH")
            svc1.advance_clock(to=1100)
            h = svc1.handover("BK-PERSIST", request_id="P-HO")
            lid = h["loans"][0]["loan_id"]
            svc1.confirm_return("T01", request_id="P-RET")
            svc1.register_inspection(lid, 120, request_id="P-INSP")
            s = svc1.settle_loan(lid, request_id="P-SET")
            sid = s["settlement"]["settlement_id"]
            accounts1 = svc1.list_deposit_accounts()["accounts"]
            events1 = [(e.seq, e.type) for e in svc1.events]
            self.assertTrue((Path(data_dir) / "tour_state.json").exists())

            # 用同一本地数据目录重启：不再传配置，配置应从快照恢复。
            svc2 = TourService(data_dir=data_dir)
            self.assertIsNotNone(svc2.deposit)
            self.assertEqual(svc2.deposit.config.canonical_json(), cfg.canonical_json())
            self.assertEqual(svc2.now, 1100)
            self.assertEqual(svc2.get_booking("BK-PERSIST")["status"], "handed_over")
            self.assertEqual(set(svc2.loans), {lid})
            self.assertEqual([r.request_id for r in svc2.requests.values()],
                             [r.request_id for r in svc1.requests.values()])
            self.assertEqual([(e.seq, e.type) for e in svc2.events], events1)
            self.assertEqual([e.seq for e in svc2.events],
                             list(range(1, len(svc2.events) + 1)))
            accounts2 = svc2.list_deposit_accounts()["accounts"]
            self.assertEqual(accounts2, accounts1)
            detail = svc2.get_deposit_loan(lid)
            self.assertEqual(detail["settlement"]["settlement_id"], sid)
            self.assertEqual(detail["latest_inspection"]["damage_amount"], 120)
            # 跨重启同请求号重放 → 原回执。
            replay = svc2.settle_loan(lid, request_id="P-SET")
            self.assertEqual(replay["settlement"]["settlement_id"], sid)
            # 重启后新业务仍可继续（新请求号）。
            svc2.submit_booking({
                "booking_id": "BK-AFTER-RESTART", "venue": "V1",
                "pickup_at": 1300, "due_at": 1400,
                "booths": [{"booth_id": "A", "acceptable": ["T02"], "min_grade": 2}],
            })
            self.assertEqual(svc2.get_booking("BK-AFTER-RESTART")["status"], "pending")

    def test_config_mismatch_with_data_dir_rejected(self):
        with tempfile.TemporaryDirectory(prefix="kiln-cfg-") as data_dir:
            TourService(deposit_config=make_config(), data_dir=data_dir)
            other = DepositConfig(
                funders=(Funder("F-X", "不同出资方", 1),),
                rules={"T01": DepositRule("T01", 1, 1)},
            )
            with self.assertRaises(ValueError):
                TourService(deposit_config=other, data_dir=data_dir)

    def _run_crash_driver(self, data_dir: str, point: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-I", str(DRIVER), data_dir, point],
            capture_output=True, text=True, timeout=90, cwd=str(ROOT),
        )

    def test_crash_during_handover_recovers_to_not_effective(self):
        with tempfile.TemporaryDirectory(prefix="kiln-crash-ho-") as data_dir:
            proc = self._run_crash_driver(data_dir, "handover")
            self.assertEqual(proc.returncode, 99, proc.stderr)
            # 残留临时快照不被加载。
            self.assertTrue((Path(data_dir) / "tour_state.json.tmp").exists())
            svc = TourService(data_dir=data_dir)  # 配置从快照恢复（演示配置）
            self.assertIsNotNone(svc.deposit)
            self.assertEqual(svc.get_booking("CR-BK")["status"], "pending")
            self.assertEqual(len(svc.loans), 0)
            accounts = {a["funder_id"]: a for a in svc.list_deposit_accounts()["accounts"]}
            self.assertEqual((accounts["F-SP"]["occupied_amount"],
                              accounts["F-SP"]["available_balance"]), (0, 200_000))
            self.assertNotIn("CR-HO", svc.requests)
            self.assertIn("CR-AUTH-SP", svc.requests)
            self.assertFalse(any(e.type == "HANDOVER" for e in svc.events))
            # 恢复后用新请求号完成交接 → 整笔生效。
            h = svc.handover("CR-BK", request_id="CR-RECOVER-HO")
            self.assertEqual(len(h["loans"]), 2)
            occupied = sum(a["occupied_amount"] for a in svc.list_deposit_accounts()["accounts"])
            self.assertEqual(occupied, 2100)  # T01 1200 + T02 900，均由 F-SP 顺序分担

    def test_crash_during_settlement_recovers_to_unsettled(self):
        with tempfile.TemporaryDirectory(prefix="kiln-crash-st-") as data_dir:
            proc = self._run_crash_driver(data_dir, "settle")
            self.assertEqual(proc.returncode, 99, proc.stderr)
            svc = TourService(data_dir=data_dir)
            self.assertEqual(svc.get_booking("CR-BK")["status"], "handed_over")
            self.assertEqual(len(svc.loans), 2)
            self.assertEqual(len(svc.deposit.settlements), 0)
            # 验收记录与归还已持久化；资金仍处于占用状态。
            t01 = next(l for l in svc.loans.values() if l.artifact_id == "T01")
            self.assertEqual(svc.deposit.latest_inspection(t01.loan_id).damage_amount, 0)
            accounts = {a["funder_id"]: a for a in svc.list_deposit_accounts()["accounts"]}
            self.assertEqual(accounts["F-SP"]["occupied_amount"], 2100)
            self.assertNotIn("CR-SET-T01", svc.requests)
            # 恢复后重新结算（新请求号）成功且只移动一次资金。
            r = svc.settle_loan(t01.loan_id, request_id="CR-RECOVER-SET")
            self.assertEqual(r["settlement"]["deducted_amount"], 0)
            self.assertEqual(r["settlement"]["refunded_amount"], 1200)
            accounts2 = {a["funder_id"]: a for a in svc.list_deposit_accounts()["accounts"]}
            self.assertEqual((accounts2["F-SP"]["occupied_amount"],
                              accounts2["F-SP"]["available_balance"]), (900, 199_100))


# ----------------------------------------------------------------------
# 并发争用
# ----------------------------------------------------------------------
class DepositConcurrencyTests(unittest.TestCase):
    def test_concurrent_same_rid_settle_executes_once_and_replays(self):
        svc, by = build_handed_scenario()
        lid = by["T01"]["loan_id"]
        svc.advance_clock(to=1200)
        svc.confirm_return("T01", request_id="R")
        svc.register_inspection(lid, 0, request_id="I")
        barrier = threading.Barrier(8)
        results, errors = [], []

        def settle():
            barrier.wait()
            try:
                results.append(svc.settle_loan(lid, request_id="SET-SAME"))
            except ApiError as exc:
                errors.append(exc.code)

        threads = [threading.Thread(target=settle) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 8)
        ids = {r["settlement"]["settlement_id"] for r in results}
        self.assertEqual(len(ids), 1)
        self.assertEqual(len(svc.deposit.settlements), 1)
        self.assertEqual(sum(1 for e in svc.events if e.type == "DEPOSIT_SETTLED"), 1)

    def test_concurrent_distinct_rid_settle_exactly_one_payout(self):
        svc, by = build_handed_scenario()
        lid = by["T01"]["loan_id"]
        svc.advance_clock(to=1203)
        svc.confirm_return("T01", request_id="R")
        svc.register_inspection(lid, 70, request_id="I")  # 应赔 30+70=100
        barrier = threading.Barrier(12)
        successes, errors = [], []

        def settle(i):
            barrier.wait()
            try:
                successes.append(svc.settle_loan(lid, request_id=f"SET-{i:02d}"))
            except ApiError as exc:
                errors.append(exc.code)

        threads = [threading.Thread(target=settle, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(successes), 1)
        self.assertEqual(errors.count("LOAN_ALREADY_SETTLED"), 11)
        receipt = successes[0]["settlement"]
        self.assertEqual(receipt["deducted_amount"], 100)
        acct = next(a for a in svc.list_deposit_accounts()["accounts"] if a["funder_id"] == "F-A")
        self.assertEqual(acct["deducted_total"], 100)
        # T01 的 F-A 份额 1000 已释放；同套 T02 凭证尚未结算，其 F-A 份额 200 仍占用。
        self.assertEqual(acct["occupied_amount"], 200)
        self.assertEqual(acct["available_balance"], 9700)
        self.assertTrue(acct["conservation_ok"])

    def test_concurrent_inspections_serialized_last_wins(self):
        svc, by = build_handed_scenario()
        lid = by["T01"]["loan_id"]
        svc.confirm_return("T01", request_id="R")  # 时钟仍 1100，早还
        barrier = threading.Barrier(10)

        def inspect(i):
            barrier.wait()
            svc.register_inspection(lid, i, request_id=f"INSP-C{i}")

        threads = [threading.Thread(target=inspect, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        records = svc.deposit.inspections[lid]
        self.assertEqual(len(records), 10)
        seqs = [r.seq for r in records]
        self.assertEqual(seqs, sorted(seqs))
        last_damage = records[-1].damage_amount
        # 结算采用串行化顺序下的最后一次有效验收（T01 已归还、未结算）。
        s = svc.settle_loan(lid, request_id="SET-FINAL")["settlement"]
        self.assertEqual(s["damage_amount"], last_damage)

    def test_concurrent_handover_contention_on_shared_balance_one_order(self):
        funder = Funder("F-X", "争用账户", 1000)
        rules = {
            "T04": DepositRule("T04", 700, 35),
            "T06": DepositRule("T06", 700, 40),
            "T10": DepositRule("T10", 700, 70),
            "T13": DepositRule("T13", 700, 30),
        }
        svc = TourService(deposit_config=DepositConfig(funders=(funder,), rules=rules))
        specs = [("CC-1", "T04", "V2"), ("CC-2", "T06", "V3"),
                 ("CC-3", "T10", "V3"), ("CC-4", "T13", "V3")]
        for bid, aid, venue in specs:
            svc.submit_booking({
                "booking_id": bid, "venue": venue, "pickup_at": 1100, "due_at": 1200,
                "booths": [{"booth_id": "A", "acceptable": [aid], "min_grade": 1}],
            })
            svc.authorize_booking(bid, "F-X", 10_000, request_id=f"AUTH-{bid}")
        svc.advance_clock(to=1100)
        barrier = threading.Barrier(4)
        outcomes = []

        def handover(bid):
            barrier.wait()
            try:
                svc.handover(bid, request_id=f"HO-{bid}")
                outcomes.append(("ok", bid))
            except ApiError as exc:
                outcomes.append((exc.code, bid))

        threads = [threading.Thread(target=handover, args=(bid,)) for bid, _, _ in specs]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        oks = [bid for status, bid in outcomes if status == "ok"]
        fails = [bid for status, bid in outcomes if status == "DEPOSIT_FUNDING_INSUFFICIENT"]
        self.assertEqual(len(oks), 1, outcomes)
        self.assertEqual(len(fails), 3, outcomes)
        self.assertEqual(len(svc.loans), 1)
        acct = svc.list_deposit_accounts()["accounts"][0]
        self.assertEqual((acct["occupied_amount"], acct["available_balance"]), (700, 300))
        self.assertEqual(sum(1 for e in svc.events if e.type == "HANDOVER"), 1)
        seqs = [e.seq for e in svc.events]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))
        # 账与实物对应同一个串行处理顺序：唯一成功的预订正是唯一产生凭证的预订。
        loan_booking = next(iter(svc.loans.values())).booking_id
        self.assertEqual(loan_booking, oks[0])

    def test_concurrent_authorizations_last_write_matches_event_order(self):
        svc = TourService(deposit_config=make_config())
        svc.submit_booking({
            "booking_id": "CA-1", "venue": "V1", "pickup_at": 1100, "due_at": 1200,
            "booths": [{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}],
        })
        barrier = threading.Barrier(12)

        def auth(i):
            barrier.wait()
            svc.authorize_booking("CA-1", "F-A", i + 1, request_id=f"CA-RID-{i:02d}")

        threads = [threading.Thread(target=auth, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        last_set = [e for e in svc.events if e.type == "AUTHORIZATION_SET"][-1]
        self.assertEqual(svc.deposit.authorizations[("CA-1", "F-A")].cap,
                         last_set.detail["cap"])
        seqs = [e.seq for e in svc.events]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))


# ----------------------------------------------------------------------
# 真实 HTTP 端到端
# ----------------------------------------------------------------------
class DepositHttpTests(unittest.TestCase):
    def setUp(self):
        self.svc = TourService(deposit_config=make_config())
        self.server = build_tour_server("127.0.0.1", 0, service=self.svc)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _request(self, path, method="GET", body=None):
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_config_accounts_and_404(self):
        status, cfg = self._request("/api/tour/deposit/config")
        self.assertEqual(status, 200)
        self.assertTrue(cfg["enabled"])
        self.assertEqual([f["funder_id"] for f in cfg["funders"]], ["F-A", "F-B", "F-C"])
        status, accounts = self._request("/api/tour/deposit/accounts")
        self.assertEqual(status, 200)
        self.assertEqual([a["funder_id"] for a in accounts["accounts"]], ["F-A", "F-B", "F-C"])
        self.assertEqual(accounts["accounts"][0]["available_balance"], 10_000)
        status, one = self._request("/api/tour/deposit/accounts/F-A")
        self.assertEqual(status, 200)
        self.assertEqual(one["funder_id"], "F-A")
        self.assertEqual(one["authorizations"], [])
        status, body = self._request("/api/tour/deposit/accounts/NOPE")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "FUNDER_NOT_FOUND")

    def test_http_full_deposit_flow_idempotency_and_receipts(self):
        # 受理两展位预订。
        status, body = self._request("/api/tour/bookings", "POST", two_booth_booking("HTTP-D"))
        self.assertEqual(status, 201, body)
        # 授权（带请求号）+ 重放 + 同号改内容冲突。
        auth_body = {"request_id": "HTTP-A1", "booking_id": "HTTP-D", "funder_id": "F-A", "cap": 1200}
        status, a1 = self._request("/api/tour/deposit/authorize", "POST", auth_body)
        self.assertEqual(status, 201, a1)
        status, a1r = self._request("/api/tour/deposit/authorize", "POST", auth_body)
        self.assertEqual(status, 201)
        self.assertEqual(a1r, a1)
        status, conflict = self._request(
            "/api/tour/deposit/authorize", "POST",
            {"request_id": "HTTP-A1", "booking_id": "HTTP-D", "funder_id": "F-A", "cap": 999},
        )
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"], "REQUEST_ID_CONFLICT")
        status, _ = self._request("/api/tour/deposit/authorize", "POST",
                                 {"request_id": "HTTP-A2", "booking_id": "HTTP-D",
                                  "funder_id": "F-B", "cap": 500})
        self.assertEqual(status, 201)
        # 时钟与交接（请求号幂等）。
        status, _ = self._request("/api/tour/clock/advance", "POST", {"to": 1100})
        self.assertEqual(status, 200)
        status, ho = self._request("/api/tour/bookings/HTTP-D/handover", "POST",
                                   {"request_id": "HTTP-HO"})
        self.assertEqual(status, 201, ho)
        self.assertEqual(len(ho["loans"]), 2)
        loan_ids = [l["loan_id"] for l in ho["loans"]]
        status, hor = self._request("/api/tour/bookings/HTTP-D/handover", "POST",
                                    {"request_id": "HTTP-HO"})
        self.assertEqual(status, 201)
        self.assertEqual([l["loan_id"] for l in hor["loans"]], loan_ids)
        # 整套保证金视图按展位顺序。
        status, bd = self._request("/api/tour/deposit/bookings/HTTP-D")
        self.assertEqual(status, 200)
        self.assertEqual([v["booth_id"] for v in bd["vouchers"]], ["A1", "B1"])
        t01 = next(v for v in bd["vouchers"] if v["artifact_id"] == "T01")
        t02 = next(v for v in bd["vouchers"] if v["artifact_id"] == "T02")
        self.assertEqual([a["funder_id"] for a in t01["deposit_terms"]["allocations"]], ["F-A"])
        self.assertEqual([a["funder_id"] for a in t02["deposit_terms"]["allocations"]], ["F-A", "F-B"])
        # 推进到 1203 并逐件归还（归还请求号幂等）。
        self._request("/api/tour/clock/advance", "POST", {"to": 1203})
        for aid, rid in [("T01", "HTTP-RET-T01"), ("T02", "HTTP-RET-T02")]:
            status, rb = self._request("/api/tour/returns", "POST",
                                      {"artifact_id": aid, "request_id": rid})
            self.assertEqual(status, 200, rb)
            status, rbr = self._request("/api/tour/returns", "POST",
                                        {"artifact_id": aid, "request_id": rid})
            self.assertEqual(status, 200)
            self.assertEqual(rbr["loan"]["returned_at"], 1203)
        # 验收：T01 先 100 后 70（最后有效）；T02 无损；重放旧请求号。
        lid1 = t01["loan_id"]
        lid2 = t02["loan_id"]
        status, i1 = self._request(f"/api/tour/deposit/loans/{lid1}/inspections", "POST",
                                   {"request_id": "HTTP-I1", "damage_amount": 100})
        self.assertEqual(status, 201, i1)
        status, i1r = self._request(f"/api/tour/deposit/loans/{lid1}/inspections", "POST",
                                    {"request_id": "HTTP-I1", "damage_amount": 100})
        self.assertEqual(status, 201)
        self.assertEqual(i1r["inspection"]["inspection_id"], i1["inspection"]["inspection_id"])
        status, i2 = self._request(f"/api/tour/deposit/loans/{lid1}/inspections", "POST",
                                   {"request_id": "HTTP-I2", "damage_amount": 70})
        self.assertEqual(status, 201, i2)
        status, _ = self._request(f"/api/tour/deposit/loans/{lid2}/inspections", "POST",
                                   {"request_id": "HTTP-I3", "damage_amount": 0})
        self.assertEqual(status, 201)
        # 结算 T01：应赔 3*10+70=100，实扣 100。
        status, st1 = self._request(f"/api/tour/deposit/loans/{lid1}/settle", "POST",
                                    {"request_id": "HTTP-SET1"})
        self.assertEqual(status, 201, st1)
        receipt = st1["settlement"]
        self.assertEqual((receipt["claimed_amount"], receipt["deducted_amount"],
                          receipt["refunded_amount"]), (100, 100, 900))
        # 同请求号重放 → 原回执；新请求号 → 409。
        status, st1r = self._request(f"/api/tour/deposit/loans/{lid1}/settle", "POST",
                                     {"request_id": "HTTP-SET1"})
        self.assertEqual(status, 201)
        self.assertEqual(st1r["settlement"]["settlement_id"], receipt["settlement_id"])
        status, st1b = self._request(f"/api/tour/deposit/loans/{lid1}/settle", "POST",
                                     {"request_id": "HTTP-SET1-NEW"})
        self.assertEqual(status, 409)
        self.assertEqual(st1b["error"], "LOAN_ALREADY_SETTLED")
        # 逐凭证回执查询与账户视图。
        status, detail = self._request(f"/api/tour/deposit/loans/{lid1}")
        self.assertEqual(status, 200)
        self.assertTrue(detail["settled"])
        self.assertEqual(detail["latest_inspection"]["damage_amount"], 70)
        status, loans = self._request("/api/tour/deposit/loans")
        self.assertEqual(status, 200)
        self.assertEqual(len(loans["loans"]), 2)
        status, accounts = self._request("/api/tour/deposit/accounts")
        fa = next(a for a in accounts["accounts"] if a["funder_id"] == "F-A")
        self.assertEqual(fa["deducted_total"], 100)
        self.assertEqual(fa["occupied_amount"], 200)  # T02 的 F-A 份额 200 尚未结算
        # 坏请求号 / 缺字段 / 负金额。
        status, bad = self._request("/api/tour/deposit/authorize", "POST",
                                    {"request_id": 123, "booking_id": "x", "funder_id": "F-A", "cap": 1})
        self.assertEqual(status, 400)
        self.assertEqual(bad["error"], "BAD_REQUEST_ID")
        status, bad = self._request(f"/api/tour/deposit/loans/{lid2}/inspections", "POST",
                                    {"damage_amount": -1})
        self.assertEqual(status, 400)
        self.assertEqual(bad["error"], "BAD_AMOUNT")

    def test_combined_server_serves_deposit_and_kiln_together(self):
        combined = build_combined_server("127.0.0.1", 0, tour=self.svc)
        base = f"http://127.0.0.1:{combined.server_address[1]}"
        thread = threading.Thread(target=combined.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(base + "/api/kiln", timeout=10) as resp:
                kiln = json.loads(resp.read().decode())
            self.assertEqual(kiln["kiln_id"], "K1")
            with urllib.request.urlopen(base + "/api/tour/deposit/config", timeout=10) as resp:
                dep = json.loads(resp.read().decode())
            self.assertTrue(dep["enabled"])
        finally:
            combined.shutdown()
            combined.server_close()
            thread.join(timeout=5)


class DepositDisabledHttpTests(unittest.TestCase):
    def setUp(self):
        self.server = build_tour_server("127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _post(self, path, body):
        req = urllib.request.Request(
            self.base + path, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def test_deposit_routes_report_disabled_but_tour_works(self):
        with urllib.request.urlopen(self.base + "/api/tour/deposit/config", timeout=10) as resp:
            cfg = json.loads(resp.read().decode())
        self.assertEqual(resp.status, 200)
        self.assertFalse(cfg["enabled"])
        status, body = self._post("/api/tour/deposit/authorize",
                                  {"booking_id": "B", "funder_id": "F-A", "cap": 1})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "DEPOSIT_NOT_ENABLED")
        # 原有巡展用法不受影响。
        status, body = self._post("/api/tour/bookings", {
            "booking_id": "PLAIN-1", "venue": "V1", "pickup_at": 1100, "due_at": 1200,
            "booths": [{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}],
        })
        self.assertEqual(status, 201, body)


if __name__ == "__main__":
    unittest.main()
