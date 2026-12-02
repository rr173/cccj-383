"""巡展预订本地 HTTP 接口（仅标准库），JSON in / JSON out。

路由前缀 ``/api/tour``。业务逻辑全部在 :class:`TourService` 的锁内执行，
HTTP 工作线程并发调用也对应同一条可解释的事件处理顺序。

:func:`build_tour_server` 只起巡展服务；:func:`build_combined_server`
在同一端口同时挂载原有拼炉判级接口（``/api/kiln``、``/api/loans`` 等）
与巡展接口——巡展库存的外借只走 ``/api/tour/bookings/{id}/handover``，
其他器物仍走原有 ``/api/loans`` 入口。
"""

from __future__ import annotations

import json
import re
from http.server import ThreadingHTTPServer
from typing import Callable, List, Optional, Tuple

from .http_app import _Handler as KilnHandler
from .mock_data import build_kiln
from .service import ApiError, KilnService
from .tour_data import build_tour_world
from .tour_service import TourService


class TourHandler(KilnHandler):
    """只服务巡展路由的处理器（复用 KilnHandler 的 JSON 收发工具）。"""

    tour: TourService = None  # 由工厂注入

    def do_GET(self) -> None:  # noqa: N802
        _tour_dispatch(self, "GET")

    def do_POST(self) -> None:  # noqa: N802
        _tour_dispatch(self, "POST")


