"""巡展预订应用服务流程测试：受理闸门、重排触发、时钟、原子交接、
凭证追查、逐件归还、逾期断供与处理顺序。"""

import unittest

from kiln_svc.service import ApiError
from kiln_svc.tour_service import TourService


def payload(
    bid="BK-1",
    venue="V1",
    pickup=1100,
    due=1200,
    booths=None,
):
    if booths is None:
        booths = [{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}]
    return {
        "booking_id": bid,
        "venue": venue,
        "pickup_at": pickup,
        "due_at": due,
        "booths": booths,
    }


def code(exc):
    return getattr(exc, "code", None)


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.svc = TourService()

    def test_pickup_must_not_be_before_now(self):
        with self.assertRaises(ApiError) as cm:
            self.svc.submit_booking(payload(pickup=999))
        self.assertEqual(cm.exception.status, 400)
        self.assertEqual(code(cm.exception), "PICKUP_BEFORE_NOW")

    def test_due_must_be_later_than_pickup(self):
        with self.assertRaises(ApiError) as cm:
            self.svc.submit_booking(payload(pickup=1100, due=1100))
        self.assertEqual(code(cm.exception), "BAD_TIME_RANGE")
        with self.assertRaises(ApiError) as cm:
            self.svc.submit_booking(payload(bid="BK-2", pickup=1200, due=1100))
        self.assertEqual(code(cm.exception), "BAD_TIME_RANGE")

    def test_bad_venue_and_unknown_artifact_and_dup_booth(self):
        with self.assertRaises(ApiError) as cm:
            self.svc.submit_booking(payload(venue="V9"))
        self.assertEqual(code(cm.exception), "BAD_VENUE")
        with self.assertRaises(ApiError) as cm:
            self.svc.submit_booking(
                payload(booths=[{"booth_id": "A", "acceptable": ["T99"], "min_grade": 1}])
            )
        self.assertEqual(code(cm.exception), "UNKNOWN_ARTIFACT")
        with self.assertRaises(ApiError) as cm:
            self.svc.submit_booking(
                payload(
                    booths=[
                        {"booth_id": "A", "acceptable": ["T01"], "min_grade": 1},
                        {"booth_id": "A", "acceptable": ["T02"], "min_grade": 1},
                    ]
                )
            )
        self.assertEqual(code(cm.exception), "DUP_BOOTH")

    def test_duplicate_booking_id(self):
        self.svc.submit_booking(payload())
        with self.assertRaises(ApiError) as cm:
            self.svc.submit_booking(payload())
        self.assertEqual(code(cm.exception), "BOOKING_EXISTS")

    def test_clock_only_forward(self):
        self.svc.advance_clock(to=1050)
        with self.assertRaises(ApiError) as cm:
            self.svc.advance_clock(to=1049)
        self.assertEqual(code(cm.exception), "CLOCK_ONLY_FORWARD")
        with self.assertRaises(ApiError) as cm:
            self.svc.advance_clock(by=-5)
        self.assertEqual(code(cm.exception), "BAD_CLOCK")


