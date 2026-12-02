"""模拟保证金结算领域（纯整数金额 + 本地模拟账户，不接真实支付）。

业务规则落点（对应巡展保证金需求）：

- :class:`DepositConfig` 为每件巡展器物配置 ``deposit``（押金额）与
  ``late_fee_per_unit``（每超时单位迟还费），并为每个出资方
  （展馆/赞助方等）配置模拟账户初始余额；金额一律非负整数。
- 出资方在交接前按 ``(预订, 出资方)`` 设置授权上限或撤销授权，
  以最后一次有效操作为准；授权本身不占余额，同一账户可支持多笔预订。
- 整套交接时按**展位 ID 顺序**逐张凭证留足押金；每张凭证按
  **出资方 ID 顺序**，从该预订的有效授权剩余上限与账户可用余额中贪心分担。
  同一笔授权上限适用于整套（跨该预订全部凭证累计）；已占资金对其他预订不可用。
  任一件凑不齐 → :class:`ApiError` ``DEPOSIT_FUNDING_INSUFFICIENT``，
  规划阶段纯计算、不触碰账本，故整套不交接、不发证、不占款。
- 交接成功后每张凭证的押金、迟还费率与出资明细全部固定为
  :class:`DepositTerms`；之后授权变更不影响已固定明细。
- 归还本身不动押金；归还后按凭证登记损伤金额（整数，0 无损），
  结算前可多次提交、以最后一次有效验收为准（:class:`Inspection` 追加留痕）。
- 结算按实际超时量 ``max(0, returned_at - due_at)`` 计迟还费，
  加最后有效损伤金额为“应赔”；实扣 ``min(应赔, 押金)``；
  按原出资方顺序扣款，每方最多扣其为该凭证占下的金额，
  其余按 ``reserved - deducted`` 退回原模拟账户。
- 未归还 / 未验收不能结算；已结算凭证的验收与出款结果固定
  （再次验收/结算在新请求号下分别得 ``LOAN_SETTLED`` /
  ``LOAN_ALREADY_SETTLED``；同请求号重放走请求流水原结果）。

本模块只包含领域数据、纯规划/结算计算与快照编解码；线程串行化、
请求号幂等与原子持久化由 :class:`kiln_svc.tour_service.TourService`
与 :class:`kiln_svc.tour_store.TourStore` 负责。
"""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .service import ApiError
from .tour_models import Booking, TourLoan


# ----------------------------------------------------------------------
# 配置
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class Funder:
    """出资方模拟账户的静态档案与初始余额（整数金额）。"""

    funder_id: str
    name: str
    initial_balance: int


@dataclass(frozen=True)
class DepositRule:
    """单件器物的保证金规则：押金额与每超时单位迟还费。"""

    artifact_id: str
    deposit: int
    late_fee_per_unit: int


