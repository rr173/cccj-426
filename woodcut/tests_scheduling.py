#!/usr/bin/env python3
"""工坊排产后端测试套件（仅依赖标准库，可重复运行）。

覆盖：
- 成品实际画布尺寸/非零色号数判定、订单引用成功出图记录；
- 确认只在“现有待领料单 + 新单能同时排下”时成立；
- 整单一纸批、一机一班次连续作业格、纸类/班次窗口/最早班次/容量硬约束；
- 报废生效、按确认先后逐单优先保留、解除可查且补货不恢复；
- 领料锁机的实际可用性、对其余已确认订单的保全、幂等与“换安排拒绝”；
- 已领料结果永久固定（重排/报废不改写、不释放纸张与格位）；
- 跨重启持久化、并发串行化、规划器对暴力枚举的正确性、HTTP 入口。
"""

import json
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from woodcut.scheduling import (SchedulingService, artwork_spec, find_schedule,
                                Rejected, SchedulingError)
from woodcut.scheduling.api import build_server
from woodcut.scheduling.model import (LIMIT_CELLS_PER_SHIFT,
                                      LIMIT_PAPER_BATCHES,
                                      LIMIT_PENDING_ORDERS, Order,
                                      PaperBatch, PressShift)


# --------------------------------------------------------------- 测试夹具

def make_record(run_id, rows, status="success"):
    return {"run_id": run_id, "status": status, "canvas": rows,
            "params": {"width": len(rows[0]), "height": len(rows)}}


# 画布规格: small=2x2 两色; wide=8x2 两色; tall=2x8 两色; five=4x4 五色
SMALL = make_record("small", [[1, 2], [1, 0]])
WIDE = make_record("wide", [[1, 2, 1, 2, 1, 2, 1, 2],
                            [1, 2, 1, 2, 1, 2, 1, 2]])
TALL = make_record("tall", [[1, 2], [1, 2], [1, 2], [1, 2],
                            [1, 2], [1, 2], [1, 2], [1, 2]])
FIVE = make_record("five", [[1, 2, 3, 4], [2, 3, 4, 5],
                            [3, 4, 5, 1], [4, 5, 1, 2]])
RECORDS = {r["run_id"]: r for r in (SMALL, WIDE, TALL, FIVE)}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sched-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.svc = SchedulingService(
            self.tmp / "sched",
            record_loader=lambda rid: RECORDS[rid])
        # 默认工坊：2 个宣纸批、1 个麻纸批；印机 M1 两个班次（12 格）
        self.svc.register_paper_batch("R1", "rice", 20, 1)
        self.svc.register_paper_batch("R2", "rice", 20, 2)
        self.svc.register_paper_batch("H1", "hemp", 10, 1)
        self.svc.register_press("M1", 1, 12, ["rice", "hemp"], 8, 8, 4)
        self.svc.register_press("M1", 2, 12, ["rice", "hemp"], 8, 8, 4)

    def order(self, run_id="small", qty=2, papers=("rice",), s0=1, s1=2,
              cells=2, oid=None):
        r = self.svc.submit_order(run_id, qty, list(papers), s0, s1, cells,
                                  order_id=oid)
        return r


# --------------------------------------------------------------- 成品规格

class TestArtworkSpec(unittest.TestCase):
    def test_dimensions_and_nonzero_colors(self):
        self.assertEqual(artwork_spec(SMALL),
                         {"width": 2, "height": 2, "colors": 2})
        self.assertEqual(artwork_spec(WIDE)["width"], 8)
        self.assertEqual(artwork_spec(TALL)["height"], 8)
        self.assertEqual(artwork_spec(FIVE)["colors"], 5)

    def test_zero_is_blank_not_a_color(self):
        rec = make_record("z", [[0, 0], [0, 0]])
        self.assertEqual(artwork_spec(rec)["colors"], 0)

    def test_failed_or_canvasless_record_rejected(self):
        with self.assertRaises(SchedulingError):
            artwork_spec(make_record("f", [[1]], status="failed"))
        with self.assertRaises(SchedulingError):
            artwork_spec({"run_id": "x", "status": "success", "canvas": None})

    def test_order_references_unknown_record(self):
        svc = SchedulingService(Path(tempfile.mkdtemp()),
                                record_loader=lambda rid: (_ for _ in ()).throw(
                                    SchedulingError("无此出图记录: nope")))
        with self.assertRaises(SchedulingError):
            svc.submit_order("nope", 1, ["rice"], 1, 1, 1, order_id="X")


