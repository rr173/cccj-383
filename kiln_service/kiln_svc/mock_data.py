"""一套手工设计的模拟炉次数据（无外部依赖、可复现）。

炉次 K1：6x6 格，(4,3) 缺估计读数；分级边界 3>=80、2>=65、1>=50。
釉料 RED/BLUE 对称禁配（仅四邻接时生效）。
作者配额均为 1，用于演示配额拦截。
"""

from __future__ import annotations

from typing import Dict, List, Tuple

from .geometry import build_placements
from .grading import grade_all_placements
from .models import Bounds, Cell, Kiln, Piece

KILN_ID = "K1"
WIDTH = 6
HEIGHT = 6

#: 行优先的估计读数表；None 表示该格缺估计。
_ESTIMATE_TABLE: List[List[int | None]] = [
    [90, 85, 80, 75, 70, 65],
    [88, 82, 78, 72, 68, 60],
    [84, 80, 74, 70, 64, 58],
    [80, 76, 70, 66, None, 54],
    [78, 72, 68, 62, 60, 52],
    [75, 70, 65, 60, 58, 50],
]

BOUNDS = (Bounds(level=3, min_reading=80), Bounds(level=2, min_reading=65), Bounds(level=1, min_reading=50))

PIECES: Tuple[Piece, ...] = (
    Piece("P1", ((0, 0), (1, 0)), 1, "Alice", "RED", "TA", 2),
    Piece("P2", ((0, 0), (0, 1)), 1, "Bob", "BLUE", "TA", 2),
    Piece("P3", ((0, 0),), 1, "Carol", "GREEN", "TA", 2),
    Piece("P4", ((0, 0),), 1, "Dan", "RED", "TB", 1),
    Piece("P5", ((0, 0),), 1, "Eve", "BLUE", "TA", 2),
    Piece("P6", ((0, 0),), 1, "Frank", "GREEN", "TA", 1),
    Piece("P7", ((0, 0),), 1, "Grace", "BLACK", "TA", 3),
    Piece("P8", ((0, 0),), 1, "Alice", "RED", "TA", 1),
    Piece("P9", ((0, 0),), 1, "Heidi", "BLUE", "TA", 1),
)

#: 每件允许的候选锚点位置。
CANDIDATE_CELLS: Dict[str, Tuple[Cell, ...]] = {
    "P1": ((0, 0), (1, 1)),
    "P2": ((2, 0), (5, 2)),
    "P3": ((3, 2), (4, 3)),
    "P4": ((0, 4), (5, 5)),
    "P5": ((3, 0), (0, 2)),
    "P6": ((4, 0), (3, 5)),
    "P7": ((5, 5),),
    "P8": ((3, 1),),
    "P9": ((5, 0),),
}

AUTHOR_QUOTAS = {
    "Alice": 1,
    "Bob": 1,
    "Carol": 1,
    "Dan": 1,
    "Eve": 1,
    "Frank": 1,
    "Grace": 1,
    "Heidi": 1,
}

GLAZE_INCOMPAT = {
    "RED": frozenset({"BLUE"}),
    "BLUE": frozenset({"RED"}),
    "BLACK": frozenset({"WHITE"}),
    "WHITE": frozenset({"BLACK"}),
    "GREEN": frozenset(),
}


def build_kiln() -> Kiln:
    estimates: Dict[Cell, int] = {}
    for y, row in enumerate(_ESTIMATE_TABLE):
        for x, value in enumerate(row):
            if value is not None:
                estimates[(x, y)] = value

    kiln = Kiln(
        kiln_id=KILN_ID,
        width=WIDTH,
        height=HEIGHT,
        estimates=estimates,
        bounds=BOUNDS,
        pieces={p.piece_id: p for p in PIECES},
        author_quotas=dict(AUTHOR_QUOTAS),
        glaze_incompat=dict(GLAZE_INCOMPAT),
        candidate_cells={k: v for k, v in CANDIDATE_CELLS.items()},
    )
    placements = build_placements(kiln)
    kiln.graded_placements = grade_all_placements(kiln, placements)
    return kiln
