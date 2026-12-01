"""占格形状的方向旋转与候选摆位生成。"""

from __future__ import annotations

from typing import Dict, List, Tuple

from .models import Cell, Kiln, Piece, Placement

#: 四邻接偏移（釉料禁配只按这四个方向判定）。
NEIGHBOURS: Tuple[Cell, ...] = ((1, 0), (-1, 0), (0, 1), (0, -1))


def rotate_cells(shape: Tuple[Cell, ...], times: int) -> Tuple[Cell, ...]:
    """顺时针旋转 90 度 *times* 次，并平移使最小坐标回到 (0, 0)。"""
    cells = list(shape)
    for _ in range(times % 4):
        cells = [(y, -x) for (x, y) in cells]
    min_x = min(x for x, _ in cells)
    min_y = min(y for _, y in cells)
    return tuple(sorted((x - min_x, y - min_y) for x, y in cells))


def _normalise(shape: Tuple[Cell, ...]) -> Tuple[Cell, ...]:
    min_x = min(x for x, _ in shape)
    min_y = min(y for _, y in shape)
    return tuple(sorted((x - min_x, y - min_y) for x, y in shape))


def build_placements(kiln: Kiln) -> Dict[str, List[Placement]]:
    """为每件生成所有合法摆位（方向受限、整体落在格内、锚点在候选位置内）。

    摆位编号按「方向、候选锚点顺序」确定，保证可复现：
    {件ID}-o{方向}-a{序号}。
    """
    result: Dict[str, List[Placement]] = {}
    for piece_id in sorted(kiln.pieces):
        piece = kiln.pieces[piece_id]
        allowed_anchors = kiln.candidate_cells.get(piece_id, ())
        seen_shapes = set()
        placements: List[Placement] = []
        anchor_index = 0
        for orientation in range(piece.allowed_orientations):
            rotated = _normalise(rotate_cells(piece.shape, orientation))
            if rotated in seen_shapes:
                continue
            seen_shapes.add(rotated)
            max_dx = max(x for x, _ in rotated)
            max_dy = max(y for _, y in rotated)
            for anchor in allowed_anchors:
                ax, ay = anchor
                cells = tuple((ax + dx, ay + dy) for dx, dy in rotated)
                if any(not kiln.in_grid(c) for c in cells):
                    continue
                anchor_index += 1
                pid = f"{piece_id}-o0-a{anchor_index}"
                placements.append(
                    Placement(
                        placement_id=pid,
                        piece_id=piece_id,
                        anchor=anchor,
                        orientation=orientation,
                        cells=cells,
                    )
                )
        result[piece_id] = placements
    return result


def overlap(a: Tuple[Cell, ...], b: Tuple[Cell, ...]) -> bool:
    return bool(set(a) & set(b))


def edge_adjacent(a: Tuple[Cell, ...], b: Tuple[Cell, ...]) -> bool:
    """两形状是否存在四邻接（共边）关系。"""
    cells_b = set(b)
    for x, y in a:
        for dx, dy in NEIGHBOURS:
            if (x + dx, y + dy) in cells_b:
                return True
    return False


def glaze_conflict(kiln: Kiln, p1: Piece, p2: Piece) -> bool:
    """釉料禁配对称表查询（只用于四邻接的两件）。"""
    forbidden = kiln.glaze_incompat.get(p1.glaze, frozenset())
    return p2.glaze in forbidden
