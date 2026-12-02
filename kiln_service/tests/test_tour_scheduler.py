"""巡展排程器单元测试：目标字典序、时间/调拨约束、朴素枚举最优性校验。"""

import unittest

from kiln_svc.tour_data import build_tour_world
from kiln_svc.tour_models import Booking, BoothSpec
from kiln_svc.tour_scheduler import TourScheduler, brute_force_solve


def make_booking(
    bid: str,
    seq: int,
    venue: str = "V1",
    pickup: int = 1100,
    due: int = 1200,
    booths=None,
    status: str = "pending",
) -> Booking:
    if booths is None:
        booths = [BoothSpec("A", ("T01",), 1)]
    if isinstance(booths, list) and booths and isinstance(booths[0], tuple):
        booths = [BoothSpec(bid_booth, tuple(acc), min_grade) for bid_booth, acc, min_grade in booths]
    return Booking(
        booking_id=bid, venue=venue, pickup_at=pickup, due_at=due,
        booths=booths, accepted_seq=seq, status=status,
    )


def grades(world, overrides=None):
    overrides = overrides or {}
    return lambda aid: overrides.get(aid, world.artifacts[aid].base_level)


def fixed_all_initial(world):
    return {aid: (a.ready_at, a.initial_venue) for aid, a in world.artifacts.items()}


class SchedulerObjectiveTests(unittest.TestCase):
    def setUp(self):
        self.world = build_tour_world()
        self.sched = TourScheduler(self.world)

    def solve(self, bookings, previous=None, grade_overrides=None, fixed=None):
        return self.sched.solve(
            now=self.world.now,
            bookings=bookings,
            grade_of=grades(self.world, grade_overrides),
            fixed_state=fixed or fixed_all_initial(self.world),
            previous=previous or {},
        )

    def test_canonical_tiebreak_picks_smallest_artifact(self):
        b = make_booking("B1", 1, booths=[("A", ["T01", "T14"], 1)])
        plan = self.solve([b])
        self.assertEqual(plan.objective_sets, 1)
        self.assertEqual(plan.assignments[0].artifact_id, "T01")  # ID 最小

    def test_retention_overrides_canonical_order(self):
        b = make_booking("B1", 1, booths=[("A", ["T01", "T14"], 1)])
        plan = self.solve([b], previous={("B1", "A"): "T14"})
        self.assertEqual(plan.assignments[0].artifact_id, "T14")
        self.assertEqual(plan.retention, 1)

    def test_earlier_accepted_wins_contested_artifact(self):
        # 同一时刻同馆只有一件 T01 可用于两个预订：最多配齐 1 套，保早受理。
        b1 = make_booking("BK-EARLY", 1, pickup=1100, due=1200,
                          booths=[("A", ["T01"], 2)])
        b2 = make_booking("BK-LATE", 2, pickup=1100, due=1200,
                          booths=[("A", ["T01"], 2)])
        plan = self.solve([b2, b1])  # 故意乱序传入
        self.assertEqual(plan.complete_ids, ("BK-EARLY",))
        self.assertEqual(plan.priority_key, (0, 1))

    def test_max_sets_takes_precedence_over_priority(self):
        # B1/B2 争用 T01（同时刻），B3 独立用 T02；最大套数 2 = {B3, B1 或 B2}。
        b1 = make_booking("B1", 1, booths=[("A", ["T01"], 2)])
        b2 = make_booking("B2", 2, booths=[("A", ["T01"], 2)])
        b3 = make_booking("B3", 3, venue="V1", pickup=1100, due=1200,
                          booths=[("A", ["T02"], 2)])
        plan = self.solve([b3, b2, b1])
        self.assertEqual(plan.objective_sets, 2)
        self.assertEqual(plan.complete_ids, ("B1", "B3"))

    def test_deterministic_repeated_solves(self):
        bookings = [
            make_booking("B1", 1, venue="V1", pickup=1100, due=1200,
                         booths=[("A", ["T01", "T14"], 2), ("B", ["T02"], 2)]),
            make_booking("B2", 2, venue="V2", pickup=1150, due=1260,
                         booths=[("A", ["T04", "T05"], 2), ("B", ["T13"], 1)]),
            make_booking("B3", 3, venue="V3", pickup=1200, due=1300,
                         booths=[("A", ["T07", "T10"], 2), ("B", ["T06"], 2)]),
        ]
        keys = set()
        for _ in range(5):
            p = self.solve(bookings)
            keys.add((p.objective_sets, p.priority_key, p.retention, p.tie_key))
        self.assertEqual(len(keys), 1)