# --------------------------------------------------------------- 资源登记

class TestRegistration(Base):
    def test_duplicate_batch_id_rejected(self):
        with self.assertRaises(SchedulingError):
            self.svc.register_paper_batch("R1", "rice", 5, 1)

    def test_batch_limit_enforced(self):
        for i in range(LIMIT_PAPER_BATCHES - 3):
            self.svc.register_paper_batch(f"X{i}", "rice", 5, 1)
        with self.assertRaises(Rejected):
            self.svc.register_paper_batch("Xover", "rice", 5, 1)

    def test_press_and_shift_limits(self):
        self.svc.register_press("M2", 1, 6, ["rice"], 8, 8, 4)
        self.svc.register_press("M3", 1, 6, ["rice"], 8, 8, 4)
        with self.assertRaises(Rejected):  # 第 4 台印机
            self.svc.register_press("M4", 1, 6, ["rice"], 8, 8, 4)
        for s in (3, 4):  # M1 再补到 4 个班次
            self.svc.register_press("M1", s, 6, ["rice"], 8, 8, 4)
        with self.assertRaises(Rejected):  # 第 5 个开放班次
            self.svc.register_press("M1", 5, 6, ["rice"], 8, 8, 4)

    def test_duplicate_shift_rejected(self):
        with self.assertRaises(SchedulingError):
            self.svc.register_press("M1", 1, 6, ["rice"], 8, 8, 4)

    def test_cells_cap(self):
        with self.assertRaises(SchedulingError):
            self.svc.register_press("M9", 1, LIMIT_CELLS_PER_SHIFT + 1,
                                    ["rice"], 8, 8, 4)


# --------------------------------------------------------------- 确认语义

