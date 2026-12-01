"""本地 HTTP 服务（仅标准库），JSON in / JSON out。

路由见模块底部 ``ROUTES``。所有业务逻辑在 KilnService 的锁内执行，
HTTP 工作线程并发调用也能得到一致的实测证据快照。
"""

from __future__ import annotations

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, List, Tuple

from .mock_data import build_kiln
from .service import ApiError, KilnService


class _Handler(BaseHTTPRequestHandler):
    service: KilnService = None  # 由工厂注入

    def log_message(self, fmt: str, *args) -> None:  # 静音默认访问日志
        return

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ApiError(400, "BAD_JSON", f"请求体不是合法 JSON：{exc}")
        if not isinstance(data, dict):
            raise ApiError(400, "BAD_JSON", "请求体必须是 JSON 对象")
        return data

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        try:
            for pattern, verb, func in ROUTES:
                match = re.fullmatch(pattern, self.path)
                if match and verb == method:
                    body = self._read_json() if method == "POST" else {}
                    status, payload = func(self.service, match, body)
                    self._send(status, payload)
                    return
            self._send(404, {"error": "NOT_FOUND", "detail": f"无此路由：{self.path}"})
        except ApiError as exc:
            self._send(exc.status, exc.to_dict())
        except Exception as exc:  # 兜底，避免工作线程静默崩溃
            self._send(500, {"error": "INTERNAL", "detail": str(exc)})


# ----------------------------------------------------------------------
# 路由处理函数：(service, regex match, body) -> (status, payload)
# ----------------------------------------------------------------------
def _cell(body: dict, key: str = "cell"):
    raw = body.get(key)
    if not (isinstance(raw, list) and len(raw) == 2 and all(isinstance(v, int) for v in raw)):
        raise ApiError(400, "BAD_CELL", f"{key} 必须是两个整数构成的数组 [x, y]")
    return raw[0], raw[1]


def h_overview(svc: KilnService, match, body) -> Tuple[int, dict]:
    return 200, svc.kiln_overview()


def h_schedule(svc: KilnService, match, body) -> Tuple[int, dict]:
    return 200, svc.get_schedule().to_dict()


def h_confirm(svc: KilnService, match, body) -> Tuple[int, dict]:
    piece_id = body.get("piece_id")
    placement_id = body.get("placement_id")
    if not piece_id or not placement_id:
        raise ApiError(400, "MISSING_FIELDS", "需要 piece_id 与 placement_id")
    return 201, svc.confirm_placement(piece_id, placement_id)


def h_confirmations(svc: KilnService, match, body) -> Tuple[int, dict]:
    return 200, svc.list_confirmations()


def h_witness_post(svc: KilnService, match, body) -> Tuple[int, dict]:
    cell = _cell(body)
    witness_type = body.get("witness_type")
    sample_id = body.get("sample_id")
    if not witness_type or not sample_id:
        raise ApiError(400, "MISSING_FIELDS", "需要 witness_type 与 sample_id")
    reading = body.get("reading")
    if reading is not None and not isinstance(reading, int):
        raise ApiError(400, "BAD_READING", "reading 必须是整数或 null")
    return 201, svc.record_witness(cell, witness_type, sample_id, reading)


def h_witness_list(svc: KilnService, match, body) -> Tuple[int, dict]:
    return 200, svc.list_witness()


def h_correction(svc: KilnService, match, body) -> Tuple[int, dict]:
    witness_type = body.get("witness_type")
    kind = body.get("kind")
    if not witness_type or not kind:
        raise ApiError(400, "MISSING_FIELDS", "需要 witness_type 与 kind")
    reason = body.get("reason", "")
    return 201, svc.apply_correction(
        witness_type=witness_type,
        kind=kind,
        value=body.get("value"),
        reason=reason,
    )


def h_corrections(svc: KilnService, match, body) -> Tuple[int, dict]:
    return 200, svc.list_corrections()


def h_grade(svc: KilnService, match, body) -> Tuple[int, dict]:
    piece_id = match.group("piece_id")
    return 200, svc.get_piece_grade(piece_id)


def h_loan_create(svc: KilnService, match, body) -> Tuple[int, dict]:
    piece_id = body.get("piece_id")
    if not piece_id:
        raise ApiError(400, "MISSING_FIELDS", "需要 piece_id")
    return 201, svc.create_loan(piece_id)


def h_loans(svc: KilnService, match, body) -> Tuple[int, dict]:
    return 200, svc.list_loans()


def h_traces(svc: KilnService, match, body) -> Tuple[int, dict]:
    loan_id = match.group("loan_id")
    return 200, svc.list_traces(loan_id)


ROUTES: List[Tuple[str, str, Callable]] = [
    (r"/api/kiln", "GET", h_overview),
    (r"/api/schedule", "GET", h_schedule),
    (r"/api/confirmations", "GET", h_confirmations),
    (r"/api/confirmations", "POST", h_confirm),
    (r"/api/witness", "GET", h_witness_list),
    (r"/api/witness", "POST", h_witness_post),
    (r"/api/corrections", "GET", h_corrections),
    (r"/api/corrections", "POST", h_correction),
    (r"/api/loans", "GET", h_loans),
    (r"/api/loans", "POST", h_loan_create),
    (r"/api/loans/(?P<loan_id>[^/]+)/traces", "GET", h_traces),
    (r"/api/pieces/(?P<piece_id>[^/]+)/grade", "GET", h_grade),
]


def build_server(host: str = "127.0.0.1", port: int = 8080) -> ThreadingHTTPServer:
    service = KilnService(build_kiln())
    handler = type("Handler", (_Handler,), {"service": service})
    server = ThreadingHTTPServer((host, port), handler)
    server.service = service  # 方便测试直接访问
    return server


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="陶艺拼炉与样片判级模拟服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    server = build_server(args.host, args.port)
    print(f"陶艺拼炉判级服务已启动: http://{args.host}:{args.port}")
    print("提示: GET /api/kiln 查看炉次，GET /api/schedule 查看排程")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