class CombinedHandler(KilnHandler):
    """同一进程同时提供原有拼炉接口与巡展接口。"""

    tour: TourService = None

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch_both("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch_both("POST")

    def _dispatch_both(self, method: str) -> None:
        if self.path.startswith("/api/tour/") or self.path == "/api/tour":
            _tour_dispatch(self, method)
            return
        super()._dispatch(method)


# ----------------------------------------------------------------------
# 路由处理函数：(TourService, regex match, body) -> (status, payload)
# ----------------------------------------------------------------------
def h_state(svc: TourService, match, body) -> Tuple[int, dict]:
    return 200, svc.overview()


def h_clock_get(svc: TourService, match, body) -> Tuple[int, dict]:
    return 200, svc.clock_view()


def h_clock_advance(svc: TourService, match, body) -> Tuple[int, dict]:
    return 200, svc.advance_clock(to=body.get("to"), by=body.get("by"))


def h_booking_submit(svc: TourService, match, body) -> Tuple[int, dict]:
    return 201, svc.submit_booking(body)


def h_bookings_list(svc: TourService, match, body) -> Tuple[int, dict]:
    return 200, svc.list_bookings()


def h_booking_get(svc: TourService, match, body) -> Tuple[int, dict]:
    return 200, svc.get_booking(match.group("booking_id"))


def h_booking_cancel(svc: TourService, match, body) -> Tuple[int, dict]:
    return 200, svc.cancel_booking(match.group("booking_id"))


def h_booking_handover(svc: TourService, match, body) -> Tuple[int, dict]:
    return 201, svc.handover(match.group("booking_id"))


def h_return(svc: TourService, match, body) -> Tuple[int, dict]:
    artifact_id = body.get("artifact_id")
    if not isinstance(artifact_id, str) or not artifact_id:
        raise ApiError(400, "MISSING_FIELDS", "需要 artifact_id")
    venue = body.get("venue")
    if venue is not None and not isinstance(venue, str):
        raise ApiError(400, "BAD_VENUE", "venue 必须是字符串")
    return 200, svc.confirm_return(artifact_id, venue=venue)


def h_artifacts(svc: TourService, match, body) -> Tuple[int, dict]:
    return 200, svc.overview()  # overview 含全部器物视图


def h_artifact_get(svc: TourService, match, body) -> Tuple[int, dict]:
    with svc._lock:
        return 200, svc.artifact_view(match.group("artifact_id"))


def h_correction_post(svc: TourService, match, body) -> Tuple[int, dict]:
    artifact_id = body.get("artifact_id")
    kind = body.get("kind")
    if not isinstance(artifact_id, str) or not artifact_id:
        raise ApiError(400, "MISSING_FIELDS", "需要 artifact_id")
    if not kind:
        raise ApiError(400, "MISSING_FIELDS", "需要 kind：delta/set/nullify")
    reason = body.get("reason", "")
    if reason is None:
        reason = ""
    return 201, svc.apply_grade_correction(
        artifact_id, kind, body.get("value"), str(reason)
    )


def h_corrections(svc: TourService, match, body) -> Tuple[int, dict]:
    return 200, svc.list_corrections()


def h_plan(svc: TourService, match, body) -> Tuple[int, dict]:
    return 200, svc.plan_view()


def h_loans(svc: TourService, match, body) -> Tuple[int, dict]:
    return 200, svc.list_loans()


def h_traces(svc: TourService, match, body) -> Tuple[int, dict]:
    return 200, svc.list_traces(match.group("loan_id"))


def h_events(svc: TourService, match, body) -> Tuple[int, dict]:
    limit = body.get("limit") if body else None
    return 200, svc.list_events(limit=limit if isinstance(limit, int) else None)


TOUR_ROUTES: List[Tuple[str, str, Callable]] = [
    (r"/api/tour/health", "GET", lambda s, m, b: (200, {"ok": True, "service": "tour-booking"})),
    (r"/api/tour/state", "GET", h_state),
    (r"/api/tour/clock", "GET", h_clock_get),
    (r"/api/tour/clock/advance", "POST", h_clock_advance),
    (r"/api/tour/bookings", "GET", h_bookings_list),
    (r"/api/tour/bookings", "POST", h_booking_submit),
    (r"/api/tour/bookings/(?P<booking_id>[^/]+)", "GET", h_booking_get),
    (r"/api/tour/bookings/(?P<booking_id>[^/]+)/cancel", "POST", h_booking_cancel),
    (r"/api/tour/bookings/(?P<booking_id>[^/]+)/handover", "POST", h_booking_handover),
    (r"/api/tour/returns", "POST", h_return),
    (r"/api/tour/artifacts", "GET", h_artifacts),
    (r"/api/tour/artifacts/(?P<artifact_id>[^/]+)", "GET", h_artifact_get),
    (r"/api/tour/corrections", "GET", h_corrections),
    (r"/api/tour/corrections", "POST", h_correction_post),
    (r"/api/tour/plan", "GET", h_plan),
    (r"/api/tour/loans", "GET", h_loans),
    (r"/api/tour/loans/(?P<loan_id>[^/]+)/traces", "GET", h_traces),
    (r"/api/tour/events", "GET", h_events),
]


def _tour_dispatch(handler: KilnHandler, method: str) -> None:
    try:
        for pattern, verb, func in TOUR_ROUTES:
            match = re.fullmatch(pattern, handler.path)
            if match and verb == method:
                body = handler._read_json() if method == "POST" else {}
                status, payload = func(handler.tour, match, body)
                handler._send(status, payload)
                return
        handler._send(404, {"error": "NOT_FOUND", "detail": f"无巡展路由：{handler.path}"})
    except ApiError as exc:
        handler._send(exc.status, exc.to_dict())
    except Exception as exc:  # 兜底，避免工作线程静默崩溃
        handler._send(500, {"error": "INTERNAL", "detail": str(exc)})


def build_tour_server(host: str = "127.0.0.1", port: int = 8090,
                      service: Optional[TourService] = None) -> ThreadingHTTPServer:
    tour = service or TourService(build_tour_world())
    handler = type("TourHttpHandler", (TourHandler,), {"tour": tour})
    server = ThreadingHTTPServer((host, port), handler)
    server.tour = tour  # 方便测试直接访问
    return server


def build_combined_server(host: str = "127.0.0.1", port: int = 8090,
                          tour: Optional[TourService] = None,
                          kiln: Optional[KilnService] = None) -> ThreadingHTTPServer:
    """同端口挂载原有拼炉服务与巡展服务。"""
    kiln_svc = kiln or KilnService(build_kiln())
    tour_svc = tour or TourService(build_tour_world())
    handler = type(
        "CombinedHttpHandler",
        (CombinedHandler,),
        {"service": kiln_svc, "tour": tour_svc},
    )
    server = ThreadingHTTPServer((host, port), handler)
    server.service = kiln_svc
    server.tour = tour_svc
    return server
