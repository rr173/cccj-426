#!/usr/bin/env python3
"""印件交接、退回与质检召回测试套件（仅依赖标准库，可重复运行）。

覆盖：
- 登记：已领纸锁机订单才能登记、份号区间合法、同一份只登记一次、
  来源以实际领料记录为准、登记后进散放区、失败不留部分变更；
- 换箱：散放区 <-> 箱互移、每份只有一个位置、换箱不改来源、整笔原子；
- 交接：整单原子成立（位置不符/未登记/被扣留都整单失败）、
  同一单号相同内容重送返回首次结果、换内容重用单号拒绝；
- 退回：允许部分退回、必须仍在原交接收件人手上、退回后可再交给他人、
  单据幂等、原交接与退回单据可查；
- 质检通知：新编号发出、按编号撤销、纸批/订单区间两种范围、
  覆盖发出后才登记的印件、命中即禁交出但退回与换箱照常、
  每条有效通知的当前清单（在手须扣留/仍待收回）、
  退回使份号从待收回移到实际接收位置、撤销只解除自己的影响；
- 持久化（含旧版无印件段的状态文件直接加载）、并发串行化、HTTP 入口。
"""

import json
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from woodcut.scheduling import (NotFound, Rejected, SchedulingError,
                                SchedulingService)
from woodcut.scheduling.api import build_server


# --------------------------------------------------------------- 测试夹具

def make_record(run_id, rows, status="success"):
    return {"run_id": run_id, "status": status, "canvas": rows,
            "params": {"width": len(rows[0]), "height": len(rows)}}


SMALL = make_record("small", [[1, 2], [1, 0]])
RECORDS = {"small": SMALL}

LOOSE = {"loose": True}


def box(name):
    return {"box": name}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="prints-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.svc = SchedulingService(
            self.tmp / "sched",
            record_loader=lambda rid: RECORDS[rid])
        self.svc.register_paper_batch("R1", "rice", 20, 1)
        self.svc.register_paper_batch("R2", "rice", 20, 1)
        self.svc.register_paper_batch("H1", "hemp", 10, 1)
        self.svc.register_press("M1", 1, 12, ["rice", "hemp"], 8, 8, 4)
        self.svc.register_press("M1", 2, 12, ["rice", "hemp"], 8, 8, 4)

    def fulfilled(self, oid, qty=5, cells=2, batch="R1", shift=1, start=1,
                  run="small", papers=("rice",)):
        """确认并领料锁机一张订单，返回订单号。"""
        r = self.svc.submit_order(run, qty, list(papers), 1, 2, cells,
                                  order_id=oid)
        assert r["accepted"], r
        self.svc.pickup(oid, batch, "M1", shift, start)
        return oid

    def prints_at(self, order_id, copies):
        """查询若干份印件的当前位置。"""
        allp = {(p["order_id"], p["copy_no"]): p
                for p in self.svc.list_prints()}
        return {n: allp[(order_id, n)]["location"] for n in copies}


# --------------------------------------------------------------- 登记

class TestRegister(Base):
    def test_register_splits_and_source_from_fulfillment(self):
        self.fulfilled("O1", qty=5, batch="R1", shift=1, start=1)
        r1 = self.svc.register_prints("O1", 1, 3)   # 分次登记
        r2 = self.svc.register_prints("O1", 4, 5)
        self.assertEqual((r1["count"], r2["count"]), (3, 2))
        # 纸批/印机班次以实际领料记录为准
        ful = self.svc.get_order("O1")["fulfillment"]
        for r in (r1, r2):
            self.assertEqual(r["source"], {
                "batch_id": ful["batch_id"], "paper_type": "rice",
                "press_id": ful["press_id"], "shift": ful["shift"]})
        self.assertEqual(len(self.svc.list_prints("O1")), 5)

    def test_registered_prints_land_in_loose(self):
        self.fulfilled("O1", qty=2)
        self.svc.register_prints("O1", 1, 2)
        locs = self.prints_at("O1", [1, 2])
        self.assertEqual(locs[1], {"kind": "loose"})
        self.assertEqual(locs[2], {"kind": "loose"})

    def test_register_requires_fulfilled_order(self):
        self.svc.submit_order("small", 2, ["rice"], 1, 2, 2, order_id="A1")
        with self.assertRaises(Rejected):       # 待领料，未锁机
            self.svc.register_prints("A1", 1, 1)
        r = self.svc.submit_order("small", 100, ["rice"], 1, 2, 2,
                                  order_id="BIG")
        self.assertFalse(r["accepted"])          # 已解除
        with self.assertRaises(Rejected):
            self.svc.register_prints("BIG", 1, 1)
        with self.assertRaises(NotFound):        # 无此订单
            self.svc.register_prints("NOPE", 1, 1)

    def test_register_range_validation(self):
        self.fulfilled("O1", qty=3)
        for first, last in [(0, 1), (2, 1), (1, 4), (-1, 2)]:
            with self.assertRaises(SchedulingError):
                self.svc.register_prints("O1", first, last)
        with self.assertRaises(SchedulingError):
            self.svc.register_prints("O1", "1", 2)   # 非整数
        self.assertEqual(self.svc.list_prints(), [])  # 全部未生效

    def test_duplicate_copy_rejected_and_registration_atomic(self):
        self.fulfilled("O1", qty=5)
        self.svc.register_prints("O1", 1, 3)
        with self.assertRaises(Rejected):
            self.svc.register_prints("O1", 3, 5)     # 3 已登记
        # 整笔失败：4、5 也没有被登记
        self.assertEqual([p["copy_no"] for p in self.svc.list_prints("O1")],
                         [1, 2, 3])

    def test_register_does_not_touch_scheduling_state(self):
        self.fulfilled("O1", qty=2, cells=3)
        before = self.svc.schedule()
        self.svc.register_prints("O1", 1, 2)
        after = self.svc.schedule()
        self.assertEqual(before["paper_batches"], after["paper_batches"])
        self.assertEqual(before["presses"], after["presses"])