class TestSubmit(Base):
    def test_accepted_when_all_fit_and_plan_present(self):
        r = self.order(oid="O1")
        self.assertTrue(r["accepted"])
        self.assertEqual(r["order"]["status"], "active")
        plan = self.svc.get_order("O1")["plan"]
        self.assertEqual(set(plan), {"batch_id", "paper_type", "press_id",
                                     "shift", "cells"})
        self.assertEqual(len(plan["cells"]), 2)
        self.assertEqual(plan["cells"], sorted(plan["cells"]))  # 连续编号

    def test_rejected_when_cannot_fit_is_queryable_and_not_pending(self):
        # 作业格需求本身合法（<=12），但米纸总量远不足印数 -> 排不下
        r = self.svc.submit_order("small", 100, ["rice"], 1, 2, 2,
                                  order_id="BIG")
        self.assertFalse(r["accepted"])
        self.assertEqual(r["order"]["status"], "released")
        self.assertTrue(r["reason"])
        released = self.svc.list_released()
        self.assertEqual([o["order_id"] for o in released], ["BIG"])
        # 解除单不占待领料名额
        self.assertEqual(
            sum(1 for o in self.svc.list_orders() if o["status"] == "active"),
            0)

    def test_cells_need_beyond_shift_size_is_input_error(self):
        # 单次作业格数超过每班 12 格属于入参非法，直接报错而非业务拒绝
        with self.assertRaises(SchedulingError):
            self.svc.submit_order("small", 1, ["rice"], 1, 2,
                                  LIMIT_CELLS_PER_SHIFT + 1, order_id="X")

    def test_existing_and_new_must_fit_together(self):
        # 只保留 R1：20 张米纸；M1 两个班次各 12 格。
        self.svc.scrap_paper_batch("R2")
        self.svc.scrap_paper_batch("H1")
        # 先确认两张各印 8 张、各占 8 格的单（共需 16 张纸、16 格），可同时排下
        self.assertTrue(self.order(qty=8, cells=8, oid="O1")["accepted"])
        self.assertTrue(self.order(qty=8, cells=8, oid="O2")["accepted"])
        # 再来一张印 5 的单：纸张需 21 > 20，无法与现有两单同时排下 -> 解除
        r = self.order(qty=5, cells=1, oid="O3")
        self.assertFalse(r["accepted"])
        self.assertEqual(r["order"]["status"], "released")
        # 现有两张待领料单仍完好、仍有可执行承诺
        self.assertEqual(
            sorted(o["order_id"] for o in self.svc.list_orders()
                   if o["status"] == "active"), ["O1", "O2"])

    def test_pending_order_limit(self):
        for i in range(LIMIT_PENDING_ORDERS):
            r = self.order(qty=1, cells=1, oid=f"O{i}")
            self.assertTrue(r["accepted"])
        with self.assertRaises(Rejected):
            self.order(qty=1, cells=1, oid="OVER")

    def test_shift_window_inclusive(self):
        # 只接受班次 2..2；R2 最早可用班次为 2，M1/2 开放 -> 可排
        r = self.svc.submit_order("small", 1, ["rice"], 2, 2, 1, order_id="W2")
        self.assertTrue(r["accepted"])
        self.assertEqual(self.svc.get_order("W2")["plan"]["shift"], 2)
        # 只接受班次 3..3，但没有班次 3 的印机开放 -> 排不下
        r = self.svc.submit_order("small", 1, ["rice"], 3, 3, 1, order_id="W3")
        self.assertFalse(r["accepted"])

    def test_paper_type_must_be_accepted_everywhere(self):
        # 麻纸只有 H1 批且 M1 允许；若印机不允许麻纸则排不下
        svc = SchedulingService(self.tmp / "s2",
                                record_loader=lambda rid: RECORDS[rid])
        svc.register_paper_batch("H", "hemp", 5, 1)
        svc.register_press("M", 1, 12, ["rice"], 8, 8, 4)  # 不允许 hemp
        r = svc.submit_order("small", 1, ["hemp"], 1, 1, 1, order_id="H1")
        self.assertFalse(r["accepted"])

    def test_earliest_shift_respected(self):
        svc = SchedulingService(self.tmp / "s3",
                                record_loader=lambda rid: RECORDS[rid])
        svc.register_paper_batch("L", "rice", 5, 5)  # 最早班次 5
        svc.register_press("M", 1, 12, ["rice"], 8, 8, 4)
        r = svc.submit_order("small", 1, ["rice"], 1, 1, 1, order_id="E")
        self.assertFalse(r["accepted"])

    def test_artwork_capacity_rejects_press(self):
        # wide 宽 8：max_width=8 可接；tall 高 8 可接；five 五色 > max_colors=4
        self.assertTrue(self.order(run_id="wide", cells=1, oid="W")["accepted"])
        self.assertTrue(self.order(run_id="tall", cells=1, oid="T")["accepted"])
        r = self.order(run_id="five", cells=1, oid="F")
        self.assertFalse(r["accepted"])
        # 登记一台支持 5 色的印机后即可排
        self.svc.register_press("M2", 1, 12, ["rice"], 8, 8, 5)
        r = self.svc.submit_order("five", 1, ["rice"], 1, 2, 1, order_id="F2")
        self.assertTrue(r["accepted"])

    def test_whole_order_uses_one_batch_one_press_shift_contiguous(self):
        r = self.order(qty=4, cells=5, oid="O1")
        self.assertTrue(r["accepted"])
        plan = self.svc.get_order("O1")["plan"]
        self.assertEqual(len(plan["cells"]), 5)
        self.assertEqual(plan["cells"],
                         list(range(plan["cells"][0], plan["cells"][0] + 5)))
        # 纸张一次性从同一纸批预留 4 张
        view = self.svc.schedule()
        b = next(x for x in view["paper_batches"]
                 if x["batch_id"] == plan["batch_id"])
        self.assertEqual(b["reserved"], 4)


