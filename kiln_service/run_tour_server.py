#!/usr/bin/env python3
"""启动巡展预订 HTTP 服务：python3 run_tour_server.py --port 8090"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from kiln_svc.tour_http import build_tour_server  # noqa: E402


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="陶艺协会巡展预订模拟服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    args = parser.parse_args()
    server = build_tour_server(args.host, args.port)
    print(f"巡展预订服务已启动: http://{args.host}:{args.port}/api/tour/health")
    print("提示: GET /api/tour/state 查看模拟库存与时钟，GET /api/tour/plan 查看当前方案")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