# --------------------------------------------------------------- 换箱

class TestMove(Base):
    def setUp(self):
        super().setUp()
        self.fulfilled("O1", qty=4, batch="R1", start=1)
        self.svc.register_prints("O1", 1, 4)

    def test_loose_to_box_to_box_and_back(self):
        self.svc.move_prints([{"order_id": "O1", "first": 1, "last": 2}],
                             box("B1"))
        self.assertEqual(self.prints_at("O1", [1, 2])[1],
                         {"kind": "box", "box": "B1"})
        self.svc.move_prints([{"order_id": "O1", "copies": [1]}], box("B2"))
        self.assertEqual(self.prints_at("O1", [1])[1],
                         {"kind": "box", "box": "B2"})
        self.svc.move_prints([{"order_id": "O1", "copies": [1, 2]}], LOOSE)
        self.assertEqual(self.prints_at("O1", [1, 2])[2], {"kind": "loose"})

    def test_move_does_not_change_source(self):
        self.svc.move_prints([{"order_id": "O1", "first": 1, "last": 4}],
                             box("B1"))
        for p in self.svc.list_prints("O1"):
            self.assertEqual((p["batch_id"], p["press_id"], p["shift"]),
                             ("R1", "M1", 1))

    def test_move_unregistered_rejected_and_atomic(self):
        with self.assertRaises(Rejected):
            self.svc.move_prints(
                [{"order_id": "O1", "copies": [1, 9]}], box("B1"))
        # 整笔失败：1 号也没有动
        self.assertEqual(self.prints_at("O1", [1])[1], {"kind": "loose"})
        with self.assertRaises(Rejected):
            self.svc.move_prints(
                [{"order_id": "NOPE", "copies": [1]}], box("B1"))

    def test_move_out_copy_rejected(self):
        self.svc.handover("H1", "甲", [
            {"order_id": "O1", "copies": [1], "from": LOOSE}])
        with self.assertRaises(Rejected):
            self.svc.move_prints([{"order_id": "O1", "copies": [1]}], box("B1"))

    def test_move_blocked_copy_allowed(self):
        self.svc.issue_notice("N1", {"batch_id": "R1"})
        r = self.svc.move_prints([{"order_id": "O1", "copies": [1, 2]}],
                                 box("B1"))
        self.assertEqual(r["count"], 2)   # 换箱照常办理

    def test_move_location_must_be_box_or_loose(self):
        with self.assertRaises(SchedulingError):
            self.svc.move_prints([{"order_id": "O1", "copies": [1]}],
                                 {"box": ""})
        with self.assertRaises(SchedulingError):
            self.svc.move_prints([{"order_id": "O1", "copies": [1]}],
                                 {"handover_id": "H9"})


# --------------------------------------------------------------- 交接