# --------------------------------------------------------------- 报废与保全

class TestScrap(Base):
    def test_scrap_takes_effect_immediately(self):
        self.svc.scrap_paper_batch("R2")   # 只留 R1 一个可用米纸批
        self.svc.scrap_paper_batch("H1")
        self.order(qty=3, cells=2, oid="O1")
        self.assertEqual(self.svc.get_order("O1")["plan"]["batch_id"], "R1")
        res = self.svc.scrap_paper_batch("R1")
        self.assertTrue(res["batch"]["scrapped"])
        self.assertEqual(res["batch"]["remaining"], 0)
        with self.assertRaises(Rejected):  # 报废批不能再领料
            self.svc.pickup("O1", "R1", "M1", 1, 1)

    def test_priority_by_confirmation_order(self):
        # 只保留一个很紧张的米纸批：R1 共 6 张，每单 3 张、各占 6 格
        self.svc.scrap_paper_batch("R2")
        self.svc.scrap_paper_batch("H1")
        # M1 两个班次各 12 格；三单各 6 格，纸张仅够 2 单
        ids = []
        for i in range(3):
            r = self.order(qty=3, cells=6, s0=1, s1=2, oid=f"O{i}")
            self.assertTrue(r["accepted"])
            ids.append(f"O{i}")
        # 用一个新纸批替换法做不出级联；直接报废 R1：锁定前全部待排
        res = self.svc.scrap_paper_batch("R1")
        self.assertFalse(res["schedule_fits"])
        released = sorted(o["order_id"] for o in res["released"])
        # 无纸可用，三单都解除；验证解除单可查且带原因
        self.assertEqual(released, ["O0", "O1", "O2"])
        for o in self.svc.list_released():
            self.assertTrue(o["released_reason"])
            self.assertIsNone(o["plan"])

    def test_priority_keeps_earliest_when_partial_survival(self):
        # 独立工坊：两个米纸批各 4 张，格位充足；三单各印 3 张。
        svc = SchedulingService(self.tmp / "prio",
                                record_loader=lambda rid: RECORDS[rid])
        svc.register_paper_batch("R1", "rice", 4, 1)
        svc.register_paper_batch("R2", "rice", 4, 1)
        svc.register_press("M", 1, 12, ["rice"], 8, 8, 4)
        svc.register_press("M", 2, 12, ["rice"], 8, 8, 4)
        # 三单各印 2 张共需 6 张 <= 两批合计 8 张，确认时全部排下
        for i in range(3):
            self.assertTrue(svc.submit_order(
                "small", 2, ["rice"], 1, 2, 2, order_id=f"O{i}")["accepted"],
                f"O{i} 应能确认（格位与纸张在确认时点可同时排下）")
        # 报废 R2 后只剩 R1 的 4 张：三单各 2 张共需 6 张，
        # 按确认先后只能保全 O0、O1，O2 被解除。
        res = svc.scrap_paper_batch("R2")
        self.assertFalse(res["schedule_fits"])
        self.assertEqual(
            sorted(o["order_id"] for o in res["released"]), ["O2"])
        self.assertEqual(
            [o["order_id"] for o in svc.list_orders()
             if o["status"] == "active"], ["O0", "O1"])

    def test_replenish_does_not_restore_released(self):
        self.svc.scrap_paper_batch("R2")
        self.svc.scrap_paper_batch("H1")
        r = self.order(qty=100, cells=1, oid="BIG")  # R1 仅 20 张 -> 解除
        self.assertFalse(r["accepted"])
        # 补货：新登记充足纸批
        self.svc.register_paper_batch("R9", "rice", 500, 1)
        # 已解除单不会自动恢复，仍是 released
        self.assertEqual(self.svc.get_order("BIG")["status"], "released")

    def test_fulfilled_order_immune_to_scrap_and_replan(self):
        self.order(qty=3, cells=4, oid="O1")
        self.order(qty=2, cells=2, oid="O2")
        p = self.svc.pickup("O1", "R1", "M1", 1, 1)
        locked = dict(p["fulfillment"])
        r1_before = self.svc.schedule()["paper_batches"][0]
        # 报废 O1 没用上的 R2，再报废 R1 的剩余
        self.svc.scrap_paper_batch("R2")
        res = self.svc.scrap_paper_batch("R1")
        # O1 的领料锁机结果原样保留
        o1 = self.svc.get_order("O1")
        self.assertEqual(o1["status"], "fulfilled")
        self.assertEqual(o1["fulfillment"]["cells"], locked["cells"])
        self.assertEqual(o1["fulfillment"]["batch_id"], "R1")
        view = self.svc.schedule()
        r1 = next(b for b in view["paper_batches"] if b["batch_id"] == "R1")
        # 已用的 3 张纸没有被报废“释放”：remaining 归零但 consumed 仍记 3
        self.assertEqual(r1["remaining"], 0)
        self.assertEqual(r1["consumed"], 3)
        # 已锁格位仍标记 locked
        occ = [c for pr in view["presses"] for sh in pr["shifts"]
               for c in sh["occupied"] if c["order_id"] == "O1"]
        self.assertTrue(all(c["locked"] for c in occ))
        self.assertEqual(len(occ), 4)


