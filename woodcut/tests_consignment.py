#!/usr/bin/env python3
"""寄售结算测试套件（仅依赖标准库，可重复运行）。

覆盖：
- 条款：展点佣金/订单作者稿酬的设置、查询、校验（0..10000 万分比）、
  修改只影响新成交；
- 成交：按标价占比分摊实收（先取整、余数从大到小、平手按订单号字典序再
  按份号）、三段分账取整、保管/未售/无有效通知/已有条款的成交资格、
  整单原子、单号幂等、售出后不得再成交/换箱/再交出/工坊退回入口收回；
- 退款：每份只在仍属该次成交时退一次、按原分摊与原分账冲回（条款已变
  也不影响）、命中质检也能收回、退回原交接的展点保管状态、可再售看当时
  通知、单号幂等；
- 结账：从第一期起顺序结账、未入账未退款无有效通知的成交份入账、受通知
  暂缓留到以后、未入账就退的份取消待结、已入账的份退款跨期冲销（原金额
  原收款方、不改旧账单）、按展点/作者/工坊核对带符号金额与明细、允许负
  余额、单号幂等；
- 查询区分展点实物与已售印件（印件/交接/总览/通知清单）；
- 持久化（含旧版无寄售段的状态文件直接接入）、并发串行化、HTTP 入口。
"""

import json
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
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


def sale_item(order_id, copy_no, handover_id, list_price):
    return {"order_id": order_id, "copy_no": copy_no,
            "handover_id": handover_id, "list_price": list_price}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="consign-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.svc = SchedulingService(
            self.tmp / "sched",
            record_loader=lambda rid: RECORDS[rid])
        self.svc.register_paper_batch("R1", "rice", 30, 1)
        self.svc.register_paper_batch("R2", "rice", 30, 1)
        self.svc.register_press("M1", 1, 12, ["rice"], 8, 8, 4)
        self.svc.register_press("M1", 2, 12, ["rice"], 8, 8, 4)

    def fulfilled(self, oid, qty=5, cells=2, batch="R1", shift=1, start=1,
                  run="small", papers=("rice",)):
        r = self.svc.submit_order(run, qty, list(papers), 1, 2, cells,
                                  order_id=oid)
        assert r["accepted"], r
        self.svc.pickup(oid, batch, "M1", shift, start)
        return oid

    def consigned(self, oid, copies, hid="H1", recipient="展点甲",
                  first=1, register=True):
        """登记并交出若干份号，返回交接单号。"""
        if register:
            self.svc.register_prints(oid, min(copies), max(copies))
        self.svc.handover(hid, recipient, [
            {"order_id": oid, "copies": list(copies), "from": LOOSE}])
        return hid

    def terms(self, recipient="展点甲", commission_bp=1000,
              orders=("O1",), author="作者A", royalty_bp=2000):
        self.svc.set_point_terms(recipient, commission_bp)
        for oid in orders:
            self.svc.set_order_terms(oid, author, royalty_bp)

    def prints_at(self, order_id, copies):
        allp = {(p["order_id"], p["copy_no"]): p
                for p in self.svc.list_prints()}
        return {n: allp[(order_id, n)]["location"] for n in copies}


# --------------------------------------------------------------- 条款

class TestTerms(Base):
    def test_set_and_query_terms(self):
        self.fulfilled("O1", qty=2)
        t = self.svc.set_point_terms("展点甲", 1234)
        self.assertEqual(t, {"recipient": "展点甲", "commission_bp": 1234,
                             "seq": t["seq"]})
        self.assertEqual(self.svc.get_point_terms("展点甲")["commission_bp"],
                         1234)
        t2 = self.svc.set_order_terms("O1", "作者A", 500)
        self.assertEqual(t2["author"], "作者A")
        self.assertEqual(self.svc.get_order_terms("O1")["royalty_bp"], 500)
        self.assertEqual(len(self.svc.list_point_terms()), 1)
        self.assertEqual(len(self.svc.list_order_terms()), 1)

    def test_terms_validation(self):
        self.fulfilled("O1", qty=2)
        for bad in (-1, 10001, 1.5, "10", True):
            with self.assertRaises(SchedulingError):
                self.svc.set_point_terms("展点甲", bad)
            with self.assertRaises(SchedulingError):
                self.svc.set_order_terms("O1", "作者A", bad)
        with self.assertRaises(SchedulingError):
            self.svc.set_point_terms("  ", 100)
        with self.assertRaises(SchedulingError):
            self.svc.set_order_terms("O1", " ", 100)
        with self.assertRaises(NotFound):
            self.svc.set_order_terms("NOPE", "作者A", 100)
        with self.assertRaises(NotFound):
            self.svc.get_point_terms("未设置")
        with self.assertRaises(NotFound):
            self.svc.get_order_terms("O1")
        # 边界值 0 与 10000 合法
        self.assertEqual(self.svc.set_point_terms("展点甲", 0)
                         ["commission_bp"], 0)
        self.assertEqual(self.svc.set_point_terms("展点甲", 10000)
                         ["commission_bp"], 10000)

    def test_terms_update_keeps_history(self):
        self.fulfilled("O1", qty=2)
        self.svc.set_point_terms("展点甲", 1000)
        self.svc.set_point_terms("展点甲", 2000)   # 修改条款
        self.assertEqual(self.svc.get_point_terms("展点甲")
                         ["commission_bp"], 2000)


# --------------------------------------------------------------- 成交

