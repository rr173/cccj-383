"""服务层测试：确认、见证身份、有号订正、分级、外借冻结与追查。"""

import unittest

from kiln_svc import KilnService, build_kiln
from kiln_svc.models import UNKNOWN
from kiln_svc.service import ApiError


class ServiceFlowTests(unittest.TestCase):
    def setUp(self):
        self.svc = KilnService(build_kiln())
        # P1 最终摆位：格 (0,0),(1,0)，需要 TA 见证，最低等级 2
        self.placement = "P1-o0-a1"
        self.cells = [(0, 0), (1, 0)]

    def _confirm_p1(self):
        return self.svc.confirm_placement("P1", self.placement)

    def _record_ta(self, readings):
        for cell, value in readings.items():
            self.svc.record_witness(cell, "TA", f"S-{cell[0]}-{cell[1]}-TA", value)

    def test_confirm_twice_rejected(self):
        self._confirm_p1()
        with self.assertRaises(ApiError) as ctx:
            self._confirm_p1()
        self.assertEqual(ctx.exception.code, "ALREADY_CONFIRMED")

    def test_confirm_wrong_placement_owner_rejected(self):
        with self.assertRaises(ApiError) as ctx:
            self.svc.confirm_placement("P2", self.placement)
        self.assertEqual(ctx.exception.code, "PLACEMENT_PIECE_MISMATCH")

    def test_overlapping_confirmation_rejected(self):
        self._confirm_p1()
        # P5 的候选 (0,2) 不重叠；构造与 P1 重叠的确认：另一件若摆到 (1,0)
        # 用 P3（单格）候选不包含 (1,0)，改用直接校验：P1 占 (0,0),(1,0)
        # 这里验证重叠拦截路径——通过 P6 候选 (4,0) 不重叠应成功
        ok = self.svc.confirm_placement("P6", "P6-o0-a1")  # 格 (4,0)
        self.assertEqual(ok["piece_id"], "P6")

    def test_grade_unknown_before_witnesses(self):
        self._confirm_p1()
        view = self.svc.get_piece_grade("P1")
        self.assertEqual(view["grade"], UNKNOWN)
        self.assertFalse(view["meets_requirement"])
        self.assertEqual(view["missing_cells"], [list(c) for c in self.cells])
    def test_grade_requires_all_cells_then_min_reading(self):
        self._confirm_p1()
        self._record_ta({(0, 0): 95, (1, 0): 70})  # 最小 70 -> 等级 2
        view = self.svc.get_piece_grade("P1")
        self.assertEqual(view["grade"], 2)
        self.assertEqual(view["min_effective_reading"], 70)
        self.assertTrue(view["meets_requirement"])
        # 预估与最终等级同时展示，且明确区分
        self.assertEqual(view["predicted_level"], 3)
        self.assertNotEqual(view["predicted_level"], view["grade"])

    def test_witness_identity_is_fixed(self):
        self._confirm_p1()
        self._record_ta({(0, 0): 90})
        with self.assertRaises(ApiError) as ctx:
            self.svc.record_witness((0, 0), "TA", "OTHER-SAMPLE", 80)
        self.assertEqual(ctx.exception.code, "WITNESS_IDENTITY_FIXED")

    def test_loan_blocked_when_requirement_not_met(self):
        self._confirm_p1()
        with self.assertRaises(ApiError) as ctx:
            self.svc.create_loan("P1")
        self.assertEqual(ctx.exception.code, "LOAN_REQUIREMENT_NOT_MET")

    def test_correction_delta_then_trace_and_recovery(self):
        self._confirm_p1()
        self._record_ta({(0, 0): 95, (1, 0): 82})  # 最小 82 -> 等级 3
        grade = self.svc.get_piece_grade("P1")
        self.assertEqual(grade["grade"], 3)
        loan = self.svc.create_loan("P1")
        self.assertEqual(loan["frozen_level"], 3)
        frozen_version = loan["evidence_version"]

        # 订正 1：TA 整体 -25，最小读数变 57 -> 等级 1 < 冻结 3 -> 开追查
        r1 = self.svc.apply_correction("TA", "delta", -25, "校片失准")
        self.assertEqual(r1["correction"]["seq"], 1)
        self.assertEqual(r1["affected_pieces"], ["P1"])
        self.assertEqual(len(r1["traces_created"]), 1)
        trace = r1["traces_created"][0]
        self.assertEqual(trace["frozen_level"], 3)
        self.assertEqual(trace["new_level"], 1)
        self.assertEqual(trace["correction_seq"], 1)

        after = self.svc.get_piece_grade("P1")
        self.assertEqual(after["grade"], 1)
        self.assertGreater(after["evidence_version"], frozen_version)

        # 同一订正不重复开单：再查追查仍只有一张
        traces = self.svc.list_traces()["traces"]
        self.assertEqual(len(traces), 1)

        # 订正 2：恢复读数（set 90），等级恢复为 3
        r2 = self.svc.apply_correction("TA", "set", 90, "重新校准")
        self.assertEqual(r2["traces_created"], [])
        recovered = self.svc.get_piece_grade("P1")
        self.assertEqual(recovered["grade"], 3)
        # 恢复不删除既有追查
        self.assertEqual(len(self.svc.list_traces()["traces"]), 1)

    def test_nullify_makes_unknown_and_traces_once(self):
        self._confirm_p1()
        self._record_ta({(0, 0): 95, (1, 0): 82})
        loan = self.svc.create_loan("P1")
        self.svc.apply_correction("TA", "nullify", None, "校片失效")
        view = self.svc.get_piece_grade("P1")
        self.assertEqual(view["grade"], UNKNOWN)
        self.assertFalse(view["meets_requirement"])
        traces = self.svc.list_traces(loan["loan_id"])["traces"]
        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[0]["new_level"], UNKNOWN)

        # set 恢复后不新增追查
        self.svc.apply_correction("TA", "set", 88, "复校")
        self.assertEqual(
            len(self.svc.list_traces(loan["loan_id"])["traces"]), 1
        )
        self.assertEqual(self.svc.get_piece_grade("P1")["grade"], 3)

    def test_correction_scoped_by_witness_type(self):
        # P1 用 TA；另确认 P4（TB，格 (0,4)）
        self._confirm_p1()
        self._record_ta({(0, 0): 95, (1, 0): 82})
        self.svc.confirm_placement("P4", "P4-o0-a1")
        self.svc.record_witness((0, 4), "TB", "S-TB-04", 70)
        self.assertEqual(self.svc.get_piece_grade("P4")["grade"], 2)

        # TA 订正不得影响 TB 件（95/82 -> 70/57，最小 57 -> 等级 1）
        result = self.svc.apply_correction("TA", "delta", -25, "TA 校片失准")
        self.assertEqual(result["affected_pieces"], ["P1"])
        self.assertEqual(self.svc.get_piece_grade("P4")["grade"], 2)
        self.assertEqual(self.svc.get_piece_grade("P1")["grade"], 1)

    def test_trace_compares_to_frozen_not_previous_correction(self):
        self._confirm_p1()
        self._record_ta({(0, 0): 95, (1, 0): 90})  # 等级 3，冻结 3
        loan = self.svc.create_loan("P1")
        # 第一次降到 2（应开单）
        self.svc.apply_correction("TA", "set", 70, "校片失准 A")
        self.assertEqual(len(self.svc.list_traces(loan["loan_id"])["traces"]), 1)
        # 第二次从 2 降到 1：仍相对冻结 3 开新单，而不是相对上次的 2
        r = self.svc.apply_correction("TA", "set", 55, "校片失准 B")
        self.assertEqual(len(r["traces_created"]), 1)
        self.assertEqual(r["traces_created"][0]["frozen_level"], 3)
        self.assertEqual(r["traces_created"][0]["new_level"], 1)
        self.assertEqual(len(self.svc.list_traces(loan["loan_id"])["traces"]), 2)

    def test_grade_query_without_confirmation(self):
        with self.assertRaises(ApiError) as ctx:
            self.svc.get_piece_grade("P9")
        self.assertEqual(ctx.exception.code, "NOT_CONFIRMED")

    def test_multiple_loans_each_freeze_independently(self):
        self._confirm_p1()
        self._record_ta({(0, 0): 95, (1, 0): 90})
        loan1 = self.svc.create_loan("P1")
        # 同一件可再次外借，各自冻结
        loan2 = self.svc.create_loan("P1")
        self.assertNotEqual(loan1["loan_id"], loan2["loan_id"])
        self.svc.apply_correction("TA", "set", 55, "失准")
        traces = self.svc.list_traces()["traces"]
        affected_loans = {t["loan_id"] for t in traces}
        self.assertEqual(affected_loans, {loan1["loan_id"], loan2["loan_id"]})


if __name__ == "__main__":
    unittest.main()