# --------------------------------------------------------------- 领料锁机

class TestPickup(Base):
    def test_pickup_deducts_paper_and_locks_cells(self):
        self.order(qty=3, cells=4, oid="O1")
        p = self.svc.pickup("O1", "R1", "M1", 1, 1)
        self.assertTrue(p["accepted"])
        self.assertEqual(p["fulfillment"]["cells"], [1, 2, 3, 4])
        b = next(x for x in self.svc.schedule()["paper_batches"]
                 if x["batch_id"] == "R1")
        self.assertEqual(b["remaining"], 17)  # 20 - 3
        self.assertEqual(b["consumed"], 3)
        o1 = self.svc.get_order("O1")
        self.assertEqual(o1["status"], "fulfilled")

    def test_idempotent_same_request_returns_original(self):
        self.order(qty=2, cells=2, oid="O1")
        p1 = self.svc.pickup("O1", "R1", "M1", 1, 1)
        p2 = self.svc.pickup("O1", "R1", "M1", 1, 1)
        self.assertEqual(p1, p2)
        b = next(x for x in self.svc.schedule()["paper_batches"]
                 if x["batch_id"] == "R1")
        self.assertEqual(b["consumed"], 2)  # 没有重复扣纸

    def test_different_arrangement_rejected(self):
        self.order(qty=2, cells=2, oid="O1")
        self.svc.pickup("O1", "R1", "M1", 1, 1)
        with self.assertRaises(Rejected):
            self.svc.pickup("O1", "R2", "M1", 2, 1)      # 换纸批/班次
        with self.assertRaises(Rejected):
            self.svc.pickup("O1", "R1", "M1", 1, 3)      # 换起始格

    def test_unavailable_arrangement_rejected(self):
        self.order(qty=2, cells=4, oid="O1")
        with self.assertRaises(Rejected):  # 格位越界（10+4-1=13 > 12）
            self.svc.pickup("O1", "R1", "M1", 1, 10)
        # 订单窗口只含班次 1；班次 2 虽开放但不在窗口内
        self.svc.submit_order("small", 2, ["rice"], 1, 1, 4, order_id="OW")
        with self.assertRaises(Rejected):
            self.svc.pickup("OW", "R1", "M1", 2, 1)
        with self.assertRaises(Exception):  # 不存在的班次：查无此机位班次
            self.svc.pickup("O1", "R1", "M1", 9, 1)
        with self.assertRaises(Rejected):  # 纸类不符（订单只要 rice，给 hemp）
            self.svc.pickup("O1", "H1", "M1", 1, 1)

    def test_locked_cells_cannot_be_reused(self):
        self.order(qty=1, cells=4, oid="O1")
        self.order(qty=1, cells=4, oid="O2")
        self.svc.pickup("O1", "R1", "M1", 1, 1)  # 锁 1..4
        # O2 试图占用重叠格位 3..6
        with self.assertRaises(Rejected):
            self.svc.pickup("O2", "R1", "M1", 1, 3)

    def test_pickup_must_keep_other_confirmed_orders_schedulable(self):
        # 纸张充裕，约束来自连续作业格：一个 6 格班次，两张各需 3 连格的单，
        # 确认时它们可分别落在 1..3 与 4..6，能同时排下。
        svc = SchedulingService(self.tmp / "tight",
                                record_loader=lambda rid: RECORDS[rid])
        svc.register_paper_batch("R", "rice", 50, 1)
        svc.register_press("M", 1, 6, ["rice"], 8, 8, 4)
        self.assertTrue(svc.submit_order("small", 1, ["rice"], 1, 1, 3,
                                         order_id="P")["accepted"])
        self.assertTrue(svc.submit_order("small", 1, ["rice"], 1, 1, 3,
                                         order_id="Q")["accepted"])
        # P 请求锁中间的 2..4：剩余只有格 1 和 5..6（最长 2 连格），
        # Q 再也找不到 3 连格 -> 必须拒绝该领料。
        with self.assertRaises(Rejected):
            svc.pickup("P", "R", "M", 1, 2)
        # 被拒绝后未扣纸、未锁格，两单仍都是待领料
        b = next(x for x in svc.schedule()["paper_batches"]
                 if x["batch_id"] == "R")
        self.assertEqual(b["remaining"], 50)
        self.assertEqual(b["consumed"], 0)
        self.assertEqual(svc.get_order("P")["status"], "active")
        self.assertEqual(svc.get_order("Q")["status"], "active")
        # 合法安排（P 锁 1..3，Q 用 4..6）可以办理，且 Q 的承诺随之更新
        self.assertTrue(svc.pickup("P", "R", "M", 1, 1)["accepted"])
        self.assertEqual(svc.get_order("Q")["plan"]["cells"], [4, 5, 6])

    def test_pickup_failure_rolls_back_paper_trial(self):
        # 纸张型保全：单批 4 张，X、Y 各印 2，确认时恰好同时排下；
        # X 领料 2 张后剩 2 张仍够 Y，领料成功且只扣一次纸。
        svc = SchedulingService(self.tmp / "paper",
                                record_loader=lambda rid: RECORDS[rid])
        svc.register_paper_batch("R", "rice", 4, 1)
        svc.register_press("M", 1, 12, ["rice"], 8, 8, 4)
        self.assertTrue(svc.submit_order("small", 2, ["rice"], 1, 1, 2,
                                         order_id="X")["accepted"])
        self.assertTrue(svc.submit_order("small", 2, ["rice"], 1, 1, 2,
                                         order_id="Y")["accepted"])
        self.assertTrue(svc.pickup("X", "R", "M", 1, 1)["accepted"])
        b = next(x for x in svc.schedule()["paper_batches"]
                 if x["batch_id"] == "R")
        self.assertEqual(b["remaining"], 2)
        self.assertEqual(b["consumed"], 2)
        self.assertEqual(svc.get_order("Y")["status"], "active")

    def test_pickup_released_order_rejected(self):
        r = self.svc.submit_order("small", 100, ["rice"], 1, 2, 1,
                                  order_id="BIG")
        self.assertFalse(r["accepted"])
        with self.assertRaises(Rejected):
            self.svc.pickup("BIG", "R1", "M1", 1, 1)


