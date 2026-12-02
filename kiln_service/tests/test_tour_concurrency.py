"""巡展并发测试：所有变更在同一把锁内串行化，事件序号连续可解释；
重复交接/归还恰好一次生效；并发订正序号连续、追查不重复。"""

import threading
import unittest

from kiln_svc.service import ApiError
from kiln_svc.tour_service import TourService


def booking(bid, aid, venue, pickup=1100, due=1200, min_grade=1):
    return {
        "booking_id": bid,
        "venue": venue,
        "pickup_at": pickup,
        "due_at": due,
        "booths": [{"booth_id": "A", "acceptable": [aid], "min_grade": min_grade}],
    }


class TourConcurrencyTests(unittest.TestCase):
    def test_concurrent_duplicate_handover_exactly_one_voucher_set(self):
        svc = TourService()
        svc.submit_booking(booking("DH-1", "T10", "V3", min_grade=1))
        svc.advance_clock(to=1100)
        barrier = threading.Barrier(16)
        successes, errors = [], []

        def handover():
            barrier.wait()
            try:
                successes.append(svc.handover("DH-1"))
            except ApiError as exc:
                errors.append(exc.code)

        threads = [threading.Thread(target=handover) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(successes), 1)
        self.assertEqual(errors.count("ALREADY_HANDED_OVER"), 15)
        self.assertEqual(len(svc.loans), 1)  # 单展位 → 一张凭证
        self.assertEqual(sum(1 for e in svc.events if e.type == "HANDOVER"), 1)
        self.assertEqual(svc.get_booking("DH-1")["status"], "handed_over")

    def test_concurrent_distinct_bookings_all_accepted_and_consistent(self):
        svc = TourService()
        # 选取初始等级已达自身外借门槛的 12 件器物，每件对应一个独立预订。
        aids = ["T01", "T02", "T03", "T04", "T05", "T06",
                "T07", "T08", "T10", "T12", "T13", "T14"]
        barrier = threading.Barrier(len(aids))
        results, errors = [], []

        def submit(i, aid):
            venue = svc.world.artifacts[aid].initial_venue
            barrier.wait()
            try:
                results.append(svc.submit_booking(booking(f"CB-{i:02d}", aid, venue,
                                                       pickup=2000, due=2100, min_grade=1)))
            except ApiError as exc:
                errors.append((f"CB-{i:02d}", exc.code, exc.detail))

        threads = [threading.Thread(target=submit, args=(i, aid)) for i, aid in enumerate(aids)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(results), len(aids))
        self.assertEqual(svc.plan.objective_sets, len(aids))
        amap = svc.plan.assignment_map()
        for i, aid in enumerate(aids):
            self.assertEqual(amap[(f"CB-{i:02d}", "A")], aid)
        seqs = [e.seq for e in svc.events]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))

    def test_concurrent_corrections_serialized_and_traces_unique(self):
        svc = TourService()
        svc.submit_booking(booking("CC-1", "T01", "V1", min_grade=2))
        svc.advance_clock(to=1100)
        svc.handover("CC-1")
        loan_id = next(iter(svc.loans.values())).loan_id

        specs = [
            ("set", 1, "降级1"),
            ("set", 2, "设为2"),
            ("delta", -1, "再减1"),
            ("set", 3, "恢复"),
            ("set", 2, "失准2"),
            ("set", 3, "恢复2"),
            ("nullify", None, "失效"),
            ("set", 3, "复校"),
        ]
        barrier = threading.Barrier(len(specs))
        outcomes, errors = [], []

        def correct(spec):
            kind, value, reason = spec
            barrier.wait()
            try:
                outcomes.append(svc.apply_grade_correction("T01", kind, value, reason))
            except ApiError as exc:
                errors.append(exc.code)

        threads = [threading.Thread(target=correct, args=(s,)) for s in specs]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual(sorted(o["correction"]["seq"] for o in outcomes), list(range(1, 9)))
        # 按实际串行化后的订正序号独立重放等级演进（并发下序号顺序即处理顺序）。
        level = 3
        for c in sorted(svc.corrections, key=lambda c: c.seq):
            if c.kind == "nullify":
                level = "unknown"
            elif level == "unknown":
                if c.kind == "set":
                    level = c.value
            elif c.kind == "delta":
                level += c.value
            else:
                level = c.value
        self.assertEqual(svc._effective_level("T01"), level)
        # 同一凭证同一订正至多一条追查
        pairs = [(t.loan_id, t.correction_seq) for t in svc.traces]
        self.assertEqual(len(pairs), len(set(pairs)))
        self.assertTrue(all(lid == loan_id for lid, _ in pairs))
        # 事件序号连续
        seqs = [e.seq for e in svc.events]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))

    def test_concurrent_duplicate_returns_exactly_once(self):
        svc = TourService()
        svc.submit_booking(booking("CR-1", "T10", "V3", min_grade=1))
        svc.advance_clock(to=1100)
        svc.handover("CR-1")
        barrier = threading.Barrier(10)
        successes, errors = [], []

        def ret():
            barrier.wait()
            try:
                successes.append(svc.confirm_return("T10"))
            except ApiError as exc:
                errors.append(exc.code)

        threads = [threading.Thread(target=ret) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(successes), 1)
        self.assertEqual(errors.count("ALREADY_RETURNED"), 9)
        loan = next(iter(svc.loans.values()))
        self.assertIsNotNone(loan.returned_at)
        self.assertEqual(svc.artifact_view("T10")["inventory_status"], "in_stock")
        with self.assertRaises(ApiError) as cm:
            svc.confirm_return("T10")
        self.assertEqual(cm.exception.code, "ALREADY_RETURNED")

    def test_mixed_concurrent_operations_keep_single_explainable_order(self):
        svc = TourService()
        safe = [("T04", "V2"), ("T05", "V2"), ("T06", "V3"),
                ("T07", "V3"), ("T10", "V3"), ("T12", "V2")]
        barrier = threading.Barrier(14)
        errors = []

        def submitter(i, aid, venue):
            barrier.wait()
            try:
                svc.submit_booking(booking(f"MX-{i:02d}", aid, venue, pickup=2000, due=2100))
            except ApiError as exc:
                errors.append(exc.code)

        def corrector(aid, value):
            barrier.wait()
            try:
                svc.apply_grade_correction(aid, "set", value, "并发订正")
            except ApiError as exc:
                errors.append(exc.code)

        def reader():
            barrier.wait()
            for _ in range(20):
                svc.overview()
                svc.list_bookings()
                svc.plan_view()
                svc.list_events()

        threads = []
        for i, (aid, venue) in enumerate(safe):
            threads.append(threading.Thread(target=submitter, args=(i, aid, venue)))
        for aid, value in [("T01", 2), ("T02", 1), ("T03", 2), ("T14", 1), ("T08", 3), ("T13", 2)]:
            threads.append(threading.Thread(target=corrector, args=(aid, value)))
        threads.append(threading.Thread(target=reader))
        threads.append(threading.Thread(target=reader))
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        seqs = [e.seq for e in svc.events]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))
        # 前两项目标（配齐套数、受理优先级）与上一次方案无关，重解必须一致。
        fresh = svc._solve(svc._pending_bookings(), {})
        self.assertEqual(fresh.objective_sets, svc.plan.objective_sets)
        self.assertEqual(fresh.priority_key, svc.plan.priority_key)
        # 独立按取件时刻重放最终方案的器物接续链，并复核两级等级门槛。
        chains = {
            aid: st
            for aid in svc.world.artifacts
            if (st := svc._fixed_state(aid)) is not None
        }
        for a in sorted(svc.plan.assignments,
                        key=lambda x: (x.pickup_at, x.booking_id, x.booth_id)):
            level = svc._effective_level(a.artifact_id)
            self.assertIsInstance(level, int)
            booth = next(
                b for b in svc.bookings[a.booking_id].booths if b.booth_id == a.booth_id
            )
            self.assertGreaterEqual(level, booth.min_grade)
            self.assertGreaterEqual(level, svc.world.artifacts[a.artifact_id].loan_min_level)
            st = chains.get(a.artifact_id)
            self.assertIsNotNone(st, f"{a.artifact_id} 供给链断开却出现在最终方案中")
            free_at, loc = st
            arrival = free_at + svc.world.travel_minutes(loc, a.venue)
            self.assertLessEqual(arrival, a.pickup_at, f"{a.booking_id}/{a.booth_id} 调拨不可行")
            chains[a.artifact_id] = (a.due_at, a.venue)


if __name__ == "__main__":
    unittest.main()
