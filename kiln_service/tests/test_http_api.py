"""HTTP 端到端集成测试：真实启动 ThreadingHTTPServer，用 urllib 调用。"""

import json
import threading
import unittest
import urllib.error
import urllib.request

from kiln_svc.http_app import build_server


class HttpIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = build_server("127.0.0.1", 0)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def _request(self, path, method="GET", body=None):
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_kiln_overview(self):
        status, body = self._request("/api/kiln")
        self.assertEqual(status, 200)
        self.assertEqual(body["kiln_id"], "K1")
        self.assertIn([4, 3], body["missing_estimate_cells"])
        self.assertTrue(body["candidate_placements"])

    def test_full_flow_over_http(self):
        # 1. 排程
        status, schedule = self._request("/api/schedule")
        self.assertEqual(status, 200)
        self.assertEqual(schedule["selected_count"], 6)
        self.assertTrue(any(e["code"] == "AUTHOR_QUOTA_FULL" for e in schedule["explanations"]))

        # 2. 确认 P1 摆位（只接受一次）
        status, confirmed = self._request(
            "/api/confirmations",
            "POST",
            {"piece_id": "P1", "placement_id": "P1-o0-a1"},
        )
        self.assertEqual(status, 201)
        status, again = self._request(
            "/api/confirmations",
            "POST",
            {"piece_id": "P1", "placement_id": "P1-o0-a1"},
        )
        self.assertEqual(status, 409)
        self.assertEqual(again["error"], "ALREADY_CONFIRMED")

        # 3. 登记 TA 见证
        for cell in [(0, 0), (1, 0)]:
            status, payload = self._request(
                "/api/witness",
                "POST",
                {
                    "cell": cell,
                    "witness_type": "TA",
                    "sample_id": f"S-{cell[0]}-{cell[1]}",
                    "reading": 90,
                },
            )
            self.assertEqual(status, 201)

        # 样片身份固定
        status, fixed = self._request(
            "/api/witness",
            "POST",
            {"cell": [0, 0], "witness_type": "TA", "sample_id": "X", "reading": 10},
        )
        self.assertEqual(status, 409)
        self.assertEqual(fixed["error"], "WITNESS_IDENTITY_FIXED")

        # 4. 实际等级
        status, grade = self._request("/api/pieces/P1/grade")
        self.assertEqual(status, 200)
        self.assertEqual(grade["grade"], 3)

        # 5. 外借冻结
        status, loan = self._request("/api/loans", "POST", {"piece_id": "P1"})
        self.assertEqual(status, 201)
        self.assertEqual(loan["frozen_level"], 3)

        # 6. 有号订正 -> 追查（90 -> 70，最小 70 -> 等级 2 < 冻结 3）
        status, correction = self._request(
            "/api/corrections",
            "POST",
            {"witness_type": "TA", "kind": "delta", "value": -20, "reason": "校片失准"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(correction["correction"]["seq"], 1)
        self.assertEqual(len(correction["traces_created"]), 1)

        status, grade2 = self._request("/api/pieces/P1/grade")
        self.assertEqual(grade2["grade"], 2)

        # 7. 追查查询
        status, traces = self._request(f"/api/loans/{loan['loan_id']}/traces")
        self.assertEqual(status, 200)
        self.assertEqual(len(traces["traces"]), 1)

        # 8. 未知场景：nullify
        status, _ = self._request(
            "/api/corrections",
            "POST",
            {"witness_type": "TA", "kind": "nullify", "reason": "失效"},
        )
        self.assertEqual(status, 201)
        status, grade3 = self._request("/api/pieces/P1/grade")
        self.assertEqual(grade3["grade"], "unknown")

        # 未知时不得再借
        status, blocked = self._request("/api/loans", "POST", {"piece_id": "P1"})
        self.assertEqual(status, 409)
        self.assertEqual(blocked["error"], "LOAN_REQUIREMENT_NOT_MET")

    def test_unknown_route_and_bad_json(self):
        status, body = self._request("/api/nope")
        self.assertEqual(status, 404)
        req = urllib.request.Request(
            self.base + "/api/confirmations",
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


if __name__ == "__main__":
    unittest.main()