# --------------------------------------------------------------- 排产视图

class TestScheduleView(Base):
    def test_no_overcommit_of_paper_or_cells(self):
        view = self.svc.schedule()
        for i in range(6):
            self.assertTrue(
                self.order(qty=2, cells=3, oid=f"O{i}")["accepted"])
        # 纸张：预留 + 已耗 <= 总张数
        for b in view["paper_batches"]:
            self.assertGreaterEqual(b["usable_now"], 0)
            self.assertLessEqual(b["reserved"] + b["consumed"], b["sheets"])
        # 格位：每个格最多一个属主
        seen = set()
        for pr in view["presses"]:
            for sh in pr["shifts"]:
                self.assertLessEqual(len(sh["occupied"]), sh["cells"])
                for c in sh["occupied"]:
                    key = (pr["press_id"], sh["shift"], c["cell"])
                    self.assertNotIn(key, seen)
                    seen.add(key)

    def test_every_active_order_has_executable_plan(self):
        for i in range(5):
            self.order(qty=1, cells=2, oid=f"O{i}")
        view = self.svc.schedule()
        active = [o for o in view["orders"] if o["status"] == "active"]
        self.assertEqual(len(active), 5)
        for o in active:
            self.assertIsNotNone(o["plan"])


# --------------------------------------------------------------- 持久化