class TestSale(Base):
    def test_single_copy_full_price_split(self):
        self.fulfilled("O1", qty=3)
        self.consigned("O1", [1, 2])
        self.terms(commission_bp=1000, royalty_bp=2000)   # 10% / 20%
        s = self.svc.record_sale("S1", "展点甲",
                                 [sale_item("O1", 1, "H1", 10000)], 10000)
        self.assertTrue(s["accepted"])
        self.assertEqual(s["total_received"], 10000)
        self.assertEqual(s["total_list"], 10000)
        it = s["items"][0]
        self.assertEqual(it["allocated"], 10000)
        self.assertEqual((it["commission"], it["royalty"], it["workshop"]),
                         (1000, 1800, 7200))
        self.assertEqual(it["author"], "作者A")
        self.assertEqual(it["status"], "sold")
        self.assertEqual(s["totals"],
                         {"allocated": 10000, "commission": 1000,
                          "royalty": 1800, "workshop": 7200})
        # 位置变为已售，查询可见成交单号
        loc = self.prints_at("O1", [1])[1]
        self.assertEqual(loc, {"kind": "sold", "handover_id": "H1",
                               "sale_id": "S1"})

    def test_prorata_allocation_with_remainder(self):
        """实收按标价占比分摊：先取整，剩余的分按小数余数从大到小，
        平手按订单号字典序再按份号数值。"""
        self.fulfilled("O1", qty=3)
        self.consigned("O1", [1, 2, 3])
        self.terms(commission_bp=0, royalty_bp=0)
        s = self.svc.record_sale("S1", "展点甲", [
            sale_item("O1", 1, "H1", 10000),
            sale_item("O1", 2, "H1", 10000),
            sale_item("O1", 3, "H1", 10001)], 20000)
        # 20000*10000/30001 = 6666 余 13334（1、2 号），
        # 20000*10001/30001 = 6667 余 3333（3 号）；剩 1 分给余数最大且
        # 份号最小的 1 号
        got = {it["copy_no"]: it["allocated"] for it in s["items"]}
        self.assertEqual(got, {1: 6667, 2: 6666, 3: 6667})
        self.assertEqual(s["totals"]["allocated"], 20000)

    def test_remainder_tie_breaks_by_order_then_copy(self):
        self.fulfilled("O1", qty=5, start=1)
        self.fulfilled("O2", qty=3, start=6)
        self.consigned("O1", [3, 5], hid="H1")
        self.consigned("O2", [1], hid="H2")
        self.terms(commission_bp=0, orders=("O1", "O2"), royalty_bp=0)
        s = self.svc.record_sale("S1", "展点甲", [
            sale_item("O2", 1, "H2", 1),
            sale_item("O1", 5, "H1", 1),
            sale_item("O1", 3, "H1", 1)], 2)
        # 三份标价相同、余数相同：按 (订单号, 份号) 排序，前两名各得 1 分
        got = {(it["order_id"], it["copy_no"]): it["allocated"]
               for it in s["items"]}
        self.assertEqual(got, {("O1", 3): 1, ("O1", 5): 1, ("O2", 1): 0})

    def test_full_price_allocation_equals_list_prices(self):
        self.fulfilled("O1", qty=2)
        self.consigned("O1", [1, 2])
        self.terms(commission_bp=0, royalty_bp=0)
        s = self.svc.record_sale("S1", "展点甲", [
            sale_item("O1", 1, "H1", 3000),
            sale_item("O1", 2, "H1", 7000)], 10000)
        got = {it["copy_no"]: it["allocated"] for it in s["items"]}
        self.assertEqual(got, {1: 3000, 2: 7000})

    def test_commission_and_royalty_rounding(self):
        self.fulfilled("O1", qty=1)
        self.consigned("O1", [1])
        self.terms(commission_bp=3333, royalty_bp=3333)
        s = self.svc.record_sale("S1", "展点甲",
                                 [sale_item("O1", 1, "H1", 1000)], 999)
        it = s["items"][0]
        # 佣金 999*3333//10000 = 332；稿酬 (999-332)*3333//10000 = 222；
        # 工坊 999-332-222 = 445
        self.assertEqual((it["commission"], it["royalty"], it["workshop"]),
                         (332, 222, 445))
        # 全额佣金：稿酬与工坊都是 0
        self.svc.set_point_terms("展点甲", 10000)
        self.fulfilled("O2", qty=1, start=6)
        self.consigned("O2", [1], hid="H2")
        self.svc.set_order_terms("O2", "作者B", 5000)
        s2 = self.svc.record_sale("S2", "展点甲",
                                  [sale_item("O2", 1, "H2", 500)], 500)
        it2 = s2["items"][0]
        self.assertEqual((it2["commission"], it2["royalty"], it2["workshop"]),
                         (500, 0, 0))

    def test_sale_input_validation(self):
        self.fulfilled("O1", qty=2)
        self.consigned("O1", [1, 2])
        self.terms()
        # 实收超过标价合计 / 非正
        with self.assertRaises(SchedulingError):
            self.svc.record_sale("S1", "展点甲",
                                 [sale_item("O1", 1, "H1", 100)], 101)
        for bad in (0, -5, 1.5, "100"):
            with self.assertRaises(SchedulingError):
                self.svc.record_sale("S2", "展点甲",
                                     [sale_item("O1", 1, "H1", 100)], bad)
        # 标价非正 / 空明细 / 重复份号 / 缺字段
        with self.assertRaises(SchedulingError):
            self.svc.record_sale("S3", "展点甲",
                                 [sale_item("O1", 1, "H1", 0)], 1)
        with self.assertRaises(SchedulingError):
            self.svc.record_sale("S4", "展点甲", [], 1)
        with self.assertRaises(SchedulingError):
            self.svc.record_sale("S5", "展点甲", [
                sale_item("O1", 1, "H1", 100),
                sale_item("O1", 1, "H1", 100)], 100)
        with self.assertRaises(SchedulingError):
            self.svc.record_sale("S6", "展点甲",
                                 [{"order_id": "O1", "copy_no": 1}], 1)
        with self.assertRaises(SchedulingError):
            self.svc.record_sale("  ", "展点甲",
                                 [sale_item("O1", 1, "H1", 100)], 100)
        with self.assertRaises(SchedulingError):
            self.svc.record_sale("S7", "  ",
                                 [sale_item("O1", 1, "H1", 100)], 100)

    def test_sale_requires_custody_terms_and_no_notice(self):
        self.fulfilled("O1", qty=4, start=1)
        self.fulfilled("O2", qty=2, start=6)
        self.svc.register_prints("O1", 1, 4)
        self.svc.register_prints("O2", 1, 2)
        self.svc.handover("H1", "展点甲", [
            {"order_id": "O1", "copies": [1, 2], "from": LOOSE}])
        self.svc.handover("H2", "展点乙", [
            {"order_id": "O1", "copies": [3], "from": LOOSE}])
        self.svc.handover("H3", "展点乙", [
            {"order_id": "O2", "copies": [1], "from": LOOSE}])
        self.terms()
        self.svc.set_point_terms("展点乙", 1000)
        # 未登记
        with self.assertRaises(Rejected):
            self.svc.record_sale("S1", "展点甲",
                                 [sale_item("O9", 1, "H9", 100)], 100)
        # 仍在散放区（未交出）
        with self.assertRaises(Rejected):
            self.svc.record_sale("S2", "展点甲",
                                 [sale_item("O1", 4, "H1", 100)], 100)
        # 交接单号不符（实际在 H2 且属展点乙）
        with self.assertRaises(Rejected):
            self.svc.record_sale("S3", "展点甲",
                                 [sale_item("O1", 3, "H1", 100)], 100)
        # 展点与交接收件人不符
        with self.assertRaises(Rejected):
            self.svc.record_sale("S4", "展点乙",
                                 [sale_item("O1", 1, "H1", 100)], 100)
        # 展点未设条款
        with self.assertRaises(Rejected):
            self.svc.record_sale("S5", "展点丙",
                                 [sale_item("O1", 1, "H1", 100)], 100)
        # 订单未设条款（O2 已交出但无作者稿酬条款）
        with self.assertRaises(Rejected):
            self.svc.record_sale("S6", "展点乙",
                                 [sale_item("O2", 1, "H3", 100)], 100)
        # 质检通知命中禁止成交
        self.svc.issue_notice("N1", {"order_id": "O1", "first": 2, "last": 2})
        with self.assertRaises(Rejected):
            self.svc.record_sale("S7", "展点甲",
                                 [sale_item("O1", 2, "H1", 100)], 100)
        self.svc.revoke_notice("N1")
        s = self.svc.record_sale("S7", "展点甲",
                                 [sale_item("O1", 2, "H1", 100)], 100)
        self.assertTrue(s["accepted"])

    def test_sale_is_atomic(self):
        self.fulfilled("O1", qty=3)
        self.consigned("O1", [1, 2])
        self.terms()
        with self.assertRaises(Rejected):   # 第 3 份未交出 -> 整单不生效
            self.svc.record_sale("S1", "展点甲", [
                sale_item("O1", 1, "H1", 100),
                sale_item("O1", 3, "H1", 100)], 200)
        # 没有任何位置变化，成交单号也未被占用
        locs = self.prints_at("O1", [1, 2])
        self.assertEqual(locs[1], {"kind": "handover", "handover_id": "H1"})
        self.assertEqual(self.svc.list_sales(), [])
        s = self.svc.record_sale("S1", "展点甲",
                                 [sale_item("O1", 1, "H1", 100)], 100)
        self.assertTrue(s["accepted"])

    def test_sale_idempotency(self):
        self.fulfilled("O1", qty=2)
        self.consigned("O1", [1, 2])
        self.terms()
        s = self.svc.record_sale("S1", "展点甲", [
            sale_item("O1", 1, "H1", 100),
            sale_item("O1", 2, "H1", 200)], 250)
        # 相同内容（明细顺序不同也算相同）重送 -> 首次办理结果
        again = self.svc.record_sale("S1", "展点甲", [
            sale_item("O1", 2, "H1", 200),
            sale_item("O1", 1, "H1", 100)], 250)
        self.assertEqual(again, s)
        # 换内容重用单号 -> 拒绝
        with self.assertRaises(Rejected):
            self.svc.record_sale("S1", "展点甲",
                                 [sale_item("O1", 1, "H1", 100)], 100)
        with self.assertRaises(Rejected):
            self.svc.record_sale("S1", "展点甲", [
                sale_item("O1", 1, "H1", 100),
                sale_item("O1", 2, "H1", 200)], 251)

    def test_sold_copy_locked_until_buyer_returns(self):
        self.fulfilled("O1", qty=3)
        self.consigned("O1", [1, 2])
        self.terms()
        self.svc.record_sale("S1", "展点甲",
                             [sale_item("O1", 1, "H1", 100)], 100)
        # 不得另行成交
        with self.assertRaises(Rejected):
            self.svc.record_sale("S2", "展点甲",
                                 [sale_item("O1", 1, "H1", 100)], 100)
        # 不得换箱
        with self.assertRaises(Rejected):
            self.svc.move_prints([{"order_id": "O1", "copies": [1]}],
                                 box("B1"))
        # 不得再交出
        with self.assertRaises(Rejected):
            self.svc.handover("H9", "展点丙", [
                {"order_id": "O1", "copies": [1], "from": LOOSE}])
        # 不得用工坊原退回入口直接收回
        with self.assertRaises(Rejected):
            self.svc.return_prints("RT1", "H1",
                                   [{"order_id": "O1", "copies": [1]}], LOOSE)
        # 未售出的 2 号不受影响
        self.svc.return_prints("RT2", "H1",
                               [{"order_id": "O1", "copies": [2]}], LOOSE)
        self.assertEqual(self.prints_at("O1", [2])[2], {"kind": "loose"})

    def test_terms_change_only_affects_new_sales(self):
        self.fulfilled("O1", qty=2)
        self.consigned("O1", [1, 2])
        self.terms(commission_bp=1000, royalty_bp=2000)
        s1 = self.svc.record_sale("S1", "展点甲",
                                  [sale_item("O1", 1, "H1", 10000)], 10000)
        # 修改条款：佣金 10%->50%，稿酬 20%->0%，换作者
        self.svc.set_point_terms("展点甲", 5000)
        self.svc.set_order_terms("O1", "作者B", 0)
        s2 = self.svc.record_sale("S2", "展点甲",
                                  [sale_item("O1", 2, "H1", 10000)], 10000)
        it1 = self.svc.get_sale("S1")["items"][0]
        it2 = s2["items"][0]
        self.assertEqual((it1["commission"], it1["royalty"], it1["author"]),
                         (1000, 1800, "作者A"))
        self.assertEqual((it2["commission"], it2["royalty"], it2["author"]),
                         (5000, 0, "作者B"))

    def test_sale_queries(self):
        self.fulfilled("O1", qty=2)
        self.consigned("O1", [1, 2])
        self.terms()
        self.svc.record_sale("S1", "展点甲",
                             [sale_item("O1", 1, "H1", 100)], 100)
        self.svc.record_sale("S2", "展点甲",
                             [sale_item("O1", 2, "H1", 200)], 200)
        self.assertEqual([s["sale_id"] for s in self.svc.list_sales()],
                         ["S1", "S2"])
        sale = self.svc.get_sale("S2")
        self.assertEqual(sale["items"][0]["allocated"], 200)
        with self.assertRaises(NotFound):
            self.svc.get_sale("NOPE")


