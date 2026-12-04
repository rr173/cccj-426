#!/usr/bin/env python3
"""数字雕版运行服务测试套件。"""

import copy
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from woodcut import (Canvas, LocalTransport, LossyTransport, ManualClock,
                     ProgramError, ReviewService, RunService, diff_records,
                     validate_program, verify_record)
from woodcut.sample import sample_program

PAINT = [36, 90, 200, 150]
CLOCK = 1_700_000_007


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="woodcut-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.review = ReviewService(self.tmp / "review")
        self.review.set_policy({"default": 0, "table": {"1": 6, "2": 3}})
        self.clock = ManualClock(CLOCK)
        self.transport = LossyTransport(LocalTransport(self.review))
        self.svc = RunService(self.tmp / "run", self.transport, self.clock)

    def run_ok(self, run_id, prog=None):
        rec = self.svc.start_run(prog or sample_program(), paint=PAINT,
                                 run_id=run_id)
        self.assertEqual(rec["status"], "success", rec["error"])
        return rec


class TestRunAndRecord(Base):
    def test_success_fixes_canvas_reads_and_values(self):
        rec = self.run_ok("A")
        self.assertEqual([e["kind"] for e in rec["reads"]],
                         ["clock", "query", "query"])
        self.assertEqual(rec["reads"][0]["value"], CLOCK)      # 电话钟已记录
        self.assertEqual([e["value"] for e in rec["reads"][1:]], [6, 3])
        self.assertEqual([e["seq"] for e in rec["reads"][1:]], [1, 2])
        self.assertIsNotNone(rec["canvas"])
        self.assertTrue(verify_record(rec).ok)

    def test_paint_numbers_recorded(self):
        rec = self.run_ok("A")
        self.assertEqual(rec["params"]["paint"], PAINT)

    def test_teacher_changes_answer_mid_run(self):
        def hook(req_id, key, resp):
            if req_id == "B:1":
                self.review.set_policy({"default": 0, "table": {"1": 6, "2": 9}})
        self.svc.transport = LossyTransport(
            LocalTransport(self.review, on_response=hook))
        rec = self.run_ok("B")
        self.assertEqual(rec["reads"][1]["value"], 6)  # 旧答复
        self.assertEqual(rec["reads"][2]["value"], 9)  # 运行中更换后的新答复

    def test_each_answer_consumes_one_seq_permanently(self):
        self.run_ok("A")
        self.run_ok("B")
        seqs = [a["seq"] for a in self.review.all_answers()]
        self.assertEqual(seqs, [1, 2, 3, 4])  # 单调递增，不复用

    def test_conditional_query_on_previous_value(self):
        # 答复 2 < 5 ⇒ 程序跳过第二次查询
        self.review.set_policy({"default": 0, "table": {"1": 2, "2": 1}})
        rec = self.run_ok("D")
        self.assertEqual([e["kind"] for e in rec["reads"]], ["clock", "query"])
        # 答复 6 ≥ 5 ⇒ 做第二次查询
        self.review.set_policy({"default": 0, "table": {"1": 6, "2": 1}})
        rec2 = self.run_ok("E")
        self.assertEqual(len(rec2["reads"]), 3)


class TestLossAndResume(Base):
    def test_retry_after_loss_dedups_seq(self):
        self.transport.drop_once.add("R:1")   # 首个查询的回包丢一次
        rec = self.run_ok("R")                # max_retries=1 ⇒ 重试成功
        self.assertEqual(len(self.review.all_answers()), 2)  # 只消耗 2 个序号
        self.assertEqual([e["seq"] for e in rec["reads"][1:]], [1, 2])

    def test_failure_then_resume_keeps_seq_and_answer(self):
        self.svc.max_retries = 0
        self.transport.drop_always.add("C:2")
        rec = self.svc.start_run(sample_program(), paint=PAINT, run_id="C")
        self.assertEqual(rec["status"], "failed")
        lost = self.review.get_by_req("C:2")
        self.assertIsNotNone(lost)                    # 审核实际已作答
        seq_before = self.review.next_seq

        self.transport.drop_always.clear()            # 网络恢复
        rec2 = self.svc.resume_run("C")
        self.assertEqual(rec2["status"], "success", rec2["error"])
        self.assertEqual(rec2["reads"][2]["seq"], lost["seq"])   # 原序号
        self.assertEqual(rec2["reads"][2]["value"], lost["answer"])  # 原回答
        self.assertEqual(self.review.next_seq, seq_before)  # 未再消耗
        self.assertTrue(verify_record(rec2).ok)

    def test_resume_reuses_recorded_clock(self):
        self.svc.max_retries = 0
        self.transport.drop_always.add("C:2")
        self.svc.start_run(sample_program(), paint=PAINT, run_id="C")
        self.clock.set(CLOCK + 999)                   # 电话钟已变
        self.transport.drop_always.clear()
        rec2 = self.svc.resume_run("C")
        self.assertEqual(rec2["reads"][0]["value"], CLOCK)  # 沿用记录的原取值

    def test_resume_survives_service_restart(self):
        self.svc.max_retries = 0
        self.transport.drop_always.add("C:2")
        self.svc.start_run(sample_program(), paint=PAINT, run_id="C")
        # 两个服务各自重启（各自磁盘恢复）
        review2 = ReviewService(self.tmp / "review")
        svc2 = RunService(self.tmp / "run", LocalTransport(review2), self.clock)
        rec2 = svc2.resume_run("C")
        self.assertEqual(rec2["status"], "success", rec2["error"])

    def test_new_run_gets_current_answers(self):
        rec_a = self.run_ok("A")
        self.review.set_policy({"default": 0, "table": {"1": 2, "2": 1}})
        rec_d = self.run_ok("D")
        self.assertEqual(rec_a["reads"][1]["value"], 6)   # 旧运行保持旧答复
        self.assertEqual(rec_d["reads"][1]["value"], 2)   # 新运行拿当前答复
        self.assertNotEqual(rec_a["reads"][1]["seq"], rec_d["reads"][1]["seq"])

    def test_teacher_correction_preserves_old_answers(self):
        self.run_ok("A")
        before = json.dumps(self.review.all_answers(), sort_keys=True)
        self.review.set_policy({"default": 9, "table": {"1": 9}})
        after = json.dumps(self.review.all_answers(), sort_keys=True)
        self.assertEqual(before, after)                    # 旧答复不变
        self.assertEqual(self.review.get_by_seq(1)["answer"], 6)