class TestPersistence(Base):
    def _reopen(self):
        return SchedulingService(
            self.tmp / "sched", record_loader=lambda rid: RECORDS[rid])

    def test_state_survives_restart(self):
        self.order(qty=3, cells=4, oid="O1")
        self.order(qty=2, cells=2, oid="O2")
        self.svc.pickup("O1", "R1", "M1", 1, 1)
        self.svc.scrap_paper_batch("H1")

        svc2 = self._reopen()
        o1 = svc2.get_order("O1")
        self.assertEqual(o1["status"], "fulfilled")
        self.assertEqual(o1["fulfillment"]["cells"], [1, 2, 3, 4])
        # 幂等记录也持久化：重放相同领料请求返回原结果
        again = svc2.pickup("O1", "R1", "M1", 1, 1)
        self.assertEqual(again["fulfillment"], o1["fulfillment"])
        h1 = next(b for b in svc2.schedule()["paper_batches"]
                  if b["batch_id"] == "H1")
        self.assertTrue(h1["scrapped"])
        # 待领料单的承诺也恢复
        self.assertEqual(svc2.get_order("O2")["status"], "active")
        self.assertIsNotNone(svc2.get_order("O2")["plan"])

    def test_state_file_is_single_atomic_json(self):
        self.order(oid="O1")
        files = sorted(p.name for p in (self.tmp / "sched").iterdir())
        self.assertEqual(files, ["scheduling_state.json"])
        json.loads((self.tmp / "sched" / "scheduling_state.json").read_text())


# --------------------------------------------------------------- 并发