# --------------------------------------------------------------- 退款

class TestRefund(Base):
    def setUp(self):
        super().setUp()
        self.fulfilled("O1", qty=4)
        self.consigned("O1", [1, 2, 3])
        self.terms(commission_bp=1000, royalty_bp=2000)
        self.svc.record_sale("S1", "展点甲", [
            sale_item("O1", 1, "H1", 10000),
            sale_item("O1", 2, "H1", 10000),
            sale_item("O1", 3, "H1", 20000)], 30000)

    def test_partial_refund_uses_original_amounts(self):
        r = self.svc.record_refund("RF1", "S1",
                                   [{"order_id": "O1", "copies": [1]}])
        self.assertTrue(r["accepted"])
        self.assertEqual(r["sale_id"], "S1")
        self.assertEqual(r["recipient"], "展点甲")
        it = r["items"][0]
        # 1 号分摊 7500：佣金 750、稿酬 1350、工坊 5400（按成交时条款）
        self.assertEqual((it["allocated"], it["commission"], it["royalty"],
                          it["workshop"]), (7500, 750, 1350, 5400))
        self.assertIsNone(it["settled_statement_id"])   # 尚未入账 -> 取消待结
        # 该份回到原交接在展点的保管状态
        self.assertEqual(self.prints_at("O1", [1])[1],
                         {"kind": "handover", "handover_id": "H1"})
        # 成交单上该份标记已退
        item = [i for i in self.svc.get_sale("S1")["items"]
                if i["copy_no"] == 1][0]
        self.assertEqual(item["status"], "refunded")
        self.assertEqual(item["refund_id"], "RF1")

    def test_refund_ignores_later_terms_change(self):
        self.svc.set_point_terms("展点甲", 9000)
        self.svc.set_order_terms("O1", "作者C", 0)
        r = self.svc.record_refund("RF1", "S1",
                                   [{"order_id": "O1", "copies": [3]}])
        it = r["items"][0]
        # 仍按成交时的金额冲回：3 号分摊 15000，佣金 1500、稿酬 2700
        self.assertEqual((it["allocated"], it["commission"], it["royalty"],
                          it["author"]), (15000, 1500, 2700, "作者A"))

    def test_refund_once_and_only_sale_members(self):
        self.svc.record_refund("RF1", "S1",
                               [{"order_id": "O1", "copies": [1]}])
        # 同一份不能退第二次
        with self.assertRaises(Rejected):
            self.svc.record_refund("RF2", "S1",
                                   [{"order_id": "O1", "copies": [1]}])
        # 不属于该次成交的份
        with self.assertRaises(Rejected):
            self.svc.record_refund("RF3", "S1",
                                   [{"order_id": "O1", "copies": [4]}])
        with self.assertRaises(NotFound):
            self.svc.record_refund("RF4", "NOPE",
                                   [{"order_id": "O1", "copies": [2]}])
        with self.assertRaises(NotFound):
            self.svc.get_refund("NOPE")

    def test_refund_idempotency(self):
        r = self.svc.record_refund("RF1", "S1", [
            {"order_id": "O1", "first": 1, "last": 2}])
        again = self.svc.record_refund("RF1", "S1", [
            {"order_id": "O1", "copies": [2, 1]}])   # 写法不同内容相同
        self.assertEqual(again, r)
        with self.assertRaises(Rejected):
            self.svc.record_refund("RF1", "S1",
                                   [{"order_id": "O1", "copies": [1]}])

    def test_refund_allowed_under_notice_and_resale_rules(self):
        self.svc.issue_notice("N1", {"batch_id": "R1"})
        # 命中质检也能收回
        r = self.svc.record_refund("RF1", "S1",
                                   [{"order_id": "O1", "copies": [2]}])
        self.assertEqual(r["items"][0]["allocated"], 7500)
        # 通知有效期间不能再售
        with self.assertRaises(Rejected):
            self.svc.record_sale("S2", "展点甲",
                                 [sale_item("O1", 2, "H1", 100)], 100)
        # 撤销后可再售（沿用原交接单）
        self.svc.revoke_notice("N1")
        s = self.svc.record_sale("S2", "展点甲",
                                 [sale_item("O1", 2, "H1", 100)], 100)
        self.assertTrue(s["accepted"])
        # 再售后又可退（按新成交单）
        self.svc.record_refund("RF2", "S2",
                               [{"order_id": "O1", "copies": [2]}])
        self.assertEqual(self.prints_at("O1", [2])[2],
                         {"kind": "handover", "handover_id": "H1"})

    def test_refunded_copy_can_return_to_workshop(self):
        self.svc.record_refund("RF1", "S1",
                               [{"order_id": "O1", "copies": [1]}])
        # 回到展点保管状态后，工坊原退回入口可正常收回
        rt = self.svc.return_prints("RT1", "H1",
                                    [{"order_id": "O1", "copies": [1]}],
                                    box("B9"))
        self.assertEqual(rt["count"], 1)
        self.assertEqual(self.prints_at("O1", [1])[1],
                         {"kind": "box", "box": "B9"})

    def test_refund_queries(self):
        self.svc.record_refund("RF1", "S1",
                               [{"order_id": "O1", "copies": [1, 2]}])
        self.assertEqual([r["refund_id"] for r in self.svc.list_refunds()],
                         ["RF1"])
        r = self.svc.get_refund("RF1")
        self.assertEqual(r["total"], 15000)
        self.assertEqual(r["count"] if "count" in r else len(r["items"]), 2)