class TestHandover(Base):
    def setUp(self):
        super().setUp()
        self.fulfilled("O1", qty=5, batch="R1", start=1)
        self.fulfilled("O2", qty=4, batch="R2", start=4)
        self.svc.register_prints("O1", 1, 5)
        self.svc.register_prints("O2", 1, 4)
        # 混装：一箱装着两张订单的印件
        self.svc.move_prints([{"order_id": "O1", "first": 1, "last": 3},
                              {"order_id": "O2", "first": 1, "last": 2}],
                             box("B1"))

    def test_handover_part_of_mixed_box(self):
        r = self.svc.handover("H1", "展点甲", [
            {"order_id": "O1", "first": 1, "last": 2, "from": box("B1")},
            {"order_id": "O2", "first": 1, "last": 2, "from": box("B1")}])
        self.assertTrue(r["accepted"])
        self.assertEqual(r["count"], 4)
        locs = self.prints_at("O1", [1, 2, 3])
        self.assertEqual(locs[1], {"kind": "handover", "handover_id": "H1"})
        self.assertEqual(locs[3], {"kind": "box", "box": "B1"})  # 部分留在箱里

    def test_handover_atomic_when_location_mismatch(self):
        with self.assertRaises(Rejected):
            self.svc.handover("H1", "甲", [
                {"order_id": "O1", "copies": [1], "from": box("B1")},
                {"order_id": "O1", "copies": [4], "from": box("B1")}])  # 4 在散放区
        # 整单不成立：1 号仍在 B1，单据未生成
        self.assertEqual(self.prints_at("O1", [1])[1],
                         {"kind": "box", "box": "B1"})
        with self.assertRaises(NotFound):
            self.svc.get_handover("H1")

    def test_handover_unregistered_or_duplicate_copy_fails(self):
        with self.assertRaises(Rejected):
            self.svc.handover("H1", "甲", [
                {"order_id": "O1", "copies": [1, 9], "from": box("B1")}])
        with self.assertRaises(SchedulingError):
            self.svc.handover("H1", "甲", [
                {"order_id": "O1", "copies": [1], "from": box("B1")},
                {"order_id": "O1", "first": 1, "last": 2, "from": box("B1")}])
        with self.assertRaises(SchedulingError):   # 缺 from
            self.svc.handover("H1", "甲", [
                {"order_id": "O1", "copies": [1]}])

    def test_handover_idempotent_replay_returns_first_result(self):
        items = [{"order_id": "O1", "first": 1, "last": 2, "from": box("B1")}]
        r1 = self.svc.handover("H1", "甲", items)
        # 份号已不在原位置，但相同内容重送仍返回首次办理结果
        r2 = self.svc.handover("H1", "甲", list(items))
        self.assertEqual(r1, r2)
        # 分组写法不同但内容相同，也视为同一单据
        r3 = self.svc.handover("H1", "甲", [
            {"order_id": "O1", "copies": [2, 1], "from": box("B1")}])
        self.assertEqual(r1, r3)
        self.assertEqual(len(self.svc.list_handovers()), 1)

    def test_handover_id_reuse_with_different_content_rejected(self):
        self.svc.handover("H1", "甲", [
            {"order_id": "O1", "copies": [1], "from": box("B1")}])
        with self.assertRaises(Rejected):   # 换收件人
            self.svc.handover("H1", "乙", [
                {"order_id": "O1", "copies": [1], "from": box("B1")}])
        with self.assertRaises(Rejected):   # 换份号
            self.svc.handover("H1", "甲", [
                {"order_id": "O1", "copies": [2], "from": box("B1")}])
        with self.assertRaises(Rejected):   # 换交出位置
            self.svc.handover("H1", "甲", [
                {"order_id": "O1", "copies": [1], "from": LOOSE}])

    def test_handover_blocked_by_active_notice(self):
        self.svc.issue_notice("N1", {"batch_id": "R1"})
        with self.assertRaises(Rejected):
            self.svc.handover("H1", "甲", [
                {"order_id": "O1", "copies": [1], "from": box("B1")}])
        # 未被命中的 O2 照常交出
        r = self.svc.handover("H2", "甲", [
            {"order_id": "O2", "copies": [1], "from": box("B1")}])
        self.assertTrue(r["accepted"])

    def test_handover_from_loose(self):
        r = self.svc.handover("H1", "甲", [
            {"order_id": "O1", "copies": [4, 5], "from": LOOSE}])
        self.assertEqual(r["count"], 2)


# --------------------------------------------------------------- 退回

