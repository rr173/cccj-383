"""巡展预订全流程进程内演示（无需启动 HTTP，确定性模拟数据）。

剧情覆盖：受理闸门与联合换件、跨馆调拨窗口、同馆同时刻还/取接续、
取消重排、时钟推进与失效边界、整套原子交接、重复交接拦截、
实测订正触发原凭证追查、逐件归还、到期未还断供与归还后重建调拨、
全局事件处理顺序。

运行：python3 -I demo_tour.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from kiln_svc.service import ApiError  # noqa: E402
from kiln_svc.tour_service import TourService  # noqa: E402


def j(obj) -> str:
    import json

    return json.dumps(obj, ensure_ascii=False, indent=2)


def section(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def show_booking(svc: TourService, bid: str) -> None:
    v = svc.get_booking(bid)
    print(f"  预订 {bid} [{v['status']}] {v['venue']} 取件 {v['pickup_at']} 应还 {v['due_at']} "
          f"整套配齐={v['complete']} 安排={v['assignment']}")
    for s in v["shortages"]:
        print(f"    缺件展位 {s['booth_id']}: {s['code']} — {s['detail']}")
        for c in s["candidate_checks"]:
            if c["reasons"]:
                print(f"      - {c['artifact_id']} 等级={c['measured_level']} 原因={c['reasons']}")


def main() -> None:
    svc = TourService()

    section("一、模拟世界：时钟起点 1000；三馆调拨配置；14 件器物的初始库位/可调拨时刻/外借门槛")
    ov = svc.overview()
    print(f"  时钟 now={ov['now']}；调拨时间 {ov['transfer_minutes']}")
    for a in ov["artifacts"]:
        print(f"  {a['artifact_id']} {a['name']:<6} 初始库位 {a['initial_venue']} "
              f"可调拨时刻 {a['transfer_ready_at']:>5} 自身外借门槛 {a['artifact_loan_min_level']} "
              f"实测等级 {a['measured_level']}")

    section("二、馆方提交预订（每个展位给白名单与最低实测等级），全局字典序排程")
    b1 = {
        "booking_id": "BK-2001", "venue": "V1", "pickup_at": 1100, "due_at": 1200,
        "booths": [
            {"booth_id": "A", "acceptable": ["T01", "T03", "T08", "T14"], "min_grade": 2},
            {"booth_id": "B", "acceptable": ["T02", "T11", "T14"], "min_grade": 2},
        ],
    }
    b2 = {
        "booking_id": "BK-2002", "venue": "V2", "pickup_at": 1150, "due_at": 1260,
        "booths": [
            {"booth_id": "A", "acceptable": ["T04", "T05", "T12"], "min_grade": 2},
            {"booth_id": "B", "acceptable": ["T09", "T13", "T04"], "min_grade": 1},
        ],
    }
    b3 = {
        "booking_id": "BK-2003", "venue": "V3", "pickup_at": 1200, "due_at": 1300,
        "booths": [
            {"booth_id": "A", "acceptable": ["T06", "T07", "T10"], "min_grade": 2},
            {"booth_id": "B", "acceptable": ["T13", "T06"], "min_grade": 1},
        ],
    }
    b4 = {
        "booking_id": "BK-2004", "venue": "V1", "pickup_at": 1200, "due_at": 1300,
        "booths": [{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}],
    }
    for b in (b1, b2, b3, b4):
        r = svc.submit_booking(b)
        print(f"  受理 {b['booking_id']}（受理序号 {r['booking']['accepted_seq']}）"
              f" 安排 {r['booking']['assignment']}")
    plan = svc.plan_view()
    print(f"  => 配齐套数 {plan['objective_sets']}，保留上次用件 {plan['retention']}，"
          f"规范键 {plan['tie_break_key']}")
    for a in plan["assignments"]:
        print(f"     {a['booking_id']}/{a['booth_id']} -> {a['artifact_id']} @{a['venue']} "
              f"取件 {a['pickup_at']}；上段 {a['source_venue']}@{a['source_free_at']} "
              f"调拨 {a['transfer_minutes']} 到达 {a['arrival_at']}")
    print("  关键接续：BK-2001 的 T01 应还 1200（V1）→ BK-2004 同馆 1200 取件，同一时刻允许；")
    print("            BK-2002-B 的 T13 从 V3（900 可调拨）调拨 45 → V2 到达 945 ≤ 1150。")

    section("三、受理闸门：紧调拨窗口的新预订自身配不齐 → 拒绝并给出可解释缺件")
    tight = {
        "booking_id": "BK-2005", "venue": "V2", "pickup_at": 1040, "due_at": 1100,
        "booths": [{"booth_id": "A", "acceptable": ["T08"], "min_grade": 1}],
    }
    try:
        svc.submit_booking(tight)
        print("  意外：BK-2005 被受理")
    except ApiError as exc:
        print(f"  BK-2005 被拒：{exc.code}")
        c = exc.extra["shortages"][0]["candidate_checks"][0]
        print(f"    T08：到达时刻 {c['arrival_at']}，原因 {c['reasons']}（需 1020+30=1050 > 取件 1040）")
    ok = {
        "booking_id": "BK-2006", "venue": "V2", "pickup_at": 1060, "due_at": 1120,
        "booths": [{"booth_id": "A", "acceptable": ["T08"], "min_grade": 1}],
    }
    r = svc.submit_booking(ok)
    print(f"  窗口放宽到 1060（到达 1050）→ BK-2006 受理，安排 {r['booking']['assignment']}")
    r = svc.cancel_booking("BK-2006")
    print(f"  取消尚未交接的 BK-2006 → 状态 {r['booking']['status']}，T08 回到可调配供给")

    section("四、时钟推进到 1100：BK-2001 在预约取件时刻整套原子交接，逐件生成外借凭证")
    adv = svc.advance_clock(to=1100)
    print(f"  时钟 {adv['from_clock']} -> {adv['clock']}；过期单 {adv['expired_bookings']}（恰在取件时刻不过期）")
    h = svc.handover("BK-2001")
    for l in h["loans"]:
        print(f"  凭证 {l['loan_id']}：{l['artifact_id']} 在 {l['venue']} 交接，"
              f"冻结实测等级 {l['frozen_level']}，应还 {l['due_at']}")
    try:
        svc.handover("BK-2001")
    except ApiError as exc:
        print(f"  重复交接被拦截：{exc.code}（凭证数仍为 {len(svc.loans)}）")

    section("五、实测等级订正：T01 降级 → 立即重排；已交接凭证照常开追查；恢复不删单")
    r1 = svc.apply_grade_correction("T01", "set", 1, "1号订正：实测降级为 1")
    print(f"  订正 {r1['correction']['seq']} 后 T01 等级={r1['artifact']['measured_level']}，"
          f"新开追查 {len(r1['traces_created'])} 张")
    show_booking(svc, "BK-2004")
    r2 = svc.apply_grade_correction("T01", "set", 3, "2号订正：复校恢复 3")
    print(f"  复校后 T01 等级={r2['artifact']['measured_level']}，新开追查 "
          f"{len(r2['traces_created'])} 张（回到冻结等级，不再触发）")
    show_booking(svc, "BK-2004")
    traces = svc.list_traces()["traces"]
    print(f"  累计追查 {len(traces)} 张（既有追查不删除、同订正不重复）：")
    for t in traces:
        print(f"    {t['trace_id']} 凭证 {t['loan_id'][:14]} 冻结 {t['frozen_level']} -> 新等级 {t['new_level']}（订正 {t['correction_seq']}）")

    section("六、按取件时刻推进并交接 BK-2002 / BK-2003")
    svc.advance_clock(to=1150)
    h2 = svc.handover("BK-2002")
    print(f"  BK-2002 交接成功，凭证 {len(h2['loans'])} 张："
          f"{[(l['artifact_id'], l['frozen_level']) for l in h2['loans']]}")
    svc.advance_clock(to=1200)
    h3 = svc.handover("BK-2003")
    print(f"  BK-2003 交接成功，凭证 {len(h3['loans'])} 张："
          f"{[(l['artifact_id'], l['frozen_level']) for l in h3['loans']]}")

    section("七、同馆还件/取件同一时刻：未先归还时 BK-2004 交接整套失败；先逐件归还再交接")
    try:
        svc.handover("BK-2004")
    except ApiError as exc:
        print(f"  未确认 T01 归还即交接 → {exc.code}：{exc.extra['failures'][0]['code']}")
        print("  整套保持不动：BK-2004 仍为 pending，凭证总数未增加")
    ret = svc.confirm_return("T01")
    print(f"  逐件确认 T01 在 V1 实际归还，归还时刻 {ret['loan']['returned_at']}；"
          f"按 V1/1200 重建供给并重排")
    h4 = svc.handover("BK-2004")
    print(f"  BK-2004 交接成功，凭证 {h4['loans'][0]['loan_id']}（T01 冻结等级 "
          f"{h4['loans'][0]['frozen_level']}）")

    section("八、到期未还断开供给；实际归还后按展馆与时刻重建调拨")
    svc.submit_booking({
        "booking_id": "BK-2007", "venue": "V3", "pickup_at": 1320, "due_at": 1420,
        "booths": [{"booth_id": "A", "acceptable": ["T13"], "min_grade": 1}],
    })
    print("  提交 BK-2007（V3 取件 1320）：预排按 BK-2002 的 T13 应还 1260（V2）"
          "+ 调拨 45 = 1305 ≤ 1320 接续")
    svc.advance_clock(to=1261)
    v = svc.get_booking("BK-2007")
    print(f"  时钟到 1261，T13 借件（应还 1260）到期未还 → BK-2007 配齐={v['complete']}，"
          f"原因 {v['shortages'][0]['candidate_checks'][0]['reasons']}")
    svc.confirm_return("T13")
    v = svc.get_booking("BK-2007")
    print(f"  确认 T13 在 V2 于 1261 实际归还 → 到达 V3 时刻 {1261 + 45} ≤ 1320，"
          f"BK-2007 重新配齐={v['complete']}，安排={v['assignment']}")

    section("九、全局处理顺序流水（并发操作的串行化解释）与最终单据")
    for e in svc.list_events()["events"]:
        print(f"  #{e['seq']:>2} clock={e['clock']:<5} {e['type']} {e['detail'].get('booking_id', '')}")
    print(f"\n  凭证总数 {len(svc.loans)}；追查总数 {len(svc.traces)}；"
          f"事件序号 1..{svc.list_events()['event_seq']} 连续。")
    print("  所有数据均为模拟数据，可由 tests/test_tour_*.py 复现校验。")


if __name__ == "__main__":
    main()