# --------------------------------------------------------------- 结账

class TestStatement(Base):
    def setUp(self):
        super().setUp()
        self.fulfilled("O1", qty=4, start=1)
        self.fulfilled("O2", qty=2, start=6)
        self.consigned("O1", [1, 2, 3, 4], hid="H1", recipient="展点甲")
        self.consigned("O2", [1, 2], hid="H2", recipient="展点乙")
        self.terms(commission_bp=1000, orders=("O1", "O2"), royalty_bp=2000)
        self.svc.set_point_terms("展点乙", 500)
        self.svc.set_order_terms("O2", "作者B", 1000)

    def sell(self, sid, recipient, items, received):
        return self.svc.record_sale(sid, recipient, items, received)

    def test_sequential_periods(self):
        self.sell("S1", "展点甲", [sale_item("O1", 1, "H1", 10000)], 10000)
        st1 = self.svc.close_statement("ST1")
        self.assertEqual(st1["period"], 1)
        self.assertEqual(self.svc.get_period()["period"], 2)
        st2 = self.svc.close_statement("ST2")
        self.assertEqual(st2["period"], 2)
        self.assertEqual([s["period"] for s in self.svc.list_statements()],
                         [1, 2])
        # 指定期盼账期：相符受理，不符拒绝
        with self.assertRaises(Rejected):
            self.svc.close_statement("ST3", period=2)
        st3 = self.svc.close_statement("ST3", period=3)
        self.assertEqual(st3["period"], 3)

    def test_statement_settles_eligible_sales(self):
        self.sell("S1", "展点甲", [sale_item("O1", 1, "H1", 10000)], 10000)
        self.sell("S2", "展点乙", [sale_item("O2", 1, "H2", 5000)], 4000)
        st = self.svc.close_statement("ST1", period=1)
        self.assertEqual(st["sales_count"], 2)
        self.assertEqual(st["reversals_count"], 0)
        # S1: 10000 -> 佣 1000 / 酬 1800 / 坊 7200；
        # S2: 4000 -> 佣 200 / 酬 380 / 坊 3420
        self.assertEqual(st["totals"],
                         {"gross": 14000, "commission": 1200,
                          "royalty": 2180, "workshop": 10620})
        # 按展点/作者/工坊核对
        parties = st["parties"]
        self.assertEqual(parties["recipients"]["展点甲"],
                         {"gross": 10000, "commission": 1000})
        self.assertEqual(parties["recipients"]["展点乙"],
                         {"gross": 4000, "commission": 200})
        self.assertEqual(parties["authors"]["作者A"],
                         {"gross": 10000, "royalty": 1800})
        self.assertEqual(parties["authors"]["作者B"],
                         {"gross": 4000, "royalty": 380})
        self.assertEqual(parties["workshop"]["share"], 10620)
        # 明细可追到具体成交份
        kinds = {e["kind"] for e in st["entries"]}
        self.assertEqual(kinds, {"sale"})
        ref = {(e["sale_id"], e["order_id"], e["copy_no"])
               for e in st["entries"]}
        self.assertEqual(ref, {("S1", "O1", 1), ("S2", "O2", 1)})
        # 已入账的份不会重复入账
        st2 = self.svc.close_statement("ST2")
        self.assertEqual(st2["sales_count"], 0)
        item = self.svc.get_sale("S1")["items"][0]
        self.assertEqual(item["statement_id"], "ST1")

    def test_notice_holds_back_and_refund_cancels_pending(self):
        self.sell("S1", "展点甲", [
            sale_item("O1", 1, "H1", 10000),
            sale_item("O1", 2, "H1", 10000),
            sale_item("O1", 3, "H1", 10000)], 30000)
        # 2 号被通知命中 -> 暂缓；3 号未入账就退 -> 取消待结
        self.svc.issue_notice("N1", {"order_id": "O1", "first": 2, "last": 2})
        self.svc.record_refund("RF1", "S1", [{"order_id": "O1", "copies": [3]}])
        st1 = self.svc.close_statement("ST1")
        settled = {(e["order_id"], e["copy_no"]) for e in st1["entries"]}
        self.assertEqual(settled, {("O1", 1)})
        self.assertEqual(st1["totals"]["gross"], 10000)
        # 暂缓的份留到通知撤销后再入账
        st2 = self.svc.close_statement("ST2")
        self.assertEqual(st2["sales_count"], 0)
        self.svc.revoke_notice("N1")
        st3 = self.svc.close_statement("ST3")
        settled3 = {(e["order_id"], e["copy_no"]) for e in st3["entries"]}
        self.assertEqual(settled3, {("O1", 2)})
        # 已退的 3 号任何结账单都不计入（成交或冲销都没有）
        for stid in ("ST1", "ST2", "ST3"):
            for e in self.svc.get_statement(stid)["entries"]:
                self.assertNotEqual((e["order_id"], e["copy_no"]), ("O1", 3))

    def test_cross_period_refund_reversal(self):
        self.sell("S1", "展点甲", [
            sale_item("O1", 1, "H1", 10000),
            sale_item("O1", 2, "H1", 10000)], 20000)
        st1 = self.svc.close_statement("ST1")
        self.assertEqual(st1["totals"]["gross"], 20000)
        # 条款变了也不影响冲销：按原金额、原收款方
        self.svc.set_point_terms("展点甲", 9000)
        self.svc.set_order_terms("O1", "作者C", 0)
        self.svc.record_refund("RF1", "S1", [{"order_id": "O1", "copies": [1]}])
        st2 = self.svc.close_statement("ST2")
        self.assertEqual(st2["sales_count"], 0)
        self.assertEqual(st2["reversals_count"], 1)
        e = st2["entries"][0]
        self.assertEqual(e["kind"], "reversal")
        self.assertEqual(e["refund_id"], "RF1")
        self.assertEqual(e["original_statement_id"], "ST1")
        self.assertEqual((e["gross"], e["commission"], e["royalty"],
                          e["workshop"]), (-10000, -1000, -1800, -7200))
        self.assertEqual(e["recipient"], "展点甲")
        self.assertEqual(e["author"], "作者A")
        # 本期余额为负也允许
        self.assertEqual(st2["totals"]["gross"], -10000)
        self.assertEqual(st2["parties"]["workshop"]["share"], -7200)
        # 旧账单不被改写
        self.assertEqual(self.svc.get_statement("ST1"), st1)

    def test_reversal_only_in_refund_period(self):
        self.sell("S1", "展点甲", [sale_item("O1", 1, "H1", 10000)], 10000)
        self.svc.close_statement("ST1")
        self.svc.record_refund("RF1", "S1", [{"order_id": "O1", "copies": [1]}])
        st2 = self.svc.close_statement("ST2")
        self.assertEqual(st2["reversals_count"], 1)
        # 再往后不再重复冲销
        st3 = self.svc.close_statement("ST3")
        self.assertEqual(st3["reversals_count"], 0)
        self.assertEqual(st3["totals"]["gross"], 0)

    def test_unsettled_refund_needs_no_reversal(self):
        self.sell("S1", "展点甲", [sale_item("O1", 1, "H1", 10000)], 10000)
        self.svc.record_refund("RF1", "S1", [{"order_id": "O1", "copies": [1]}])
        st = self.svc.close_statement("ST1")
        self.assertEqual(st["sales_count"], 0)
        self.assertEqual(st["reversals_count"], 0)
        self.assertEqual(st["totals"]["gross"], 0)

    def test_statement_idempotency(self):
        self.sell("S1", "展点甲", [sale_item("O1", 1, "H1", 10000)], 10000)
        st = self.svc.close_statement("ST1", period=1)
        again = self.svc.close_statement("ST1", period=1)
        self.assertEqual(again, st)
        # 换内容重用单号（不指定期 / 指别的期）-> 拒绝
        with self.assertRaises(Rejected):
            self.svc.close_statement("ST1")
        with self.assertRaises(Rejected):
            self.svc.close_statement("ST1", period=2)
        # 不指定期的单号幂等
        st2 = self.svc.close_statement("ST2")
        self.assertEqual(self.svc.close_statement("ST2"), st2)
        # 幂等重送不推进账期
        self.assertEqual(self.svc.get_period()["period"], 3)

    def test_get_period_overview(self):
        self.sell("S1", "展点甲", [
            sale_item("O1", 1, "H1", 10000),
            sale_item("O1", 2, "H1", 10000)], 20000)
        self.svc.issue_notice("N1", {"order_id": "O1", "first": 2, "last": 2})
        p = self.svc.get_period()
        self.assertEqual(p["period"], 1)
        self.assertEqual(p["pending_sales"], 2)
        self.assertEqual(p["pending_held_by_notice"], 1)
        self.assertEqual(p["pending_reversals"], 0)
        self.svc.close_statement("ST1")
        self.svc.record_refund("RF1", "S1",
                               [{"order_id": "O1", "copies": [1]}])
        p = self.svc.get_period()
        self.assertEqual(p["period"], 2)
        self.assertEqual(p["pending_reversals"], 1)


