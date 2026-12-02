"""巡展预订领域模型（纯标准库 dataclass）。

时间一律为整数模拟时钟时刻（只向前推进）。等级沿用拼炉服务的约定：
整数越大等级越高，``UNKNOWN`` 表示未知/失效，不满足任何最低等级要求。

核心概念：
- ``Venue``：展馆（同时也是器物初始库位与归还地点）。
- ``Artifact``：巡展库存器物，带初始库位、可调拨时刻与自身外借门槛。
- ``BoothSpec``：馆方预订中的一个展位，列出可接受器物 ID 与最低实测等级。
- ``Booking``：馆方提交的预订（编号、展馆、整数取件/应还时刻、展位清单）。
- ``TourLoan``：交接成功后逐件生成的现有外借凭证（冻结当时实测等级）。
- ``TourTrace``：读数订正触发的原凭证追查单（比较基准为凭证冻结等级）。
- ``GradeCorrection`` / ``TourEvent``：有号等级订正与全局处理顺序流水。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .models import UNKNOWN

#: 预订生命周期状态。
BOOKING_PENDING = "pending"          # 已受理、尚未交接（可调整/取消/重排）
BOOKING_HANDED = "handed_over"      # 已在取件时刻整套交接
BOOKING_CANCELLED = "cancelled"    # 尚未交接时被取消
BOOKING_EXPIRED = "expired"         # 取件时刻已过仍未交接（缺件单/未交接单失效）
BOOKING_REJECTED = "rejected"       # 受理闸门未通过（未进入排程）

#: 器物库存状态（由是否存在未归还凭证推导，另存归还库位/时刻）。
STOCK_IN = "in_stock"
STOCK_ON_LOAN = "on_loan"


@dataclass(frozen=True)
class Venue:
    venue_id: str
    name: str


@dataclass(frozen=True)
class Artifact:
    """一件巡展器物的静态档案与模拟实测基准。

    initial_venue: 初始库位（展馆库房 ID）。
    ready_at: 可调拨时刻——从该时刻起才可从初始库位调出。
    loan_min_level: 器物自身的外借门槛（交接时还须达到它）。
    base_level: 初始实测等级（整数或 UNKNOWN）；后续订正在此基础上演进。
    """

    artifact_id: str
    name: str
    initial_venue: str
    ready_at: int
    loan_min_level: int
    base_level: object


@dataclass(frozen=True)
class BoothSpec:
    """一个展位的配器要求。

    acceptable: 可接受的器物 ID 白名单（按提交顺序保留，去重由解析层保证）。
    min_grade: 该展位要求的最低实测等级。
    """

    booth_id: str
    acceptable: Tuple[str, ...]
    min_grade: int


@dataclass
class Booking:
    """馆方预订（运行时实体，方案与状态由服务层维护）。"""

    booking_id: str
    venue: str
    pickup_at: int
    due_at: int
    booths: List[BoothSpec]
    accepted_seq: int
    status: str = BOOKING_PENDING
    created_event: int = 0
    handed_at: Optional[int] = None
    handover_event: Optional[int] = None
    #: 当前方案：booth_id -> artifact_id（仅整套配齐时有全部展位）
    assignment: Dict[str, str] = field(default_factory=dict)
    complete: bool = False
    #: 缺件/不可行解释（每个未落实展位一条）
    shortages: List[dict] = field(default_factory=list)
    reject_reason: Optional[str] = None

    def booth(self, booth_id: str) -> Optional[BoothSpec]:
        for b in self.booths:
            if b.booth_id == booth_id:
                return b
        return None


@dataclass
class Assignment:
    """全局方案中的一条展位用件安排（含接续物流信息）。"""

    booking_id: str
    booth_id: str
    artifact_id: str
    venue: str
    pickup_at: int
    due_at: int
    #: 该器物上一段供给结束时刻（初始可调拨时刻 / 上次应还时刻 / 实际归还时刻）
    source_free_at: int
    #: 上一段所在库位
    source_venue: str
    #: 从 source 到本展馆的配置调拨时长
    transfer_minutes: int
    #: 到达本展馆时刻 = source_free_at + transfer_minutes（同馆为 0 调拨）
    arrival_at: int

    @property
    def logistics_ok(self) -> bool:
        return self.arrival_at <= self.pickup_at

    def to_dict(self) -> dict:
        return {
            "booking_id": self.booking_id,
            "booth_id": self.booth_id,
            "artifact_id": self.artifact_id,
            "venue": self.venue,
            "pickup_at": self.pickup_at,
            "due_at": self.due_at,
            "source_free_at": self.source_free_at,
            "source_venue": self.source_venue,
            "transfer_minutes": self.transfer_minutes,
            "arrival_at": self.arrival_at,
            "logistics_ok": self.logistics_ok,
        }


@dataclass
class Plan:
    """一次全局重排的最优方案与可解释目标值。"""

    assignments: Tuple[Assignment, ...]
    complete_ids: Tuple[str, ...]
    objective_sets: int
    priority_key: Tuple[int, ...]
    retention: int
    tie_key: Tuple[Tuple[str, str, str], ...]
    #: booking_id -> 缺件解释列表
    shortages: Dict[str, List[dict]] = field(default_factory=dict)
    #: 参与本次求解的受理顺序（booking_id 按 accepted_seq）
    accept_order: Tuple[str, ...] = ()

    def assignment_map(self) -> Dict[Tuple[str, str], str]:
        return {(a.booking_id, a.booth_id): a.artifact_id for a in self.assignments}

    def to_dict(self) -> dict:
        return {
            "complete_booking_ids": list(self.complete_ids),
            "objective_sets": self.objective_sets,
            "priority_key": list(self.priority_key),
            "retention": self.retention,
            "tie_break_key": [list(t) for t in self.tie_key],
            "accept_order": list(self.accept_order),
            "assignments": [a.to_dict() for a in self.assignments],
            "shortages": self.shortages,
            "note": (
                "优化字典序：配齐套数最多 → 较早受理预订优先保住 → "
                "保留上一次展位用件最多 → (预订,展位,器物) 键最小。"
            ),
        }


@dataclass
class GradeCorrection:
    """对单件巡展器物实测等级的有号订正（与拼炉服务订正同构）。"""

    seq: int
    artifact_id: str
    kind: str  # "delta" | "set" | "nullify"
    value: Optional[int]
    reason: str


@dataclass
class TourLoan:
    """巡展交接产生的现有外借凭证（一件器物一张）。"""

    loan_id: str
    booking_id: str
    booth_id: str
    artifact_id: str
    venue: str
    pickup_at: int
    due_at: int
    frozen_level: object
    created_event: int
    returned_at: Optional[int] = None
    return_venue: Optional[str] = None
    return_event: Optional[int] = None

    def to_dict(self) -> dict:
        return {
            "loan_id": self.loan_id,
            "kind": "tour_exhibition",
            "booking_id": self.booking_id,
            "booth_id": self.booth_id,
            "piece_id": self.artifact_id,
            "artifact_id": self.artifact_id,
            "venue": self.venue,
            "pickup_at": self.pickup_at,
            "due_at": self.due_at,
            "frozen_level": self.frozen_level,
            "created_event": self.created_event,
            "returned_at": self.returned_at,
            "return_venue": self.return_venue,
            "returned": self.returned_at is not None,
        }


@dataclass
class TourTrace:
    """订正对原外借凭证触发的追查单。"""

    trace_id: str
    loan_id: str
    booking_id: str
    artifact_id: str
    frozen_level: object
    new_level: object
    correction_seq: int
    reason: str

    def to_dict(self) -> dict:
        return {
            "trace_id": self.trace_id,
            "loan_id": self.loan_id,
            "booking_id": self.booking_id,
            "artifact_id": self.artifact_id,
            "frozen_level": self.frozen_level,
            "new_level": self.new_level,
            "correction_seq": self.correction_seq,
            "reason": self.reason,
        }


@dataclass
class TourEvent:
    """全局处理顺序流水：所有变更在同一把锁内按序追加。"""

    seq: int
    type: str
    clock: int
    detail: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"seq": self.seq, "type": self.type, "clock": self.clock, "detail": self.detail}