class AcceptanceGateTests(unittest.TestCase):
    def setUp(self):
        self.svc = TourService()

    def test_happy_acceptance_and_canonical_assignment(self):
        r = self.svc.submit_booking(
            payload(
                booths=[
                    {"booth_id": "A", "acceptable": ["T01", "T14"], "min_grade": 2},
                    {"booth_id": "B", "acceptable": ["T02"], "min_grade": 2},
                ]
            )
        )
        self.assertEqual(r["booking"]["status"], "pending")
        self.assertTrue(r["booking"]["complete"])
        self.assertEqual(r["booking"]["assignment"], {"A": "T01", "B": "T02"})
        self.assertEqual(r["plan"]["objective_sets"], 1)

    def test_new_booking_blocked_when_it_breaks_current_complete(self):
        self.svc.submit_booking(payload("BK-1", booths=[{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}]))
        with self.assertRaises(ApiError) as cm:
            self.svc.submit_booking(
                payload("BK-2", booths=[{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}])
            )
        self.assertEqual(code(cm.exception), "BOOKING_NOT_FEASIBLE")
        extra = cm.exception.extra
        self.assertEqual(extra["would_complete"], ["BK-1"])
        self.assertEqual(extra["previously_complete"], ["BK-1"])
        # 被拒单留痕但不改变既有方案
        view = self.svc.get_booking("BK-2")
        self.assertEqual(view["status"], "rejected")
        self.assertEqual(self.svc.get_booking("BK-1")["assignment"], {"A": "T01"})

    def test_gate_allows_joint_swap(self):
        # BK-1 原按规范键用 T01；BK-2 只认 T01；联合求解时 BK-1 可换 T14。
        self.svc.submit_booking(
            payload("BK-1", booths=[{"booth_id": "A", "acceptable": ["T01", "T14"], "min_grade": 2}])
        )
        r = self.svc.submit_booking(
            payload("BK-2", booths=[{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}])
        )
        self.assertTrue(r["booking"]["complete"])
        self.assertEqual(r["booking"]["assignment"], {"A": "T01"})
        self.assertEqual(self.svc.get_booking("BK-1")["assignment"], {"A": "T14"})

    def test_rejection_carries_shortage_diagnostics(self):
        # T08 初始 V1、可调拨 1020，到 V2 调拨 30 → 到达 1050；取件 1040 窗口不足。
        with self.assertRaises(ApiError) as cm:
            self.svc.submit_booking(
                payload(
                    "BK-TIGHT", venue="V2", pickup=1040, due=1100,
                    booths=[{"booth_id": "A", "acceptable": ["T08"], "min_grade": 1}],
                )
            )
        self.assertEqual(code(cm.exception), "BOOKING_NOT_FEASIBLE")
        shortages = cm.exception.extra["shortages"]
        self.assertEqual(len(shortages), 1)
        reasons = shortages[0]["candidate_checks"][0]["reasons"]
        self.assertIn("TRANSFER_TIME_INSUFFICIENT", reasons)
        view = self.svc.get_booking("BK-TIGHT")
        self.assertEqual(view["status"], "rejected")
        self.assertEqual(view["shortages"][0]["code"], "NO_FEASIBLE_ARTIFACT")

    def test_cancel_removes_booking_and_replans(self):
        self.svc.submit_booking(payload("BK-1"))
        self.svc.submit_booking(
            payload("BK-2", pickup=1200, due=1300,
                    booths=[{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}])
        )
        r = self.svc.cancel_booking("BK-2")
        self.assertEqual(r["booking"]["status"], "cancelled")
        self.assertNotIn("BK-2", r["plan"]["complete_booking_ids"])
        with self.assertRaises(ApiError) as cm:
            self.svc.cancel_booking("BK-2")
        self.assertEqual(code(cm.exception), "ALREADY_CANCELLED")
        with self.assertRaises(ApiError) as cm:
            self.svc.cancel_booking("MISSING")
        self.assertEqual(cm.exception.status, 404)


class ClockExpiryTests(unittest.TestCase):
    def setUp(self):
        self.svc = TourService()

    def test_booking_expires_only_after_pickup_passes(self):
        self.svc.submit_booking(payload("BK-DUE", pickup=1100, due=1200))
        self.svc.submit_booking(
            payload(
                "BK-EARLY",
                pickup=1050,
                due=1120,
                booths=[{"booth_id": "A", "acceptable": ["T02"], "min_grade": 2}],
            )
        )
        # 恰在取件时刻：仍有效、可交接
        r = self.svc.advance_clock(to=1050)
        self.assertEqual(r["expired_bookings"], [])
        self.assertTrue(self.svc.get_booking("BK-EARLY")["complete"])
        # 越过取件时刻：失效
        r = self.svc.advance_clock(to=1051)
        self.assertEqual(r["expired_bookings"], ["BK-EARLY"])
        self.assertEqual(self.svc.get_booking("BK-EARLY")["status"], "expired")
        with self.assertRaises(ApiError) as cm:
            self.svc.handover("BK-EARLY")
        self.assertEqual(code(cm.exception), "BOOKING_EXPIRED")
        # BK-DUE 取件 1100 仍未到
        self.assertEqual(self.svc.get_booking("BK-DUE")["status"], "pending")
        with self.assertRaises(ApiError) as cm:
            self.svc.handover("BK-DUE")
        self.assertEqual(code(cm.exception), "PICKUP_NOT_REACHED")