# --------------------------------------------------------------- 已售与实物区分

class TestSoldViews(Base):
    def setUp(self):
        super().setUp()
        self.fulfilled("O1", qty=4)
        self.consigned("O1", [1, 2, 3, 4])
        self.terms()
        self.svc.record_sale("S1", "展点甲", [
            sale_item("O1", 1, "H1", 100),
            sale_item("O1", 2, "H1", 100)], 200)

    def test_prints_view_marks_sold(self):
        views = {p["copy_no"]: p for p in self.svc.list_prints("O1")}
        self.assertTrue(views[1]["sold"])
        self.assertEqual(views[1]["sale_id"], "S1")
        self.assertFalse(views[1]["held"])
        self.assertFalse(views[1]["consigned"])
        self.assertFalse(views[3]["sold"])
        self.assertTrue(views[3]["consigned"])

    def test_inventory_distinguishes_sold(self):
        inv = self.svc.inventory()
        self.assertEqual(inv["totals"]["out"], 2)      # 展点实物（未售）
        self.assertEqual(len(inv["sold"]), 1)
        sold = inv["sold"][0]
        self.assertEqual(sold["sale_id"], "S1")
        self.assertEqual(sold["handover_id"], "H1")
        self.assertEqual(sold["recipient"], "展点甲")
        self.assertEqual({c["copy_no"] for c in sold["copies"]}, {1, 2})
        physical = inv["out"][0]
        self.assertEqual({c["copy_no"] for c in physical["copies"]}, {3, 4})

    def test_handover_view_distinguishes_sold(self):
        hd = self.svc.get_handover("H1")
        self.assertEqual({c["copy_no"] for c in hd["outstanding"]}, {3, 4})
        self.assertEqual({c["copy_no"] for c in hd["sold"]}, {1, 2})
        self.assertEqual(hd["sold"][0]["sale_id"], "S1")
        self.assertFalse(hd["done"])
        # 买家退货后回到待收回
        self.svc.record_refund("RF1", "S1", [{"order_id": "O1", "copies": [1]}])
        hd = self.svc.get_handover("H1")
        self.assertEqual({c["copy_no"] for c in hd["outstanding"]}, {1, 3, 4})
        self.assertEqual({c["copy_no"] for c in hd["sold"]}, {2})

    def test_notice_lists_sold_for_buyer_contact(self):
        self.svc.issue_notice("N1", {"batch_id": "R1"})
        n = self.svc.get_notice("N1")
        # 已售的 1、2 号单列：需要展点联系买家，附原交接与成交单号
        self.assertEqual(len(n["sold"]), 1)
        sold = n["sold"][0]
        self.assertEqual(sold["sale_id"], "S1")
        self.assertEqual(sold["handover_id"], "H1")
        self.assertEqual(sold["recipient"], "展点甲")
        self.assertEqual({c["copy_no"] for c in sold["copies"]}, {1, 2})
        # 展点实物的 3、4 号在待收回清单
        self.assertEqual({c["copy_no"] for c in n["outstanding"][0]["copies"]},
                         {3, 4})
        # 买家退货后，该份回到同一通知下展点待收回清单
        self.svc.record_refund("RF1", "S1", [{"order_id": "O1", "copies": [1]}])
        n = self.svc.get_notice("N1")
        self.assertEqual({c["copy_no"] for c in n["sold"][0]["copies"]}, {2})
        self.assertEqual({c["copy_no"] for c in n["outstanding"][0]["copies"]},
                         {1, 3, 4})
        # 撤销后清单清空
        self.svc.revoke_notice("N1")
        n = self.svc.get_notice("N1")
        self.assertEqual(n["sold"], [])


