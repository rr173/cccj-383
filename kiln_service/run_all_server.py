#!/usr/bin/env python3
"""同端口启动原有拼炉判级服务与巡展预订服务：python3 run_all_server.py --port 8080

可选 ``--data-dir`` / ``--deposit-config``，语义与 run_tour_server.py 相同：
给出保证金配置即启用模拟保证金结算；给出数据目录即原子持久化并支持重启恢复。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from kiln_svc.deposit import load_deposit_config  # noqa: E402
from kiln_svc.tour_data import build_tour_world  # noqa: E402
from kiln_svc.tour_http import build_combined_server  # noqa: E402


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="陶艺协会综合模拟服务（拼炉判级 + 巡展预订 + 模拟保证金）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--data-dir", default=None, help="本地数据目录（巡展/保证金状态原子持久化）")
    parser.add_argument("--deposit-config", default=None, help="保证金配置 JSON 路径")
    args = parser.parse_args()

    deposit_config = None
    if args.deposit_config:
        deposit_config = load_deposit_config(
            args.deposit_config, artifact_ids=build_tour_world().artifacts.keys()
        )
        print(f"已启用模拟保证金：{args.deposit_config}")
    if args.data_dir:
        print(f"本地数据目录：{os.path.abspath(args.data_dir)}")

    server = build_combined_server(
        args.host, args.port, data_dir=args.data_dir, deposit_config=deposit_config
    )
    print(f"综合服务已启动: http://{args.host}:{args.port}")
    print("  拼炉判级: GET /api/kiln, GET /api/schedule, POST /api/loans ...")
    print("  巡展预订: GET /api/tour/state, POST /api/tour/bookings ...")
    print("  保证金:   GET /api/tour/deposit/accounts, POST /api/tour/deposit/authorize ...")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
