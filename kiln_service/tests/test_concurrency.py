"""并发测试：并发借出与订正必须匹配一致的实测证据版本。"""

import threading
import unittest

from kiln_svc import KilnService, build_kiln


class ConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.svc = KilnService(build_kiln())
        self.svc.confirm_placement("P1", "P1-o0-a1")
        for cell in [(0, 0), (1, 0)]:
            self.svc.record_witness(tuple(cell), "TA", f"S-{cell[0]}-{cell[1]}", 90)

    def test_concurrent_loans_see_consistent_evidence(self):
        loans = []
        errors = []

        def borrow():
            try:
                loans.append(self.svc.create_loan("P1"))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=borrow) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertFalse(errors)
        self.assertEqual(len(loans), 20)
        # 所有在订正前发出的外借，冻结等级与证据版本一致
        versions = {loan["evidence_version"] for loan in loans}
        self.assertEqual(len(versions), 1)
        self.assertTrue(all(loan["frozen_level"] == 3 for loan in loans))

    def test_concurrent_corrections_serialised_and_traces_not_duplicated(self):
        for _ in range(3):
            self.svc.create_loan("P1")
        barrier = threading.Barrier(8)
        outcomes = []

        def correct(kind, value, reason):
            barrier.wait()
            outcomes.append(
                self.svc.apply_correction("TA", kind, value, reason)
            )

        specs = [
            ("set", 55, "失准1"),
            ("set", 58, "失准2"),
            ("delta", -5, "失准3"),
            ("set", 90, "恢复1"),
            ("set", 60, "失准4"),
            ("set", 92, "恢复2"),
            ("nullify", None, "失效"),
            ("set", 88, "复校"),
        ]
        threads = [threading.Thread(target=correct, args=s) for s in specs]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # 订正顺序号严格连续、无重复
        seqs = [o["correction"]["seq"] for o in outcomes]
        self.assertEqual(sorted(seqs), list(range(1, 9)))

        # 每张外借凭证对每个订正至多一条追查，总数 = 触发订正数 x 凭证数
        traces = self.svc.list_traces()["traces"]
        pairs = [(t["loan_id"], t["correction_seq"]) for t in traces]
        self.assertEqual(len(pairs), len(set(pairs)))

        # 最终证据版本对所有查询一致
        grade = self.svc.get_piece_grade("P1")
        witnesses = self.svc.list_witness()
        self.assertEqual(grade["evidence_version"], witnesses["evidence_version"])

    def test_loan_and_correction_interleaving_invariant(self):
        """外借冻结的等级必须等于其证据版本对应的当时等级。"""
        frozen = []
        lock = threading.Lock()

        def worker(borrow_first):
            if borrow_first:
                with lock:
                    loan = self.svc.create_loan("P1")
                    grade = self.svc.get_piece_grade("P1")
                    frozen.append((loan["frozen_level"], loan["evidence_version"], grade["grade"]))
            self.svc.apply_correction("TA", "set", 70, "并发失准")
            if not borrow_first:
                with lock:
                    loan = self.svc.create_loan("P1")
                    grade = self.svc.get_piece_grade("P1")
                    frozen.append((loan["frozen_level"], loan["evidence_version"], grade["grade"]))

        threads = [
            threading.Thread(target=worker, args=(True,)),
            threading.Thread(target=worker, args=(False,)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(frozen), 2)
        for frozen_level, version, grade_at_version in frozen:
            self.assertEqual(frozen_level, grade_at_version)
            self.assertIsInstance(version, int)


if __name__ == "__main__":
    unittest.main()
