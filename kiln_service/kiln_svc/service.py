"""应用服务层：排程缓存、实际确认、见证读数、有号订正、外借与追查。

线程模型：所有变更与需要一致快照的读取都在同一把可重入锁内完成，
保证并发借出与订正匹配同一份实测证据（同一证据版本号）。
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .grading import actual_grade
from .models import UNKNOWN, Cell, GradedPlacement, Kiln, Schedule
from .scheduler import Scheduler


class ApiError(Exception):
    def __init__(self, status: int, code: str, detail: str, extra: Optional[dict] = None) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail
        self.extra = extra

    def to_dict(self) -> dict:
        out = {"error": self.code, "detail": self.detail}
        if self.extra:
            out.update(self.extra)
        return out


@dataclass
class WitnessEntry:
    """实测见证读数。身份由 (炉次, 格, 所需类型) 固定。"""

    kiln_id: str
    cell: Cell
    witness_type: str
    sample_id: str
    base_reading: Optional[int]
    recorded_at_event: int


@dataclass
class Correction:
    """运营对同炉某类读数发起的有号订正。"""

    seq: int
    kiln_id: str
    witness_type: str
    kind: str  # "delta" | "set" | "nullify"
    value: Optional[int]
    reason: str
    affected_sample_ids: List[str] = field(default_factory=list)


@dataclass
class Confirmation:
    piece_id: str
    placement_id: str
    cells: Tuple[Cell, ...]
    witness_type: str
    event_id: int


@dataclass
class Loan:
    loan_id: str
    kiln_id: str
    piece_id: str
    placement_id: str
    frozen_level: object
    evidence_version: int


@dataclass
class Trace:
    trace_id: str
    loan_id: str
    kiln_id: str
    piece_id: str
    frozen_level: object
    new_level: object
    correction_seq: Optional[int]
    reason: str


class KilnService:
    def __init__(self, kiln: Kiln) -> None:
        self.kiln = kiln
        self._lock = threading.RLock()
        self._schedule: Optional[Schedule] = None

        self.confirmations: Dict[str, Confirmation] = {}
        self.witness: Dict[Tuple[str, Cell, str], WitnessEntry] = {}
        self.corrections: List[Correction] = []
        self.loans: Dict[str, Loan] = {}
        self.traces: List[Trace] = []
        self._event = 0

    # ------------------------------------------------------------------
    # 基础工具
    # ------------------------------------------------------------------
    def _next_event(self) -> int:
        self._event += 1
        return self._event

    def _piece(self, piece_id: str):
        piece = self.kiln.pieces.get(piece_id)
        if piece is None:
            raise ApiError(404, "PIECE_NOT_FOUND", f"炉次内不存在件 {piece_id}")
        return piece

    def _graded(self, placement_id: str) -> GradedPlacement:
        gp = self.kiln.graded_placements.get(placement_id)
        if gp is None:
            raise ApiError(404, "PLACEMENT_NOT_FOUND", f"不存在摆位 {placement_id}")
        return gp

    def evidence_version(self) -> int:
        """实测证据版本：事件号随见证记录与订正单调递增。"""
        return self._event

    # ------------------------------------------------------------------
    # 排程
    # ------------------------------------------------------------------
    def get_schedule(self) -> Schedule:
        with self._lock:
            if self._schedule is None:
                self._schedule = Scheduler(self.kiln).solve()
            return self._schedule

    # ------------------------------------------------------------------
    # 实际确认：一件在本炉最终摆位只接受一次
    # ------------------------------------------------------------------
    def confirm_placement(self, piece_id: str, placement_id: str) -> dict:
        with self._lock:
            piece = self._piece(piece_id)
            gp = self._graded(placement_id)
            if gp.placement.piece_id != piece_id:
                raise ApiError(
                    400,
                    "PLACEMENT_PIECE_MISMATCH",
                    f"摆位 {placement_id} 不属于件 {piece_id}",
                )
            if piece_id in self.confirmations:
                existing = self.confirmations[piece_id]
                raise ApiError(
                    409,
                    "ALREADY_CONFIRMED",
                    f"件 {piece_id} 已确认最终摆位 {existing.placement_id}，"
                    "每件只接受一次确认",
                )
            if any(not self.kiln.in_grid(c) for c in gp.placement.cells):
                raise ApiError(400, "OUT_OF_GRID", "摆位越出格界")
            for other_id, other in self.confirmations.items():
                overlap = set(gp.placement.cells) & set(other.cells)
                if overlap:
                    raise ApiError(
                        409,
                        "CONFIRM_OVERLAP",
                        f"与已确认件 {other_id}（{other.placement_id}）在格 "
                        f"{sorted(overlap)} 重叠",
                    )
            confirmation = Confirmation(
                piece_id=piece_id,
                placement_id=placement_id,
                cells=tuple(gp.placement.cells),
                witness_type=piece.witness_type,
                event_id=self._next_event(),
            )
            self.confirmations[piece_id] = confirmation
            return self._confirmation_view(confirmation)

    def _confirmation_view(self, c: Confirmation) -> dict:
        return {
            "piece_id": c.piece_id,
            "placement_id": c.placement_id,
            "cells": [list(cell) for cell in c.cells],
            "required_witness_type": c.witness_type,
            "event_id": c.event_id,
        }

    # ------------------------------------------------------------------
    # 见证读数：按 (炉次, 格, 所需类型) 关联，身份固定
    # ------------------------------------------------------------------
    def record_witness(
        self, cell: Cell, witness_type: str, sample_id: str, reading: Optional[int]
    ) -> dict:
        with self._lock:
            if not self.kiln.in_grid(cell):
                raise ApiError(400, "OUT_OF_GRID", f"格 {list(cell)} 不在炉内")
            key = (self.kiln.kiln_id, cell, witness_type)
            if key in self.witness:
                existing = self.witness[key]
                raise ApiError(
                    409,
                    "WITNESS_IDENTITY_FIXED",
                    f"该见证已由原样片 {existing.sample_id} 固定，"
                    "不得改挂其他样片；读数变更须走有号订正",
                )
            entry = WitnessEntry(
                kiln_id=self.kiln.kiln_id,
                cell=cell,
                witness_type=witness_type,
                sample_id=sample_id,
                base_reading=reading,
                recorded_at_event=self._next_event(),
            )
            self.witness[key] = entry
            return self._witness_view(entry)

    def _witness_view(self, w: WitnessEntry) -> dict:
        effective = self._effective_reading(w)
        return {
            "kiln_id": w.kiln_id,
            "cell": list(w.cell),
            "witness_type": w.witness_type,
            "sample_id": w.sample_id,
            "base_reading": w.base_reading,
            "effective_reading": effective,
            "recorded_at_event": w.recorded_at_event,
        }

    # ------------------------------------------------------------------
    # 有号订正：同炉、同类型；只影响实际使用该组样片的件
    # ------------------------------------------------------------------
    def apply_correction(
        self, witness_type: str, kind: str, value: Optional[int], reason: str
    ) -> dict:
        with self._lock:
            if kind not in ("delta", "set", "nullify"):
                raise ApiError(400, "BAD_CORRECTION_KIND", "kind 须为 delta/set/nullify")
            if kind == "delta" and not isinstance(value, int):
                raise ApiError(400, "BAD_CORRECTION_VALUE", "delta 订正必须给整数")
            if kind == "set" and not isinstance(value, int):
                raise ApiError(400, "BAD_CORRECTION_VALUE", "set 订正必须给整数")
            if kind == "nullify":
                value = None
            seq = len(self.corrections) + 1
            targets = [
                w
                for w in self.witness.values()
                if w.witness_type == witness_type
            ]
            correction = Correction(
                seq=seq,
                kiln_id=self.kiln.kiln_id,
                witness_type=witness_type,
                kind=kind,
                value=value,
                reason=reason,
                affected_sample_ids=sorted(w.sample_id for w in targets),
            )
            self.corrections.append(correction)
            self._next_event()

            affected_pieces = self._pieces_using_type(witness_type)
            trace_views: List[dict] = []
            for piece_id in affected_pieces:
                trace_views.extend(self._refresh_piece_traces(piece_id, seq))
            return {
                "correction": self._correction_view(correction),
                "affected_pieces": sorted(affected_pieces),
                "traces_created": trace_views,
                "evidence_version": self.evidence_version(),
            }

    def _pieces_using_type(self, witness_type: str) -> List[str]:
        out = []
        for piece_id, c in self.confirmations.items():
            if c.witness_type == witness_type:
                out.append(piece_id)
        return out

    def _effective_reading(self, w: WitnessEntry) -> Optional[int]:
        """按该炉该类型的全部订正顺序计算有效读数。"""
        current = w.base_reading
        for c in self.corrections:
            if c.witness_type != w.witness_type:
                continue
            if c.kind == "nullify":
                current = None
            elif current is None:
                # 已失准的读数只能被 set 恢复
                if c.kind == "set":
                    current = c.value
            elif c.kind == "delta":
                current = current + c.value
            elif c.kind == "set":
                current = c.value
        return current

    def _effective_readings_for(self, confirmation: Confirmation) -> Dict[Cell, int]:
        readings: Dict[Cell, int] = {}
        for cell in confirmation.cells:
            key = (self.kiln.kiln_id, cell, confirmation.witness_type)
            entry = self.witness.get(key)
            if entry is None:
                continue
            value = self._effective_reading(entry)
            if value is not None:
                readings[cell] = value
        return readings

    def _correction_view(self, c: Correction) -> dict:
        return {
            "seq": c.seq,
            "kiln_id": c.kiln_id,
            "witness_type": c.witness_type,
            "kind": c.kind,
            "value": c.value,
            "reason": c.reason,
            "affected_sample_ids": c.affected_sample_ids,
        }

    # ------------------------------------------------------------------
    # 实际等级查询：必需格有效读数齐全才分级，否则未知
    # ------------------------------------------------------------------
    def get_piece_grade(self, piece_id: str) -> dict:
        with self._lock:
            return self._grade_view(piece_id)

    def _grade_view(self, piece_id: str) -> dict:
        piece = self._piece(piece_id)
        confirmation = self.confirmations.get(piece_id)
        if confirmation is None:
            raise ApiError(
                409,
                "NOT_CONFIRMED",
                f"件 {piece_id} 尚未确认最终摆位，无法判定实际等级",
            )
        readings = self._effective_readings_for(confirmation)
        level, min_reading, missing = actual_grade(
            self.kiln, piece, confirmation.cells, readings
        )
        required = [
            {
                "cell": list(cell),
                "witness_type": confirmation.witness_type,
                "sample_id": self.witness[
                    (self.kiln.kiln_id, cell, confirmation.witness_type)
                ].sample_id
                if (self.kiln.kiln_id, cell, confirmation.witness_type) in self.witness
                else None,
                "effective_reading": readings.get(cell),
            }
            for cell in confirmation.cells
        ]
        return {
            "kiln_id": self.kiln.kiln_id,
            "piece_id": piece_id,
            "placement_id": confirmation.placement_id,
            "witness_type": confirmation.witness_type,
            "required_witnesses": required,
            "missing_cells": [list(c) for c in missing],
            "min_effective_reading": min_reading,
            "grade": level,
            "min_level_required": piece.min_level,
            "meets_requirement": level != UNKNOWN and level >= piece.min_level,
            "evidence_version": self.evidence_version(),
            "predicted_level": self.kiln.graded_placements[
                confirmation.placement_id
            ].predicted_level,
            "note": "实际等级按有效读数判定；预估等级不作为最终等级。",
        }

    # ------------------------------------------------------------------
    # 外借：借出前按本次判定达到要求，借出时冻结认可等级
    # ------------------------------------------------------------------
    def create_loan(self, piece_id: str) -> dict:
        with self._lock:
            grade_view = self._grade_view(piece_id)
            if not grade_view["meets_requirement"]:
                raise ApiError(
                    409,
                    "LOAN_REQUIREMENT_NOT_MET",
                    f"件 {piece_id} 当前等级 {grade_view['grade']} "
                    f"未达到最低等级 {grade_view['min_level_required']}，不得借出",
                )
            # 外借只冻结当时证据版本，不推进证据事件号
            loan = Loan(
                loan_id=f"LOAN-{uuid.uuid4().hex[:10]}",
                kiln_id=self.kiln.kiln_id,
                piece_id=piece_id,
                placement_id=grade_view["placement_id"],
                frozen_level=grade_view["grade"],
                evidence_version=grade_view["evidence_version"],
            )
            self.loans[loan.loan_id] = loan
            view = self._loan_view(loan)
            view["existing_traces"] = [
                self._trace_view(t)
                for t in self.traces
                if t.loan_id == loan.loan_id
            ]
            return view

    def _loan_view(self, loan: Loan) -> dict:
        return {
            "loan_id": loan.loan_id,
            "kiln_id": loan.kiln_id,
            "piece_id": loan.piece_id,
            "placement_id": loan.placement_id,
            "frozen_level": loan.frozen_level,
            "evidence_version": loan.evidence_version,
        }

    # ------------------------------------------------------------------
    # 追查：与凭证冻结等级比较（不与上次校正后的等级比较）；
    # 恢复等级不删除既有追查，同一外借同一触发不重复开单
    # ------------------------------------------------------------------
    def _refresh_piece_traces(self, piece_id: str, correction_seq: Optional[int]) -> List[dict]:
        grade_view = self._grade_view(piece_id)
        new_level = grade_view["grade"]
        created: List[dict] = []
        for loan in self.loans.values():
            if loan.piece_id != piece_id:
                continue
            already = any(
                t.loan_id == loan.loan_id and t.correction_seq == correction_seq
                for t in self.traces
            )
            if already:
                continue
            triggered = new_level == UNKNOWN or new_level < loan.frozen_level
            if not triggered:
                continue
            if new_level == UNKNOWN:
                reason = (
                    f"校正后等级变为未知，低于外借凭证 {loan.loan_id} 冻结等级 "
                    f"{loan.frozen_level}"
                )
            else:
                reason = (
                    f"校正后新等级 {new_level} 低于外借凭证 {loan.loan_id} 冻结等级 "
                    f"{loan.frozen_level}"
                )
            trace = Trace(
                trace_id=f"TRACE-{uuid.uuid4().hex[:10]}",
                loan_id=loan.loan_id,
                kiln_id=loan.kiln_id,
                piece_id=piece_id,
                frozen_level=loan.frozen_level,
                new_level=new_level,
                correction_seq=correction_seq,
                reason=reason,
            )
            self.traces.append(trace)
            created.append(self._trace_view(trace))
        return created

    def _trace_view(self, t: Trace) -> dict:
        return {
            "trace_id": t.trace_id,
            "loan_id": t.loan_id,
            "kiln_id": t.kiln_id,
            "piece_id": t.piece_id,
            "frozen_level": t.frozen_level,
            "new_level": t.new_level,
            "correction_seq": t.correction_seq,
            "reason": t.reason,
        }

    # ------------------------------------------------------------------
    # 查询集合
    # ------------------------------------------------------------------
    def list_confirmations(self) -> dict:
        with self._lock:
            return {
                "kiln_id": self.kiln.kiln_id,
                "confirmations": [
                    self._confirmation_view(c)
                    for c in sorted(self.confirmations.values(), key=lambda c: c.piece_id)
                ],
            }

    def list_witness(self) -> dict:
        with self._lock:
            return {
                "kiln_id": self.kiln.kiln_id,
                "witnesses": [
                    self._witness_view(w)
                    for w in sorted(
                        self.witness.values(),
                        key=lambda w: (w.cell, w.witness_type),
                    )
                ],
                "evidence_version": self.evidence_version(),
            }

    def list_corrections(self) -> dict:
        with self._lock:
            return {
                "kiln_id": self.kiln.kiln_id,
                "corrections": [self._correction_view(c) for c in self.corrections],
                "evidence_version": self.evidence_version(),
            }

    def list_loans(self) -> dict:
        with self._lock:
            return {
                "kiln_id": self.kiln.kiln_id,
                "loans": [self._loan_view(l) for l in self.loans.values()],
            }

    def list_traces(self, loan_id: Optional[str] = None) -> dict:
        with self._lock:
            traces = self.traces
            if loan_id is not None:
                if loan_id not in self.loans:
                    raise ApiError(404, "LOAN_NOT_FOUND", f"不存在外借 {loan_id}")
                traces = [t for t in traces if t.loan_id == loan_id]
            return {
                "kiln_id": self.kiln.kiln_id,
                "traces": [self._trace_view(t) for t in traces],
            }

    def kiln_overview(self) -> dict:
        with self._lock:
            return {
                "kiln_id": self.kiln.kiln_id,
                "width": self.kiln.width,
                "height": self.kiln.height,
                "estimates": {
                    f"{x},{y}": v for (x, y), v in sorted(self.kiln.estimates.items())
                },
                "missing_estimate_cells": [
                    list(c)
                    for x in range(self.kiln.width)
                    for y in range(self.kiln.height)
                    for c in [(x, y)]
                    if c not in self.kiln.estimates
                ],
                "bounds": [
                    {"level": b.level, "min_reading": b.min_reading}
                    for b in sorted(self.kiln.bounds, key=lambda b: b.level)
                ],
                "pieces": [
                    {
                        "piece_id": p.piece_id,
                        "author": p.author,
                        "glaze": p.glaze,
                        "witness_type": p.witness_type,
                        "min_level": p.min_level,
                        "shape": [list(c) for c in p.shape],
                        "allowed_orientations": p.allowed_orientations,
                        "candidate_cells": [
                            list(c) for c in self.kiln.candidate_cells[p.piece_id]
                        ],
                    }
                    for p in sorted(self.kiln.pieces.values(), key=lambda p: p.piece_id)
                ],
                "author_quotas": self.kiln.author_quotas,
                "glaze_incompat": {
                    k: sorted(v) for k, v in self.kiln.glaze_incompat.items()
                },
                "candidate_placements": [
                    gp.to_dict()
                    for gp in sorted(
                        self.kiln.graded_placements.values(),
                        key=lambda g: g.placement.placement_id,
                    )
                ],
            }