class TestReturn(Base):
    def setUp(self):
        super().setUp()
        self.fulfilled("O1", qty=5, batch="R1", start=1)
        self.svc.register_prints("O1", 1, 5)
        self.svc.move_prints([{"order_id": "O1", "first": 1, "last": 4}],
                             box("B1"))
        self.svc.handover("H1", "展点甲", [
            {"order_id": "O1", "first": 1, "last": 4, "from": box("B1")}])

    def test_partial_return_to_box_and_loose(self):
        r1 = self.svc.return_prints("RT1", "H1",
                                    [{"order_id": "O1", "copies": [1, 2]}],
                                    box("B9"))
        self.assertEqual(r1["count"], 2)
        self.assertEqual([c["copy_no"] for c in r1["outstanding"]], [3, 4])
        r2 = self.svc.return_prints("RT2", "H1",
                                    [{"order_id": "O1", "copies": [3]}], LOOSE)
        self.assertEqual([c["copy_no"] for c in r2["outstanding"]], [4])
        locs = self.prints_at("O1", [1, 2, 3, 4])
        self.assertEqual(locs[1], {"kind": "box", "box": "B9"})
        self.assertEqual(locs[3], {"kind": "loose"})
        self.assertEqual(locs[4], {"kind": "handover", "handover_id": "H1"})
        # 原交接单可查：待收回与已退回（含退回单号）分列
        hd = self.svc.get_handover("H1")
        self.assertEqual([c["copy_no"] for c in hd["outstanding"]], [4])
        self.assertEqual([(c["copy_no"], c["return_id"]) for c in hd["returned"]],
                         [(1, "RT1"), (2, "RT1"), (3, "RT2")])
        self.assertFalse(hd["done"])

    def test_return_requires_still_with_recipient(self):
        self.svc.return_prints("RT1", "H1",
                               [{"order_id": "O1", "copies": [1]}], LOOSE)
        with self.assertRaises(Rejected):   # 已退回，不在收件人手上了
            self.svc.return_prints("RT2", "H1",
                                   [{"order_id": "O1", "copies": [1]}], LOOSE)
        with self.assertRaises(Rejected):   # 从未随 H1 交出
            self.svc.return_prints("RT3", "H1",
                                   [{"order_id": "O1", "copies": [5]}], LOOSE)
        with self.assertRaises(NotFound):   # 无此交接单
            self.svc.return_prints("RT4", "H9",
                                   [{"order_id": "O1", "copies": [2]}], LOOSE)
        # 全部失败不留变更：2..4 仍在收件人手上
        hd = self.svc.get_handover("H1")
        self.assertEqual([c["copy_no"] for c in hd["outstanding"]], [2, 3, 4])

    def test_return_atomic_when_one_copy_not_with_recipient(self):
        with self.assertRaises(Rejected):
            self.svc.return_prints("RT1", "H1",
                                   [{"order_id": "O1", "copies": [2, 5]}],
                                   box("B8"))
        self.assertEqual(self.prints_at("O1", [2])[2],
                         {"kind": "handover", "handover_id": "H1"})

    def test_return_idempotent_replay_and_reuse_rejected(self):
        items = [{"order_id": "O1", "copies": [1, 2]}]
        r1 = self.svc.return_prints("RT1", "H1", items, box("B9"))
        r2 = self.svc.return_prints("RT1", "H1", list(items), box("B9"))
        self.assertEqual(r1, r2)            # 重送返回首次办理结果
        with self.assertRaises(Rejected):   # 换接收位置
            self.svc.return_prints("RT1", "H1", items, LOOSE)
        with self.assertRaises(Rejected):   # 换份号
            self.svc.return_prints("RT1", "H1",
                                   [{"order_id": "O1", "copies": [3]}],
                                   box("B9"))
        self.assertEqual(len(self.svc.list_returns()), 1)

    def test_returned_copy_can_be_handed_to_another_recipient(self):
        self.svc.return_prints("RT1", "H1",
                               [{"order_id": "O1", "copies": [1]}], box("B9"))
        r = self.svc.handover("H2", "展点乙", [
            {"order_id": "O1", "copies": [1], "from": box("B9")}])
        self.assertTrue(r["accepted"])
        # 原交接单与退回单据仍可查
        self.assertEqual(self.svc.get_handover("H1")["recipient"], "展点甲")
        self.assertEqual(self.svc.get_return("RT1")["handover_id"], "H1")
        self.assertEqual(self.svc.get_handover("H2")["recipient"], "展点乙")

    def test_return_of_blocked_copy_allowed(self):
        self.svc.issue_notice("N1", {"batch_id": "R1"})
        r = self.svc.return_prints("RT1", "H1",
                                   [{"order_id": "O1", "copies": [1]}], LOOSE)
        self.assertEqual(r["count"], 1)     # 退回照常办理


# --------------------------------------------------------------- 质检通知