class HandoverAndReturnTests(unittest.TestCase):
    def setUp(self):
        self.svc = TourService()

    def _submit_two_booth(self, bid="BK-H"):
        return self.svc.submit_booking(
            payload(
                bid,
                booths=[
                    {"booth_id": "A", "acceptable": ["T01"], "min_grade": 2},
                    {"booth_id": "B", "acceptable": ["T02"], "min_grade": 2},
                ],
            )
        )

    def test_handover_at_pickup_creates_vouchers_once(self):
        self._submit_two_booth()
        self.svc.advance_clock(to=1100)
        r = self.svc.handover("BK-H")
        self.assertEqual(len(r["loans"]), 2)
        by_artifact = {l["artifact_id"]: l for l in r["loans"]}
        self.assertEqual(by_artifact["T01"]["frozen_level"], 3)
        self.assertEqual(by_artifact["T02"]["frozen_level"], 2)
        self.assertTrue(all(l["kind"] == "tour_exhibition" for l in r["loans"]))
        self.assertEqual(self.svc.get_booking("BK-H")["status"], "handed_over")
        self.assertEqual(self.svc.artifact_view("T01")["inventory_status"], "on_loan")
        # 重复交接：409 且不再开凭证
        with self.assertRaises(ApiError) as cm:
            self.svc.handover("BK-H")
        self.assertEqual(code(cm.exception), "ALREADY_HANDED_OVER")
        self.assertEqual(len(self.svc.loans), 2)

    def test_handover_requires_full_arrangement(self):
        self.svc.submit_booking(payload("BK-Y", booths=[{"booth_id": "A", "acceptable": ["T01", "T14"], "min_grade": 2}]))
        self.svc.apply_grade_correction("T01", "set", 1, "降级")
        # T01 不可用后方案应改派 T14，仍配齐；再把 T14 也降级
        self.svc.apply_grade_correction("T14", "set", 1, "降级2")
        self.svc.advance_clock(to=1100)
        view = self.svc.get_booking("BK-Y")
        self.assertFalse(view["complete"])
        with self.assertRaises(ApiError) as cm:
            self.svc.handover("BK-Y")
        self.assertEqual(code(cm.exception), "NOT_FULLY_ARRANGED")
        self.assertEqual(len(self.svc.loans), 0)

    def test_same_time_return_then_handover_ordering_and_atomic_failure(self):
        # HA：1100-1200 V1 用 T01，1100 交接。
        self.svc.submit_booking(payload("HA", pickup=1100, due=1200,
                                        booths=[{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}]))
        self.svc.advance_clock(to=1100)
        self.svc.handover("HA")
        # HB：1200 同馆取件，预排按 HA 应还 1200 接续（同一时刻还/取允许）。
        self.svc.submit_booking(payload("HB", pickup=1200, due=1300,
                                        booths=[{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}]))
        self.svc.advance_clock(to=1200)
        # 尚未确认归还 → 交接原子失败，整套不动、无新凭证。
        with self.assertRaises(ApiError) as cm:
            self.svc.handover("HB")
        self.assertEqual(code(cm.exception), "HANDOVER_NOT_FEASIBLE")
        self.assertEqual(cm.exception.extra["failures"][0]["code"], "ARTIFACT_STILL_ON_LOAN")
        self.assertEqual(len(self.svc.loans), 1)
        self.assertEqual(self.svc.get_booking("HB")["status"], "pending")
        # 同一时刻先逐件确认归还 → 再交接成功；事件顺序可解释。
        ret = self.svc.confirm_return("T01")
        self.assertEqual(ret["loan"]["returned_at"], 1200)
        r = self.svc.handover("HB")
        self.assertEqual(len(r["loans"]), 1)
        self.assertEqual(len(self.svc.loans), 2)
        types = [(e.seq, e.type) for e in self.svc.events]
        ret_seq = next(seq for seq, t in types if t == "RETURN_CONFIRMED")
        handovers = [seq for seq, t in types if t == "HANDOVER"]
        self.assertLess(ret_seq, handovers[-1])
        # 重复归还：当前 T01 挂在 HB 凭证上，先还 HB 的件，再还一次即 409。
        self.svc.confirm_return("T01")
        with self.assertRaises(ApiError) as cm:
            self.svc.confirm_return("T01")
        self.assertEqual(code(cm.exception), "ALREADY_RETURNED")

    def test_overdue_loan_severs_chain_then_return_restores(self):
        self.svc.submit_booking(payload("HA", pickup=1100, due=1200,
                                        booths=[{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}]))
        self.svc.submit_booking(payload("HC", pickup=1230, due=1350,
                                        booths=[{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}]))
        self.svc.advance_clock(to=1100)
        self.svc.handover("HA")
        # 到 1201 仍未还：HA 借件到期未还 → T01 供给断开，HC 变缺件。
        self.svc.advance_clock(to=1201)
        view = self.svc.get_booking("HC")
        self.assertFalse(view["complete"])
        reasons = view["shortages"][0]["candidate_checks"][0]["reasons"]
        self.assertIn("SUPPLY_SEVERED_OVERDUE", reasons)
        # 实际归还后按归还馆/时刻重建供给，HC 重新配齐。
        self.svc.confirm_return("T01")
        view = self.svc.get_booking("HC")
        self.assertTrue(view["complete"])
        self.assertEqual(view["assignment"], {"A": "T01"})
        # 推进到取件时刻并交接成功。
        self.svc.advance_clock(to=1230)
        r = self.svc.handover("HC")
        self.assertEqual(len(r["loans"]), 1)
        self.assertEqual(len(self.svc.loans), 2)

    def test_return_venue_mismatch_rejected(self):
        self.svc.submit_booking(payload("HA", pickup=1100, due=1200,
                                        booths=[{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}]))
        self.svc.advance_clock(to=1100)
        self.svc.handover("HA")
        with self.assertRaises(ApiError) as cm:
            self.svc.confirm_return("T01", venue="V2")
        self.assertEqual(code(cm.exception), "RETURN_VENUE_MISMATCH")


