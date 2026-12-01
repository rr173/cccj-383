"""领域模型：格点、夹具、炉次、候选位置、排程结果。

全部使用标准库 dataclass。等级用整数表示，数字越大等级越高；
``UNKNOWN`` 表示未知等级，不满足任何最低等级要求。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple

#: 未知等级的哨兵；任何最低等级要求都不被它满足。
UNKNOWN = "unknown"

#: 平面格坐标 (x, y)，x/y 均为非负整数。
Cell = Tuple[int, int]


@dataclass(frozen=True)
class Bounds:
    """分级边界。读数 r 的等级为满足 ``r >= min_reading`` 的最大 level。"""

    level: int
    min_reading: int


@dataclass(frozen=True)
class Piece:
    """一件待入炉器物。

    shape: 占格形状（相对坐标，第一项视作锚点 (0,0)）。
    allowed_orientations: 允许的方向数量（1..4，每次顺时针旋转 90 度）。
    witness_type: 实际应采的见证片类型。
    min_level: 所需最低等级。
    glaze: 釉料标签。
    author: 作者。
    """

    piece_id: str
    shape: Tuple[Cell, ...]
    allowed_orientations: int
    author: str
    glaze: str
    witness_type: str
    min_level: int


@dataclass(frozen=True)
class Placement:
    """一个候选摆位。"""

    placement_id: str
    piece_id: str
    anchor: Cell
    orientation: int
    cells: Tuple[Cell, ...]

    def to_dict(self) -> dict:
        return {
            "placement_id": self.placement_id,
            "piece_id": self.piece_id,
            "anchor": list(self.anchor),
            "orientation": self.orientation,
            "cells": [list(c) for c in self.cells],
        }


@dataclass(frozen=True)
class GradedPlacement:
    """带预估等级的候选摆位。

    predicted_level 为整数等级或 UNKNOWN。
    """

    placement: Placement
    predicted_level: object
    min_estimate: Optional[int]
    missing_cells: Tuple[Cell, ...]

    def to_dict(self) -> dict:
        data = self.placement.to_dict()
        data.update(
            {
                "predicted_level": self.predicted_level,
                "min_estimate": self.min_estimate,
                "missing_cells": [list(c) for c in self.missing_cells],
            }
        )
        return data


@dataclass
class Kiln:
    """一个炉次的静态配置与模拟数据。"""

    kiln_id: str
    width: int
    height: int
    estimates: Dict[Cell, int]
    bounds: Tuple[Bounds, ...]
    pieces: Dict[str, Piece]
    author_quotas: Dict[str, int]
    glaze_incompat: Dict[str, frozenset]
    candidate_cells: Dict[str, Tuple[Cell, ...]]
    graded_placements: Dict[str, GradedPlacement] = field(default_factory=dict)

    def in_grid(self, cell: Cell) -> bool:
        x, y = cell
        return 0 <= x < self.width and 0 <= y < self.height

    def grade_reading(self, min_reading: Optional[int]) -> object:
        """按分级边界把（一组读数中的）最小读数换算成等级。"""
        if min_reading is None:
            return UNKNOWN
        result = UNKNOWN
        for b in sorted(self.bounds, key=lambda b: b.level):
            if min_reading >= b.min_reading:
                result = b.level
        return result


@dataclass(frozen=True)
class Explanation:
    """未入选（或候选被排除）原因。"""

    piece_id: str
    code: str
    detail: str
    placement_id: Optional[str] = None

    def to_dict(self) -> dict:
        out = {"piece_id": self.piece_id, "code": self.code, "detail": self.detail}
        if self.placement_id is not None:
            out["placement_id"] = self.placement_id
        return out


@dataclass(frozen=True)
class Schedule:
    kiln_id: str
    selected: Tuple[GradedPlacement, ...]
    selected_count: int
    objective_sum: int
    explanations: Tuple[Explanation, ...]
    tie_break_key: Tuple[Tuple[str, str], ...]

    def to_dict(self) -> dict:
        return {
            "kiln_id": self.kiln_id,
            "selected": [gp.to_dict() for gp in self.selected],
            "selected_count": self.selected_count,
            "objective_sum": self.objective_sum,
            "tie_break_key": [list(pair) for pair in self.tie_break_key],
            "explanations": [e.to_dict() for e in self.explanations],
            "note": "预估等级仅用于排程，不是最终等级；最终等级以实际见证读数判定为准。",
        }