class TestNotice(Base):
    def setUp(self):
        super().setUp()
        self.fulfilled("O1", qty=5, batch="R1", start=1)
        self.fulfilled("O2", qty=4, batch="R1", start=4)   # 同一纸批
        self.fulfilled("O3", qty=3, batch="R2", shift=2, start=1)
        self.svc.register_prints("O1", 1, 5)
        self.svc.register_prints("O2", 1, 4)
        self.svc.register_prints("O3", 1, 3)

    def test_batch_scope_hits_all_orders_of_that_batch(self):
        n = self.svc.issue_notice("N1", {"batch_id": "R1"})
        self.assertTrue(n["active"])
        hit = {(p["order_id"], p["copy_no"])
               for p in self.svc.list_prints() if p["blocked"]}
        self.assertEqual(hit, {("O1", n) for n in range(1, 6)}
                         | {("O2", n) for n in range(1, 5)})

    def test_order_scope_hits_only_range(self):
        self.svc.issue_notice("N1", {"order_id": "O1", "first": 2, "last": 4})
        hit = {p["copy_no"] for p in self.svc.list_prints("O1")
               if p["blocked"]}
        self.assertEqual(hit, {2, 3, 4})
        self.assertFalse(any(p["blocked"] for p in self.svc.list_prints("O2")))

    def test_notice_covers_later_registrations(self):
        self.fulfilled("O4", qty=3, batch="R2", shift=2, start=5)
        self.svc.issue_notice("N1", {"order_id": "O4", "first": 2, "last": 3})
        self.svc.register_prints("O4", 1, 3)   # 通知发出后才登记
        blocked = {p["copy_no"] for p in self.svc.list_prints("O4")
                   if p["blocked"]}
        self.assertEqual(blocked, {2, 3})
        with self.assertRaises(Rejected):
            self.svc.handover("H1", "甲", [
                {"order_id": "O4", "copies": [2], "from": LOOSE}])
        r = self.svc.handover("H2", "甲", [   # 未命中的份号可交出
            {"order_id": "O4", "copies": [1], "from": LOOSE}])
        self.assertTrue(r["accepted"])

    def test_notice_requires_new_number(self):
        self.svc.issue_notice("N1", {"batch_id": "R1"})
        with self.assertRaises(Rejected):   # 即使内容相同也须用新编号
            self.svc.issue_notice("N1", {"batch_id": "R1"})
        with self.assertRaises(Rejected):
            self.svc.issue_notice("N1", {"batch_id": "R2"})

    def test_notice_scope_validation(self):
        with self.assertRaises(NotFound):
            self.svc.issue_notice("N1", {"batch_id": "NOPE"})
        self.svc.submit_order("small", 1, ["rice"], 1, 2, 1, order_id="A1")
        with self.assertRaises(Rejected):   # 未领料订单
            self.svc.issue_notice("N2", {"order_id": "A1", "first": 1,
                                         "last": 1})
        with self.assertRaises(SchedulingError):   # 区间越界
            self.svc.issue_notice("N3", {"order_id": "O1", "first": 1,
                                         "last": 99})
        with self.assertRaises(SchedulingError):   # 两种范围只能给一个
            self.svc.issue_notice("N4", {"batch_id": "R1", "order_id": "O1",
                                         "first": 1, "last": 1})
        with self.assertRaises(SchedulingError):
            self.svc.issue_notice("N5", {})
        self.assertEqual(self.svc.list_notices(), [])   # 全部未生效

    def test_revoke_releases_only_its_own_effect(self):
        self.svc.issue_notice("N1", {"batch_id": "R1"})
        self.svc.issue_notice("N2", {"order_id": "O1", "first": 1, "last": 2})
        self.svc.revoke_notice("N1")
        # N2 仍有效：O1 的 1、2 号仍被扣留；O1 其余与 O2 放行
        blocked = {(p["order_id"], p["copy_no"])
                   for p in self.svc.list_prints() if p["blocked"]}
        self.assertEqual(blocked, {("O1", 1), ("O1", 2)})
        self.svc.revoke_notice("N2")
        self.assertFalse(any(p["blocked"] for p in self.svc.list_prints()))
        with self.assertRaises(NotFound):
            self.svc.revoke_notice("NOPE")

    def test_revoked_notice_has_empty_listing(self):
        self.svc.issue_notice("N1", {"batch_id": "R1"})
        v = self.svc.revoke_notice("N1")
        self.assertFalse(v["active"])
        self.assertEqual(v["detained"], {"loose": [], "boxes": {}})
        self.assertEqual(v["outstanding"], [])

    def test_notice_listing_detained_and_outstanding(self):
        # 布局：O1:1..2 在箱 B1，O1:3 散放，O1:4..5 交给展点甲
        self.svc.move_prints([{"order_id": "O1", "copies": [1, 2]}], box("B1"))
        self.svc.handover("H1", "展点甲", [
            {"order_id": "O1", "copies": [4, 5], "from": LOOSE}])
        n = self.svc.issue_notice("N1", {"batch_id": "R1"})
        self.assertEqual([c["copy_no"] for c in n["detained"]["boxes"]["B1"]],
                         [1, 2])
        self.assertEqual([c["copy_no"] for c in n["detained"]["loose"]
                          if c["order_id"] == "O1"], [3])
        self.assertEqual(len(n["outstanding"]), 1)
        out = n["outstanding"][0]
        self.assertEqual((out["handover_id"], out["recipient"]),
                         ("H1", "展点甲"))
        self.assertEqual([c["copy_no"] for c in out["copies"]], [4, 5])
        # O2 也在 R1 上：散放着，全部须扣留
        self.assertEqual([c["copy_no"] for c in n["detained"]["loose"]
                          if c["order_id"] == "O2"], [1, 2, 3, 4])

    def test_return_moves_copy_from_outstanding_to_detained(self):
        self.svc.handover("H1", "展点甲", [
            {"order_id": "O1", "copies": [1, 2], "from": LOOSE}])
        self.svc.issue_notice("N1", {"batch_id": "R1"})
        before = self.svc.get_notice("N1")
        self.assertEqual([c["copy_no"]
                          for c in before["outstanding"][0]["copies"]], [1, 2])
        # 部分退回到箱 B9：从待收回移到实际接收位置
        self.svc.return_prints("RT1", "H1",
                               [{"order_id": "O1", "copies": [1]}], box("B9"))
        after = self.svc.get_notice("N1")
        self.assertEqual([c["copy_no"]
                          for c in after["outstanding"][0]["copies"]], [2])
        self.assertEqual([c["copy_no"]
                          for c in after["detained"]["boxes"]["B9"]], [1])


# --------------------------------------------------------------- 总览与单据查询

