#!/usr/bin/env python3
"""同端口启动原有拼炉判级服务与巡展预订服务：python3 run_all_server.py --port 8080"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from kiln_svc.tour_http import build_combined_server  # noqa: E402


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="陶艺协会综合模拟服务（拼炉判级 + 巡展预订）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    server = build_combined_server(args.host, args.port)
    print(f"综合服务已启动: http://{args.host}:{args.port}")
    print("  拼炉判级: GET /api/kiln, GET /api/schedule, POST /api/loans ...")
    print("  巡展预订: GET /api/tour/state, POST /api/tour/bookings ...")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