@dataclass(frozen=True)
class DepositConfig:
    """一次启用保证金的巡展配置：出资方账户 + 逐器物押金规则。"""

    funders: Tuple[Funder, ...]
    rules: Dict[str, DepositRule]
    currency: str = "SIM-CNY"

    def funder(self, funder_id: str) -> Funder:
        for f in self.funders:
            if f.funder_id == funder_id:
                return f
        raise KeyError(funder_id)

    def sorted_funder_ids(self) -> List[str]:
        return [f.funder_id for f in sorted(self.funders, key=lambda f: f.funder_id)]

    def to_dict(self) -> dict:
        """人类可读 / 可落盘的配置形状（deposits 以器物 ID 为键）。"""
        return {
            "currency": self.currency,
            "amount_unit": "integer",
            "funders": [asdict(f) for f in self.funders],
            "deposits": {
                aid: {"deposit": r.deposit, "late_fee_per_unit": r.late_fee_per_unit}
                for aid, r in sorted(self.rules.items())
            },
        }

    def canonical_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_dict(cls, data: dict, artifact_ids: Optional[Sequence[str]] = None) -> "DepositConfig":
        if not isinstance(data, dict):
            raise ApiError(400, "BAD_DEPOSIT_CONFIG", "保证金配置必须是 JSON 对象")
        currency = data.get("currency", "SIM-CNY")
        if not isinstance(currency, str) or not currency:
            raise ApiError(400, "BAD_DEPOSIT_CONFIG", "currency 必须是非空字符串")

        raw_funders = data.get("funders")
        if not isinstance(raw_funders, list) or not raw_funders:
            raise ApiError(400, "BAD_DEPOSIT_CONFIG", "funders 必须是非空数组（至少一个出资方模拟账户）")
        funders: List[Funder] = []
        seen: set = set()
        for raw in raw_funders:
            if not isinstance(raw, dict):
                raise ApiError(400, "BAD_DEPOSIT_CONFIG", "每个出资方必须是对象")
            fid = raw.get("funder_id")
            if not isinstance(fid, str) or not fid.strip():
                raise ApiError(400, "BAD_DEPOSIT_CONFIG", "出资方需要非空 funder_id")
            fid = fid.strip()
            if fid in seen:
                raise ApiError(400, "BAD_DEPOSIT_CONFIG", f"出资方 ID 重复：{fid}")
            seen.add(fid)
            name = raw.get("name", fid)
            if name is None:
                name = fid
            if not isinstance(name, str):
                raise ApiError(400, "BAD_DEPOSIT_CONFIG", f"出资方 {fid} 的 name 必须是字符串")
            initial = raw.get("initial_balance", 0)
            _nonneg_int(initial, f"出资方 {fid} 的 initial_balance")
            funders.append(Funder(funder_id=fid, name=name, initial_balance=initial))

        raw_rules = data.get("deposits", data.get("rules"))
        if not isinstance(raw_rules, dict) or not raw_rules:
            raise ApiError(
                400,
                "BAD_DEPOSIT_CONFIG",
                "deposits 必须是以器物 ID 为键的对象，每件器物配置 {deposit, late_fee_per_unit}",
            )
        rules: Dict[str, DepositRule] = {}
        for aid, raw_rule in raw_rules.items():
            if not isinstance(aid, str) or not aid.strip():
                raise ApiError(400, "BAD_DEPOSIT_CONFIG", "deposits 的键必须是器物 ID 字符串")
            aid = aid.strip()
            if not isinstance(raw_rule, dict):
                raise ApiError(400, "BAD_DEPOSIT_CONFIG", f"器物 {aid} 的押金规则必须是对象")
            deposit = raw_rule.get("deposit")
            rate = raw_rule.get("late_fee_per_unit")
            _nonneg_int(deposit, f"器物 {aid} 的 deposit")
            _nonneg_int(rate, f"器物 {aid} 的 late_fee_per_unit")
            rules[aid] = DepositRule(artifact_id=aid, deposit=deposit, late_fee_per_unit=rate)

        if artifact_ids is not None:
            expected = set(artifact_ids)
            actual = set(rules)
            missing = sorted(expected - actual)
            extra = sorted(actual - expected)
            if missing or extra:
                raise ApiError(
                    400,
                    "BAD_DEPOSIT_CONFIG",
                    "保证金规则必须覆盖世界中的每件器物："
                    f"缺少 {missing}，多余 {extra}",
                )
        return cls(funders=tuple(funders), rules=rules, currency=currency)


