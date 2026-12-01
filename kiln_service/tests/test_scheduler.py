"""排程优化目标与解释测试。"""

import unittest

from kiln_svc import KilnService, build_kiln
from kiln_svc.models import UNKNOWN
from kiln_svc.scheduler import Scheduler


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.svc = KilnService(build_kiln())
        self.schedule = self.svc.get_schedule()

    def test_deterministic_repeatable(self):
        again = Scheduler(self.svc.kiln).solve()
        self.assertEqual(
            [g.placement.placement_id for g in self.schedule.selected],
            [g.placement.placement_id for g in again.selected],
        )
        self.assertEqual(self.schedule.tie_break_key, again.tie_break_key)

    def test_expected_optimal_selection(self):
        ids = {g.placement.piece_id for g in self.schedule.selected}
        self.assertEqual(ids, {"P1", "P3", "P4", "P5", "P6", "P9"})
        self.assertEqual(self.schedule.selected_count, 6)
        # 等级 3+2+2+3+2+2
        self.assertEqual(self.schedule.objective_sum, 14)

    def test_tie_break_key_sorted(self):
        keys = self.schedule.tie_break_key
        self.assertEqual(keys, tuple(sorted(keys)))
        self.assertEqual(keys[0][0], "P1")

    def test_no_overlap_in_selection(self):
        occupied = []
        for g in self.schedule.selected:
            for cell in g.placement.cells:
                self.assertNotIn(cell, occupied)
                occupied.append(cell)

    def test_author_quota_respected(self):
        authors = [self.svc.kiln.pieces[g.placement.piece_id].author for g in self.schedule.selected]
        for author in set(authors):
            self.assertLessEqual(
                authors.count(author),
                self.svc.kiln.author_quotas[author],
            )

    def test_no_edge_glaze_conflict_in_selection(self):
        from kiln_svc.geometry import edge_adjacent, glaze_conflict

        selected = list(self.schedule.selected)
        for i in range(len(selected)):
            for j in range(i + 1, len(selected)):
                gi, gj = selected[i], selected[j]
                pi = self.svc.kiln.pieces[gi.placement.piece_id]
                pj = self.svc.kiln.pieces[gj.placement.piece_id]
                if edge_adjacent(gi.placement.cells, gj.placement.cells):
                    self.assertFalse(glaze_conflict(self.svc.kiln, pi, pj))

    def test_explanation_codes(self):
        by_piece = {}
        for e in self.schedule.explanations:
            by_piece.setdefault(e.piece_id, []).append(e.code)

        # P7 无合格摆位（唯一候选低于最低级）
        self.assertIn("NO_QUALIFIED_PLACEMENT", by_piece["P7"])
        self.assertIn("PLACEMENT_BELOW_MIN_LEVEL", by_piece["P7"])
        # P3 有摆位因缺估计预测为未知
        self.assertIn("PLACEMENT_UNKNOWN_PREDICTION", by_piece["P3"])
        # P8 被作者配额拦截（Alice 的 P1 已入选）
        self.assertIn("AUTHOR_QUOTA_FULL", by_piece["P8"])
        # P2 的合格摆位与 P1 红蓝四邻接冲突
        self.assertIn("GLAZE_EDGE_CONFLICT", by_piece["P2"])

    def test_all_selected_predicted_levels_qualify(self):
        for g in self.schedule.selected:
            piece = self.svc.kiln.pieces[g.placement.piece_id]
            self.assertNotEqual(g.predicted_level, UNKNOWN)
            self.assertGreaterEqual(g.predicted_level, piece.min_level)

    def test_optimality_by_brute_force(self):
        """用独立的朴素枚举验证件数与等级和最优性。"""
        import itertools

        from kiln_svc.geometry import edge_adjacent, glaze_conflict, overlap

        kiln = self.svc.kiln
        eligible = {}
        for piece_id, piece in kiln.pieces.items():
            cands = [
                gp
                for gp in kiln.graded_placements.values()
                if gp.placement.piece_id == piece_id
                and gp.predicted_level != UNKNOWN
                and gp.predicted_level >= piece.min_level
            ]
            eligible[piece_id] = cands

        best_count, best_sum = -1, -1
        piece_ids = sorted(eligible)
        for r in range(len(piece_ids) + 1):
            for subset in itertools.combinations(piece_ids, r):
                # 配额
                authors = [kiln.pieces[p].author for p in subset]
                if any(
                    authors.count(a) > kiln.author_quotas[a] for a in set(authors)
                ):
                    continue
                pools = [eligible[p] for p in subset]
                if any(not pool for pool in pools):
                    continue
                for combo in itertools.product(*pools):
                    ok = True
                    for i in range(len(combo)):
                        for j in range(i + 1, len(combo)):
                            gi, gj = combo[i], combo[j]
                            pi = kiln.pieces[gi.placement.piece_id]
                            pj = kiln.pieces[gj.placement.piece_id]
                            if overlap(gi.placement.cells, gj.placement.cells):
                                ok = False
                            if edge_adjacent(
                                gi.placement.cells, gj.placement.cells
                            ) and glaze_conflict(kiln, pi, pj):
                                ok = False
                    if ok:
                        cnt = len(combo)
                        total = sum(g.predicted_level for g in combo)
                        if (cnt, total) > (best_count, best_sum):
                            best_count, best_sum = cnt, total
        self.assertEqual(best_count, self.schedule.selected_count)
        self.assertEqual(best_sum, self.schedule.objective_sum)


if __name__ == "__main__":
    unittest.main()
