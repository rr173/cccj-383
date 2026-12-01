#!/usr/bin/env python3
"""启动本地 HTTP 服务：python3 run_server.py --port 8080"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from kiln_svc.http_app import main  # noqa: E402

if __name__ == "__main__":
    main()
