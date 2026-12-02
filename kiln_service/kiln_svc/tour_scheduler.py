"""巡展配器排程优化器。

问题：把若干待交接预订的每个展位分配一件器物，使全局方案满足——

* 展位白名单与两级等级门槛（展位最低实测等级 + 器物自身外借门槛）；
* 同一件器物在同一时刻不得占两个展位（同一预订内不得重复；
  时间重叠的预订经接续链检查自然互斥）；
* 物流接续：器物从上一段供给（初始库位/未逾期借件应还时刻/实际归还时刻/
  上一个已排预订的应还时刻）出发，同馆可在同一时刻还件+取件，
  跨馆必须留出配置调拨时间：``pickup >= free_at + travel(from, to)``；
* 到期未还的借件会把该器物的供给链断开（fixed_state 为 None）。

优化目标（字典序，取最小键）：
1. 配齐预订（整套）套数最多，即键首项 ``-sets`` 最小；
2. 套数相同时，按受理序号从早到晚的配齐向量优先（较早受理先保住）；
3. 再最大化保留上一次方案的 ``(预订, 展位) -> 器物`` 用件数；
4. 仍打平，按排序后的 ``(预订 ID, 展位 ID, 器物 ID)`` 元组取最小，
   保证结果唯一、可复现。

规模为模拟数据量级，使用带回溯与上界剪枝的精确枚举；
测试中另用独立的朴素 itertools 枚举校验最优性。
"""

from __future__ import annotations

from itertools import product
from typing import Callable, Dict, List, Optional, Tuple

from .tour_data import TourWorld
from .tour_models import UNKNOWN, Assignment, Booking, Plan

#: 器物的一段可接续供给状态：(最早可再用时刻, 所在展馆)；None 表示供给断开。
ChainState = Optional[Tuple[int, str]]

#: 一条展位候选的检查结论：(是否可行, 原因码列表, 到达时刻或 None)。
CandidateCheck = Tuple[bool, List[str], Optional[int]]


def candidate_check(
    world: TourWorld,
    grade: object,
    fixed: ChainState,
    booking: Booking,
    booth_id: str,
    artifact_id: str,
) -> CandidateCheck:
    """单个 ``(预订, 展位, 器物)`` 候选相对当前具体库存状态的静态检查。

    只检查等级与“从当前具体供给段到本预订取件”的物流；
    多个待排预订之间的接续由 :class:`TourScheduler` 的回溯处理。
    """
    booth = booking.booth(booth_id)
    artifact = world.artifacts.get(artifact_id)
    reasons: List[str] = []
    if artifact is None:
        return False, ["ARTIFACT_NOT_FOUND"], None
    if booth is None:
        return False, ["BOOTH_NOT_FOUND"], None
    if artifact_id not in booth.acceptable:
        reasons.append("NOT_IN_ACCEPTABLE_LIST")
    if grade == UNKNOWN or not isinstance(grade, int):
        reasons.append("MEASURED_GRADE_UNKNOWN")
    else:
        if grade < booth.min_grade:
            reasons.append("BOOTH_MIN_GRADE")
        if grade < artifact.loan_min_level:
            reasons.append("ARTIFACT_LOAN_THRESHOLD")
    arrival: Optional[int] = None
    if fixed is None:
        reasons.append("SUPPLY_SEVERED_OVERDUE")
    else:
        free_at, source_venue = fixed
        transfer = world.travel_minutes(source_venue, booking.venue)
        arrival = free_at + transfer
        if booking.pickup_at < arrival:
            reasons.append("TRANSFER_TIME_INSUFFICIENT")
    return (not reasons), reasons, arrival