def _nonneg_int(value, label: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ApiError(400, "BAD_DEPOSIT_CONFIG", f"{label} 必须是非负整数，收到 {value!r}")


def load_deposit_config(path: str | Path, artifact_ids: Optional[Sequence[str]] = None) -> DepositConfig:
    """从本地 JSON 文件加载保证金配置（纯本地文件，不访问网络）。"""
    p = Path(path)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ApiError(400, "DEPOSIT_CONFIG_NOT_FOUND", f"保证金配置文件不存在：{p}") from exc
    except json.JSONDecodeError as exc:
        raise ApiError(400, "BAD_DEPOSIT_CONFIG", f"保证金配置 JSON 非法：{exc}") from exc
    except OSError as exc:
        raise ApiError(400, "DEPOSIT_CONFIG_READ_FAILED", f"读取保证金配置失败：{exc}") from exc
    return DepositConfig.from_dict(raw, artifact_ids=artifact_ids)


#: 随仓库提供的可复现演示配置（与 deposit_demo.json 保持一致，有测试校验）。
DEMO_DEPOSIT_TABLE: Tuple[Tuple[str, int, int], ...] = (
    ("T01", 1200, 60),
    ("T02", 900, 45),
    ("T03", 1800, 90),
    ("T04", 700, 35),
    ("T05", 1500, 75),
    ("T06", 800, 40),
    ("T07", 1600, 80),
    ("T08", 1100, 55),
    ("T09", 500, 25),
    ("T10", 1400, 70),
    ("T11", 1700, 85),
    ("T12", 1000, 50),
    ("T13", 600, 30),
    ("T14", 1300, 65),
)


def build_demo_deposit_config() -> DepositConfig:
    """构建内置演示保证金配置：展馆 F-V1 与赞助方 F-SP 各 200000 初始余额。"""
    rules = {
        aid: DepositRule(artifact_id=aid, deposit=deposit, late_fee_per_unit=rate)
        for aid, deposit, rate in DEMO_DEPOSIT_TABLE
    }
    funders = (
        Funder("F-V1", "青瓷馆展馆（共同出资方）", 200_000),
        Funder("F-SP", "陶艺协会赞助方（共同出资方）", 200_000),
    )
    return DepositConfig(funders=funders, rules=rules)


# ----------------------------------------------------------------------
# 运行时账本模型
# ----------------------------------------------------------------------
@dataclass
class Account:
    """出资方模拟账户的两个资金桶 + 累计赔付（守恒：initial = available + occupied + deducted）。"""

    funder_id: str
    available: int  # 可用余额（未被任何预订占款）
    occupied: int = 0  # 占用额（已为交接凭证占下、尚未结算释放）
    deducted: int = 0  # 累计实扣赔付（已结算且不可退回）

    def to_view(self, name: str, initial: int) -> dict:
        return {
            "funder_id": self.funder_id,
            "name": name,
            "initial_balance": initial,
            "available_balance": self.available,
            "occupied_amount": self.occupied,
            "deducted_total": self.deducted,
            "conservation_ok": initial == self.available + self.occupied + self.deducted,
        }


@dataclass
class Authorization:
    """``(预订, 出资方)`` 的最新有效授权；revoked=True 表示撤销（cap 无意义）。"""

    booking_id: str
    funder_id: str
    cap: Optional[int]
    revoked: bool = False
    request_id: str = ""
    seq: int = 0
    clock: int = 0

    def status(self) -> str:
        return "revoked" if self.revoked else "active"

    def to_view(self, name: Optional[str] = None) -> dict:
        return {
            "booking_id": self.booking_id,
            "funder_id": self.funder_id,
            "funder_name": name,
            "status": self.status(),
            "cap": None if self.revoked else self.cap,
            "request_id": self.request_id or None,
            "event_seq": self.seq or None,
            "clock": self.clock,
        }


@dataclass
class DepositShare:
    """一张凭证上某出资方按顺序分担并占下的押金金额（交接时固定）。"""

    funder_id: str
    reserved_amount: int


@dataclass
class DepositTerms:
    """交接成功时固定到每张外借凭证的押金条款与出资明细。"""

    loan_id: str
    booking_id: str
    booth_id: str
    artifact_id: str
    deposit: int
    late_fee_per_unit: int
    shares: List[DepositShare] = field(default_factory=list)

    def to_view(self, name_of: Optional[callable] = None) -> dict:
        return {
            "loan_id": self.loan_id,
            "booking_id": self.booking_id,
            "booth_id": self.booth_id,
            "artifact_id": self.artifact_id,
            "deposit": self.deposit,
            "late_fee_per_unit": self.late_fee_per_unit,
            "reserved_total": sum(s.reserved_amount for s in self.shares),
            "allocation_order": [s.funder_id for s in self.shares],
            "allocations": [
                {
                    "funder_id": s.funder_id,
                    "funder_name": name_of(s.funder_id) if name_of else None,
                    "reserved_amount": s.reserved_amount,
                }
                for s in self.shares
            ],
        }


@dataclass
class Inspection:
    """归还后按凭证登记的一次损伤验收（历史追加；最新一条为有效结果）。"""

    inspection_id: str
    loan_id: str
    damage_amount: int
    request_id: str
    seq: int
    clock: int

    def to_view(self) -> dict:
        return {
            "inspection_id": self.inspection_id,
            "loan_id": self.loan_id,
            "damage_amount": self.damage_amount,
            "request_id": self.request_id or None,
            "event_seq": self.seq or None,
            "clock": self.clock,
        }


@dataclass
class SettlementLine:
    """结算时某原出资方的扣款/退回明细（顺序同交接分担顺序）。"""

    funder_id: str
    reserved_amount: int
    deducted_amount: int
    refunded_amount: int


@dataclass
class Settlement:
    """一张凭证的结算回执（出款结果固定）。"""

    settlement_id: str
    loan_id: str
    booking_id: str
    request_id: str
    seq: int
    clock: int
    returned_at: int
    due_at: int
    overdue_units: int
    late_fee_rate: int
    late_fee_amount: int
    damage_amount: int
    inspection_seq: int
    claimed_amount: int
    deposit: int
    deducted_amount: int
    refunded_amount: int
    lines: List[SettlementLine] = field(default_factory=list)

    def to_view(self, name_of: Optional[callable] = None) -> dict:
        return {
            "settlement_id": self.settlement_id,
            "loan_id": self.loan_id,
            "booking_id": self.booking_id,
            "request_id": self.request_id or None,
            "event_seq": self.seq or None,
            "clock": self.clock,
            "returned_at": self.returned_at,
            "due_at": self.due_at,
            "overdue_units": self.overdue_units,
            "late_fee_rate": self.late_fee_rate,
            "late_fee_amount": self.late_fee_amount,
            "damage_amount": self.damage_amount,
            "inspection_event_seq": self.inspection_seq or None,
            "claimed_amount": self.claimed_amount,
            "deposit": self.deposit,
            "deducted_amount": self.deducted_amount,
            "refunded_amount": self.refunded_amount,
            "deduction_order": [ln.funder_id for ln in self.lines],
            "lines": [
                {
                    "funder_id": ln.funder_id,
                    "funder_name": name_of(ln.funder_id) if name_of else None,
                    "reserved_amount": ln.reserved_amount,
                    "deducted_amount": ln.deducted_amount,
                    "refunded_amount": ln.refunded_amount,
                }
                for ln in self.lines
            ],
        }


@dataclass
class VoucherReservation:
    """交接规划中一张凭证的暂定分担（提交前不触碰账本）。"""

    booth_id: str
    artifact_id: str
    deposit: int
    late_fee_per_unit: int
    shares: List[DepositShare]


# ----------------------------------------------------------------------
# 账本
# ----------------------------------------------------------------------
class DepositLedger:
    """保证金运行时账本：授权、账户、固定条款、验收历史、结算回执。

    所有方法假定调用方已持有 :class:`TourService` 的同一把锁；
    规划方法 :meth:`plan_reservation` 只读账本并返回暂定方案，
    失败时不产生任何副作用。
    """

    def __init__(self, config: DepositConfig) -> None:
        self.config = config
        self.accounts: Dict[str, Account] = {
            f.funder_id: Account(funder_id=f.funder_id, available=f.initial_balance)
            for f in config.funders
        }
        #: (booking_id, funder_id) -> 最新有效授权
        self.authorizations: Dict[Tuple[str, str], Authorization] = {}
        #: loan_id -> 固定押金条款
        self.terms: Dict[str, DepositTerms] = {}
        #: loan_id -> 验收记录（按处理顺序追加）
        self.inspections: Dict[str, List[Inspection]] = {}
        #: loan_id -> 结算回执（至多一张）
        self.settlements: Dict[str, Settlement] = {}

    # ------------------------------------------------------------------
    # 配置 / 账户视图
    # ------------------------------------------------------------------
    def funder_name(self, funder_id: str) -> str:
        try:
            return self.config.funder(funder_id).name
        except KeyError:
            return funder_id

    def config_view(self) -> dict:
        return {
            "enabled": True,
            "world_deposit_config": self.config.to_dict(),
            "funders": [
                {
                    "funder_id": f.funder_id,
                    "name": f.name,
                    "initial_balance": f.initial_balance,
                }
                for f in sorted(self.config.funders, key=lambda f: f.funder_id)
            ],
            "deposit_rules": [
                {
                    "artifact_id": aid,
                    "deposit": r.deposit,
                    "late_fee_per_unit": r.late_fee_per_unit,
                }
                for aid, r in sorted(self.config.rules.items())
            ],
            "rules_note": "金额均为非负整数模拟单位；授权上限按 (预订,出资方) 生效，整套共用。",
        }

    def accounts_view(self) -> dict:
        return {
            "currency": self.config.currency,
            "accounts": [
                self.accounts[fid].to_view(self.funder_name(fid), self.config.funder(fid).initial_balance)
                for fid in self.config.sorted_funder_ids()
            ],
        }

    def account_view(self, funder_id: str) -> dict:
        if funder_id not in self.accounts:
            raise ApiError(404, "FUNDER_NOT_FOUND", f"不存在出资方模拟账户 {funder_id}")
        acct = self.accounts[funder_id]
        view = acct.to_view(self.funder_name(funder_id), self.config.funder(funder_id).initial_balance)
        view["authorizations"] = [
            a.to_view(self.funder_name(a.funder_id))
            for a in sorted(
                (a for a in self.authorizations.values() if a.funder_id == funder_id),
                key=lambda a: (a.booking_id, a.seq),
            )
        ]
        return view

    # ------------------------------------------------------------------
    # 授权（交接前；最后一次有效操作为准）
    # ------------------------------------------------------------------
    def set_authorization(
        self, booking_id: str, funder_id: str, cap: int, request_id: str, seq: int, clock: int
    ) -> Authorization:
        auth = Authorization(
            booking_id=booking_id,
            funder_id=funder_id,
            cap=cap,
            revoked=False,
            request_id=request_id or "",
            seq=seq,
            clock=clock,
        )
        self.authorizations[(booking_id, funder_id)] = auth
        return auth

    def revoke_authorization(
        self, booking_id: str, funder_id: str, request_id: str, seq: int, clock: int
    ) -> Authorization:
        auth = Authorization(
            booking_id=booking_id,
            funder_id=funder_id,
            cap=None,
            revoked=True,
            request_id=request_id or "",
            seq=seq,
            clock=clock,
        )
        self.authorizations[(booking_id, funder_id)] = auth
        return auth

    def list_authorizations(self, booking_id: Optional[str] = None) -> List[Authorization]:
        auths = list(self.authorizations.values())
        if booking_id is not None:
            auths = [a for a in auths if a.booking_id == booking_id]
        return sorted(auths, key=lambda a: (a.booking_id, a.funder_id))

    def _effective_cap(self, booking_id: str, funder_id: str) -> Optional[int]:
        auth = self.authorizations.get((booking_id, funder_id))
        if auth is None or auth.revoked:
            return None
        return auth.cap

    # ------------------------------------------------------------------
    # 交接规划与提交（原子：规划失败无副作用）
    # ------------------------------------------------------------------
    def plan_reservation(self, booking: Booking, assigned: Dict[str, str]) -> List[VoucherReservation]:
        """按展位 ID 顺序、出资方 ID 顺序计算整套押金分担。

        ``assigned`` 为当前方案 ``booth_id -> artifact_id``（已通过物理校验）。
        任一凭证凑不齐即抛 :class:`ApiError`，错误体带逐展位诊断；
        本方法只使用局部投影，不修改账户/授权/条款。
        """
        failures: List[dict] = []
        plans: List[VoucherReservation] = []
        cap_used: Dict[str, int] = {}
        avail_proj: Dict[str, int] = {fid: acct.available for fid, acct in self.accounts.items()}
        ordered_booths = sorted(booking.booths, key=lambda b: b.booth_id)

        for booth in ordered_booths:
            booth_id = booth.booth_id
            aid = assigned.get(booth_id)
            rule = self.config.rules.get(aid or "")
            if rule is None:
                failures.append(
                    {
                        "booth_id": booth_id,
                        "artifact_id": aid,
                        "code": "DEPOSIT_RULE_MISSING",
                        "detail": f"器物 {aid} 缺少保证金配置，无法留押",
                    }
                )
                continue

            required = rule.deposit
            remaining = required
            shares: List[DepositShare] = []
            candidate_details: List[dict] = []
            for fid in self.config.sorted_funder_ids():
                cap = self._effective_cap(booking.booking_id, fid)
                cap_left = None if cap is None else cap - cap_used.get(fid, 0)
                cash_left = avail_proj[fid]
                candidate_details.append(
                    {
                        "funder_id": fid,
                        "funder_name": self.funder_name(fid),
                        "authorization_status": "revoked" if (
                            self.authorizations.get((booking.booking_id, fid)) is not None
                            and self.authorizations[(booking.booking_id, fid)].revoked
                        ) else ("active" if cap is not None else "none"),
                        "cap_total": cap,
                        "cap_remaining_for_booking": cap_left,
                        "available_balance": cash_left,
                    }
                )
                if remaining == 0:
                    break
                if cap is None or cap_left is None or cap_left <= 0 or cash_left <= 0:
                    continue
                take = min(remaining, cap_left, cash_left)
                if take <= 0:
                    continue
                shares.append(DepositShare(funder_id=fid, reserved_amount=take))
                cap_used[fid] = cap_used.get(fid, 0) + take
                avail_proj[fid] -= take
                remaining -= take

            plans.append(
                VoucherReservation(
                    booth_id=booth_id,
                    artifact_id=aid or "",
                    deposit=rule.deposit,
                    late_fee_per_unit=rule.late_fee_per_unit,
                    shares=shares,
                )
            )
            if remaining > 0:
                failures.append(
                    {
                        "booth_id": booth_id,
                        "artifact_id": aid,
                        "code": "DEPOSIT_FUNDING_INSUFFICIENT",
                        "detail": (
                            f"展位 {booth_id} 器物 {aid} 押金 {required} 中尚有 {remaining} "
                            "无法由该预订的有效授权上限与账户可用余额分担"
                        ),
                        "required_deposit": required,
                        "uncovered_amount": remaining,
                        "funder_candidates": candidate_details,
                    }
                )

        if failures:
            raise ApiError(
                409,
                "DEPOSIT_FUNDING_INSUFFICIENT",
                "保证金分担不足：整套交接取消，未生成凭证、未发证、未占用任何资金",
                extra={"failures": failures},
            )
        return plans

    def commit_reservation(
        self,
        booking_id: str,
        plans: Sequence[VoucherReservation],
        loan_id_by_booth: Dict[str, str],
    ) -> List[DepositTerms]:
        """交接提交点：把暂定分担固化为条款并实际占用账户资金。"""
        terms_list: List[DepositTerms] = []
        for plan in plans:
            loan_id = loan_id_by_booth[plan.booth_id]
            terms = DepositTerms(
                loan_id=loan_id,
                booking_id=booking_id,
                booth_id=plan.booth_id,
                artifact_id=plan.artifact_id,
                deposit=plan.deposit,
                late_fee_per_unit=plan.late_fee_per_unit,
                shares=list(plan.shares),
            )
            self.terms[loan_id] = terms
            for share in plan.shares:
                acct = self.accounts[share.funder_id]
                acct.available -= share.reserved_amount
                acct.occupied += share.reserved_amount
            terms_list.append(terms)
        return terms_list

    def reservation_event_detail(self, plans: Sequence[VoucherReservation]) -> dict:
        return {
            "vouchers": [
                {
                    "booth_id": p.booth_id,
                    "artifact_id": p.artifact_id,
                    "deposit": p.deposit,
                    "late_fee_per_unit": p.late_fee_per_unit,
                    "allocations": [asdict(s) for s in p.shares],
                }
                for p in plans
            ]
        }

    # ------------------------------------------------------------------
    # 验收
    # ------------------------------------------------------------------
    def add_inspection(
        self, loan_id: str, damage_amount: int, request_id: str, seq: int, clock: int
    ) -> Inspection:
        insp = Inspection(
            inspection_id=f"INSP-{uuid.uuid4().hex[:10]}",
            loan_id=loan_id,
            damage_amount=damage_amount,
            request_id=request_id or "",
            seq=seq,
            clock=clock,
        )
        self.inspections.setdefault(loan_id, []).append(insp)
        return insp

    def latest_inspection(self, loan_id: str) -> Optional[Inspection]:
        lst = self.inspections.get(loan_id)
        return lst[-1] if lst else None

    def list_inspections(self, loan_id: str) -> List[Inspection]:
        return list(self.inspections.get(loan_id, []))

    # ------------------------------------------------------------------
    # 结算（逐凭证；扣款顺序 = 固定出资顺序）
    # ------------------------------------------------------------------
    def settle(
        self,
        loan: TourLoan,
        inspection: Inspection,
        request_id: str,
        seq: int,
        clock: int,
    ) -> Settlement:
        terms = self.terms.get(loan.loan_id)
        if terms is None:
            raise ApiError(500, "DEPOSIT_TERMS_MISSING", f"凭证 {loan.loan_id} 缺少固定押金条款")
        if loan.returned_at is None:
            raise ApiError(409, "LOAN_NOT_RETURNED", f"凭证 {loan.loan_id} 尚未归还，不能结算")

        overdue_units = max(0, loan.returned_at - loan.due_at)
        late_fee_amount = overdue_units * terms.late_fee_per_unit
        damage_amount = inspection.damage_amount
        claimed = late_fee_amount + damage_amount
        deducted_total = min(claimed, terms.deposit)

        lines: List[SettlementLine] = []
        remaining_deduction = deducted_total
        for share in terms.shares:  # 已按出资方 ID 顺序固定
            deducted = min(remaining_deduction, share.reserved_amount)
            refunded = share.reserved_amount - deducted
            acct = self.accounts[share.funder_id]
            acct.occupied -= share.reserved_amount
            acct.available += refunded
            acct.deducted += deducted
            lines.append(
                SettlementLine(
                    funder_id=share.funder_id,
                    reserved_amount=share.reserved_amount,
                    deducted_amount=deducted,
                    refunded_amount=refunded,
                )
            )
            remaining_deduction -= deducted

        receipt = Settlement(
            settlement_id=f"SETTLE-{uuid.uuid4().hex[:10]}",
            loan_id=loan.loan_id,
            booking_id=loan.booking_id,
            request_id=request_id or "",
            seq=seq,
            clock=clock,
            returned_at=loan.returned_at,
            due_at=loan.due_at,
            overdue_units=overdue_units,
            late_fee_rate=terms.late_fee_per_unit,
            late_fee_amount=late_fee_amount,
            damage_amount=damage_amount,
            inspection_seq=inspection.seq,
            claimed_amount=claimed,
            deposit=terms.deposit,
            deducted_amount=deducted_total,
            refunded_amount=terms.deposit - deducted_total,
            lines=lines,
        )
        self.settlements[loan.loan_id] = receipt
        return receipt

    def settlement_for(self, loan_id: str) -> Optional[Settlement]:
        return self.settlements.get(loan_id)

    # ------------------------------------------------------------------
    # 视图
    # ------------------------------------------------------------------
    def terms_view(self, loan_id: str) -> Optional[dict]:
        terms = self.terms.get(loan_id)
        return terms.to_view(self.funder_name) if terms else None

    def loan_detail_view(self, loan: TourLoan) -> dict:
        terms = self.terms.get(loan.loan_id)
        inspections = self.list_inspections(loan.loan_id)
        latest = inspections[-1] if inspections else None
        settlement = self.settlements.get(loan.loan_id)
        return {
            "loan_id": loan.loan_id,
            "booking_id": loan.booking_id,
            "booth_id": loan.booth_id,
            "artifact_id": loan.artifact_id,
            "artifact_name": None,  # 由服务层补世界档案名
            "venue": loan.venue,
            "pickup_at": loan.pickup_at,
            "due_at": loan.due_at,
            "returned_at": loan.returned_at,
            "return_venue": loan.return_venue,
            "returned": loan.returned_at is not None,
            "deposit_terms": terms.to_view(self.funder_name) if terms else None,
            "inspections": [i.to_view() for i in inspections],
            "latest_inspection": latest.to_view() if latest else None,
            "settled": settlement is not None,
            "settlement": settlement.to_view(self.funder_name) if settlement else None,
        }

    def loan_summary_view(self, loan: TourLoan) -> dict:
        terms = self.terms.get(loan.loan_id)
        latest = self.latest_inspection(loan.loan_id)
        settlement = self.settlements.get(loan.loan_id)
        return {
            "loan_id": loan.loan_id,
            "booking_id": loan.booking_id,
            "booth_id": loan.booth_id,
            "artifact_id": loan.artifact_id,
            "deposit": terms.deposit if terms else None,
            "late_fee_per_unit": terms.late_fee_per_unit if terms else None,
            "reserved_total": sum(s.reserved_amount for s in terms.shares) if terms else 0,
            "returned": loan.returned_at is not None,
            "inspected": latest is not None,
            "latest_damage_amount": latest.damage_amount if latest else None,
            "settled": settlement is not None,
            "claimed_amount": settlement.claimed_amount if settlement else None,
            "deducted_amount": settlement.deducted_amount if settlement else None,
            "refunded_amount": settlement.refunded_amount if settlement else None,
            "settlement_id": settlement.settlement_id if settlement else None,
        }

    def booking_deposit_view(self, booking: Booking, loans: Sequence[TourLoan]) -> dict:
        booking_loans = [l for l in loans if l.booking_id == booking.booking_id]
        booking_loans = sorted(booking_loans, key=lambda l: l.booth_id)
        auths = [
            a.to_view(self.funder_name(a.funder_id))
            for a in self.list_authorizations(booking.booking_id)
        ]
        vouchers = [self.loan_detail_view(l) for l in booking_loans]
        for v in vouchers:
            v["artifact_name"] = None
        return {
            "booking_id": booking.booking_id,
            "status": booking.status,
            "venue": booking.venue,
            "pickup_at": booking.pickup_at,
            "due_at": booking.due_at,
            "authorizations": auths,
            "vouchers": vouchers,
            "all_settled": bool(booking_loans)
            and all(l.loan_id in self.settlements for l in booking_loans),
        }

    # ------------------------------------------------------------------
    # 持久化编解码
    # ------------------------------------------------------------------
    def to_state(self) -> dict:
        return {
            "config": self.config.to_dict(),
            "accounts": [asdict(a) for a in self.accounts.values()],
            "authorizations": [asdict(a) for a in self.authorizations.values()],
            "terms": [asdict(t) for t in self.terms.values()],
            "inspections": [asdict(i) for lst in self.inspections.values() for i in lst],
            "settlements": [asdict(s) for s in self.settlements.values()],
        }

    @classmethod
    def from_state(cls, state: dict) -> "DepositLedger":
        config = DepositConfig.from_dict(state.get("config", {}))
        ledger = cls(config)
        for raw in state.get("accounts", []):
            ledger.accounts[raw["funder_id"]] = Account(
                funder_id=raw["funder_id"],
                available=raw["available"],
                occupied=raw.get("occupied", 0),
                deducted=raw.get("deducted", 0),
            )
        for raw in state.get("authorizations", []):
            ledger.authorizations[(raw["booking_id"], raw["funder_id"])] = Authorization(
                booking_id=raw["booking_id"],
                funder_id=raw["funder_id"],
                cap=raw.get("cap"),
                revoked=raw.get("revoked", False),
                request_id=raw.get("request_id", ""),
                seq=raw.get("seq", 0),
                clock=raw.get("clock", 0),
            )
        for raw in state.get("terms", []):
            ledger.terms[raw["loan_id"]] = DepositTerms(
                loan_id=raw["loan_id"],
                booking_id=raw["booking_id"],
                booth_id=raw["booth_id"],
                artifact_id=raw["artifact_id"],
                deposit=raw["deposit"],
                late_fee_per_unit=raw["late_fee_per_unit"],
                shares=[DepositShare(**s) for s in raw.get("shares", [])],
            )
        for raw in state.get("inspections", []):
            insp = Inspection(
                inspection_id=raw["inspection_id"],
                loan_id=raw["loan_id"],
                damage_amount=raw["damage_amount"],
                request_id=raw.get("request_id", ""),
                seq=raw.get("seq", 0),
                clock=raw.get("clock", 0),
            )
            ledger.inspections.setdefault(insp.loan_id, []).append(insp)
        for raw in state.get("settlements", []):
            receipt = Settlement(
                settlement_id=raw["settlement_id"],
                loan_id=raw["loan_id"],
                booking_id=raw["booking_id"],
                request_id=raw.get("request_id", ""),
                seq=raw.get("seq", 0),
                clock=raw.get("clock", 0),
                returned_at=raw["returned_at"],
                due_at=raw["due_at"],
                overdue_units=raw["overdue_units"],
                late_fee_rate=raw["late_fee_rate"],
                late_fee_amount=raw["late_fee_amount"],
                damage_amount=raw["damage_amount"],
                inspection_seq=raw.get("inspection_seq", 0),
                claimed_amount=raw["claimed_amount"],
                deposit=raw["deposit"],
                deducted_amount=raw["deducted_amount"],
                refunded_amount=raw["refunded_amount"],
                lines=[SettlementLine(**ln) for ln in raw.get("lines", [])],
            )
            ledger.settlements[receipt.loan_id] = receipt
        return ledger
