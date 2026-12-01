"""预估分级与实际分级。

- 预估：取占用格中最低的估计读数套入夹具分级边界；占用格缺估计则未知，
  未知不满足最低等级。
- 实际：所有必需格的有效读数齐全才按最小读数分级，否则未知。
"""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Tuple

from .models import UNKNOWN, Cell, GradedPlacement, Kiln, Piece, Placement


def predict_placement(kiln: Kiln, placement: Placement) -> GradedPlacement:
    """按占用格估计读数给出预估等级。"""
    readings: List[int] = []
    missing: List[Cell] = []
    for cell in placement.cells:
        if cell in kiln.estimates:
            readings.append(kiln.estimates[cell])
        else:
            missing.append(cell)
    if missing:
        return GradedPlacement(
            placement=placement,
            predicted_level=UNKNOWN,
            min_estimate=None,
            missing_cells=tuple(missing),
        )
    min_estimate = min(readings)
    return GradedPlacement(
        placement=placement,
        predicted_level=kiln.grade_reading(min_estimate),
        min_estimate=min_estimate,
        missing_cells=(),
    )


def grade_all_placements(
    kiln: Kiln, placements: Dict[str, List[Placement]]
) -> Dict[str, GradedPlacement]:
    graded: Dict[str, GradedPlacement] = {}
    for plist in placements.values():
        for p in plist:
            graded[p.placement_id] = predict_placement(kiln, p)
    return graded


def qualifies(kiln: Kiln, piece: Piece, gp: GradedPlacement) -> bool:
    """预估是否满足该件所需最低等级（未知一律不满足）。"""
    if gp.predicted_level == UNKNOWN:
        return False
    return gp.predicted_level >= piece.min_level


def actual_grade(
    kiln: Kiln, piece: Piece, cells: Iterable[Cell], readings: Dict[Cell, int]
) -> Tuple[object, Optional[int], List[Cell]]:
    """按实际有效读数分级。

    返回 (等级, 最小读数, 缺失格列表)。任一必需格缺有效读数则为未知。
    """
    values: List[int] = []
    missing: List[Cell] = []
    for cell in cells:
        if cell in readings:
            values.append(readings[cell])
        else:
            missing.append(cell)
    if missing:
        return UNKNOWN, None, missing
    min_reading = min(values)
    return kiln.grade_reading(min_reading), min_reading, []