class TourScheduler:
    def __init__(self, world: TourWorld) -> None:
        self.world = world

    # ------------------------------------------------------------------
    def solve(
        self,
        *,
        now: int,
        bookings: List[Booking],
        grade_of: Callable[[str], object],
        fixed_state: Dict[str, ChainState],
        previous: Dict[Tuple[str, str], str],
    ) -> Plan:
        """求字典序最优方案。``now`` 仅用于日志/外部语义，约束都在状态里。"""
        _ = now
        accept_order = tuple(b.booking_id for b in sorted(bookings, key=lambda b: b.accepted_seq))
        chrono = sorted(
            bookings,
            key=lambda b: (b.pickup_at, b.accepted_seq, b.booking_id),
        )

        # 1) 每个展位的可行器物候选（已过等级 + 当前具体供给物流）。
        candidates: Dict[Tuple[str, str], List[str]] = {}
        for b in chrono:
            for booth in b.booths:
                ok_ids: List[str] = []
                for aid in booth.acceptable:
                    ok, _, _ = candidate_check(
                        self.world, grade_of(aid), fixed_state.get(aid), b, booth.booth_id, aid
                    )
                    if ok:
                        ok_ids.append(aid)
                candidates[(b.booking_id, booth.booth_id)] = sorted(set(ok_ids))

        # 2) 每个预订的整套配器包：展位→器物的无重复注入分配。
        packages: Dict[str, List[Tuple[Tuple[str, str], ...]]] = {}
        for b in chrono:
            slot_lists = [
                [(booth.booth_id, aid) for aid in candidates[(b.booking_id, booth.booth_id)]]
                for booth in b.booths
            ]
            pkgs: List[Tuple[Tuple[str, str], ...]] = []
            if all(slot_lists):
                for combo in product(*slot_lists):
                    aids = [aid for _, aid in combo]
                    if len(set(aids)) != len(aids):
                        continue  # 同一预订内一件器物不得占两个展位
                    pkgs.append(tuple(combo))
            # 确定性枚举次序：按器物 ID 元组排序，便于早找到高质量解。
            pkgs.sort(key=lambda pkg: tuple(aid for _, aid in pkg))
            packages[b.booking_id] = pkgs

        # 3) 按取件时刻先后回溯，维护每件器物的接续状态。
        best_key: Optional[tuple] = None
        best_records: Optional[List[dict]] = None
        best_count = 0

        def objective_key(chosen: List[dict]) -> tuple:
            chosen_ids = {r["booking_id"] for r in chosen}
            priority_vec = tuple(0 if bid in chosen_ids else 1 for bid in accept_order)
            retention = sum(
                1
                for r in chosen
                if previous.get((r["booking_id"], r["booth_id"])) == r["artifact_id"]
            )
            tie_key = tuple(
                sorted((r["booking_id"], r["booth_id"], r["artifact_id"]) for r in chosen)
            )
            return (-len(chosen_ids), priority_vec, -retention, tie_key)

        def dfs(idx: int, chains: Dict[str, ChainState], chosen: List[dict]) -> None:
            nonlocal best_key, best_records, best_count
            if idx == len(chrono):
                key = objective_key(chosen)
                count = len({r["booking_id"] for r in chosen})
                if best_key is None or key < best_key:
                    best_key = key
                    best_records = [dict(r) for r in chosen]
                    best_count = count
                return
            remaining = len(chrono) - idx
            # 上界剪枝：即使剩下预订全部配齐也无法超过已见最大套数。
            if len({r["booking_id"] for r in chosen}) + remaining < best_count:
                return

            b = chrono[idx]

            # 先尝试整套配齐（尽快得到高套数下界），再尝试跳过该预订。
            for pkg in packages[b.booking_id]:
                applied: List[Tuple[str, ChainState]] = []
                records: List[dict] = []
                feasible = True
                for booth_id, aid in pkg:
                    st = chains.get(aid)
                    if st is None:
                        feasible = False
                        break
                    free_at, source_venue = st
                    transfer = self.world.travel_minutes(source_venue, b.venue)
                    arrival = free_at + transfer
                    if b.pickup_at < arrival:
                        feasible = False
                        break
                    records.append(
                        {
                            "booking_id": b.booking_id,
                            "booth_id": booth_id,
                            "artifact_id": aid,
                            "venue": b.venue,
                            "pickup_at": b.pickup_at,
                            "due_at": b.due_at,
                            "source_free_at": free_at,
                            "source_venue": source_venue,
                            "transfer_minutes": transfer,
                            "arrival_at": arrival,
                        }
                    )
                    applied.append((aid, chains.get(aid)))
                    chains[aid] = (b.due_at, b.venue)
                if feasible:
                    chosen.extend(records)
                    dfs(idx + 1, chains, chosen)
                    chosen[:] = chosen[: len(chosen) - len(records)]
                # 回溯器物接续状态
                for aid, old in applied:
                    if old is None:
                        chains.pop(aid, None)
                    else:
                        chains[aid] = old

            # 跳过本预订（它在本方案中为缺件单）。
            dfs(idx + 1, chains, chosen)

        initial_chains: Dict[str, ChainState] = {
            aid: state for aid, state in fixed_state.items() if state is not None
        }
        dfs(0, initial_chains, [])

        records = best_records or []
        assignments = tuple(
            Assignment(
                booking_id=r["booking_id"],
                booth_id=r["booth_id"],
                artifact_id=r["artifact_id"],
                venue=r["venue"],
                pickup_at=r["pickup_at"],
                due_at=r["due_at"],
                source_free_at=r["source_free_at"],
                source_venue=r["source_venue"],
                transfer_minutes=r["transfer_minutes"],
                arrival_at=r["arrival_at"],
            )
            for r in sorted(records, key=lambda r: (r["booking_id"], r["booth_id"]))
        )
        complete_ids = tuple(
            bid for bid in accept_order if any(a.booking_id == bid for a in assignments)
        )
        key = best_key
        assert key is not None
        return Plan(
            assignments=assignments,
            complete_ids=complete_ids,
            objective_sets=key[0] * -1,
            priority_key=key[1],
            retention=-key[2],
            tie_key=key[3],
            accept_order=accept_order,
        )


