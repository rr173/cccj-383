#!/usr/bin/env python3
"""启动巡展预订 HTTP 服务：python3 run_tour_server.py --port 8090

保证金结算为可选能力：

- ``--deposit-config deposit_demo.json``：启用模拟保证金（每件器物押金/
  迟还费率 + 出资方模拟账户初始余额）；
- ``--data-dir ./data_tour``：把全部巡展/保证金/请求记录以原子快照持久化
  到该目录，重启后从同一目录恢复（崩溃恢复只可见整笔生效或尚未生效）；
- 两者都不给时，保持原有纯内存巡展用法（与旧版本完全一致）。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from kiln_svc.deposit import load_deposit_config  # noqa: E402
from kiln_svc.tour_data import build_tour_world  # noqa: E402
from kiln_svc.tour_http import build_tour_server  # noqa: E402


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="陶艺协会巡展预订模拟服务（可选模拟保证金结算）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument(
        "--data-dir",
        default=None,
        help="本地数据目录：启用后所有状态原子持久化，重启从同一目录恢复",
    )
    parser.add_argument(
        "--deposit-config",
        default=None,
        help="保证金配置 JSON 路径（出资方账户初始余额、每件器物押金与迟还费率）",
    )
    args = parser.parse_args()

    deposit_config = None
    if args.deposit_config:
        artifact_ids = build_tour_world().artifacts.keys()
        deposit_config = load_deposit_config(args.deposit_config, artifact_ids=artifact_ids)
        print(f"已启用模拟保证金：配置 {args.deposit_config}，"
              f"出资方 {[f.funder_id for f in deposit_config.funders]}，"
              f"规则 {len(deposit_config.rules)} 件器物")
    if args.data_dir:
        print(f"本地数据目录：{os.path.abspath(args.data_dir)}（原子快照持久化 + 重启恢复）")

    server = build_tour_server(
        args.host, args.port, data_dir=args.data_dir, deposit_config=deposit_config
    )
    print(f"巡展预订服务已启动: http://{args.host}:{args.port}/api/tour/health")
    print("提示: GET /api/tour/state 查看模拟库存与时钟，GET /api/tour/plan 查看当前方案")
    if deposit_config is not None:
        print("保证金: GET /api/tour/deposit/config | /deposit/accounts | /deposit/loans")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
