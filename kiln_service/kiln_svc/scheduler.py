"""拼炉排程。

优化目标（字典序）：
1. 合格入选件数最多；
2. 在件数相同的方案中，入选件最低预估等级之和最大；
3. 仍相同时，按 (件 ID, 摆位编号) 排序后的键序取最小，保证唯一可复现。

约束：
- 同炉件占格不得重叠；
- 同一作者入选件数不得超过该炉整数配额；
- 釉料禁配（对称表）只禁止四邻接的两件，相距至少一格不禁止；
- 只有预估满足该件最低等级的摆位可参与排程。
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from .geometry import edge_adjacent, glaze_conflict, overlap
from .grading import qualifies
from .models import (
    UNKNOWN,
    Explanation,
    GradedPlacement,
    Kiln,
    Placement,
    Schedule,
)


class Scheduler:
    def __init__(self, kiln: Kiln) -> None:
        self.kiln = kiln
        #: piece_id -> 通过最低等级筛选的候选（按 placement_id 排序）
        self.eligible: Dict[str, List[GradedPlacement]] = {}
        #: piece_id -> 被排除摆位及原因
        self.rejected_placements: Dict[str, List[Tuple[GradedPlacement, str, str]]] = {}

    def _classify_placements(self) -> None:
        kiln = self.kiln
        for piece_id in sorted(kiln.pieces):
            piece = kiln.pieces[piece_id]
            ok: List[GradedPlacement] = []
            bad: List[Tuple[GradedPlacement, str, str]] = []
            for gp in kiln.graded_placements.values():
                if gp.placement.piece_id != piece_id:
                    continue
                if gp.predicted_level == UNKNOWN:
                    bad.append(
                        (
                            gp,
                            "PLACEMENT_UNKNOWN_PREDICTION",
                            f"占用格 {[list(c) for c in gp.missing_cells]} 缺估计读数，"
                            "预估为未知，不满足最低等级 "
                            f"{piece.min_level}（见证类型 {piece.witness_type}）",
                        )
                    )
                elif not qualifies(kiln, piece, gp):
                    bad.append(
                        (
                            gp,
                            "PLACEMENT_BELOW_MIN_LEVEL",
                            f"预估等级 {gp.predicted_level} 低于所需最低等级 "
                            f"{piece.min_level}（最低估计读数 {gp.min_estimate}）",
                        )
                    )
                else:
                    ok.append(gp)
            ok.sort(key=lambda g: g.placement.placement_id)
            self.eligible[piece_id] = ok
            self.rejected_placements[piece_id] = bad

    def _compatible(
        self, gp: GradedPlacement, chosen: List[GradedPlacement]
    ) -> Optional[str]:
        """返回冲突原因；无冲突返回 None。"""
        kiln = self.kiln
        piece = kiln.pieces[gp.placement.piece_id]
        for other in chosen:
            other_piece = kiln.pieces[other.placement.piece_id]
            if overlap(gp.placement.cells, other.placement.cells):
                return (
                    "OVERLAP",
                    f"与 {other_piece.piece_id} 的摆位 {other.placement.placement_id} "
                    "占格重叠",
                )
            if (
                edge_adjacent(gp.placement.cells, other.placement.cells)
                and glaze_conflict(kiln, piece, other_piece)
            ):
                return (
                    "GLAZE_EDGE_CONFLICT",
                    f"釉料 {piece.glaze} 与 {other_piece.glaze} 禁配，且与 "
                    f"{other_piece.piece_id} 的摆位 {other.placement.placement_id} 四邻接",
                )
        return None

    def solve(self) -> Schedule:
        self._classify_placements()
        kiln = self.kiln
        piece_ids = sorted(kiln.pieces)

        best: Optional[List[GradedPlacement]] = None
        best_key = None

        chosen: List[GradedPlacement] = []
        author_count: Dict[str, int] = {}

        def dfs(index: int) -> None:
            nonlocal best, best_key
            if index == len(piece_ids):
                key = (
                    len(chosen),
                    sum(g.predicted_level for g in chosen),
                    _ReverseTuple(
                        tuple(
                            sorted(
                                (g.placement.piece_id, g.placement.placement_id)
                                for g in chosen
                            )
                        )
                    ),
                )
                # 件数最多 -> 等级和最大 -> tie-break 键最小（由 _ReverseTuple 反向）
                if best is None or key > best_key:
                    best = list(chosen)
                    best_key = key
                return

            piece_id = piece_ids[index]
            piece = kiln.pieces[piece_id]
            candidates = self.eligible[piece_id]

            # 上界剪枝：剩余件全选也无法超过当前最佳件数
            remaining = len(piece_ids) - index
            if best_key is not None and len(chosen) + remaining < best_key[0]:
                return

            placed = False
            if candidates and author_count.get(piece.author, 0) < kiln.author_quotas.get(
                piece.author, 0
            ):
                for gp in candidates:
                    conflict = self._compatible(gp, chosen)
                    if conflict is None:
                        placed = True
                        chosen.append(gp)
                        author_count[piece.author] = author_count.get(piece.author, 0) + 1
                        dfs(index + 1)
                        author_count[piece.author] -= 1
                        chosen.pop()
            # 该件不入选（含无候选、配额已满、全部冲突的情形）
            dfs(index + 1)

        dfs(0)
        assert best is not None and best_key is not None

        selected_ids = {g.placement.piece_id for g in best}
        explanations = self._explain(piece_ids, selected_ids, best)

        selected_sorted = sorted(best, key=lambda g: g.placement.piece_id)
        return Schedule(
            kiln_id=kiln.kiln_id,
            selected=tuple(selected_sorted),
            selected_count=len(best),
            objective_sum=best_key[1],
            explanations=tuple(explanations),
            tie_break_key=best_key[2].value,
        )

    def _explain(
        self,
        piece_ids: List[str],
        selected_ids: set,
        selected: List[GradedPlacement],
    ) -> List[Explanation]:
        kiln = self.kiln
        out: List[Explanation] = []
        for piece_id in piece_ids:
            piece = kiln.pieces[piece_id]
            # 1) 摆位级排除原因（未知 / 低于最低级）
            for gp, code, detail in self.rejected_placements[piece_id]:
                out.append(
                    Explanation(
                        piece_id=piece_id,
                        code=code,
                        detail=detail,
                        placement_id=gp.placement.placement_id,
                    )
                )
            if piece_id in selected_ids:
                continue
            candidates = self.eligible[piece_id]
            if not candidates:
                out.append(
                    Explanation(
                        piece_id=piece_id,
                        code="NO_QUALIFIED_PLACEMENT",
                        detail=(
                            "没有任何候选摆位的预估等级达到所需最低等级 "
                            f"{piece.min_level}，无法参与排程"
                        ),
                    )
                )
                continue
            # 2) 配额原因
            quota = kiln.author_quotas.get(piece.author, 0)
            same_author_selected = [
                g.placement.piece_id
                for g in selected
                if kiln.pieces[g.placement.piece_id].author == piece.author
            ]
            quota_blocked = len(same_author_selected) >= quota
            # 3) 针对最优方案的逐摆位冲突
            blockers: List[Explanation] = []
            any_blocked = False
            for gp in candidates:
                conflict = self._compatible(gp, selected)
                if conflict is not None:
                    any_blocked = True
                    blockers.append(
                        Explanation(
                            piece_id=piece_id,
                            code=conflict[0],
                            detail=conflict[1],
                            placement_id=gp.placement.placement_id,
                        )
                    )
            if quota_blocked:
                out.append(
                    Explanation(
                        piece_id=piece_id,
                        code="AUTHOR_QUOTA_FULL",
                        detail=(
                            f"作者 {piece.author} 本炉配额上限 {quota} 已被 "
                            f"{sorted(same_author_selected)} 用满"
                        ),
                    )
                )
            if any_blocked and not quota_blocked:
                out.extend(blockers)
            if not quota_blocked and not any_blocked:
                out.append(
                    Explanation(
                        piece_id=piece_id,
                        code="NOT_REQUIRED_FOR_OPTIMUM",
                        detail=(
                            "存在合格摆位且无约束冲突，但入选不会增加合格件数；"
                            "在件数、等级和与次序比较中未进入最优方案"
                        ),
                    )
                )
        return out


class _ReverseTuple:
    """把元组比较反向，用于 tie-break 取最小键。"""

    __slots__ = ("value",)

    def __init__(self, value):
        self.value = value

    def __lt__(self, other: "_ReverseTuple") -> bool:
        return self.value > other.value

    def __gt__(self, other: "_ReverseTuple") -> bool:
        return self.value < other.value

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _ReverseTuple) and self.value == other.value
