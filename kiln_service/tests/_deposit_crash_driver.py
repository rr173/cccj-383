#!/usr/bin/env python3
"""崩溃恢复子进程驱动（由 tests/test_tour_deposit.py 以子进程启动，不被测试发现）。

用法：
    python3 -I _deposit_crash_driver.py <data_dir> <handover|settle>

在目标操作的**持久化提交点**模拟进程中断：把 ``TourStore.save_snapshot``
替换为“写好临时快照并 fsync 后、``os.replace`` 原子改名前 ``os._exit(99)``”。
于是正式 ``tour_state.json`` 停留在上一笔已完成操作的快照，残留
``tour_state.json.tmp`` 不会被加载——恢复后只能看到目标整笔“尚未生效”。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kiln_svc.deposit import build_demo_deposit_config  # noqa: E402
from kiln_svc.tour_service import TourService  # noqa: E402
from kiln_svc.tour_store import TourStore  # noqa: E402


def main() -> int:
    data_dir = sys.argv[1]
    point = sys.argv[2]

    cfg = build_demo_deposit_config()
    svc = TourService(deposit_config=cfg, data_dir=data_dir)

    # 固定剧情：CR-BK 两展位（A→T01 押金 1200/费率 60；B→T02 押金 900/费率 45），
    # 两个出资方各给 10000 的整套授权（账户初始各 200000）。
    svc.submit_booking(
        {
            "booking_id": "CR-BK",
            "venue": "V1",
            "pickup_at": 1100,
            "due_at": 1200,
            "booths": [
                {"booth_id": "A", "acceptable": ["T01"], "min_grade": 2},
                {"booth_id": "B", "acceptable": ["T02"], "min_grade": 2},
            ],
        }
    )
    svc.authorize_booking("CR-BK", "F-SP", 10000, request_id="CR-AUTH-SP")
    svc.authorize_booking("CR-BK", "F-V1", 10000, request_id="CR-AUTH-V1")
    svc.advance_clock(to=1100)

    def crash_before_replace(self, data: dict) -> None:
        """模拟在原子 rename 之前被 SIGKILL：临时文件已落盘，正式快照未更新。"""
        self.dir.mkdir(parents=True, exist_ok=True)
        with self.tmp_path.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, ensure_ascii=False))
            fh.flush()
            os.fsync(fh.fileno())
        os._exit(99)

    if point == "handover":
        # 安装崩溃钩子后只发起交接；其末尾唯一一次快照提交即崩溃点。
        TourStore.save_snapshot = crash_before_replace  # type: ignore[assignment]
        svc.handover("CR-BK", request_id="CR-HO")
        print("ERROR: handover 未按预期中断", file=sys.stderr)
        return 2

    if point == "settle":
        # 交接/归还/验收均正常持久化，然后在结算快照提交点崩溃。
        handover = svc.handover("CR-BK", request_id="CR-HO")
        loan_by_artifact = {l["artifact_id"]: l["loan_id"] for l in handover["loans"]}
        svc.advance_clock(to=1200)  # 恰在应还时刻归还 → 超时量 0
        svc.confirm_return("T01", request_id="CR-RET-T01")
        svc.confirm_return("T02", request_id="CR-RET-T02")
        svc.register_inspection(loan_by_artifact["T01"], 0, request_id="CR-INSP-T01")
        svc.register_inspection(loan_by_artifact["T02"], 0, request_id="CR-INSP-T02")

        original_save = TourStore.save_snapshot

        def crash_on_settlement(self, data: dict) -> None:
            deposit = data.get("deposit") or {}
            if deposit.get("settlements"):
                crash_before_replace(self, data)
            original_save(self, data)

        TourStore.save_snapshot = crash_on_settlement  # type: ignore[assignment]
        svc.settle_loan(loan_by_artifact["T01"], request_id="CR-SET-T01")
        print("ERROR: settle 未按预期中断", file=sys.stderr)
        return 2

    print(f"未知崩溃点：{point}", file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main())