class CorrectionTraceTests(unittest.TestCase):
    def setUp(self):
        self.svc = TourService()
        self.svc.submit_booking(
            payload(
                "BK-TR",
                booths=[
                    {"booth_id": "A", "acceptable": ["T01"], "min_grade": 2},
                    {"booth_id": "B", "acceptable": ["T02"], "min_grade": 2},
                ],
            )
        )
        self.svc.advance_clock(to=1100)
        self.svc.handover("BK-TR")
        self.loan_t01 = next(l for l in self.svc.loans.values() if l.artifact_id == "T01")

    def test_corrections_replan_and_traces_against_frozen_level(self):
        r1 = self.svc.apply_grade_correction("T01", "set", 1, "1号降级")
        self.assertEqual(r1["correction"]["seq"], 1)
        self.assertEqual(len(r1["traces_created"]), 1)
        t = r1["traces_created"][0]
        self.assertEqual((t["loan_id"], t["correction_seq"]), (self.loan_t01.loan_id, 1))
        self.assertEqual(t["frozen_level"], 3)
        self.assertEqual(t["new_level"], 1)

        r2 = self.svc.apply_grade_correction("T01", "set", 2, "2号仍低")
        self.assertEqual(len(r2["traces_created"]), 1)  # 2 < 冻结 3，再开单
        r3 = self.svc.apply_grade_correction("T01", "set", 3, "恢复")
        self.assertEqual(r3["traces_created"], [])      # 回到冻结等级，不开单
        r4 = self.svc.apply_grade_correction("T01", "nullify", None, "失效")
        self.assertEqual(len(r4["traces_created"]), 1)  # 未知也开单

        traces = self.svc.list_traces(self.loan_t01.loan_id)["traces"]
        self.assertEqual([t["correction_seq"] for t in traces], [1, 2, 4])
        pairs = [(t.loan_id, t.correction_seq) for t in self.svc.traces]
        self.assertEqual(len(pairs), len(set(pairs)))
        # 恢复不删既有追查
        self.svc.apply_grade_correction("T01", "set", 3, "再次恢复")
        self.assertEqual(len(self.svc.list_traces(self.loan_t01.loan_id)["traces"]), 3)

    def test_correction_on_second_voucher_also_traces_original(self):
        # 第一张凭证归还后，T01 经新预订再次交接产生第二张凭证。
        self.svc.confirm_return("T01")
        self.svc.apply_grade_correction("T01", "set", 3, "复校回3")  # seq1（本测试独立世界）
        self.svc.submit_booking(
            payload("BK-TR2", pickup=1200, due=1300,
                    booths=[{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}])
        )
        self.svc.advance_clock(to=1200)
        h = self.svc.handover("BK-TR2")
        loan2 = h["loans"][0]
        self.assertEqual(loan2["frozen_level"], 3)
        # 降级订正同时触发两张历史凭证的追查（比较基准各自冻结等级）。
        r = self.svc.apply_grade_correction("T01", "set", 2, "再次失准")
        seqs = sorted((t["loan_id"], t["correction_seq"]) for t in r["traces_created"])
        self.assertIn((self.loan_t01.loan_id, r["correction"]["seq"]), seqs)
        self.assertIn((loan2["loan_id"], r["correction"]["seq"]), seqs)

    def test_correction_replans_assignment_to_alternative_artifact(self):
        svc = TourService()
        svc.submit_booking(
            payload("BK-G", booths=[{"booth_id": "A", "acceptable": ["T01", "T14"], "min_grade": 2}])
        )
        self.assertEqual(svc.get_booking("BK-G")["assignment"], {"A": "T01"})
        svc.apply_grade_correction("T01", "set", 1, "T01 降级")
        self.assertEqual(svc.get_booking("BK-G")["assignment"], {"A": "T14"})
        self.assertTrue(svc.get_booking("BK-G")["complete"])

    def test_bad_correction_args(self):
        with self.assertRaises(ApiError) as cm:
            self.svc.apply_grade_correction("T01", "frobnicate", 1, "x")
        self.assertEqual(code(cm.exception), "BAD_CORRECTION_KIND")
        with self.assertRaises(ApiError) as cm:
            self.svc.apply_grade_correction("T01", "delta", "x", "x")
        self.assertEqual(code(cm.exception), "BAD_CORRECTION_VALUE")
        with self.assertRaises(ApiError) as cm:
            self.svc.apply_grade_correction("T99", "set", 2, "x")
        self.assertEqual(cm.exception.status, 404)


