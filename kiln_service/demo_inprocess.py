#!/usr/bin/env python3
"""进程内完整业务演示（无需启动 HTTP）：

排程 -> 解释 -> 实际确认 -> 见证登记 -> 实际分级 -> 外借冻结
-> 有号订正 -> 追查开单/恢复不删单 -> 未知与外借拦截。

运行：python3 -I demo_inprocess.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from kiln_svc import KilnService, build_kiln  # noqa: E402


def main() -> None:
    svc = KilnService(build_kiln())

    print("=" * 68)
    print("一、拼炉排程（目标：合格件数最多 → 最低预估等级和最大 → ID/摆位次序）")
    print("=" * 68)
    schedule = svc.get_schedule()
    for g in schedule.selected:
        piece = svc.kiln.pieces[g.placement.piece_id]
        print(
            f"  入选 {g.placement.placement_id}: 作者 {piece.author} 釉 {piece.glaze} "
            f"格 {[list(c) for c in g.placement.cells]} 预估等级 {g.predicted_level}"
        )
    print(f"  => 合格件数 {schedule.selected_count}，预估等级和 {schedule.objective_sum}")

    print("\n未入选/被排除件的约束解释：")
    for e in schedule.explanations:
        where = f"[{e.placement_id}] " if e.placement_id else ""
        print(f"  - {e.piece_id} {e.code} {where}{e.detail}")
    print("  注：预估等级仅用于排程，不作为最终等级。")

    print("\n" + "=" * 68)
    print("二、实际确认与见证（每件只接受一次最终摆位；样片身份固定）")
    print("=" * 68)
    svc.confirm_placement("P1", "P1-o0-a1")
    print("  P1 已确认最终摆位 P1-o0-a1，占格 (0,0),(1,0)，需要 TA 见证")
    for cell in [(0, 0), (1, 0)]:
        svc.record_witness(tuple(cell), "TA", f"S-{cell[0]}-{cell[1]}", 90 if cell == (0, 0) else 82)
        print(f"  登记见证 {cell} TA 样片 S-{cell[0]}-{cell[1]}")

    print("\n" + "=" * 68)
    print("三、实际分级（必需格有效读数齐全，按最小读数分级）")
    print("=" * 68)
    grade = svc.get_piece_grade("P1")
    print(f"  最小有效读数 {grade['min_effective_reading']} -> 实际等级 {grade['grade']}")
    print(f"  （同件排程预估等级为 {grade['predicted_level']}，仅作对照，不是最终等级）")

    print("\n" + "=" * 68)
    print("四、外借：按本次判定达标才放行，借出即冻结认可等级")
    print("=" * 68)
    loan = svc.create_loan("P1")
    print(f"  外借凭证 {loan['loan_id']}，冻结等级 {loan['frozen_level']}，证据版本 {loan['evidence_version']}")

    print("\n" + "=" * 68)
    print("五、有号订正与追查（与凭证冻结等级比较，不与上次校正后等级比较）")
    print("=" * 68)
    r1 = svc.apply_correction("TA", "delta", -25, "1号订正：TA 校片失准")
    print(f"  订正{r1['correction']['seq']} 后实际等级 {svc.get_piece_grade('P1')['grade']}，"
          f"新开追查 {len(r1['traces_created'])} 张，仅影响实际使用 TA 的件 {r1['affected_pieces']}")
    r2 = svc.apply_correction("TA", "set", 70, "2号订正：复校")
    print(f"  订正{r2['correction']['seq']} 后实际等级 {svc.get_piece_grade('P1')['grade']}，"
          f"仍低于冻结等级，再开 {len(r2['traces_created'])} 张")
    r3 = svc.apply_correction("TA", "set", 90, "3号订正：恢复")
    print(f"  订正{r3['correction']['seq']} 后等级恢复 {svc.get_piece_grade('P1')['grade']}，"
          f"新开追查 {len(r3['traces_created'])} 张，既有追查不删除")
    traces = svc.list_traces(loan["loan_id"])["traces"]
    print(f"  凭证 {loan['loan_id']} 累计追查 {len(traces)} 张：")
    for t in traces:
        print(f"    {t['trace_id']}: 冻结 {t['frozen_level']} -> {t['new_level']}（订正 {t['correction_seq']} 号触发）")

    print("\n" + "=" * 68)
    print("六、读数失准变未知：不达标不得外借")
    print("=" * 68)
    svc.apply_correction("TA", "nullify", None, "4号订正：样片失效")
    view = svc.get_piece_grade("P1")
    print(f"  当前实际等级：{view['grade']}，缺失/失效格 {view['missing_cells']}")
    try:
        svc.create_loan("P1")
    except Exception as exc:  # noqa: BLE001
        print(f"  外借被拒：{getattr(exc, 'code', type(exc).__name__)} - {exc}")


if __name__ == "__main__":
    main()
