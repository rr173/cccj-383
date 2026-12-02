"""巡展预订应用服务。

线程模型与拼炉服务一致：所有状态变更与需要一致快照的读取都在同一把
可重入锁内完成；每个变更追加一条带连续序号的 :class:`TourEvent`，
因此并发的预订/交接/归还/订正结果必然对应同一个可解释的串行处理顺序。

业务规则落点：
- 模拟时钟只向前推进；取件不得早于当前时刻，应还严格晚于取件；
- 新预订只有在“自己 + 当前已配齐预订”联合可配齐时才受理，联合求解可一起换件；
- 退订/时钟推进/实测等级订正/实际归还后，为未交接且未错过取件时刻的预订重排；
- 重排目标 = 套数最多 → 较早受理优先 → 保留上次用件最多 → ID 字典序最小；
- 缺件单持续有效，取件时刻过去（clock > pickup）才失效；
- 交接在预约取件时刻按当前库存与等级整套原子执行，失败整套不动；
- 成功后逐件生成外借凭证；订正按凭证冻结等级开追查，不重复开单；
- 归还按件确认，重复归还/交接不再开凭证或释放库存。
"""

from __future__ import annotations

import copy
import threading
import uuid
from dataclasses import asdict
from typing import Dict, List, Optional, Tuple

from .deposit import (
    DepositConfig,
    DepositLedger,
    VoucherReservation,
)
from .service import ApiError
from .tour_data import TourWorld, build_tour_world
from .tour_models import (
    BOOKING_CANCELLED,
    BOOKING_EXPIRED,
    BOOKING_HANDED,
    BOOKING_PENDING,
    BOOKING_REJECTED,
    STOCK_ON_LOAN,
    UNKNOWN,
    Assignment,
    Booking,
    BoothSpec,
    GradeCorrection,
    Plan,
    TourEvent,
    TourLoan,
    TourTrace,
)
from .tour_scheduler import TourScheduler, candidate_check
from .tour_store import SNAPSHOT_FORMAT, RequestRecord, TourStore, fingerprint