# --------------------------------------------------------------- 持久化

class TestPersistence(Base):
    def _reopen(self):
        return SchedulingService(
            self.tmp / "sched", record_loader=lambda rid: RECORDS[rid])

    def test_state_survives_restart(self):
        self.fulfilled("O1", qty=3)
        self.consigned("O1", [1, 2, 3])
        self.terms()
        s = self.svc.record_sale("S1", "展点甲", [
            sale_item("O1", 1, "H1", 10000),
            sale_item("O1", 2, "H1", 10000)], 20000)
        st1 = self.svc.close_statement("ST1")
        self.svc.record_refund("RF1", "S1", [{"order_id": "O1", "copies": [1]}])

        svc2 = self._reopen()
        self.assertEqual(svc2.get_period()["period"], 2)
        self.assertEqual(svc2.get_sale("S1"), self.svc.get_sale("S1"))
        self.assertEqual(svc2.get_statement("ST1"), st1)
        self.assertEqual(svc2.get_refund("RF1")["total"], 10000)
        self.assertEqual(svc2.get_point_terms("展点甲")["commission_bp"], 1000)
        # 幂等记录也恢复：重送返回首次办理结果
        self.assertEqual(svc2.record_sale("S1", "展点甲", [
            sale_item("O1", 1, "H1", 10000),
            sale_item("O1", 2, "H1", 10000)], 20000), s)
        self.assertEqual(svc2.close_statement("ST1"), st1)
        # 重启后跨期冲销照常
        st2 = svc2.close_statement("ST2")
        self.assertEqual(st2["reversals_count"], 1)
        self.assertEqual(st2["totals"]["gross"], -10000)

    def test_legacy_state_without_consignment_section_loads(self):
        """旧版（无寄售段）状态文件可直接加载，已有印件与交接记录直接接入。"""
        self.fulfilled("O1", qty=2)
        self.consigned("O1", [1, 2])
        state_path = self.tmp / "sched" / "scheduling_state.json"
        st = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertIn("consignment", st)
        del st["consignment"]          # 模拟功能上线前写下的状态文件
        state_path.write_text(json.dumps(st, ensure_ascii=False),
                              encoding="utf-8")
        svc2 = self._reopen()
        self.assertEqual(svc2.list_sales(), [])
        self.assertEqual(svc2.get_period()["period"], 1)
        svc2.set_point_terms("展点甲", 1000)
        svc2.set_order_terms("O1", "作者A", 2000)
        s = svc2.record_sale("S1", "展点甲",
                             [sale_item("O1", 1, "H1", 10000)], 10000)
        self.assertTrue(s["accepted"])


# --------------------------------------------------------------- 并发

