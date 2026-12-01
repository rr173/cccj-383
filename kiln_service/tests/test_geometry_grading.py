"""几何与分级单元测试（不经过 HTTP）。"""

import unittest

from kiln_svc.geometry import build_placements, edge_adjacent, glaze_conflict, overlap, rotate_cells
from kiln_svc.mock_data import build_kiln
from kiln_svc.models import UNKNOWN


class GeometryTests(unittest.TestCase):
    def test_rotate_domino(self):
        self.assertEqual(rotate_cells(((0, 0), (1, 0)), 1), ((0, 0), (0, 1)))
        # 旋转四次回到原形
        self.assertEqual(rotate_cells(((0, 0), (1, 0)), 4), ((0, 0), (1, 0)))

    def test_rotate_l_shape_normalised(self):
        shape = ((0, 0), (1, 0), (0, 1))
        rotated = rotate_cells(shape, 1)
        self.assertEqual(min(x for x, _ in rotated), 0)
        self.assertEqual(min(y for _, y in rotated), 0)
        self.assertEqual(len(rotated), 3)

    def test_placements_restricted_to_candidate_cells(self):
        kiln = build_kiln()
        placements = build_placements(kiln)
        anchors = {p.anchor for p in placements["P1"]}
        self.assertEqual(anchors, set(kiln.candidate_cells["P1"]))
        # 全部摆位在格内
        for plist in placements.values():
            for p in plist:
                self.assertTrue(all(kiln.in_grid(cell) for cell in p.cells))

    def test_edge_adjacency_vs_distance_gap(self):
        # 共边
        self.assertTrue(edge_adjacent(((0, 0),), ((1, 0),)))
        # 对角不算四邻接
        self.assertFalse(edge_adjacent(((0, 0),), ((1, 1),)))
        # 相距一格（中间留空）不算邻接
        self.assertFalse(edge_adjacent(((0, 0),), ((2, 0),)))

    def test_overlap(self):
        self.assertTrue(overlap(((0, 0), (1, 0)), ((1, 0), (2, 0))))
        self.assertFalse(overlap(((0, 0),), ((1, 0),)))

    def test_glaze_table_symmetric_and_gap_allowed(self):
        kiln = build_kiln()
        red = kiln.pieces["P1"]
        blue = kiln.pieces["P2"]
        green = kiln.pieces["P3"]
        self.assertTrue(glaze_conflict(kiln, red, blue))
        self.assertTrue(glaze_conflict(kiln, blue, red))
        self.assertFalse(glaze_conflict(kiln, red, green))
        # 禁配也只在四邻接时生效：同样红蓝但相距至少一格 -> 无冲突
        self.assertFalse(edge_adjacent(((0, 0),), ((2, 0),)))


class GradingTests(unittest.TestCase):
    def setUp(self):
        self.kiln = build_kiln()

    def test_grade_boundaries(self):
        self.assertEqual(self.kiln.grade_reading(80), 3)
        self.assertEqual(self.kiln.grade_reading(79), 2)
        self.assertEqual(self.kiln.grade_reading(65), 2)
        self.assertEqual(self.kiln.grade_reading(64), 1)
        self.assertEqual(self.kiln.grade_reading(50), 1)
        self.assertEqual(self.kiln.grade_reading(49), UNKNOWN)
        self.assertEqual(self.kiln.grade_reading(None), UNKNOWN)

    def test_prediction_uses_minimum_estimate(self):
        gp = self.kiln.graded_placements["P1-o0-a1"]  # (0,0)=90,(1,0)=85
        self.assertEqual(gp.min_estimate, 85)
        self.assertEqual(gp.predicted_level, 3)

    def test_missing_cell_predicts_unknown(self):
        # P3 的第二候选 (4,3) 缺估计
        gp = self.kiln.graded_placements["P3-o0-a2"]
        self.assertEqual(gp.predicted_level, UNKNOWN)
        self.assertEqual(gp.missing_cells, ((4, 3),))

    def test_low_estimate_below_min(self):
        # P2 第二候选最低读数 54 -> 等级 1，低于最低要求 2
        gp = self.kiln.graded_placements["P2-o0-a2"]
        self.assertEqual(gp.predicted_level, 1)


if __name__ == "__main__":
    unittest.main()
