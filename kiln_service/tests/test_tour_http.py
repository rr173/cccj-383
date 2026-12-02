"""巡展 HTTP 端到端测试：真实 ThreadingHTTPServer + urllib，
并验证综合服务同端口挂载原有拼炉接口与巡展接口、两套外借入口分离。"""

import json
import threading
import unittest
import urllib.error
import urllib.request

from kiln_svc.tour_http import build_combined_server, build_tour_server


class TourHttpTests(unittest.TestCase):
    def setUp(self):
        self.server = build_tour_server("127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _request(self, path, method="GET", body=None):
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_health_state_and_clock(self):
        status, body = self._request("/api/tour/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        status, state = self._request("/api/tour/state")
        self.assertEqual(status, 200)
        self.assertEqual(state["world_id"], "TOUR-T1")
        self.assertEqual(state["now"], 1000)
        self.assertEqual(state["transfer_minutes"]["V1->V3"], 60)
        self.assertEqual(len(state["artifacts"]), 14)
        status, clock = self._request("/api/tour/clock")
        self.assertEqual(clock["now"], 1000)

    def test_full_http_flow(self):
        # 1. 受理两个可联合配齐的预订
        b1 = {
            "booking_id": "HTTP-B1", "venue": "V1", "pickup_at": 1100, "due_at": 1200,
            "booths": [
                {"booth_id": "A", "acceptable": ["T01", "T14"], "min_grade": 2},
                {"booth_id": "B", "acceptable": ["T02"], "min_grade": 2},
            ],
        }
        status, body = self._request("/api/tour/bookings", "POST", b1)
        self.assertEqual(status, 201, body)
        self.assertEqual(body["booking"]["assignment"], {"A": "T01", "B": "T02"})

        b2 = {
            "booking_id": "HTTP-B2", "venue": "V1", "pickup_at": 1200, "due_at": 1300,
            "booths": [{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}],
        }
        status, body = self._request("/api/tour/bookings", "POST", b2)
        self.assertEqual(status, 201, body)
        self.assertEqual(body["booking"]["assignment"], {"A": "T01"})  # 同馆同时刻接续

        # 2. 冲突预订被闸门拒绝
        bad = {
            "booking_id": "HTTP-B3", "venue": "V1", "pickup_at": 1200, "due_at": 1300,
            "booths": [{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}],
        }
        status, body = self._request("/api/tour/bookings", "POST", bad)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "BOOKING_NOT_FEASIBLE")
        self.assertIn("shortages", body)

        # 3. 校验错误
        status, body = self._request(
            "/api/tour/bookings",
            "POST",
            {"booking_id": "BAD", "venue": "V1", "pickup_at": 900, "due_at": 1200,
             "booths": [{"booth_id": "A", "acceptable": ["T01"], "min_grade": 2}]},
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "PICKUP_BEFORE_NOW")

        # 4. 推进时钟到取件时刻并整套交接
        status, body = self._request("/api/tour/clock/advance", "POST", {"to": 1100})
        self.assertEqual(status, 200)
        self.assertEqual(body["expired_bookings"], [])
        status, body = self._request("/api/tour/bookings/HTTP-B1/handover", "POST", {})
        self.assertEqual(status, 201, body)
        self.assertEqual(len(body["loans"]), 2)
        loan_id = body["loans"][0]["loan_id"]
        # 重复交接
        status, body = self._request("/api/tour/bookings/HTTP-B1/handover", "POST", {})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "ALREADY_HANDED_OVER")

        # 5. 订正触发追查
        status, body = self._request(
            "/api/tour/corrections", "POST",
            {"artifact_id": "T01", "kind": "set", "value": 1, "reason": "HTTP 降级"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(len(body["traces_created"]), 1)
        status, traces = self._request(f"/api/tour/loans/{loan_id}/traces")
        self.assertEqual(status, 200)
        self.assertEqual(len(traces["traces"]), 1)

        # 6. 逐件归还
        status, body = self._request("/api/tour/returns", "POST", {"artifact_id": "T01"})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["loan"]["returned"])
        status, body = self._request("/api/tour/returns", "POST", {"artifact_id": "T01"})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "ALREADY_RETURNED")

        # 7. 查询与事件流水
        status, bookings = self._request("/api/tour/bookings")
        self.assertEqual(status, 200)
        ids = {b["booking_id"]: b["status"] for b in bookings["bookings"]}
        self.assertEqual(ids["HTTP-B1"], "handed_over")
        self.assertEqual(ids["HTTP-B3"], "rejected")
        status, events = self._request("/api/tour/events")
        self.assertEqual(status, 200)
        seqs = [e["seq"] for e in events["events"]]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))
        status, plan = self._request("/api/tour/plan")
        self.assertEqual(status, 200)
        self.assertIn("tie_break_key", plan)

        # 8. 404 与坏 JSON
        status, body = self._request("/api/tour/nope")
        self.assertEqual(status, 404)
        req = urllib.request.Request(
            self.base + "/api/tour/bookings",
            data=b"{not-json",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=10)
            self.fail("应当返回 400")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 400)
            self.assertEqual(json.loads(exc.read())["error"], "BAD_JSON")

    def test_cancel_endpoint(self):
        status, _ = self._request(
            "/api/tour/bookings", "POST",
            {"booking_id": "HTTP-C1", "venue": "V3", "pickup_at": 1100, "due_at": 1200,
             "booths": [{"booth_id": "A", "acceptable": ["T10"], "min_grade": 1}]},
        )
        self.assertEqual(status, 201)
        status, body = self._request("/api/tour/bookings/HTTP-C1/cancel", "POST", {})
        self.assertEqual(status, 200)
        self.assertEqual(body["booking"]["status"], "cancelled")
        status, body = self._request("/api/tour/bookings/HTTP-C1/handover", "POST", {})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "BOOKING_CANCELLED")


class CombinedServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = build_combined_server("127.0.0.1", 0)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def _get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def _post(self, path, body):
        req = urllib.request.Request(
            self.base + path, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_both_services_coexist_and_loan_entries_separated(self):
        status, kiln = self._get("/api/kiln")
        self.assertEqual(status, 200)
        self.assertEqual(kiln["kiln_id"], "K1")
        status, tour = self._get("/api/tour/state")
        self.assertEqual(status, 200)
        self.assertEqual(tour["world_id"], "TOUR-T1")
        # 原有入口 /api/loans 只认拼炉件 P1..P9；巡展器物 T01 不能走该入口。
        status, body = self._post("/api/loans", {"piece_id": "T01"})
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "PIECE_NOT_FOUND")
        # 原有拼炉流程入口仍可用（排程接口）。
        status, schedule = self._get("/api/schedule")
        self.assertEqual(status, 200)
        self.assertEqual(schedule["selected_count"], 6)
        # 巡展外借统一走交接入口：未交接前没有巡展凭证。
        status, loans = self._get("/api/tour/loans")
        self.assertEqual(status, 200)
        self.assertEqual(loans["loans"], [])


if __name__ == "__main__":
    unittest.main()