class TestConcurrency(Base):
    def test_concurrent_sales_same_copy_only_one_wins(self):
        self.fulfilled("O1", qty=4)
        self.consigned("O1", [1, 2, 3])
        self.terms()
        outcomes = []

        def worker(i):
            try:
                self.svc.record_sale(f"S{i}", "展点甲", [
                    sale_item("O1", 1, "H1", 100),
                    sale_item("O1", 2, "H1", 100)], 200)
                outcomes.append((i, True))
            except Rejected:
                outcomes.append((i, False))

        ts = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        winners = [i for i, ok in outcomes if ok]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(self.svc.list_sales()), 1)
        self.assertEqual(self.svc.inventory()["totals"]["out"], 1)

    def test_concurrent_refunds_same_copy_only_one_wins(self):
        self.fulfilled("O1", qty=2)
        self.consigned("O1", [1, 2])
        self.terms()
        self.svc.record_sale("S1", "展点甲", [
            sale_item("O1", 1, "H1", 100),
            sale_item("O1", 2, "H1", 100)], 200)
        outcomes = []

        def worker(i):
            try:
                self.svc.record_refund(f"RF{i}", "S1",
                                       [{"order_id": "O1", "copies": [1]}])
                outcomes.append(True)
            except Rejected:
                outcomes.append(False)

        ts = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(sum(outcomes), 1)
        sale = self.svc.get_sale("S1")
        refunded = [i for i in sale["items"] if i["status"] == "refunded"]
        self.assertEqual(len(refunded), 1)

    def test_concurrent_statements_sequential_periods(self):
        self.fulfilled("O1", qty=2)
        self.consigned("O1", [1, 2])
        self.terms()
        self.svc.record_sale("S1", "展点甲",
                             [sale_item("O1", 1, "H1", 100)], 100)
        results = []

        def worker(i):
            results.append(self.svc.close_statement(f"ST{i}"))

        ts = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(sorted(r["period"] for r in results), [1, 2, 3, 4, 5])
        # 全部成交份恰好在第一张结账单入账
        first = [r for r in results if r["period"] == 1][0]
        self.assertEqual(first["sales_count"], 1)
        self.assertEqual(sum(r["sales_count"] for r in results), 1)

    def test_concurrent_same_statement_id_idempotent(self):
        results = []

        def worker():
            results.append(self.svc.close_statement("ST1"))

        ts = [threading.Thread(target=worker) for _ in range(5)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertTrue(all(r == results[0] for r in results))
        self.assertEqual(len(self.svc.list_statements()), 1)
        self.assertEqual(self.svc.get_period()["period"], 2)

    def test_concurrent_mixed_ops_stay_consistent(self):
        """成交/退款/结账/质检/工坊退回并发：结果对应某个串行办理顺序，
        最终账目自洽（每份位置与成交状态一致、分摊守恒、账期顺序）。"""
        self.fulfilled("O1", qty=8, cells=4, start=1)
        self.fulfilled("O2", qty=6, cells=3, start=6)
        self.svc.register_prints("O1", 1, 8)
        self.svc.register_prints("O2", 1, 6)
        self.svc.handover("H1", "展点甲", [
            {"order_id": "O1", "first": 1, "last": 6, "from": LOOSE}])
        self.svc.handover("H2", "展点乙", [
            {"order_id": "O2", "first": 1, "last": 4, "from": LOOSE}])
        self.terms(orders=("O1", "O2"))
        self.svc.set_point_terms("展点乙", 500)
        self.svc.record_sale("S0", "展点甲",
                             [sale_item("O1", 1, "H1", 100)], 100)
        errors = []

        def safe(fn):
            try:
                fn()
            except (Rejected, NotFound, SchedulingError):
                pass
            except Exception as e:      # noqa: BLE001
                errors.append(e)

        def w_sale(i):
            safe(lambda: self.svc.record_sale(f"S{i}", "展点甲", [
                sale_item("O1", 2, "H1", 100),
                sale_item("O1", 3, "H1", 100)], 180))

        def w_sale2(i):
            safe(lambda: self.svc.record_sale(f"T{i}", "展点乙", [
                sale_item("O2", 1, "H2", 200),
                sale_item("O2", 2, "H2", 200)], 400))

        def w_refund(i):
            safe(lambda: self.svc.record_refund(
                f"RF{i}", "S0", [{"order_id": "O1", "copies": [1]}]))

        def w_statement(i):
            safe(lambda: self.svc.close_statement(f"ST{i}"))

        def w_notice(i):
            safe(lambda: self.svc.issue_notice(
                f"N{i}", {"order_id": "O2", "first": 3, "last": 4}))

        def w_return(i):
            safe(lambda: self.svc.return_prints(
                f"RT{i}", "H1", [{"order_id": "O1", "copies": [5]}], LOOSE))

        workers = []
        for i in range(4):
            workers += [threading.Thread(target=w_sale, args=(i,)),
                        threading.Thread(target=w_sale2, args=(i,)),
                        threading.Thread(target=w_refund, args=(i,)),
                        threading.Thread(target=w_statement, args=(i,)),
                        threading.Thread(target=w_notice, args=(i,)),
                        threading.Thread(target=w_return, args=(i,))]
        for t in workers:
            t.start()
        for t in workers:
            t.join()
        self.assertFalse(errors)

        # 每份成交明细的状态与印件位置一致
        prints = {(p["order_id"], p["copy_no"]): p
                  for p in self.svc.list_prints()}
        for sale in self.svc.list_sales():
            for it in sale["items"]:
                loc = prints[(it["order_id"], it["copy_no"])]["location"]
                if it["status"] == "sold":
                    self.assertEqual(loc["kind"], "sold")
                    self.assertEqual(loc["sale_id"], sale["sale_id"])
                else:
                    self.assertNotEqual(
                        loc,
                        {"kind": "sold", "handover_id": it["handover_id"],
                         "sale_id": sale["sale_id"]})
        # 每笔成交分摊守恒：各份实收之和 = 整单实收；三段分账守恒
        for sale in self.svc.list_sales():
            self.assertEqual(sum(i["allocated"] for i in sale["items"]),
                             sale["total_received"])
            for i in sale["items"]:
                self.assertEqual(i["commission"] + i["royalty"] + i["workshop"],
                                 i["allocated"])
        # 账期从 1 起顺序编号
        periods = sorted(s["period"] for s in self.svc.list_statements())
        self.assertEqual(periods, list(range(1, len(periods) + 1)))
        # 已入账的份恰入账一次
        booked = {}
        for st in self.svc.list_statements():
            for e in st["entries"]:
                if e["kind"] == "sale":
                    key = (e["sale_id"], e["order_id"], e["copy_no"])
                    self.assertNotIn(key, booked)
                    booked[key] = st["statement_id"]
        for sale in self.svc.list_sales():
            for it in sale["items"]:
                if it["statement_id"] is not None:
                    self.assertEqual(
                        booked.get((sale["sale_id"], it["order_id"],
                                    it["copy_no"])), it["statement_id"])


# --------------------------------------------------------------- HTTP 入口

class TestHttpApi(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="consign-http-"))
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
            "run_id": "small", "quantity": 3, "paper_types": ["rice"],
            "shift_start": 1, "shift_end": 1, "cells_needed": 2,
            "order_id": "O1"})
        self._call("POST", "/pickups", {
            "order_id": "O1", "batch_id": "R1", "press_id": "M1",
            "shift": 1, "start_cell": 1})
        self._call("POST", "/prints/registrations",
                   {"order_id": "O1", "first": 1, "last": 3})
        self._call("POST", "/handovers", {
            "handover_id": "H1", "recipient": "展点甲",
            "items": [{"order_id": "O1", "first": 1, "last": 3,
                       "from": {"loose": True}}]})

    def test_consignment_flow_over_http(self):
        self._prepare()
        # 条款
        code, t = self._call("POST", "/terms/points",
                             {"recipient": "展点甲", "commission_bp": 1000})
        self.assertEqual(200, code)
        self.assertEqual(t["commission_bp"], 1000)
        self.assertEqual(200, self._call("POST", "/terms/orders", {
            "order_id": "O1", "author": "作者A", "royalty_bp": 2000})[0])
        self.assertEqual(400, self._call("POST", "/terms/points", {
            "recipient": "展点甲", "commission_bp": 10001})[0])
        self.assertEqual(404, self._call("POST", "/terms/orders", {
            "order_id": "NOPE", "author": "x", "royalty_bp": 1})[0])
        code, terms = self._call(
            "GET", "/terms/points?recipient=" + urllib.parse.quote("展点甲"))
        self.assertEqual(200, code)
        self.assertEqual(terms["commission_bp"], 1000)
        self.assertEqual(200, self._call("GET", "/terms/orders?order_id=O1")[0])
        self.assertEqual(200, self._call("GET", "/terms/points")[0])
        self.assertEqual(200, self._call("GET", "/terms/orders")[0])

        # 成交（整单优惠：标价合计 30000，实收 25000）
        payload = {"sale_id": "S1", "recipient": "展点甲",
                   "items": [sale_item("O1", 1, "H1", 10000),
                             sale_item("O1", 2, "H1", 10000),
                             sale_item("O1", 3, "H1", 10000)],
                   "total_received": 25000}
        code, s = self._call("POST", "/sales", payload)
        self.assertEqual(200, code)
        self.assertEqual(s["totals"]["allocated"], 25000)
        got = sorted(i["allocated"] for i in s["items"])
        self.assertEqual(got, [8333, 8333, 8334])
        # 幂等重送
        code, s2 = self._call("POST", "/sales", payload)
        self.assertEqual(200, code)
        self.assertEqual(s2, s)
        # 换内容重用单号 -> 409
        bad = dict(payload, total_received=24000)
        self.assertEqual(409, self._call("POST", "/sales", bad)[0])
        # 已售出的份再成交 -> 409；未设条款的展点 -> 409
        self.assertEqual(409, self._call("POST", "/sales", {
            "sale_id": "S2", "recipient": "展点甲",
            "items": [sale_item("O1", 1, "H1", 100)],
            "total_received": 100})[0])
        # 实收超过标价合计 -> 400
        self.assertEqual(400, self._call("POST", "/sales", {
            "sale_id": "S3", "recipient": "展点甲",
            "items": [sale_item("O1", 1, "H1", 100)],
            "total_received": 101})[0])
        # 已售的份不能用工坊退回入口收回 -> 409
        self.assertEqual(409, self._call("POST", "/returns", {
            "return_id": "RT1", "handover_id": "H1",
            "items": [{"order_id": "O1", "copies": [1]}],
            "to": {"loose": True}})[0])

        # 结账第 1 期
        code, st1 = self._call("POST", "/statements",
                               {"statement_id": "ST1", "period": 1})
        self.assertEqual(200, code)
        self.assertEqual(st1["period"], 1)
        self.assertEqual(st1["sales_count"], 3)
        self.assertEqual(st1["totals"]["gross"], 25000)
        # 账期不符 -> 409
        self.assertEqual(409, self._call("POST", "/statements",
                                         {"statement_id": "ST9",
                                          "period": 1})[0])

        # 买家退 1 号（已入账 -> 下期冲销）
        code, rf = self._call("POST", "/refunds", {
            "refund_id": "RF1", "sale_id": "S1",
            "items": [{"order_id": "O1", "copies": [1]}]})
        self.assertEqual(200, code)
        self.assertEqual(rf["items"][0]["allocated"], 8334)
        self.assertEqual(rf["items"][0]["settled_statement_id"], "ST1")
        # 幂等重送
        self.assertEqual(self._call("POST", "/refunds", {
            "refund_id": "RF1", "sale_id": "S1",
            "items": [{"order_id": "O1", "copies": [1]}]})[1], rf)
        # 退第二次 -> 409
        self.assertEqual(409, self._call("POST", "/refunds", {
            "refund_id": "RF2", "sale_id": "S1",
            "items": [{"order_id": "O1", "copies": [1]}]})[0])
        self.assertEqual(404, self._call("POST", "/refunds", {
            "refund_id": "RF3", "sale_id": "NOPE",
            "items": [{"order_id": "O1", "copies": [1]}]})[0])

        # 第 2 期：只有冲销，余额为负
        code, st2 = self._call("POST", "/statements",
                               {"statement_id": "ST2"})
        self.assertEqual(200, code)
        self.assertEqual(st2["period"], 2)
        self.assertEqual(st2["reversals_count"], 1)
        self.assertEqual(st2["totals"]["gross"], -8334)
        e = st2["entries"][0]
        self.assertEqual(e["original_statement_id"], "ST1")
        self.assertEqual(e["refund_id"], "RF1")

        # 查询入口
        self.assertEqual(200, self._call("GET", "/sales")[0])
        self.assertEqual(200, self._call("GET", "/sales/S1")[0])
        self.assertEqual(200, self._call("GET", "/refunds")[0])
        self.assertEqual(200, self._call("GET", "/refunds/RF1")[0])
        self.assertEqual(200, self._call("GET", "/statements")[0])
        self.assertEqual(200, self._call("GET", "/statements/ST1")[0])
        code, p = self._call("GET", "/period")
        self.assertEqual(200, code)
        self.assertEqual(p["period"], 3)
        # 印件查询区分已售
        code, prints = self._call("GET", "/prints?order_id=O1")
        sold = {p["copy_no"]: p["sold"] for p in prints["prints"]}
        self.assertEqual(sold, {1: False, 2: True, 3: True})
        code, inv = self._call("GET", "/inventory")
        self.assertEqual(len(inv["sold"]), 1)
        # 404
        self.assertEqual(404, self._call("GET", "/sales/NOPE")[0])
        self.assertEqual(404, self._call("GET", "/refunds/NOPE")[0])
        self.assertEqual(404, self._call("GET", "/statements/NOPE")[0])

    def test_http_state_survives_restart(self):
        self._prepare()
        self._call("POST", "/terms/points",
                   {"recipient": "展点甲", "commission_bp": 1000})
        self._call("POST", "/terms/orders",
                   {"order_id": "O1", "author": "作者A", "royalty_bp": 2000})
        self._call("POST", "/sales", {
            "sale_id": "S1", "recipient": "展点甲",
            "items": [sale_item("O1", 1, "H1", 10000)],
            "total_received": 10000})
        self._call("POST", "/statements", {"statement_id": "ST1"})
        self.httpd.shutdown()
        self.httpd.server_close()
        httpd2 = build_server(
            self.tmp / "sched",
            record_loader=lambda rid: RECORDS[rid],
            host="127.0.0.1", port=0)
        port2 = httpd2.server_address[1]
        threading.Thread(target=httpd2.serve_forever, daemon=True).start()
        self.addCleanup(httpd2.shutdown)

        def get(path):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port2}{path}", method="GET")
            with urllib.request.urlopen(req) as resp:
                return json.loads(resp.read().decode())

        self.assertEqual(get("/period")["period"], 2)
        sale = get("/sales/S1")
        self.assertEqual(sale["items"][0]["statement_id"], "ST1")
        self.assertEqual(sale["items"][0]["allocated"], 10000)
        st = get("/statements/ST1")
        self.assertEqual(st["totals"]["gross"], 10000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