# ----------------------------------------------------------------------
# 朴素独立枚举：供测试暴力校验优化器最优性（不参与生产路径）。
# ----------------------------------------------------------------------
def brute_force_solve(
    world: TourWorld,
    bookings: List[Booking],
    grade_of: Callable[[str], object],
    fixed_state: Dict[str, ChainState],
    previous: Dict[Tuple[str, str], str],
) -> Plan:
    """用 itertools 枚举每个预订的“跳过/任一配器包”，逐条时间链校验后取最优键。"""
    accept_order = tuple(b.booking_id for b in sorted(bookings, key=lambda b: b.accepted_seq))

    def packages_of(b: Booking):
        opts: List[List[Tuple[str, str]]] = []
        for booth in b.booths:
            slot = []
            for aid in booth.acceptable:
                ok, _, _ = candidate_check(
                    world, grade_of(aid), fixed_state.get(aid), b, booth.booth_id, aid
                )
                if ok:
                    slot.append((booth.booth_id, aid))
            if not slot:
                return []
            opts.append(slot)
        out = []
        for combo in product(*opts):
            aids = [aid for _, aid in combo]
            if len(set(aids)) == len(aids):
                out.append(combo)
        return out

    ordered_bookings = sorted(bookings, key=lambda b: b.accepted_seq)
    choices = [([None] + packages_of(b)) for b in ordered_bookings]
    best: Optional[tuple] = None
    best_plan: Optional[Plan] = None
    for combo in product(*choices):
        # 先收集本次枚举选中的全部展位用件，再按取件时刻统一重放接续链，
        # 避免受理顺序与取件顺序不一致时误判。
        uses: List[dict] = []
        ok = True
        for b, pkg in zip(ordered_bookings, combo):
            if pkg is None:
                continue
            for booth_id, aid in pkg:
                uses.append(
                    {
                        "booking_id": b.booking_id,
                        "booth_id": booth_id,
                        "artifact_id": aid,
                        "venue": b.venue,
                        "pickup_at": b.pickup_at,
                        "due_at": b.due_at,
                    }
                )
        uses.sort(key=lambda r: (r["pickup_at"], r["booking_id"], r["booth_id"]))
        chains: Dict[str, ChainState] = {
            aid: st for aid, st in fixed_state.items() if st is not None
        }
        records: List[dict] = []
        for use in uses:
            aid = use["artifact_id"]
            st = chains.get(aid)
            if st is None:
                ok = False
                break
            free_at, loc = st
            transfer = world.travel_minutes(loc, use["venue"])
            arrival = free_at + transfer
            if use["pickup_at"] < arrival:
                ok = False
                break
            records.append(
                {
                    **use,
                    "source_free_at": free_at,
                    "source_venue": loc,
                    "transfer_minutes": transfer,
                    "arrival_at": arrival,
                }
            )
            chains[aid] = (use["due_at"], use["venue"])
        if not ok:
            continue
        chosen_ids = {r["booking_id"] for r in records}
        priority_vec = tuple(0 if bid in chosen_ids else 1 for bid in accept_order)
        retention = sum(
            1
            for r in records
            if previous.get((r["booking_id"], r["booth_id"])) == r["artifact_id"]
        )
        tie_key = tuple(sorted((r["booking_id"], r["booth_id"], r["artifact_id"]) for r in records))
        key = (-len(chosen_ids), priority_vec, -retention, tie_key)
        if best is None or key < best:
            best = key
            assignments = tuple(
                Assignment(
                    booking_id=r["booking_id"],
                    booth_id=r["booth_id"],
                    artifact_id=r["artifact_id"],
                    venue=r["venue"],
                    pickup_at=r["pickup_at"],
                    due_at=r["due_at"],
                    source_free_at=r["source_free_at"],
                    source_venue=r["source_venue"],
                    transfer_minutes=r["transfer_minutes"],
                    arrival_at=r["arrival_at"],
                )
                for r in sorted(records, key=lambda r: (r["booking_id"], r["booth_id"]))
            )
            complete_ids = tuple(bid for bid in accept_order if bid in chosen_ids)
            best_plan = Plan(
                assignments=assignments,
                complete_ids=complete_ids,
                objective_sets=len(chosen_ids),
                priority_key=priority_vec,
                retention=retention,
                tie_key=tie_key,
                accept_order=accept_order,
            )
    assert best_plan is not None
    return best_plan