class QueryAndEventOrderTests(unittest.TestCase):
    def setUp(self):
        self.svc = TourService()

    def test_event_sequence_is_contiguous_and_query_404s(self):
        svc = self.svc
        svc.submit_booking(payload("BK-1"))
        svc.advance_clock(to=1100)
        svc.handover("BK-1")
        svc.confirm_return("T01")
        events = svc.list_events()["events"]
        self.assertEqual([e["seq"] for e in events], list(range(1, len(events) + 1)))
        self.assertEqual(svc.list_events()["event_seq"], len(events))
        with self.assertRaises(ApiError) as cm:
            svc.get_booking("NOPE")
        self.assertEqual(cm.exception.status, 404)
        with self.assertRaises(ApiError) as cm:
            svc.list_traces("LOAN-NOPE")
        self.assertEqual(cm.exception.status, 404)

    def test_overview_shape(self):
        ov = self.svc.overview()
        self.assertEqual(ov["world_id"], "TOUR-T1")
        self.assertEqual(len(ov["venues"]), 3)
        self.assertEqual(ov["transfer_minutes"]["V1->V2"], 30)
        t08 = next(a for a in ov["artifacts"] if a["artifact_id"] == "T08")
        self.assertEqual(t08["initial_venue"], "V1")
        self.assertEqual(t08["transfer_ready_at"], 1020)


if __name__ == "__main__":
    unittest.main()