class TestViews(Base):
    def setUp(self):
        super().setUp()
        self.fulfilled("O1", qty=4, batch="R1", start=1)
        self.fulfilled("O2", qty=2, batch="R2", start=4)
        self.svc.register_prints("O1", 1, 4)
        self.svc.register_prints("O2", 1, 2)

    def test_inventory_groups_in_hand_and_out(self):
        self.svc.move_prints([{"order_id": "O1", "copies": [1, 2]}], box("B1"))
        self.svc.move_prints([{"order_id": "O2", "copies": [1]}], box("B1"))
        self.svc.handover("H1", "展点甲", [
            {"order_id": "O1", "copies": [1], "from": box("B1")},
            {"order_id": "O2", "copies": [2], "from": LOOSE}])
        self.svc.issue_notice("N1", {"order_id": "O1", "first": 3, "last": 3})
        inv = self.svc.inventory()
        self.assertEqual(inv["totals"],
                         {"registered": 6, "in_hand": 4, "out": 2,
                          "blocked_in_hand": 1, "blocked_out": 0})
        self.assertEqual(sorted(inv["in_hand"]["boxes"]), ["B1"])
        self.assertEqual(len(inv["in_hand"]["loose"]), 2)   # O1:3, O1:4
        self.assertEqual(inv["out"][0]["recipient"], "展点甲")
        self.assertEqual(len(inv["out"][0]["copies"]), 2)

    def test_documents_remain_queryable(self):
        self.svc.handover("H1", "甲", [
            {"order_id": "O1", "copies": [1, 2], "from": LOOSE}])
        self.svc.return_prints("RT1", "H1",
                               [{"order_id": "O1", "copies": [1]}], LOOSE)
        self.assertEqual(len(self.svc.list_handovers()), 1)
        self.assertEqual(len(self.svc.list_returns()), 1)
        rt = self.svc.get_return("RT1")
        self.assertEqual(rt["to"], {"kind": "loose"})
        with self.assertRaises(NotFound):
            self.svc.get_handover("NOPE")
        with self.assertRaises(NotFound):
            self.svc.get_return("NOPE")
        with self.assertRaises(NotFound):
            self.svc.get_notice("NOPE")


# --------------------------------------------------------------- 持久化

class TestPersistence(Base):
    def _reopen(self):
        return SchedulingService(
            self.tmp / "sched", record_loader=lambda rid: RECORDS[rid])

    def test_state_survives_restart(self):
        self.fulfilled("O1", qty=4, batch="R1", start=1)
        self.svc.register_prints("O1", 1, 4)
        self.svc.move_prints([{"order_id": "O1", "copies": [1, 2]}], box("B1"))
        h = self.svc.handover("H1", "甲", [
            {"order_id": "O1", "copies": [1], "from": box("B1")}])
        self.svc.return_prints("RT1", "H1",
                               [{"order_id": "O1", "copies": [1]}], box("B9"))
        self.svc.issue_notice("N1", {"order_id": "O1", "first": 3, "last": 4})

        svc2 = self._reopen()
        # 位置、单据、通知全部恢复
        self.assertEqual(svc2.inventory()["totals"],
                         self.svc.inventory()["totals"])
        self.assertEqual(svc2.get_handover("H1")["returned"][0]["return_id"],
                         "RT1")
        self.assertTrue(svc2.get_notice("N1")["active"])
        # 幂等记录也恢复：重送同一交接单返回首次办理结果
        again = svc2.handover("H1", "甲", [
            {"order_id": "O1", "copies": [1], "from": box("B1")}])
        self.assertEqual(again, h)
        # 通知仍生效：命中份号禁止交出
        with self.assertRaises(Rejected):
            svc2.handover("H2", "乙", [
                {"order_id": "O1", "copies": [3], "from": LOOSE}])

    def test_legacy_state_without_prints_section_loads(self):
        """旧版（无印件段）状态文件可直接加载，已有领料记录直接作印件来源。"""
        self.fulfilled("O1", qty=3, batch="R1", start=1)
        state_path = self.tmp / "sched" / "scheduling_state.json"
        st = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertIn("prints", st)
        del st["prints"]            # 模拟功能上线前写下的状态文件
        state_path.write_text(json.dumps(st, ensure_ascii=False),
                              encoding="utf-8")
        svc2 = self._reopen()
        self.assertEqual(svc2.list_prints(), [])
        r = svc2.register_prints("O1", 1, 3)   # 已有领料记录直接作来源
        self.assertEqual(r["source"]["batch_id"], "R1")
        self.assertEqual(r["count"], 3)


# --------------------------------------------------------------- 并发