class TestOfflineVerification(Base):
    def test_replay_without_review_service(self):
        rec = self.run_ok("A")
        # verify_record 只依赖记录本身（无审核端、无时钟）
        res = verify_record(rec)
        self.assertTrue(res.ok, res.errors)
        self.assertEqual(res.replayed_rows, rec["canvas"])

    def test_record_is_self_contained(self):
        rec = self.run_ok("A")
        other = self.tmp / "elsewhere.json"
        other.write_text(json.dumps(rec), encoding="utf-8")
        loaded = json.loads(other.read_text(encoding="utf-8"))
        self.assertTrue(verify_record(loaded).ok)

    def test_forged_answer_is_visible(self):
        rec = self.run_ok("A")
        forged = copy.deepcopy(rec)
        forged["reads"][1]["value"] = 2
        res = verify_record(forged)
        self.assertFalse(res.ok)
        self.assertTrue(any("链式校验和" in e for e in res.errors))
        self.assertTrue(any("画布" in e for e in res.errors))
        d = diff_records(rec, forged)
        self.assertTrue(d["read_diffs"])
        # 伪造的答复使重放输出偏离原件画布
        self.assertIsNotNone(res.replayed_rows)
        self.assertNotEqual(res.replayed_rows, rec["canvas"])

    def test_omitted_answer_is_visible(self):
        rec = self.run_ok("A")
        omitted = copy.deepcopy(rec)
        del omitted["reads"][2]
        res = verify_record(omitted)
        self.assertFalse(res.ok)
        self.assertTrue(any("遗漏" in e for e in res.errors))
        # 抹掉中间一条 ⇒ 后续读取错位，同样可见
        omitted2 = copy.deepcopy(rec)
        del omitted2["reads"][1]
        res2 = verify_record(omitted2)
        self.assertFalse(res2.ok)

    def test_failed_record_verifies_reads_chain(self):
        self.svc.max_retries = 0
        self.transport.drop_always.add("C:2")
        rec = self.svc.start_run(sample_program(), paint=PAINT, run_id="C")
        res = verify_record(rec)
        self.assertTrue(res.ok, res.errors)   # 失败记录：链与散列仍可核
        self.assertTrue(res.notes)


class TestInstructionSetLimits(Base):
    def test_unknown_op_rejected(self):
        with self.assertRaises(ProgramError):
            validate_program({"main": [{"op": "system", "cmd": "rm -rf /"}]})

    def test_user_code_is_inert_data(self):
        # 程序只是数据：恶意字符串永远不会被执行
        with self.assertRaises(ProgramError):
            validate_program({"main": [{"op": "__import__('os').system('id')"}]})
        prog = {"main": [{"op": "mov", "dst": 0,
                          "src": {"lit": 1}}],
                "subs": {}}
        validate_program(prog)  # 合法程序正常通过

    def test_extra_fields_rejected(self):
        with self.assertRaises(ProgramError):
            validate_program({"main": [{"op": "set", "x": 0, "y": 0,
                                        "color": 1, "backdoor": "x"}]})

    def test_step_limit_terminates_runaway(self):
        prog = {"main": [
            {"op": "repeat", "count": 1000, "body": [
                {"op": "repeat", "count": 1000, "body": [
                    {"op": "mov", "dst": 0, "src": 1}]}]}]}
        rec = self.svc.start_run(prog, paint=PAINT, run_id="X")
        self.assertEqual(rec["status"], "failed")
        self.assertIn("步数超限", rec["error"])

    def test_call_depth_limit(self):
        prog = {"main": [{"op": "call", "name": "f"}],
                "subs": {"f": [{"op": "call", "name": "f"}]}}
        rec = self.svc.start_run(prog, paint=PAINT, run_id="X")
        self.assertEqual(rec["status"], "failed")
        self.assertIn("深度", rec["error"])

    def test_canvas_is_bounded(self):
        prog = {"main": [
            {"op": "fill", "x0": -100, "y0": -100, "x1": 9999, "y1": 9999,
             "color": 7}]}
        rec = self.svc.start_run(prog, paint=PAINT, run_id="X")
        self.assertEqual(rec["status"], "success", rec["error"])
        self.assertEqual(len(rec["canvas"]), 32)
        self.assertTrue(all(len(r) == 32 for r in rec["canvas"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