class LogisticsTests(unittest.TestCase):
    def setUp(self):
        self.world = build_tour_world()
        self.sched = TourScheduler(self.world)

    def test_same_venue_return_and_pickup_at_same_instant_allowed(self):
        b1 = make_booking("B1", 1, venue="V1", pickup=1100, due=1200,
                          booths=[("A", ["T01"], 2)])
        b2 = make_booking("B2", 2, venue="V1", pickup=1200, due=1300,
                          booths=[("A", ["T01"], 2)])
        plan = self.sched.solve(
            now=1000, bookings=[b1, b2], grade_of=grades(self.world),
            fixed_state=fixed_all_initial(self.world), previous={},
        )
        self.assertEqual(plan.objective_sets, 2)
        b2_rec = next(a for a in plan.assignments if a.booking_id == "B2")
        self.assertEqual(b2_rec.artifact_id, "T01")
        self.assertEqual(b2_rec.source_free_at, 1200)
        self.assertEqual(b2_rec.arrival_at, 1200)
        self.assertTrue(b2_rec.logistics_ok)

    def test_cross_venue_transfer_window_boundary(self):
        # T08 初始 V1、可调拨 1020；到 V2 调拨 30 → 到达 1050。
        ok = make_booking("B-OK", 1, venue="V2", pickup=1050, due=1120,
                         booths=[("A", ["T08"], 1)])
        tight = make_booking("B-TIGHT", 2, venue="V2", pickup=1049, due=1120,
                             booths=[("A", ["T08"], 1)])
        plan_ok = self.sched.solve(
            now=1000, bookings=[ok], grade_of=grades(self.world),
            fixed_state=fixed_all_initial(self.world), previous={})
        self.assertEqual(plan_ok.complete_ids, ("B-OK",))
        rec = plan_ok.assignments[0]
        self.assertEqual(rec.arrival_at, 1050)
        self.assertEqual(rec.transfer_minutes, 30)

        plan_tight = self.sched.solve(
            now=1000, bookings=[tight], grade_of=grades(self.world),
            fixed_state=fixed_all_initial(self.world), previous={})
        self.assertEqual(plan_tight.complete_ids, ())  # 调拨时间不足，无法配齐

    def test_active_loan_chains_from_due(self):
        # T01 有未归还借件：应还 1200、借馆 V1；新预订 V1 取件 1200 可接续。
        fixed = fixed_all_initial(self.world)
        fixed["T01"] = (1200, "V1")
        b = make_booking("B-NEW", 1, venue="V1", pickup=1200, due=1300,
                         booths=[("A", ["T01"], 2)])
        plan = self.sched.solve(
            now=1100, bookings=[b], grade_of=grades(self.world),
            fixed_state=fixed, previous={})
        self.assertEqual(plan.complete_ids, ("B-NEW",))
        self.assertEqual(plan.assignments[0].source_free_at, 1200)

    def test_overdue_loan_severs_supply(self):
        fixed = fixed_all_initial(self.world)
        fixed["T01"] = None  # 到期未还
        b = make_booking("B-NEW", 1, venue="V1", pickup=1300, due=1400,
                         booths=[("A", ["T01"], 2)])
        plan = self.sched.solve(
            now=1201, bookings=[b], grade_of=grades(self.world),
            fixed_state=fixed, previous={})
        self.assertEqual(plan.complete_ids, ())

    def test_grade_thresholds_both_levels(self):
        # T09 实测 1 < 自身外借门槛 2；展位 min_grade=1 也救不了。
        b = make_booking("B-G", 1, venue="V2", pickup=1100, due=1200,
                         booths=[("A", ["T09"], 1)])
        plan = self.sched.solve(
            now=1000, bookings=[b], grade_of=grades(self.world),
            fixed_state=fixed_all_initial(self.world), previous={})
        self.assertEqual(plan.complete_ids, ())
        # 订正把 T09 提到 2 后可配
        plan2 = self.sched.solve(
            now=1000, bookings=[b], grade_of=grades(self.world, {"T09": 2}),
            fixed_state=fixed_all_initial(self.world), previous={})
        self.assertEqual(plan2.complete_ids, ("B-G",))

    def test_chain_across_three_bookings_with_transfer(self):
        # T01: V1 B1 [1100,1200] -> V2 B2 pickup 1230（1200+30），应还 1280
        #      -> V3 B3 pickup 1325（1280+45），三段都在边界上恰好可行。
        b1 = make_booking("B1", 1, venue="V1", pickup=1100, due=1200,
                          booths=[("A", ["T01"], 2)])
        b2 = make_booking("B2", 2, venue="V2", pickup=1230, due=1280,
                          booths=[("A", ["T01"], 2)])
        b3 = make_booking("B3", 3, venue="V3", pickup=1325, due=1400,
                          booths=[("A", ["T01"], 2)])
        plan = self.sched.solve(
            now=1000, bookings=[b3, b2, b1], grade_of=grades(self.world),
            fixed_state=fixed_all_initial(self.world), previous={})
        self.assertEqual(plan.objective_sets, 3)
        by_b = {a.booking_id: a for a in plan.assignments}
        self.assertEqual(by_b["B2"].arrival_at, 1230)
        self.assertEqual(by_b["B3"].arrival_at, 1325)  # 1280 + 45
        self.assertTrue(all(a.logistics_ok for a in plan.assignments))

        # 把 B3 取件提前 1 个时刻 → 调拨窗口不足，B3 无法配齐，其余两段不受影响。
        b3_tight = make_booking("B3", 3, venue="V3", pickup=1324, due=1400,
                                booths=[("A", ["T01"], 2)])
        plan2 = self.sched.solve(
            now=1000, bookings=[b3_tight, b2, b1], grade_of=grades(self.world),
            fixed_state=fixed_all_initial(self.world), previous={})
        self.assertEqual(plan2.complete_ids, ("B1", "B2"))