class TourService:
    def __init__(
        self,
        world: Optional[TourWorld] = None,
        deposit_config: Optional[DepositConfig] = None,
        data_dir: Optional[str] = None,
    ) -> None:
        self.world = world or build_tour_world()
        self._lock = threading.RLock()
        self.scheduler = TourScheduler(self.world)

        # 本地数据目录（可选）：配置后所有变更按“单快照原子替换”持久化，
        # 重启时从同一目录恢复全部巡展/保证金/请求记录。
        self.store = TourStore(data_dir) if data_dir else None
        #: 请求号 -> 首次处理记录（幂等回放与同号内容冲突拒绝）
        self.requests: Dict[str, RequestRecord] = {}
        #: 保证金账本；None 表示未启用保证金（保持原有纯巡展用法）。
        self.deposit: Optional[DepositLedger] = None

        self.bookings: Dict[str, Booking] = {}
        self.submission_order: List[str] = []
        self.loans: Dict[str, TourLoan] = {}
        self.traces: List[TourTrace] = []
        self.corrections: List[GradeCorrection] = []
        self.events: List[TourEvent] = []

        self.plan: Optional[Plan] = None
        self._event_seq = 0
        self._correction_seq = 0
        self._accept_seq = 0
        #: 器物实际在库时的库位与入库时刻（初始为初始库位 + 可调拨时刻）。
        self._stock: Dict[str, Tuple[str, int]] = {
            aid: (a.initial_venue, a.ready_at) for aid, a in self.world.artifacts.items()
        }

        if self.store is not None:
            snapshot = self.store.load_snapshot()
            if snapshot is not None:
                self._restore_snapshot(snapshot, deposit_config)
            else:
                if deposit_config is not None:
                    self.deposit = DepositLedger(deposit_config)
                self._persist_locked()
        elif deposit_config is not None:
            self.deposit = DepositLedger(deposit_config)

    # ------------------------------------------------------------------
    # 持久化快照与请求号幂等
    # ------------------------------------------------------------------
    def _persist_locked(self) -> None:
        """把当前完整状态原子写入数据目录；未配置数据目录时为空操作。

        必须在持有 ``self._lock`` 的变更路径末尾调用（构造期单线程除外）。
        """
        if self.store is None:
            return
        self.store.save_snapshot(self._snapshot_locked())

    def _snapshot_locked(self) -> dict:
        return {
            "format": SNAPSHOT_FORMAT,
            "world_id": self.world.world_id,
            "now": self.world.now,
            "counters": {
                "event_seq": self._event_seq,
                "correction_seq": self._correction_seq,
                "accept_seq": self._accept_seq,
            },
            "submission_order": list(self.submission_order),
            "stock": {aid: [venue, since] for aid, (venue, since) in self._stock.items()},
            "bookings": [asdict(b) for b in self.bookings.values()],
            "loans": [asdict(l) for l in self.loans.values()],
            "traces": [asdict(t) for t in self.traces],
            "corrections": [asdict(c) for c in self.corrections],
            "events": [asdict(e) for e in self.events],
            "plan": self._plan_to_state(self.plan),
            "requests": [r.to_dict() for r in self.requests.values()],
            "deposit": self.deposit.to_state() if self.deposit is not None else None,
        }

    def _plan_to_state(self, plan: Optional[Plan]) -> Optional[dict]:
        if plan is None:
            return None
        return {
            "assignments": [asdict(a) for a in plan.assignments],
            "complete_ids": list(plan.complete_ids),
            "objective_sets": plan.objective_sets,
            "priority_key": list(plan.priority_key),
            "retention": plan.retention,
            "tie_key": [list(t) for t in plan.tie_key],
            "shortages": plan.shortages,
            "accept_order": list(plan.accept_order),
        }

    def _plan_from_state(self, raw: Optional[dict]) -> Optional[Plan]:
        if raw is None:
            return None
        assignments = tuple(Assignment(**a) for a in raw.get("assignments", []))
        return Plan(
            assignments=assignments,
            complete_ids=tuple(raw.get("complete_ids", [])),
            objective_sets=raw.get("objective_sets", 0),
            priority_key=tuple(raw.get("priority_key", [])),
            retention=raw.get("retention", 0),
            tie_key=tuple(tuple(t) for t in raw.get("tie_key", [])),
            shortages=raw.get("shortages", {}),
            accept_order=tuple(raw.get("accept_order", [])),
        )

    def _restore_snapshot(self, snap: dict, config_arg: Optional[DepositConfig]) -> None:
        if snap.get("world_id") != self.world.world_id:
            raise ValueError(
                f"数据目录快照属于世界 {snap.get('world_id')}，当前服务世界为 {self.world.world_id}，拒绝恢复"
            )
        self.world.now = int(snap.get("now", self.world.now))
        counters = snap.get("counters", {})
        self._event_seq = int(counters.get("event_seq", 0))
        self._correction_seq = int(counters.get("correction_seq", 0))
        self._accept_seq = int(counters.get("accept_seq", 0))
        self.submission_order = list(snap.get("submission_order", []))
        self._stock = {
            aid: (list(pair)[0], list(pair)[1])
            for aid, pair in snap.get("stock", {}).items()
        }
        self.bookings = {}
        for bd in snap.get("bookings", []):
            booths = [
                BoothSpec(
                    booth_id=xb["booth_id"],
                    acceptable=tuple(xb["acceptable"]),
                    min_grade=int(xb["min_grade"]),
                )
                for xb in bd.get("booths", [])
            ]
            booking = Booking(
                booking_id=bd["booking_id"],
                venue=bd["venue"],
                pickup_at=int(bd["pickup_at"]),
                due_at=int(bd["due_at"]),
                booths=booths,
                accepted_seq=int(bd.get("accepted_seq", 0) or 0),
                status=bd.get("status", BOOKING_PENDING),
                created_event=bd.get("created_event"),
                handed_at=bd.get("handed_at"),
                handover_event=bd.get("handover_event"),
                assignment=dict(bd.get("assignment", {})),
                complete=bool(bd.get("complete", False)),
                shortages=list(bd.get("shortages", [])),
                reject_reason=bd.get("reject_reason"),
            )
            self.bookings[booking.booking_id] = booking
        self.loans = {ld["loan_id"]: TourLoan(**ld) for ld in snap.get("loans", [])}
        self.traces = [TourTrace(**td) for td in snap.get("traces", [])]
        self.corrections = [GradeCorrection(**cd) for cd in snap.get("corrections", [])]
        self.events = [TourEvent(**ed) for ed in snap.get("events", [])]
        self.plan = self._plan_from_state(snap.get("plan"))
        self.requests = {
            rd["request_id"]: RequestRecord.from_dict(rd) for rd in snap.get("requests", [])
        }
        deposit_state = snap.get("deposit")
        if deposit_state is not None:
            ledger = DepositLedger.from_state(deposit_state)
            if config_arg is not None and config_arg.canonical_json() != ledger.config.canonical_json():
                raise ValueError(
                    "传入的保证金配置与数据目录中已确认的配置不一致；"
                    "请使用同一 deposit 配置目录/文件重启，或更换空数据目录"
                )
            self.deposit = ledger
        elif config_arg is not None:
            # 旧版巡展数据目录 + 新保证金配置：以配置启用保证金并补存快照。
            self.deposit = DepositLedger(config_arg)

    # ------------------------------------------------------------------
    # 请求号幂等
    # ------------------------------------------------------------------
    def _idem_check(
        self, request_id: Optional[str], operation: str, content: dict
    ) -> Optional[RequestRecord]:
        """锁内调用：无请求号返回 None；同号同内容返回历史记录；同号异内容拒绝。"""
        if request_id is None:
            return None
        if not isinstance(request_id, str) or not request_id.strip():
            raise ApiError(400, "BAD_REQUEST_ID", "request_id 必须是非空字符串")
        request_id = request_id.strip()
        fp = fingerprint(operation, content)
        record = self.requests.get(request_id)
        if record is not None:
            if record.operation != operation or record.fingerprint != fp:
                raise ApiError(
                    409,
                    "REQUEST_ID_CONFLICT",
                    f"请求号 {request_id} 已用于操作 {record.operation}，"
                    "相同请求号不得更改操作或业务内容",
                    extra={
                        "request_id": request_id,
                        "previous_operation": record.operation,
                        "previous_fingerprint": record.fingerprint,
                        "current_operation": operation,
                        "current_fingerprint": fp,
                    },
                )
            return record
        return RequestRecord(
            request_id=request_id,
            operation=operation,
            fingerprint=fp,
            status=0,
            response={},
            error=False,
        )

    @staticmethod
    def _idem_replay(record: RequestRecord) -> dict:
        if record.error:
            raise ApiError(
                record.status,
                record.code or "INTERNAL",
                record.detail or "原请求失败",
                extra=record.extra,
            )
        return copy.deepcopy(record.response)

    def _idem_run(self, request_id: Optional[str], operation: str, content: dict, action):
        """在同一把锁内执行幂等操作：查流水 → 执行业务 → 记录结果 → 持久化。

        ``action`` 是无参可调用对象，返回可 JSON 序列化的结果字典。
        业务抛出 :class:`ApiError` 时同样把原错误（含结构化 extra）记入流水，
        使同号重送得到原业务结果。
        """
        record = self._idem_check(request_id, operation, content)
        if record is not None and record.status != 0:
            return self._idem_replay(record)
        pending = record  # 新请求的占位记录（status==0）；None 表示未带请求号
        try:
            result = action()
        except ApiError as exc:
            if pending is not None:
                self.requests[pending.request_id] = RequestRecord(
                    request_id=pending.request_id,
                    operation=operation,
                    fingerprint=pending.fingerprint,
                    status=exc.status,
                    response=exc.to_dict(),
                    error=True,
                    code=exc.code,
                    detail=exc.detail,
                    extra=exc.extra,
                    seq=self._event_seq,
                    clock=self.world.now,
                )
                self._persist_locked()
            else:
                self._persist_locked()
            raise
        if pending is not None:
            self.requests[pending.request_id] = RequestRecord(
                request_id=pending.request_id,
                operation=operation,
                fingerprint=pending.fingerprint,
                status=200,
                response=result,
                error=False,
                seq=self._event_seq,
                clock=self.world.now,
            )
        self._persist_locked()
        return result

    # ------------------------------------------------------------------
    # 基础工具
    # ------------------------------------------------------------------
    @property
    def now(self) -> int:
        return self.world.now

    def _emit(self, event_type: str, detail: Optional[dict] = None) -> int:
        self._event_seq += 1
        self.events.append(
            TourEvent(seq=self._event_seq, type=event_type, clock=self.world.now, detail=detail or {})
        )
        return self._event_seq

    def _require_booking(self, booking_id: str) -> Booking:
        b = self.bookings.get(booking_id)
        if b is None:
            raise ApiError(404, "BOOKING_NOT_FOUND", f"不存在预订 {booking_id}")
        return b

    def _require_artifact(self, artifact_id: str):
        a = self.world.artifacts.get(artifact_id)
        if a is None:
            raise ApiError(404, "ARTIFACT_NOT_FOUND", f"巡展库存中不存在器物 {artifact_id}")
        return a

    def _effective_level(self, artifact_id: str) -> object:
        """按该器物全部有号订正顺序计算当前实测等级（与拼炉订正同构）。"""
        artifact = self.world.artifacts[artifact_id]
        current = artifact.base_level
        for c in self.corrections:
            if c.artifact_id != artifact_id:
                continue
            if c.kind == "nullify":
                current = UNKNOWN
            elif current == UNKNOWN:
                if c.kind == "set":
                    current = c.value
            elif c.kind == "delta":
                current = current + c.value  # type: ignore[operator]
            elif c.kind == "set":
                current = c.value
        return current

    def _active_loan(self, artifact_id: str) -> Optional[TourLoan]:
        for loan in self.loans.values():
            if loan.artifact_id == artifact_id and loan.returned_at is None:
                return loan
        return None

    def _fixed_state(self, artifact_id: str) -> Optional[Tuple[int, str]]:
        """器物当前对未来排程而言的供给段状态。

        - 有未归还凭证：未逾期可按应还时刻/借馆接续；到期未还供给断开（None）；
        - 否则按实际归还库位与归还时刻（或初始库位与可调拨时刻）。
        """
        loan = self._active_loan(artifact_id)
        if loan is not None:
            if self.world.now > loan.due_at:
                return None  # 到期未还：这项供给断开
            return (loan.due_at, loan.venue)
        venue, since = self._stock[artifact_id]
        return (since, venue)

    def _plan_map(self) -> Dict[Tuple[str, str], str]:
        if self.plan is None:
            return {}
        return self.plan.assignment_map()

    def _pending_bookings(self) -> List[Booking]:
        return [b for b in self.bookings.values() if b.status == BOOKING_PENDING]

    def _solve(self, bookings: List[Booking], previous: Dict[Tuple[str, str], str]) -> Plan:
        fixed = {aid: self._fixed_state(aid) for aid in self.world.artifacts}
        return self.scheduler.solve(
            now=self.world.now,
            bookings=bookings,
            grade_of=self._effective_level,
            fixed_state=fixed,
            previous=previous,
        )

    def _commit_plan(self, plan: Plan) -> None:
        """把最优方案写回各预订的当前安排与缺件解释。"""
        self.plan = plan
        amap = plan.assignment_map()
        for b in self.bookings.values():
            if b.status != BOOKING_PENDING:
                continue
            b.assignment = {
                booth.booth_id: amap[(b.booking_id, booth.booth_id)]
                for booth in b.booths
                if (b.booking_id, booth.booth_id) in amap
            }
            b.complete = all(
                (b.booking_id, booth.booth_id) in amap for booth in b.booths
            )
            if b.complete:
                b.shortages = []
            else:
                b.shortages = self._shortages_for(b, plan)

    def _shortages_for(self, b: Booking, plan: Plan) -> List[dict]:
        """为未配齐预订逐展位生成可解释的缺件/冲突诊断。"""
        amap = plan.assignment_map()
        out: List[dict] = []
        for booth in b.booths:
            checks: List[dict] = []
            locally_feasible: List[str] = []
            for aid in booth.acceptable:
                level = self._effective_level(aid)
                ok, reasons, arrival = candidate_check(
                    self.world, level, self._fixed_state(aid), b, booth.booth_id, aid
                )
                check = {
                    "artifact_id": aid,
                    "artifact_name": self.world.artifacts[aid].name if aid in self.world.artifacts else None,
                    "measured_level": level,
                    "artifact_loan_min_level": self.world.artifacts[aid].loan_min_level
                    if aid in self.world.artifacts
                    else None,
                    "booth_min_grade": booth.min_grade,
                    "arrival_at": arrival,
                    "feasible_now": ok,
                    "reasons": reasons,
                }
                checks.append(check)
                if ok:
                    locally_feasible.append(aid)
            if not locally_feasible:
                code = "NO_FEASIBLE_ARTIFACT"
                detail = f"展位 {booth.booth_id} 的全部可接受器物均不满足当前等级/物流条件"
                allocated_to: Dict[str, str] = {}
            else:
                allocated_to = {
                    aid: f"{bid}/{bth}"
                    for (bid, bth), used_aid in amap.items()
                    if used_aid in locally_feasible
                }
                code = "NOT_COVERED_IN_OPTIMAL_PLAN"
                detail = (
                    f"展位 {booth.booth_id} 虽有 {locally_feasible} 可用器物，"
                    "但全局最优方案把资源优先用于套数更多/受理更早的预订"
                )
            out.append(
                {
                    "booth_id": booth.booth_id,
                    "code": code,
                    "detail": detail,
                    "locally_feasible": locally_feasible,
                    "allocated_to": allocated_to,
                    "candidate_checks": checks,
                }
            )
        return out

    def _replan_locked(self) -> Plan:
        return self._commit_plan(self._solve(self._pending_bookings(), self._plan_map()))

    # ------------------------------------------------------------------
    # 预订受理（含受理闸门与联合换件）
    # ------------------------------------------------------------------
    def submit_booking(self, payload: dict) -> dict:
        with self._lock:
            booking = self._parse_booking(payload)
            if booking.booking_id in self.bookings:
                raise ApiError(
                    409,
                    "BOOKING_EXISTS",
                    f"预订编号 {booking.booking_id} 已存在",
                )
            if booking.pickup_at < self.world.now:
                raise ApiError(
                    400,
                    "PICKUP_BEFORE_NOW",
                    f"取件时刻 {booking.pickup_at} 不得早于当前模拟时刻 {self.world.now}",
                )

            previous_map = self._plan_map()
            prev_complete = {
                b.booking_id
                for b in self._pending_bookings()
                if b.complete
            }
            provisional_seq = self._accept_seq + 1
            candidate = Booking(
                booking_id=booking.booking_id,
                venue=booking.venue,
                pickup_at=booking.pickup_at,
                due_at=booking.due_at,
                booths=booking.booths,
                accepted_seq=provisional_seq,
                status=BOOKING_PENDING,
            )
            plan = self._solve(self._pending_bookings() + [candidate], previous_map)
            new_complete = set(plan.complete_ids)

            if candidate.booking_id not in new_complete or not prev_complete.issubset(new_complete):
                candidate.status = BOOKING_REJECTED
                candidate.reject_reason = (
                    "新预订自身无法配齐，或受理后会导致当前已配齐预订无法全部配齐"
                )
                candidate.shortages = self._shortages_for(candidate, plan)
                self.bookings[candidate.booking_id] = candidate
                self.submission_order.append(candidate.booking_id)
                event_seq = self._emit(
                    "BOOKING_REJECTED",
                    {
                        "booking_id": candidate.booking_id,
                        "would_complete": sorted(new_complete),
                        "previously_complete": sorted(prev_complete),
                        "shortages": candidate.shortages,
                    },
                )
                candidate.created_event = event_seq
                self._persist_locked()
                raise ApiError(
                    409,
                    "BOOKING_NOT_FEASIBLE",
                    "受理闸门未通过：新预订与当前已配齐预订无法联合配齐",
                    extra={
                        "booking_id": candidate.booking_id,
                        "would_complete": sorted(new_complete),
                        "previously_complete": sorted(prev_complete),
                        "shortages": candidate.shortages,
                        "event_seq": event_seq,
                    },
                )

            # 受理：分配正式受理序号（与临时序号一致），提交联合最优方案。
            self._accept_seq += 1
            candidate.accepted_seq = self._accept_seq
            event_seq = self._emit(
                "BOOKING_ACCEPTED",
                {
                    "booking_id": candidate.booking_id,
                    "accepted_seq": candidate.accepted_seq,
                    "venue": candidate.venue,
                    "pickup_at": candidate.pickup_at,
                    "due_at": candidate.due_at,
                    "booth_count": len(candidate.booths),
                },
            )
            candidate.created_event = event_seq
            self.bookings[candidate.booking_id] = candidate
            self.submission_order.append(candidate.booking_id)
            self._commit_plan(plan)
            self._persist_locked()
            return {"booking": self.booking_view(candidate), "plan": self.plan_view()}

    def _parse_booking(self, payload: dict) -> Booking:
        bid = payload.get("booking_id")
        venue = payload.get("venue")
        pickup = payload.get("pickup_at")
        due = payload.get("due_at")
        raw_booths = payload.get("booths")
        if not isinstance(bid, str) or not bid.strip():
            raise ApiError(400, "MISSING_FIELDS", "需要非空字符串 booking_id")
        if not isinstance(venue, str) or venue not in self.world.venues:
            raise ApiError(400, "BAD_VENUE", f"venue 必须是已配置展馆之一：{sorted(self.world.venues)}")
        if not isinstance(pickup, int) or isinstance(pickup, bool):
            raise ApiError(400, "BAD_TIME", "pickup_at 必须是整数时刻")
        if not isinstance(due, int) or isinstance(due, bool):
            raise ApiError(400, "BAD_TIME", "due_at 必须是整数时刻")
        if due <= pickup:
            raise ApiError(400, "BAD_TIME_RANGE", f"应还时刻 {due} 须晚于取件时刻 {pickup}")
        if not isinstance(raw_booths, list) or not raw_booths:
            raise ApiError(400, "MISSING_FIELDS", "booths 必须是非空数组，每个展位至少需要一件器物")
        booths: List[BoothSpec] = []
        seen_booth: set = set()
        for raw in raw_booths:
            if not isinstance(raw, dict):
                raise ApiError(400, "BAD_BOOTH", "每个展位必须是对象 {booth_id, acceptable, min_grade}")
            booth_id = raw.get("booth_id")
            if not isinstance(booth_id, str) or not booth_id.strip():
                raise ApiError(400, "BAD_BOOTH", "展位需要非空 booth_id")
            if booth_id in seen_booth:
                raise ApiError(400, "DUP_BOOTH", f"预订内展位编号重复：{booth_id}")
            seen_booth.add(booth_id)
            acceptable = raw.get("acceptable")
            min_grade = raw.get("min_grade")
            if not isinstance(acceptable, list) or not acceptable:
                raise ApiError(400, "BAD_BOOTH", f"展位 {booth_id} 的 acceptable 必须是非空器物 ID 数组")
            if not all(isinstance(a, str) and a for a in acceptable):
                raise ApiError(400, "BAD_BOOTH", f"展位 {booth_id} 的 acceptable 必须都是非空器物 ID")
            if not isinstance(min_grade, int) or isinstance(min_grade, bool) or min_grade < 0:
                raise ApiError(400, "BAD_GRADE", f"展位 {booth_id} 的 min_grade 必须是非负整数")
            uniq = tuple(dict.fromkeys(acceptable))
            for aid in uniq:
                if aid not in self.world.artifacts:
                    raise ApiError(400, "UNKNOWN_ARTIFACT", f"展位 {booth_id} 引用了不存在的器物 {aid}")
            booths.append(BoothSpec(booth_id=booth_id, acceptable=uniq, min_grade=min_grade))
        return Booking(
            booking_id=bid.strip(),
            venue=venue,
            pickup_at=pickup,
            due_at=due,
            booths=booths,
            accepted_seq=0,
        )

    # ------------------------------------------------------------------
    # 取消
    # ------------------------------------------------------------------
    def cancel_booking(self, booking_id: str) -> dict:
        with self._lock:
            b = self._require_booking(booking_id)
            if b.status == BOOKING_CANCELLED:
                raise ApiError(409, "ALREADY_CANCELLED", f"预订 {booking_id} 已取消")
            if b.status == BOOKING_HANDED:
                raise ApiError(409, "BOOKING_HANDED_OVER", f"预订 {booking_id} 已整套交接，不能取消")
            if b.status == BOOKING_EXPIRED:
                raise ApiError(409, "BOOKING_EXPIRED", f"预订 {booking_id} 已错过取件时刻并失效")
            if b.status == BOOKING_REJECTED:
                raise ApiError(409, "BOOKING_REJECTED", f"预订 {booking_id} 未被受理，无需取消")
            b.status = BOOKING_CANCELLED
            b.complete = False
            b.assignment = {}
            b.shortages = []
            self._emit(
                "BOOKING_CANCELLED",
                {"booking_id": booking_id, "venue": b.venue, "pickup_at": b.pickup_at},
            )
            self._replan_locked()
            self._persist_locked()
            return {"booking": self.booking_view(b), "plan": self.plan_view()}

    # ------------------------------------------------------------------
    # 模拟时钟（只向前）+ 过期失效 + 重排
    # ------------------------------------------------------------------
    def advance_clock(self, to: Optional[int] = None, by: Optional[int] = None) -> dict:
        with self._lock:
            if to is not None:
                if not isinstance(to, int) or isinstance(to, bool):
                    raise ApiError(400, "BAD_CLOCK", "to 必须是整数时刻")
                target = to
            elif by is not None:
                if not isinstance(by, int) or isinstance(by, bool) or by <= 0:
                    raise ApiError(400, "BAD_CLOCK", "by 必须是正整数")
                target = self.world.now + by
            else:
                raise ApiError(400, "BAD_CLOCK", "需要 {\"to\": 整数} 或 {\"by\": 正整数}")
            if target < self.world.now:
                raise ApiError(
                    400,
                    "CLOCK_ONLY_FORWARD",
                    f"模拟时钟只向前推进：当前 {self.world.now}，目标 {target} 更小",
                )
            old = self.world.now
            self.world.now = target
            expired: List[str] = []
            for b in self._pending_bookings():
                # 取件时刻过去（严格大于）才失效；恰在取件时刻仍可交接。
                if b.pickup_at < target:
                    b.status = BOOKING_EXPIRED
                    b.complete = False
                    b.assignment = {}
                    b.shortages = []
                    expired.append(b.booking_id)
            event_seq = self._emit(
                "CLOCK_ADVANCED",
                {"from": old, "to": target, "expired": expired},
            )
            plan = self._replan_locked()
            self._persist_locked()
            return {
                "clock": target,
                "from_clock": old,
                "expired_bookings": expired,
                "event_seq": event_seq,
                "plan": self._plan_view(plan),
            }

    # ------------------------------------------------------------------
    # 实测等级有号订正 → 重排 + 原凭证追查
    # ------------------------------------------------------------------
    def apply_grade_correction(
        self, artifact_id: str, kind: str, value: Optional[int], reason: str
    ) -> dict:
        with self._lock:
            self._require_artifact(artifact_id)
            if kind not in ("delta", "set", "nullify"):
                raise ApiError(400, "BAD_CORRECTION_KIND", "kind 须为 delta/set/nullify")
            if kind in ("delta", "set") and (not isinstance(value, int) or isinstance(value, bool)):
                raise ApiError(400, "BAD_CORRECTION_VALUE", f"{kind} 订正必须给整数 value")
            if kind == "nullify":
                value = None
            self._correction_seq += 1
            seq = self._correction_seq
            correction = GradeCorrection(
                seq=seq, artifact_id=artifact_id, kind=kind, value=value, reason=reason or ""
            )
            self.corrections.append(correction)
            event_seq = self._emit(
                "GRADE_CORRECTED",
                {
                    "seq": seq,
                    "artifact_id": artifact_id,
                    "kind": kind,
                    "value": value,
                    "reason": correction.reason,
                    "new_level": self._effective_level(artifact_id),
                },
            )
            traces_created = self._refresh_traces(artifact_id, seq)
            plan = self._replan_locked()
            self._persist_locked()
            return {
                "correction": self._correction_view(correction),
                "artifact": self.artifact_view(artifact_id),
                "traces_created": [t.to_dict() for t in traces_created],
                "plan": self._plan_view(plan),
                "event_seq": event_seq,
            }

    def _refresh_traces(self, artifact_id: str, correction_seq: int) -> List[TourTrace]:
        """对该器物的每张历史外借凭证按冻结等级比较开追查；同订正不重复。"""
        new_level = self._effective_level(artifact_id)
        created: List[TourTrace] = []
        for loan in self.loans.values():
            if loan.artifact_id != artifact_id:
                continue
            if any(t.loan_id == loan.loan_id and t.correction_seq == correction_seq for t in self.traces):
                continue
            frozen = loan.frozen_level
            triggered = new_level == UNKNOWN or (
                isinstance(new_level, int) and isinstance(frozen, int) and new_level < frozen
            )
            if not triggered:
                continue
            if new_level == UNKNOWN:
                reason = (
                    f"实测订正 {correction_seq} 号后等级变为未知，低于外借凭证 "
                    f"{loan.loan_id} 的冻结等级 {frozen}"
                )
            else:
                reason = (
                    f"实测订正 {correction_seq} 号后等级 {new_level} 低于外借凭证 "
                    f"{loan.loan_id} 的冻结等级 {frozen}"
                )
            trace = TourTrace(
                trace_id=f"TRACE-{uuid.uuid4().hex[:10]}",
                loan_id=loan.loan_id,
                booking_id=loan.booking_id,
                artifact_id=artifact_id,
                frozen_level=frozen,
                new_level=new_level,
                correction_seq=correction_seq,
                reason=reason,
            )
            self.traces.append(trace)
            created.append(trace)
        return created

    # ------------------------------------------------------------------
    # 整套交接：取件时刻、当前库存与等级；一次成功或整套不动
    # ------------------------------------------------------------------
    def handover(self, booking_id: str, request_id: Optional[str] = None) -> dict:
        """预约取件时刻整套原子交接；带 ``request_id`` 时走请求号幂等流水。"""
        with self._lock:
            return self._idem_run(
                request_id,
                "handover",
                {"booking_id": booking_id},
                lambda: self._handover_locked(booking_id),
            )

    def _loan_response(self, loan: TourLoan) -> dict:
        """凭证视图；启用保证金时附上交接时固定的押金条款与出资明细。"""
        view = loan.to_dict()
        if self.deposit is not None:
            terms = self.deposit.terms_view(loan.loan_id)
            if terms is not None:
                view["deposit"] = terms
        return view

    def _handover_locked(self, booking_id: str) -> dict:
        b = self._require_booking(booking_id)
        if b.status == BOOKING_HANDED:
            existing = [l for l in self.loans.values() if l.booking_id == booking_id]
            raise ApiError(
                409,
                "ALREADY_HANDED_OVER",
                f"预订 {booking_id} 已在时刻 {b.handed_at} 整套交接，"
                "重复交接不会再次生成凭证",
                extra={"loans": [self._loan_response(l) for l in existing]},
            )
        if b.status == BOOKING_CANCELLED:
            raise ApiError(409, "BOOKING_CANCELLED", f"预订 {booking_id} 已取消，不能交接")
        if b.status == BOOKING_EXPIRED:
            raise ApiError(409, "BOOKING_EXPIRED", f"预订 {booking_id} 取件时刻已过，已失效")
        if b.status == BOOKING_REJECTED:
            raise ApiError(409, "BOOKING_REJECTED", f"预订 {booking_id} 未受理，不能交接")
        if self.world.now < b.pickup_at:
            raise ApiError(
                400,
                "PICKUP_NOT_REACHED",
                f"当前时刻 {self.world.now} 早于预约取件时刻 {b.pickup_at}，"
                "请先推进模拟时钟",
            )

        amap = self._plan_map()
        assigned: Dict[str, str] = {}
        missing: List[str] = []
        for booth in b.booths:
            aid = amap.get((b.booking_id, booth.booth_id))
            if aid is None:
                missing.append(booth.booth_id)
            else:
                assigned[booth.booth_id] = aid
        if missing or not b.complete:
            raise ApiError(
                409,
                "NOT_FULLY_ARRANGED",
                f"预订 {booking_id} 尚未整套配齐，不能交接",
                extra={"missing_booths": missing, "shortages": b.shortages},
            )

        # ---- 原子预校验：当前实测等级 + 当前库存/调拨到位情况 ----
        failures: List[dict] = []
        for booth in b.booths:
            aid = assigned[booth.booth_id]
            artifact = self._require_artifact(aid)
            level = self._effective_level(aid)
            if level == UNKNOWN or not isinstance(level, int):
                failures.append(
                    {"booth_id": booth.booth_id, "artifact_id": aid, "code": "GRADE_UNKNOWN",
                     "detail": f"器物 {aid} 当前实测等级未知"}
                )
            else:
                if level < booth.min_grade:
                    failures.append(
                        {"booth_id": booth.booth_id, "artifact_id": aid,
                             "code": "BOOTH_MIN_GRADE_NOT_MET",
                             "detail": f"当前等级 {level} 低于展位要求 {booth.min_grade}"}
                    )
                if level < artifact.loan_min_level:
                    failures.append(
                        {"booth_id": booth.booth_id, "artifact_id": aid,
                             "code": "ARTIFACT_LOAN_THRESHOLD_NOT_MET",
                             "detail": f"当前等级 {level} 低于器物自身外借门槛 {artifact.loan_min_level}"}
                    )
            active_loan = self._active_loan(aid)
            if active_loan is not None:
                failures.append(
                    {"booth_id": booth.booth_id, "artifact_id": aid,
                     "code": "ARTIFACT_STILL_ON_LOAN",
                     "detail": f"器物 {aid} 仍有未归还凭证 {active_loan.loan_id}"
                               f"（借馆 {active_loan.venue}，应还 {active_loan.due_at}），"
                               "须先逐件确认归还"}
                )
            else:
                stock_venue, since = self._stock[aid]
                transfer = self.world.travel_minutes(stock_venue, b.venue)
                arrival = since + transfer
                if b.pickup_at < arrival:
                    failures.append(
                        {"booth_id": booth.booth_id, "artifact_id": aid,
                             "code": "TRANSFER_NOT_COMPLETE",
                             "detail": f"器物 {aid} 从 {stock_venue}（{since}）调拨至 {b.venue} "
                                       f"需 {transfer}，预计到达 {arrival}，晚于取件 {b.pickup_at}"}
                    )
        if failures:
            raise ApiError(
                409,
                "HANDOVER_NOT_FEASIBLE",
                "交接预校验失败：整套保持不动，未生成任何凭证、未释放/占用库存",
                extra={"failures": failures},
            )

        # ---- 保证金分担规划（纯计算）：按展位 ID 顺序、出资方 ID 顺序 ----
        # 任一件凑不齐都会在这里抛 DEPOSIT_FUNDING_INSUFFICIENT；
        # 规划不触碰账本，故与物理预校验一样保证“整套不动”。
        deposit_plans: Optional[List[VoucherReservation]] = None
        if self.deposit is not None:
            deposit_plans = self.deposit.plan_reservation(b, assigned)

        # 展位统一按展位 ID 顺序提交凭证与占款，使处理顺序与规则顺序一致、可复现。
        ordered_booths = sorted(b.booths, key=lambda booth: booth.booth_id)

        # ---- 提交：一次整套原子提交（事件 → 逐件凭证 → 保证金占款）----
        handover_detail: dict = {
            "booking_id": booking_id,
            "clock": self.world.now,
            "pickup_at": b.pickup_at,
            "venue": b.venue,
            "booth_artifacts": [
                {"booth_id": booth.booth_id, "artifact_id": assigned[booth.booth_id]}
                for booth in ordered_booths
            ],
        }
        if deposit_plans is not None:
            handover_detail["deposit"] = self.deposit.reservation_event_detail(deposit_plans)
        event_seq = self._emit("HANDOVER", handover_detail)

        vouchers: List[TourLoan] = []
        loan_id_by_booth: Dict[str, str] = {}
        for booth in ordered_booths:
            aid = assigned[booth.booth_id]
            frozen = self._effective_level(aid)
            loan = TourLoan(
                loan_id=f"LOAN-{uuid.uuid4().hex[:10]}",
                booking_id=b.booking_id,
                booth_id=booth.booth_id,
                artifact_id=aid,
                venue=b.venue,
                pickup_at=b.pickup_at,
                due_at=b.due_at,
                frozen_level=frozen,
                created_event=event_seq,
            )
            self.loans[loan.loan_id] = loan
            vouchers.append(loan)
            loan_id_by_booth[booth.booth_id] = loan.loan_id

        if self.deposit is not None and deposit_plans is not None:
            terms = self.deposit.commit_reservation(b.booking_id, deposit_plans, loan_id_by_booth)
            self._emit(
                "DEPOSIT_RESERVED",
                {
                    "booking_id": booking_id,
                    "voucher_terms": [
                        {
                            "loan_id": t.loan_id,
                            "booth_id": t.booth_id,
                            "artifact_id": t.artifact_id,
                            "deposit": t.deposit,
                            "late_fee_per_unit": t.late_fee_per_unit,
                            "allocations": [
                                {"funder_id": s.funder_id, "reserved_amount": s.reserved_amount}
                                for s in t.shares
                            ],
                        }
                        for t in terms
                    ],
                    "accounts": self.deposit.accounts_view()["accounts"],
                },
            )

        b.status = BOOKING_HANDED
        b.handed_at = self.world.now
        b.handover_event = event_seq
        # 交接后剩余待交接预订按“凭证化的固定供给段”重新对齐方案。
        self._replan_locked()
        return {
            "booking": self.booking_view(b),
            "loans": [self._loan_response(l) for l in vouchers],
            "plan": self.plan_view(),
            "event_seq": event_seq,
        }

    # ------------------------------------------------------------------
    # 逐件实际归还
    # ------------------------------------------------------------------
    def confirm_return(
        self, artifact_id: str, venue: Optional[str] = None, request_id: Optional[str] = None
    ) -> dict:
        with self._lock:
            return self._idem_run(
                request_id,
                "return",
                {"artifact_id": artifact_id, "venue": venue},
                lambda: self._confirm_return_locked(artifact_id, venue),
            )

    def _confirm_return_locked(self, artifact_id: str, venue: Optional[str]) -> dict:
        self._require_artifact(artifact_id)
        loan = self._active_loan(artifact_id)
        if loan is None:
            raise ApiError(
                409,
                "ALREADY_RETURNED",
                f"器物 {artifact_id} 没有未归还的巡展外借凭证；"
                "重复归还不会再次释放库存",
            )
        if venue is not None and venue != loan.venue:
            raise ApiError(
                409,
                "RETURN_VENUE_MISMATCH",
                f"器物 {artifact_id} 的交接展馆为 {loan.venue}，不能在 {venue} 确认归还",
            )
        event_seq = self._emit(
            "RETURN_CONFIRMED",
            {
                "artifact_id": artifact_id,
                "loan_id": loan.loan_id,
                "booking_id": loan.booking_id,
                "venue": loan.venue,
                "returned_at": self.world.now,
            },
        )
        loan.returned_at = self.world.now
        loan.return_venue = loan.venue
        loan.return_event = event_seq
        # 实际归还后按该展馆与归还时刻重建调拨供给；归还本身不动押金。
        self._stock[artifact_id] = (loan.venue, self.world.now)
        plan = self._replan_locked()
        return {
            "artifact": self.artifact_view(artifact_id),
            "loan": loan.to_dict(),
            "plan": self._plan_view(plan),
            "event_seq": event_seq,
        }

    # ------------------------------------------------------------------
    # 保证金：授权 / 验收 / 结算 / 查询
    # ------------------------------------------------------------------
    def _require_deposit(self) -> DepositLedger:
        if self.deposit is None:
            raise ApiError(
                409,
                "DEPOSIT_NOT_ENABLED",
                "本巡展服务未启用保证金结算：请以 --deposit-config 配置（或携带保证金快照的数据目录）启动",
            )
        return self.deposit

    def _validate_nonneg_int(self, value, label: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ApiError(400, "BAD_AMOUNT", f"{label} 必须是非负整数，收到 {value!r}")
        return value

    def authorize_booking(
        self, booking_id: str, funder_id: str, cap: int, request_id: Optional[str] = None
    ) -> dict:
        """出资方为指定预订设置授权上限（交接前；最后一次有效操作为准）。"""
        with self._lock:
            content = {"booking_id": booking_id, "funder_id": funder_id, "cap": cap}
            return self._idem_run(
                request_id,
                "authorize",
                content,
                lambda: self._authorize_locked(booking_id, funder_id, cap, request_id),
            )

    def _authorize_locked(
        self, booking_id: str, funder_id: str, cap, request_id: Optional[str]
    ) -> dict:
        ledger = self._require_deposit()
        b = self._require_booking(booking_id)
        if funder_id not in ledger.accounts:
            raise ApiError(404, "FUNDER_NOT_FOUND", f"不存在出资方模拟账户 {funder_id}")
        cap_value = self._validate_nonneg_int(cap, "授权上限 cap")
        if b.status != BOOKING_PENDING:
            raise ApiError(
                409,
                "AUTHORIZATION_BOOKING_NOT_PENDING",
                f"预订 {booking_id} 当前状态为 {b.status}，仅交接前的 pending 预订可设置/撤销授权",
            )
        event_seq = self._emit(
            "AUTHORIZATION_SET",
            {
                "booking_id": booking_id,
                "funder_id": funder_id,
                "cap": cap_value,
                "request_id": request_id,
            },
        )
        auth = ledger.set_authorization(
            booking_id, funder_id, cap_value, request_id or "", event_seq, self.world.now
        )
        return {"authorization": auth.to_view(ledger.funder_name(funder_id)),
                "accounts": ledger.accounts_view()}

    def revoke_authorization(
        self, booking_id: str, funder_id: str, request_id: Optional[str] = None
    ) -> dict:
        """出资方撤销对指定预订的授权（交接前；与设置上限同为最后一次有效操作）。"""
        with self._lock:
            content = {"booking_id": booking_id, "funder_id": funder_id}
            return self._idem_run(
                request_id,
                "revoke",
                content,
                lambda: self._revoke_locked(booking_id, funder_id, request_id),
            )

    def _revoke_locked(
        self, booking_id: str, funder_id: str, request_id: Optional[str]
    ) -> dict:
        ledger = self._require_deposit()
        b = self._require_booking(booking_id)
        if funder_id not in ledger.accounts:
            raise ApiError(404, "FUNDER_NOT_FOUND", f"不存在出资方模拟账户 {funder_id}")
        if b.status != BOOKING_PENDING:
            raise ApiError(
                409,
                "AUTHORIZATION_BOOKING_NOT_PENDING",
                f"预订 {booking_id} 当前状态为 {b.status}，仅交接前的 pending 预订可撤销授权",
            )
        event_seq = self._emit(
            "AUTHORIZATION_REVOKED",
            {"booking_id": booking_id, "funder_id": funder_id, "request_id": request_id},
        )
        auth = ledger.revoke_authorization(
            booking_id, funder_id, request_id or "", event_seq, self.world.now
        )
        return {"authorization": auth.to_view(ledger.funder_name(funder_id)),
                "accounts": ledger.accounts_view()}

    def register_inspection(
        self, loan_id: str, damage_amount: int, request_id: Optional[str] = None
    ) -> dict:
        """验收人员在归还后按凭证登记损伤金额；结算前可覆盖，最后一次有效为准。"""
        with self._lock:
            content = {"loan_id": loan_id, "damage_amount": damage_amount}
            return self._idem_run(
                request_id,
                "inspect",
                content,
                lambda: self._inspect_locked(loan_id, damage_amount, request_id),
            )

    def _inspect_locked(self, loan_id: str, damage_amount, request_id: Optional[str]) -> dict:
        ledger = self._require_deposit()
        loan = self.loans.get(loan_id)
        if loan is None:
            raise ApiError(404, "LOAN_NOT_FOUND", f"不存在外借凭证 {loan_id}")
        damage = self._validate_nonneg_int(damage_amount, "损伤金额 damage_amount")
        if loan.returned_at is None:
            raise ApiError(
                409,
                "LOAN_NOT_RETURNED",
                f"凭证 {loan_id} 对应器物尚未确认归还，归还后才能登记验收",
            )
        if ledger.settlement_for(loan_id) is not None:
            raise ApiError(
                409,
                "LOAN_SETTLED",
                f"凭证 {loan_id} 已结清，验收结果与出款结果固定，不能再提交验收",
                extra={"settlement": ledger.settlement_for(loan_id).to_view(ledger.funder_name)},
            )
        event_seq = self._emit(
            "INSPECTION_RECORDED",
            {
                "loan_id": loan_id,
                "booking_id": loan.booking_id,
                "artifact_id": loan.artifact_id,
                "damage_amount": damage,
            },
        )
        insp = ledger.add_inspection(
            loan_id, damage, request_id or "", event_seq, self.world.now
        )
        detail = ledger.loan_detail_view(loan)
        detail["artifact_name"] = self.world.artifacts[loan.artifact_id].name
        return {"inspection": insp.to_view(), "loan_deposit": detail}

    def settle_loan(self, loan_id: str, request_id: Optional[str] = None) -> dict:
        """财务按单张凭证结清：迟还费 + 损伤，最多扣足押金，按原出资顺序扣款退回。"""
        with self._lock:
            content = {"loan_id": loan_id}
            return self._idem_run(
                request_id,
                "settle",
                content,
                lambda: self._settle_locked(loan_id, request_id),
            )

    def _settle_locked(self, loan_id: str, request_id: Optional[str]) -> dict:
        ledger = self._require_deposit()
        loan = self.loans.get(loan_id)
        if loan is None:
            raise ApiError(404, "LOAN_NOT_FOUND", f"不存在外借凭证 {loan_id}")
        if loan.returned_at is None:
            raise ApiError(
                409,
                "LOAN_NOT_RETURNED",
                f"凭证 {loan_id} 对应器物尚未归还，不能结清",
            )
        inspection = ledger.latest_inspection(loan_id)
        if inspection is None:
            raise ApiError(
                409,
                "LOAN_NOT_INSPECTED",
                f"凭证 {loan_id} 尚未登记验收结果（损伤金额，0 表示无损），不能结清",
            )
        existing = ledger.settlement_for(loan_id)
        if existing is not None:
            raise ApiError(
                409,
                "LOAN_ALREADY_SETTLED",
                f"凭证 {loan_id} 已结清，结算回执与出款结果固定",
                extra={"settlement": existing.to_view(ledger.funder_name)},
            )
        event_seq = self._emit(
            "DEPOSIT_SETTLED",
            {"loan_id": loan_id, "booking_id": loan.booking_id, "artifact_id": loan.artifact_id},
        )
        receipt = ledger.settle(
            loan, inspection, request_id or "", event_seq, self.world.now
        )
        detail = ledger.loan_detail_view(loan)
        detail["artifact_name"] = self.world.artifacts[loan.artifact_id].name
        return {
            "settlement": receipt.to_view(ledger.funder_name),
            "loan_deposit": detail,
            "accounts": ledger.accounts_view(),
            "event_seq": event_seq,
        }

    # ------------------------------------------------------------------
    # 保证金查询视图
    # ------------------------------------------------------------------
    def deposit_config_view(self) -> dict:
        with self._lock:
            if self.deposit is None:
                return {"enabled": False, "note": "未启用保证金结算；原有巡展用法不受影响"}
            return self.deposit.config_view()

    def list_deposit_accounts(self) -> dict:
        with self._lock:
            return self._require_deposit().accounts_view()

    def get_deposit_account(self, funder_id: str) -> dict:
        with self._lock:
            return self._require_deposit().account_view(funder_id)

    def list_deposit_authorizations(self, booking_id: Optional[str] = None) -> dict:
        with self._lock:
            ledger = self._require_deposit()
            if booking_id is not None:
                self._require_booking(booking_id)
            return {
                "authorizations": [
                    a.to_view(ledger.funder_name(a.funder_id))
                    for a in ledger.list_authorizations(booking_id)
                ]
            }

    def deposit_booking_view(self, booking_id: str) -> dict:
        with self._lock:
            ledger = self._require_deposit()
            b = self._require_booking(booking_id)
            view = ledger.booking_deposit_view(b, list(self.loans.values()))
            for voucher in view["vouchers"]:
                voucher["artifact_name"] = self.world.artifacts[voucher["artifact_id"]].name
            return view

    def list_deposit_loans(self) -> dict:
        with self._lock:
            ledger = self._require_deposit()
            loans = sorted(self.loans.values(), key=lambda l: (l.booking_id, l.booth_id, l.loan_id))
            return {"loans": [ledger.loan_summary_view(l) for l in loans]}

    def get_deposit_loan(self, loan_id: str) -> dict:
        with self._lock:
            ledger = self._require_deposit()
            loan = self.loans.get(loan_id)
            if loan is None:
                raise ApiError(404, "LOAN_NOT_FOUND", f"不存在外借凭证 {loan_id}")
            view = ledger.loan_detail_view(loan)
            view["artifact_name"] = self.world.artifacts[loan.artifact_id].name
            return view

    # ------------------------------------------------------------------
    # 视图序列化
    # ------------------------------------------------------------------
    def clock_view(self) -> dict:
        with self._lock:
            return {
                "world_id": self.world.world_id,
                "now": self.world.now,
                "time_unit": "integer-tick",
                "clock_policy": "monotonic-only-forward",
            }

    def overview(self) -> dict:
        with self._lock:
            matrix = {
                f"{a}->{b}": self.world.travel_minutes(a, b)
                for a in self.world.venues for b in self.world.venues
            }
            return {
                **self.clock_view(),
                "deposit_enabled": self.deposit is not None,
                "venues": [
                    {"venue_id": v.venue_id, "name": v.name}
                    for v in sorted(self.world.venues.values(), key=lambda v: v.venue_id)
                ],
                "transfer_minutes": matrix,
                "artifacts": [self.artifact_view(aid) for aid in sorted(self.world.artifacts)],
                "counts": {
                    "bookings": len(self.bookings),
                    "pending": len(self._pending_bookings()),
                    "handed_over": sum(1 for b in self.bookings.values() if b.status == BOOKING_HANDED),
                    "active_loans": sum(1 for l in self.loans.values() if l.returned_at is None),
                    "loans": len(self.loans),
                    "traces": len(self.traces),
                    "events": len(self.events),
                },
            }

    def artifact_view(self, artifact_id: str) -> dict:
        a = self._require_artifact(artifact_id)
        level = self._effective_level(artifact_id)
        loan = self._active_loan(artifact_id)
        if loan is not None:
            if self.world.now > loan.due_at:
                inventory_status = "overdue_on_loan"
                location = loan.venue
                supply = {"state": "severed_until_return", "loan_id": loan.loan_id,
                          "due_at": loan.due_at, "venue": loan.venue}
            else:
                inventory_status = STOCK_ON_LOAN
                location = loan.venue
                supply = {"state": "on_loan", "loan_id": loan.loan_id,
                          "planned_free_at": loan.due_at, "venue": loan.venue}
        else:
            stock_venue, since = self._stock[artifact_id]
            inventory_status = "in_stock"
            location = stock_venue
            supply = {"state": "in_stock", "since": since, "venue": stock_venue}
        return {
            "artifact_id": a.artifact_id,
            "name": a.name,
            "initial_venue": a.initial_venue,
            "initial_venue_name": self.world.venue_name(a.initial_venue),
            "transfer_ready_at": a.ready_at,
            "artifact_loan_min_level": a.loan_min_level,
            "base_measured_level": a.base_level,
            "measured_level": level,
            "meets_own_loan_threshold": level != UNKNOWN
            and isinstance(level, int) and level >= a.loan_min_level,
            "inventory_status": inventory_status,
            "current_location": location,
            "supply": supply,
            "active_loan_id": loan.loan_id if loan is not None and loan.returned_at is None else None,
        }

    def booking_view(self, b: Booking) -> dict:
        amap = b.assignment
        booth_views = []
        for booth in b.booths:
            aid = amap.get(booth.booth_id)
            slot = {
                "booth_id": booth.booth_id,
                "min_grade": booth.min_grade,
                "acceptable": list(booth.acceptable),
                "assigned_artifact_id": aid,
            }
            if aid is not None:
                slot["assigned_artifact"] = self.artifact_view(aid)
                # 附上方案中的物流接续信息（若当前方案里仍有该条）。
                if self.plan is not None:
                    rec = next(
                        (
                            a.to_dict()
                            for a in self.plan.assignments
                            if a.booking_id == b.booking_id and a.booth_id == booth.booth_id
                        ),
                        None,
                    )
                    if rec is not None:
                        slot["logistics"] = {
                            k: rec[k]
                            for k in (
                                "source_free_at", "source_venue", "transfer_minutes", "arrival_at",
                                "logistics_ok",
                            )
                        }
            booth_views.append(slot)
        return {
            "booking_id": b.booking_id,
            "venue": b.venue,
            "venue_name": self.world.venue_name(b.venue),
            "pickup_at": b.pickup_at,
            "due_at": b.due_at,
            "accepted_seq": b.accepted_seq if b.status != BOOKING_REJECTED else None,
            "status": b.status,
            "complete": b.complete,
            "handed_at": b.handed_at,
            "created_event": b.created_event or None,
            "handover_event": b.handover_event,
            "booths": booth_views,
            "assignment": dict(amap),
            "shortages": b.shortages,
            "reject_reason": b.reject_reason,
        }

    def list_bookings(self) -> dict:
        with self._lock:
            ids = self.submission_order
            return {
                "world_id": self.world.world_id,
                "now": self.world.now,
                "bookings": [self.booking_view(self.bookings[bid]) for bid in ids if bid in self.bookings],
            }

    def get_booking(self, booking_id: str) -> dict:
        with self._lock:
            return self.booking_view(self._require_booking(booking_id))

    def plan_view(self) -> dict:
        with self._lock:
            return self._plan_view(self.plan)

    def _plan_view(self, plan: Optional[Plan]) -> dict:
        if plan is None:
            return {"assignments": [], "complete_booking_ids": [], "objective_sets": 0}
        return plan.to_dict()

    def list_loans(self) -> dict:
        with self._lock:
            loans = []
            for lid in sorted(self.loans):
                loan = self.loans[lid]
                view = loan.to_dict()
                if self.deposit is not None:
                    view["deposit_summary"] = self.deposit.loan_summary_view(loan)
                loans.append(view)
            return {
                "world_id": self.world.world_id,
                "deposit_enabled": self.deposit is not None,
                "loans": loans,
            }

    def list_traces(self, loan_id: Optional[str] = None) -> dict:
        with self._lock:
            traces = self.traces
            if loan_id is not None:
                if loan_id not in self.loans:
                    raise ApiError(404, "LOAN_NOT_FOUND", f"不存在外借凭证 {loan_id}")
                traces = [t for t in traces if t.loan_id == loan_id]
            return {"traces": [t.to_dict() for t in traces]}

    def list_corrections(self) -> dict:
        with self._lock:
            return {
                "corrections": [self._correction_view(c) for c in self.corrections],
                "next_seq": self._correction_seq + 1,
            }

    def _correction_view(self, c: GradeCorrection) -> dict:
        return {
            "seq": c.seq,
            "artifact_id": c.artifact_id,
            "kind": c.kind,
            "value": c.value,
            "reason": c.reason,
            "effective_level_after": self._effective_level(c.artifact_id),
        }

    def list_events(self, limit: Optional[int] = None) -> dict:
        with self._lock:
            events = self.events
            if limit is not None:
                events = events[-limit:]
            return {"events": [e.to_dict() for e in events], "event_seq": self._event_seq}