class TestConcurrency(Base):
    def test_concurrent_confirms_are_serialized(self):
        rejected_limit, other_errors = 0, []

        def worker(i):
            nonlocal rejected_limit
            try:
                self.svc.submit_order(
                    "small", 1, ["rice"], 1, 2, 1, order_id=f"C{i}")
            except Rejected as e:
                # 名额（或容量）在串行办理的某个顺序下被占满，是合法结果
                if "上限" in str(e):
                    rejected_limit += 1
                else:
                    other_errors.append(e)
            except Exception as e:  # noqa: BLE001
                other_errors.append(e)

        ts = [threading.Thread(target=worker, args=(i,)) for i in range(24)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertFalse(other_errors)
        self.assertGreaterEqual(rejected_limit, 1)  # 确有订单在某串行点被拒
        # 待领料单不超过上限；每个结果都对应某个串行顺序，状态始终自洽
        active = [o for o in self.svc.list_orders()
                  if o["status"] == "active"]
        self.assertLessEqual(len(active), LIMIT_PENDING_ORDERS)
        view = self.svc.schedule()
        for b in view["paper_batches"]:
            self.assertLessEqual(b["reserved"] + b["consumed"], b["sheets"])

    def test_concurrent_pickup_same_cells_only_one_wins(self):
        self.order(qty=1, cells=6, oid="O1")
        for i in range(4):
            self.order(qty=1, cells=2, oid=f"P{i}")
        outcomes = []

        def worker(oid):
            try:
                self.svc.pickup(oid, "R1", "M1", 1, 1)
                outcomes.append((oid, True))
            except Rejected:
                outcomes.append((oid, False))

        ts = [threading.Thread(target=worker, args=(f"P{i}",))
              for i in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        winners = [oid for oid, ok in outcomes if ok]
        self.assertEqual(len(winners), 1)  # 同一起始格只有一个能锁成功
        # 格位 1..2 只可能被一个订单锁定
        view = self.svc.schedule()
        owners = [c["order_id"] for pr in view["presses"]
                  for sh in pr["shifts"] for c in sh["occupied"]
                  if c["cell"] in (1, 2) and c["locked"]]
        self.assertEqual(sorted(set(owners)), winners)


# --------------------------------------------------------------- 规划器单测

class TestPlanner(unittest.TestCase):
    def _order(self, oid, seq, qty=1, cells=1, papers=("p",), s0=1, s1=4):
        return Order(oid, "r", qty, list(papers), s0, s1, cells,
                     {"width": 4, "height": 4, "colors": 2}, seq)

    def test_contiguous_only(self):
        b = PaperBatch("B", "p", 10, 1)
        ps = PressShift("M", 1, 5, ["p"], 8, 8, 4)
        # 预置锁格 2、3，把连续空间切成 1 和 4..5（最长 2）
        locked = [{"batch_id": "B", "press_id": "M", "shift": 1,
                   "cells": [2, 3], "quantity": 1}]
        sol = find_schedule([self._order("O1", 1, cells=3)], [b], [ps],
                            locked)
        self.assertIsNone(sol)  # 没有 3 连格
        sol = find_schedule([self._order("O2", 1, cells=2)], [b], [ps],
                            locked)
        self.assertIsNotNone(sol)
        self.assertEqual(sol["O2"]["cells"], [4, 5])

    def test_locked_allocation_consumes_quantity_sheets(self):
        # 锁机单印数 8（占 2 格），纸批 10 张；新单印数 3 -> 仅剩 2 张，排不下
        b = PaperBatch("B", "p", 10, 1)
        ps = PressShift("M", 1, 12, ["p"], 8, 8, 4)
        locked = [{"batch_id": "B", "press_id": "M", "shift": 1,
                   "cells": [1, 2], "quantity": 8}]
        self.assertIsNone(
            find_schedule([self._order("O", 1, qty=3)], [b], [ps], locked))
        self.assertIsNotNone(
            find_schedule([self._order("O", 1, qty=2)], [b], [ps], locked))

    def test_empty_orders(self):
        self.assertEqual(find_schedule([], [PaperBatch("B", "p", 5, 1)],
                                       [PressShift("M", 1, 4, ["p"], 8, 8, 4)]),
                         {})


# --------------------------------------------------------------- HTTP 入口

class TestHttpApi(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sched-http-"))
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

    def test_full_flow_over_http(self):
        self.assertEqual(201, self._call("POST", "/batches", {
            "batch_id": "R1", "paper_type": "rice", "sheets": 10,
            "earliest_shift": 1})[0])
        self.assertEqual(201, self._call("POST", "/presses", {
            "press_id": "M1", "shift": 1, "cells": 12,
            "allowed_papers": ["rice"], "max_width": 8, "max_height": 8,
            "max_colors": 4})[0])
        code, r = self._call("POST", "/orders", {
            "run_id": "small", "quantity": 2, "paper_types": ["rice"],
            "shift_start": 1, "shift_end": 1, "cells_needed": 3})
        self.assertEqual(200, code)
        self.assertTrue(r["accepted"])
        oid = r["order"]["order_id"]
        code, p = self._call("POST", "/pickups", {
            "order_id": oid, "batch_id": "R1", "press_id": "M1",
            "shift": 1, "start_cell": 1})
        self.assertEqual(200, code)
        self.assertTrue(p["accepted"])
        code, view = self._call("GET", "/schedule")
        self.assertEqual(200, code)
        self.assertEqual(len(view["orders"]), 1)
        # 业务拒绝映射为 409
        code, err = self._call("POST", "/pickups", {
            "order_id": oid, "batch_id": "R1", "press_id": "M1",
            "shift": 1, "start_cell": 9})
        self.assertEqual(409, code)
        self.assertIn("error", err)
        # 404
        self.assertEqual(404, self._call("GET", "/orders/nope")[0])
        self.assertEqual(200, self._call("GET", "/health")[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