class TestConcurrency(Base):
    def test_concurrent_handovers_same_copy_only_one_wins(self):
        self.fulfilled("O1", qty=8, cells=4, start=1)
        self.svc.register_prints("O1", 1, 8)
        outcomes = []

        def worker(i):
            try:
                self.svc.handover(f"H{i}", f"展点{i}", [
                    {"order_id": "O1", "copies": [1, 2, 3], "from": LOOSE}])
                outcomes.append((i, True))
            except Rejected:
                outcomes.append((i, False))

        ts = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        winners = [i for i, ok in outcomes if ok]
        self.assertEqual(len(winners), 1)   # 同一批份号只有一单成立
        inv = self.svc.inventory()
        self.assertEqual(inv["totals"]["out"], 3)
        self.assertEqual(inv["totals"]["in_hand"], 5)

    def test_concurrent_registration_same_range_only_one_wins(self):
        self.fulfilled("O1", qty=4, start=1)
        outcomes = []

        def worker():
            try:
                self.svc.register_prints("O1", 1, 4)
                outcomes.append(True)
            except Rejected:
                outcomes.append(False)

        ts = [threading.Thread(target=worker) for _ in range(6)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(sum(outcomes), 1)
        self.assertEqual(len(self.svc.list_prints("O1")), 4)

    def test_concurrent_mixed_ops_stay_consistent(self):
        """交接/退回/换箱/通知并发：结果对应某个串行办理顺序，
        最终台账自洽（每份恰一个位置，交出份数 = 各交接单待收回之和）。"""
        self.fulfilled("O1", qty=8, cells=4, start=1)
        self.fulfilled("O2", qty=6, cells=3, start=6)
        self.svc.register_prints("O1", 1, 8)
        self.svc.register_prints("O2", 1, 6)
        self.svc.handover("H0", "甲", [
            {"order_id": "O1", "copies": [1, 2], "from": LOOSE}])
        errors = []

        def safe(fn):
            try:
                fn()
            except (Rejected, NotFound, SchedulingError):
                pass
            except Exception as e:      # noqa: BLE001
                errors.append(e)

        def w_handover(i):
            safe(lambda: self.svc.handover(f"H{i}", f"点{i}", [
                {"order_id": "O1", "copies": [3, 4], "from": LOOSE},
                {"order_id": "O2", "copies": [1], "from": LOOSE}]))

        def w_return(i):
            safe(lambda: self.svc.return_prints(
                f"RT{i}", "H0", [{"order_id": "O1", "copies": [1]}], LOOSE))

        def w_move(i):
            safe(lambda: self.svc.move_prints(
                [{"order_id": "O2", "copies": [2, 3]}], box(f"BX{i % 2}")))

        def w_notice(i):
            safe(lambda: self.svc.issue_notice(
                f"N{i}", {"order_id": "O2", "first": 5, "last": 6}))

        workers = []
        for i in range(4):
            workers += [threading.Thread(target=w_handover, args=(i,)),
                        threading.Thread(target=w_return, args=(i,)),
                        threading.Thread(target=w_move, args=(i,)),
                        threading.Thread(target=w_notice, args=(i,))]
        for t in workers:
            t.start()
        for t in workers:
            t.join()
        self.assertFalse(errors)
        inv = self.svc.inventory()
        totals = inv["totals"]
        self.assertEqual(totals["registered"], 14)
        self.assertEqual(totals["in_hand"] + totals["out"], 14)
        outstanding = sum(len(h["outstanding"])
                          for h in self.svc.list_handovers())
        self.assertEqual(outstanding, totals["out"])
        # 每份已登记印件恰有一个位置
        locs = [p["location"] for p in self.svc.list_prints()]
        self.assertEqual(len(locs), 14)
        for loc in locs:
            self.assertIn(loc["kind"], ("loose", "box", "handover"))


# --------------------------------------------------------------- HTTP 入口

class TestHttpApi(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="prints-http-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.httpd = build_server(
            self.tmp / "sched",
            record_loader=lambda rid: RECORDS[rid],
            host="127.0.0.1", port=0)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.addCleanup(self.httpd.shutdown)

    def _call(self, method, path, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data,
            headers={"Content-Type": "application/json"}, method=method)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def _prepare(self):
        self.assertEqual(201, self._call("POST", "/batches", {
            "batch_id": "R1", "paper_type": "rice", "sheets": 20,
            "earliest_shift": 1})[0])
        self._call("POST", "/presses", {
            "press_id": "M1", "shift": 1, "cells": 12,
            "allowed_papers": ["rice"], "max_width": 8, "max_height": 8,
            "max_colors": 4})
        self._call("POST", "/orders", {
            "run_id": "small", "quantity": 4, "paper_types": ["rice"],
            "shift_start": 1, "shift_end": 1, "cells_needed": 2,
            "order_id": "O1"})
        self._call("POST", "/pickups", {
            "order_id": "O1", "batch_id": "R1", "press_id": "M1",
            "shift": 1, "start_cell": 1})

    def test_handover_return_recall_flow_over_http(self):
        self._prepare()
        code, r = self._call("POST", "/prints/registrations",
                             {"order_id": "O1", "first": 1, "last": 4})
        self.assertEqual(200, code)
        self.assertEqual(r["count"], 4)
        # 未领料订单登记 -> 409
        self._call("POST", "/orders", {
            "run_id": "small", "quantity": 1, "paper_types": ["rice"],
            "shift_start": 1, "shift_end": 1, "cells_needed": 1,
            "order_id": "O2"})
        self.assertEqual(409, self._call("POST", "/prints/registrations",
                                         {"order_id": "O2", "first": 1,
                                          "last": 1})[0])
        # 份号越界 -> 400
        self.assertEqual(400, self._call("POST", "/prints/registrations",
                                         {"order_id": "O1", "first": 1,
                                          "last": 9})[0])
        # 换箱
        code, m = self._call("POST", "/prints/moves", {
            "items": [{"order_id": "O1", "first": 1, "last": 2}],
            "to": {"box": "B1"}})
        self.assertEqual(200, code)
        self.assertEqual(m["count"], 2)
        # 交接（部分从箱、部分从散放区）
        code, h = self._call("POST", "/handovers", {
            "handover_id": "H1", "recipient": "展点甲",
            "items": [{"order_id": "O1", "copies": [1], "from": {"box": "B1"}},
                      {"order_id": "O1", "copies": [3],
                       "from": {"loose": True}}]})
        self.assertEqual(200, code)
        self.assertTrue(h["accepted"])
        # 相同内容重送 -> 首次办理结果
        code, h2 = self._call("POST", "/handovers", {
            "handover_id": "H1", "recipient": "展点甲",
            "items": [{"order_id": "O1", "copies": [3],
                       "from": {"loose": True}},
                      {"order_id": "O1", "copies": [1],
                       "from": {"box": "B1"}}]})
        self.assertEqual(200, code)
        self.assertEqual(h, h2)
        # 换内容重用单号 -> 409
        self.assertEqual(409, self._call("POST", "/handovers", {
            "handover_id": "H1", "recipient": "别人",
            "items": [{"order_id": "O1", "copies": [1],
                       "from": {"box": "B1"}}]})[0])
        # 质检通知：发出 -> 命中禁交出 -> 清单 -> 部分退回 -> 清单更新 -> 撤销
        code, n = self._call("POST", "/notices", {
            "notice_id": "N1", "scope": {"batch_id": "R1"}})
        self.assertEqual(200, code)
        self.assertTrue(n["active"])
        self.assertEqual(409, self._call("POST", "/handovers", {
            "handover_id": "H2", "recipient": "乙",
            "items": [{"order_id": "O1", "copies": [2],
                       "from": {"box": "B1"}}]})[0])
        code, cur = self._call("GET", "/notices/N1")
        self.assertEqual(200, code)
        self.assertEqual([c["copy_no"]
                          for c in cur["outstanding"][0]["copies"]], [1, 3])
        code, rt = self._call("POST", "/returns", {
            "return_id": "RT1", "handover_id": "H1",
            "items": [{"order_id": "O1", "copies": [1]}],
            "to": {"box": "B9"}})
        self.assertEqual(200, code)
        code, cur = self._call("GET", "/notices/N1")
        self.assertEqual([c["copy_no"]
                          for c in cur["outstanding"][0]["copies"]], [3])
        self.assertEqual([c["copy_no"]
                          for c in cur["detained"]["boxes"]["B9"]], [1])
        code, v = self._call("POST", "/notices/N1/revoke")
        self.assertEqual(200, code)
        self.assertFalse(v["active"])
        # 撤销后可再交出（退回的 1 号交给另一个人）
        code, h3 = self._call("POST", "/handovers", {
            "handover_id": "H3", "recipient": "展点丙",
            "items": [{"order_id": "O1", "copies": [1],
                       "from": {"box": "B9"}}]})
        self.assertEqual(200, code)
        self.assertTrue(h3["accepted"])
        # 查询入口
        self.assertEqual(200, self._call("GET", "/prints?order_id=O1")[0])
        self.assertEqual(200, self._call("GET", "/inventory")[0])
        self.assertEqual(200, self._call("GET", "/handovers")[0])
        self.assertEqual(200, self._call("GET", "/handovers/H1")[0])
        self.assertEqual(200, self._call("GET", "/returns")[0])
        self.assertEqual(200, self._call("GET", "/returns/RT1")[0])
        self.assertEqual(200, self._call("GET", "/notices")[0])
        # 404
        self.assertEqual(404, self._call("GET", "/handovers/NOPE")[0])
        self.assertEqual(404, self._call("GET", "/notices/NOPE")[0])
        self.assertEqual(404, self._call("POST", "/notices/NOPE/revoke")[0])

    def test_http_state_survives_restart(self):
        self._prepare()
        self._call("POST", "/prints/registrations",
                   {"order_id": "O1", "first": 1, "last": 4})
        self._call("POST", "/handovers", {
            "handover_id": "H1", "recipient": "甲",
            "items": [{"order_id": "O1", "copies": [1],
                       "from": {"loose": True}}]})
        self.httpd.shutdown()
        self.httpd.server_close()
        httpd2 = build_server(
            self.tmp / "sched",
            record_loader=lambda rid: RECORDS[rid],
            host="127.0.0.1", port=0)
        port2 = httpd2.server_address[1]
        threading.Thread(target=httpd2.serve_forever, daemon=True).start()
        self.addCleanup(httpd2.shutdown)
        req = urllib.request.Request(
            f"http://127.0.0.1:{port2}/handovers/H1", method="GET")
        with urllib.request.urlopen(req) as resp:
            hd = json.loads(resp.read().decode())
        self.assertEqual(hd["recipient"], "甲")
        self.assertEqual([c["copy_no"] for c in hd["outstanding"]], [1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