class BruteForceCrossCheckTests(unittest.TestCase):
    """用独立的 itertools 朴素枚举验证优化器在多组场景下的字典序最优。"""

    def _check(self, bookings, previous=None, overrides=None, fixed=None):
        world = build_tour_world()
        sched = TourScheduler(world)
        g = grades(world, overrides)
        fx = fixed or fixed_all_initial(world)
        prev = previous or {}
        fast = sched.solve(now=1000, bookings=bookings, grade_of=g, fixed_state=fx, previous=prev)
        brute = brute_force_solve(world, bookings, g, fx, prev)
        key_fast = (fast.objective_sets, fast.priority_key, fast.retention, fast.tie_key)
        key_brute = (brute.objective_sets, brute.priority_key, brute.retention, brute.tie_key)
        self.assertEqual(key_fast, key_brute, msg=f"fast={key_fast}\nbrute={key_brute}")
        self.assertEqual(fast.assignment_map(), brute.assignment_map())

    def test_scenario_mixed(self):
        bookings = [
            make_booking("BK-1", 1, venue="V1", pickup=1100, due=1200,
                         booths=[("A", ["T01", "T03", "T08", "T14"], 2),
                                 ("B", ["T02", "T11", "T14"], 2)]),
            make_booking("BK-2", 2, venue="V2", pickup=1150, due=1260,
                         booths=[("A", ["T04", "T05", "T12"], 2),
                                 ("B", ["T09", "T13", "T04"], 1)]),
            make_booking("BK-3", 3, venue="V3", pickup=1200, due=1300,
                         booths=[("A", ["T06", "T07", "T10"], 2),
                                 ("B", ["T13", "T06"], 1)]),
            make_booking("BK-4", 4, venue="V1", pickup=1200, due=1300,
                         booths=[("A", ["T01"], 2)]),
            make_booking("BK-5", 5, venue="V2", pickup=1060, due=1120,
                         booths=[("A", ["T08"], 1)]),
        ]
        self._check(bookings)

    def test_scenario_contention_and_retention(self):
        bookings = [
            make_booking("B1", 1, venue="V1", pickup=1100, due=1200,
                         booths=[("A", ["T01", "T14"], 2)]),
            make_booking("B2", 2, venue="V1", pickup=1100, due=1200,
                         booths=[("A", ["T01", "T14"], 2)]),
            make_booking("B3", 3, venue="V2", pickup=1180, due=1250,
                         booths=[("A", ["T14", "T05"], 2)]),
        ]
        self._check(bookings, previous={("B1", "A"): "T14", ("B2", "A"): "T01"})

    def test_scenario_grade_changes(self):
        bookings = [
            make_booking("B1", 1, venue="V1", pickup=1100, due=1200,
                         booths=[("A", ["T01", "T11"], 2), ("B", ["T02"], 2)]),
            make_booking("B2", 2, venue="V1", pickup=1200, due=1300,
                         booths=[("A", ["T01"], 2)]),
        ]
        self._check(bookings, overrides={"T01": 1})
        self._check(bookings, overrides={"T11": 3})

    def test_scenario_overdue_chain(self):
        fixed = fixed_all_initial(build_tour_world())
        fixed["T01"] = None
        fixed["T02"] = (1200, "V1")
        bookings = [
            make_booking("B1", 1, venue="V1", pickup=1300, due=1400,
                         booths=[("A", ["T01", "T02"], 2)]),
            make_booking("B2", 2, venue="V2", pickup=1260, due=1350,
                         booths=[("A", ["T02"], 2)]),
        ]
        self._check(bookings, fixed=fixed)


if __name__ == "__main__":
    unittest.main()
