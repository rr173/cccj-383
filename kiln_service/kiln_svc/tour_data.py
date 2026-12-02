"""手工设计的巡展模拟数据（无外部依赖、可复现）。

世界 T1：模拟时钟起点 ``NOW0 = 1000``（整数时刻，只向前推进）。
三个展馆 V1/V2/V3 互为跨馆调拨，配置调拨时长（同馆为 0）：

- V1 青瓷馆 ↔ V2 白瓷馆：30
- V1 青瓷馆 ↔ V3 黑釉馆：60
- V2 白瓷馆 ↔ V3 黑釉馆：45

14 件巡展器物各有初始库位、可调拨时刻与自身外借门槛；
其中故意布置了：低等级不达自身门槛（T09/T11）、晚可调拨（T08/T12）、
跨馆调拨紧窗口（T08→V2）等场景，供测试与演示复现。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Tuple

from .tour_models import Artifact, Venue

WORLD_ID = "TOUR-T1"
NOW0 = 1000

VENUES: Tuple[Venue, ...] = (
    Venue("V1", "青瓷馆"),
    Venue("V2", "白瓷馆"),
    Venue("V3", "黑釉馆"),
)

#: 配置的跨馆调拨时间（分钟/时刻单位）；查询用 :func:`travel_minutes`。
TRANSFER_MINUTES: Dict[Tuple[str, str], int] = {
    ("V1", "V1"): 0,
    ("V2", "V2"): 0,
    ("V3", "V3"): 0,
    ("V1", "V2"): 30,
    ("V2", "V1"): 30,
    ("V1", "V3"): 60,
    ("V3", "V1"): 60,
    ("V2", "V3"): 45,
    ("V3", "V2"): 45,
}

#: artifact_id -> (名称, 初始库位, 可调拨时刻, 自身外借门槛, 初始实测等级)
_ARTIFACT_TABLE: Tuple[Tuple[str, str, str, int, int, object], ...] = (
    ("T01", "莲瓣碗", "V1", 900, 2, 3),
    ("T02", "刻花盘", "V1", 900, 2, 2),
    ("T03", "梅子青瓶", "V1", 900, 3, 3),
    ("T04", "白瓷盏", "V2", 900, 1, 2),
    ("T05", "定窑刻花瓶", "V2", 900, 2, 3),
    ("T06", "黑釉茶盏", "V3", 900, 2, 2),
    ("T07", "兔毫盏", "V3", 900, 3, 3),
    ("T08", "青瓷洗", "V1", 1020, 1, 2),
    ("T09", "白瓷小杯", "V2", 900, 2, 1),   # 实测 1 < 自身外借门槛 2
    ("T10", "黑釉罐", "V3", 900, 1, 3),
    ("T11", "莲纹罐", "V1", 900, 3, 2),     # 实测 2 < 自身外借门槛 3
    ("T12", "青白瓷碗", "V2", 1050, 2, 3),   # 晚可调拨
    ("T13", "酱釉瓶", "V3", 900, 1, 1),
    ("T14", "青釉壶", "V1", 900, 2, 3),
)


@dataclass
class TourWorld:
    """巡展模拟世界：时钟、展馆、调拨配置与库存器物档案。"""

    world_id: str
    now: int
    venues: Dict[str, Venue]
    transfer_minutes: Dict[Tuple[str, str], int]
    artifacts: Dict[str, Artifact] = field(default_factory=dict)

    def travel_minutes(self, from_venue: str, to_venue: str) -> int:
        if from_venue == to_venue:
            return 0
        try:
            return self.transfer_minutes[(from_venue, to_venue)]
        except KeyError as exc:  # 未配置的馆间调拨视为错误配置
            raise KeyError(f"未配置 {from_venue} -> {to_venue} 的调拨时间") from exc

    def venue_name(self, venue_id: str) -> str:
        return self.venues[venue_id].name


def build_tour_world() -> TourWorld:
    artifacts: Dict[str, Artifact] = {}
    for aid, name, venue, ready_at, loan_min, level in _ARTIFACT_TABLE:
        artifacts[aid] = Artifact(
            artifact_id=aid,
            name=name,
            initial_venue=venue,
            ready_at=ready_at,
            loan_min_level=loan_min,
            base_level=level,
        )
    return TourWorld(
        world_id=WORLD_ID,
        now=NOW0,
        venues={v.venue_id: v for v in VENUES},
        transfer_minutes=dict(TRANSFER_MINUTES),
        artifacts=artifacts,
    )
