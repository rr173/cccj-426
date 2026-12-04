"""可调用的工坊排产服务入口。

一个服务实例就是一台串行办理机：
- 所有操作（确认、报废、领料、印件登记/换箱/交接/退回/质检、查询）都在
  同一把可重入锁内原子完成，并发调用的结果必然对应某个串行办理顺序；
- 每次办理整体落盘（单文件原子替换），查询只能看到完整办理后的状态，
  状态跨进程重启保留；
- 已领料锁机的结果（纸张扣减、作业格占用）永久固定，后续重排或报废
  既不改写它，也不会重新释放已用纸张或作业格；
- 无法保全全部待领料订单时，按确认先后（seq）逐单优先保留；
- 印件台账（prints.py）以实际领料记录为印件来源，交接/退回/质检通知
  与排产状态同文件落盘；旧版没有印件段的状态文件可直接加载。
- 寄售结算（consignment.py）挂在印件台账之上：分账条款、成交、退款与
  按期结账同锁同盘；旧版没有寄售段的状态文件可直接加载，已有印件与
  交接记录可直接接入。
"""

import json
import os
import threading
from pathlib import Path

from .model import (LIMIT_CELLS_PER_SHIFT, LIMIT_PAPER_BATCHES, LIMIT_PRESSES,
                    LIMIT_SHIFTS_PER_PRESS, LIMIT_PENDING_ORDERS, Order,
                    PaperBatch, PressShift, NotFound, Rejected,
                    SchedulingError, artwork_spec)
from .planner import find_schedule
from .prints import PrintDesk
from .consignment import ConsignmentDesk

STATE_VERSION = 1
STATE_FILE = "scheduling_state.json"


class SchedulingService:
    def __init__(self, disk_dir, run_service=None, runs_dir=None,
                 record_loader=None):
        """disk_dir: 排产服务自己的磁盘目录（与出图服务磁盘分离）。

        出图记录来源三选一：
        - record_loader: 可调用对象 run_id -> 成功出图记录；
        - run_service:  现有 RunService 实例（用其 get_record）；
        - runs_dir:     出图服务 runs 目录路径（直接读 <run_id>.json）。
        """
        self.dir = Path(disk_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.dir / STATE_FILE
        self._lock = threading.RLock()

        if record_loader is not None:
            self._load_record = record_loader
        elif run_service is not None:
            self._load_record = run_service.get_record
        elif runs_dir is not None:
            runs_dir = Path(runs_dir)

            def _from_disk(run_id):
                p = runs_dir / f"{run_id}.json"
                if not p.exists():
                    raise SchedulingError(f"无此出图记录: {run_id}")
                return json.loads(p.read_text(encoding="utf-8"))

            self._load_record = _from_disk
        else:
            self._load_record = None

        self.orders = {}        # order_id -> Order
        self.batches = {}       # batch_id -> PaperBatch
        self.shifts = []        # list[PressShift]
        self.seq_counter = 0
        self.idempotency = {}   # order_id -> {"request": {...}, "result": {...}}
        # 印件台账：以实际领料记录为印件来源；与排产共用同一把锁、同一份落盘
        self.prints = PrintDesk(
            get_order=lambda oid: self.orders.get(oid),
            has_batch=lambda bid: bid in self.batches)
        # 寄售结算：条款/成交/退款/结账，挂在印件台账之上，同锁同盘
        self.consignment = ConsignmentDesk(
            self.prints, get_order=lambda oid: self.orders.get(oid))
        if self.state_path.exists():
            self._load()

    # ============================================================ 登记资源

    def register_paper_batch(self, batch_id, paper_type, sheets,
                             earliest_shift):
        """登记一个纸批。返回纸批快照。"""
        with self._lock:
            batch_id = str(batch_id)
            if batch_id in self.batches:
                raise SchedulingError(f"纸批号已存在: {batch_id}")
            active = [b for b in self.batches.values() if not b.scrapped]
            if len(active) >= LIMIT_PAPER_BATCHES:
                raise Rejected(
                    f"可用纸批已达上限 {LIMIT_PAPER_BATCHES}，不能再登记")
            batch = PaperBatch(batch_id, paper_type, sheets, earliest_shift)
            self.batches[batch_id] = batch
            self._persist()
            return batch.to_dict()

    def register_press(self, press_id, shift, cells, allowed_papers,
                       max_width, max_height, max_colors):
        """登记某台印机的一个开放班次。返回班次快照。"""
        with self._lock:
            press_id = str(press_id)
            existing_presses = {ps.press_id for ps in self.shifts}
            if press_id not in existing_presses and \
                    len(existing_presses) >= LIMIT_PRESSES:
                raise Rejected(f"印机数量已达上限 {LIMIT_PRESSES}")
            same_press = [ps for ps in self.shifts if ps.press_id == press_id]
            if len(same_press) >= LIMIT_SHIFTS_PER_PRESS:
                raise Rejected(
                    f"印机 {press_id} 开放班次已达上限 "
                    f"{LIMIT_SHIFTS_PER_PRESS}")
            if any(ps.shift == shift for ps in same_press):
                raise SchedulingError(
                    f"印机 {press_id} 的班次 {shift} 已登记")
            ps = PressShift(press_id, shift, cells, allowed_papers,
                            max_width, max_height, max_colors)
            self.shifts.append(ps)
            self.shifts.sort(key=lambda x: (x.press_id, x.shift))
            self._persist()
            return ps.to_dict()

    # ============================================================ 确认订单

    def submit_order(self, run_id, quantity, paper_types, shift_start,
                     shift_end, cells_needed, order_id=None):
        """确认一张新单。

        只有当现有待领料订单与新单【能同时排下】时才确认（status=active），
        否则登记为已解除（status=released，可查，补货不自动恢复）。
        返回 {"accepted", "order", "reason"}。
        """
        with self._lock:
            run_id = str(run_id)
            if self._load_record is None:
                raise SchedulingError("未配置出图记录来源，无法引用成品")
            record = self._load_record(run_id)  # 不存在/失败都会抛错
            artwork = artwork_spec(record)       # 实际画布尺寸 + 非零色号数

            if order_id is None:
                order_id = f"O-{self.seq_counter + 1:04d}"
            order_id = str(order_id)
            if order_id in self.orders:
                raise SchedulingError(f"订单号已存在: {order_id}")
            if sum(1 for o in self.orders.values() if o.is_active) \
                    >= LIMIT_PENDING_ORDERS:
                raise Rejected(
                    f"待领料订单已达上限 {LIMIT_PENDING_ORDERS}")

            self.seq_counter += 1
            order = Order(order_id, run_id, quantity, paper_types,
                          shift_start, shift_end, cells_needed, artwork,
                          self.seq_counter)

            active = [o for o in self.orders.values() if o.is_active]
            sol = find_schedule(active + [order],
                                list(self.batches.values()), self.shifts,
                                self._locked_allocations())
            if sol is None:
                order.status = Order.RELEASED
                order.released_reason = \
                    "确认时无法与全部现有待领料订单同时排下"
                order.plan = None
                self.orders[order_id] = order
                self._persist()
                return {"accepted": False, "order": order.to_dict(),
                        "reason": order.released_reason}

            order.status = Order.ACTIVE
            self.orders[order_id] = order
            for o in active:
                o.plan = sol[o.order_id]
            order.plan = sol[order_id]
            self._persist()
            return {"accepted": True, "order": order.to_dict(), "reason": None}

    # ============================================================ 报废纸批

    def scrap_paper_batch(self, batch_id):
        """库管报废一个纸批的剩余纸张；报废立即生效并触发保全重排。

        返回 {"batch", "schedule_fits", "released"}：
        若全部待领料订单无法保全，按确认先后逐单优先保留，被解除的单列在
        released 中（可查、补货不自动恢复）。
        """
        with self._lock:
            batch_id = str(batch_id)
            batch = self._get_batch(batch_id)
            batch.scrapped = True
            batch.remaining = 0   # 剩余纸张全部报废；已领用的不受影响
            fits, released = self._replan(
                f"纸批 {batch_id} 报废后无法保全排产")
            self._persist()
            return {"batch": batch.to_dict(), "schedule_fits": fits,
                    "released": [o.to_dict() for o in released]}

    # ============================================================ 领料锁机

    def pickup(self, order_id, batch_id, press_id, shift, start_cell):
        """工人领料并锁定作业格。

        - 同一订单相同请求重送：返回原结果（幂等）；
        - 同一订单换成别的安排：拒绝；
        - 只有纸批/机位/班次/格位实际可用，且领料后其余【已确认】订单仍能
          全部排下时，才扣纸并锁定连续作业格；
        - 锁机结果永久固定，重排/报废不改写、不释放。
        """
        with self._lock:
            order_id = str(order_id)
            request = {"order_id": order_id, "batch_id": str(batch_id),
                       "press_id": str(press_id), "shift": int(shift),
                       "start_cell": int(start_cell)}

            prior = self.idempotency.get(order_id)
            if prior is not None:
                if prior["request"] == request:
                    return dict(prior["result"])
                raise Rejected("该订单已有不同安排的领料记录，"
                               "换成别的安排须拒绝")

            order = self.orders.get(order_id)
            if order is None:
                raise NotFound(f"无此订单: {order_id}")
            if order.status == Order.RELEASED:
                raise Rejected("订单已被解除，不能领料")
            if order.status == Order.FULFILLED:
                raise Rejected("订单已领料完成")  # 理论上被幂等分支覆盖

            batch = self._get_batch(request["batch_id"])
            ps = self._get_shift(request["press_id"], request["shift"])
            start = request["start_cell"]
            if not isinstance(start, int) or isinstance(start, bool):
                raise SchedulingError("起始格必须是整数")
            cells = list(range(start, start + order.cells_needed))
            if cells[0] < 1 or cells[-1] > ps.cells:
                raise Rejected(
                    f"作业格 {cells} 超出班次 {ps.press_id}/{ps.shift} "
                    f"的格位范围 1..{ps.cells}")

            # ---- 实际可用性校验（纸类、班次窗口、最早班次、画布/色号）----
            if batch.scrapped:
                raise Rejected(f"纸批 {batch.batch_id} 已报废")
            if batch.paper_type not in order.paper_types:
                raise Rejected(
                    f"纸类 {batch.paper_type} 不在订单可用纸类内")
            if not ps.accepts_paper(batch.paper_type):
                raise Rejected(
                    f"印机班次不接受纸类 {batch.paper_type}")
            if not order.shift_acceptable(ps.shift):
                raise Rejected(
                    f"班次 {ps.shift} 不在订单可接受范围 "
                    f"{order.shift_start}..{order.shift_end} 内")
            if batch.earliest_shift > ps.shift:
                raise Rejected(
                    f"纸批最早可用班次 {batch.earliest_shift} 晚于 {ps.shift}")
            if not ps.accepts_artwork(order.artwork):
                raise Rejected("成品画布尺寸或非零色号数超出印机上限")
            if batch.remaining < order.quantity:
                raise Rejected(
                    f"纸批剩余 {batch.remaining} 张，不足本单 {order.quantity} 张")

            locked_cells = self._locked_cells(ps.key)
            if any(c in locked_cells for c in cells):
                raise Rejected("作业格已被其他已领料订单锁定")

            alloc = {"batch_id": batch.batch_id,
                     "paper_type": batch.paper_type,
                     "press_id": ps.press_id, "shift": ps.shift,
                     "cells": cells, "quantity": order.quantity}

            # ---- 先验证：按此安排扣纸锁格后，其余已确认订单仍能全部排下。
            # 把本次占用当作固定占用交给求解器：纸张（印数）与作业格都计入，
            # 求解器只会绕开它，因此此刻还不能真正改动 batch.remaining。
            others = [o for o in self.orders.values()
                      if o.is_active and o.order_id != order_id]
            trial_locked = self._locked_allocations() + [alloc]
            sol = find_schedule(others, list(self.batches.values()),
                                self.shifts, trial_locked)
            if sol is None:
                raise Rejected("按此安排领料后，其余已确认订单无法全部排下")

            # ---- 兑现承诺：扣纸、锁格、永久固定 ----
            fulfillment = dict(alloc)
            fulfillment.update({
                "order_id": order_id, "quantity": order.quantity,
                "request": dict(request),
            })
            order.fulfillment = fulfillment
            order.plan = dict(alloc)
            order.status = Order.FULFILLED
            order.released_reason = None
            batch.remaining -= order.quantity  # 真正扣纸（已通过求解器容量校验）
            for o in others:
                o.plan = sol[o.order_id]

            result = {"accepted": True, "order_id": order_id,
                      "fulfillment": fulfillment}
            self.idempotency[order_id] = {"request": request, "result": result}
            self._persist()
            return dict(result)

    # ============================================================ 查询视图

    def get_order(self, order_id):
        with self._lock:
            order = self.orders.get(str(order_id))
            if order is None:
                raise NotFound(f"无此订单: {order_id}")
            return order.to_dict()

    def list_orders(self):
        with self._lock:
            return [o.to_dict() for o in
                    sorted(self.orders.values(), key=lambda o: (o.seq,
                                                                o.order_id))]

    def list_released(self):
        """所有被解除的订单（确认即拒、或报废级联解除），永久可查。"""
        with self._lock:
            return [o.to_dict() for o in
                    sorted(self.orders.values(), key=lambda o: (o.seq,
                                                                o.order_id))
                    if o.status == Order.RELEASED]

    def schedule(self):
        """一份随时可执行的排产视图：每单的纸批/印机/班次/作业格，
        以及纸张与格位的占用情况（可直接核对不超用）。"""
        with self._lock:
            allocations = []  # (order_id, alloc, locked)
            for o in self.orders.values():
                if o.is_fulfilled and o.fulfillment:
                    allocations.append((o.order_id, o.fulfillment, True))
                elif o.is_active and o.plan:
                    allocations.append((o.order_id, o.plan, False))

            reserved_paper = {bid: 0 for bid in self.batches}
            locked_paper = {bid: 0 for bid in self.batches}
            cell_owner = {}  # (press,shift,cell) -> (order_id, locked)
            for oid, a, locked in allocations:
                if locked:
                    locked_paper[a["batch_id"]] += a.get(
                        "quantity", len(a["cells"]))
                else:
                    reserved_paper[a["batch_id"]] += \
                        self.orders[oid].quantity
                for c in a["cells"]:
                    cell_owner[(a["press_id"], a["shift"], c)] = (oid, locked)

            batch_view = []
            for b in self.batches.values():
                d = b.to_dict()
                d["consumed"] = locked_paper.get(b.batch_id, 0)
                d["reserved"] = reserved_paper.get(b.batch_id, 0)
                d["usable_now"] = b.remaining - d["reserved"]
                batch_view.append(d)

            press_view = []
            for press_id in sorted({ps.press_id for ps in self.shifts}):
                shifts = []
                for ps in (x for x in self.shifts if x.press_id == press_id):
                    occupied = []
                    for cell in range(1, ps.cells + 1):
                        owner = cell_owner.get((press_id, ps.shift, cell))
                        if owner:
                            occupied.append({"cell": cell,
                                             "order_id": owner[0],
                                             "locked": owner[1]})
                    shifts.append({
                        "shift": ps.shift, "cells": ps.cells,
                        "allowed_papers": list(ps.allowed_papers),
                        "max_width": ps.max_width,
                        "max_height": ps.max_height,
                        "max_colors": ps.max_colors,
                        "occupied": occupied,
                        "free_cells": ps.cells - len(occupied),
                    })
                press_view.append({"press_id": press_id, "shifts": shifts})

            return {
                "orders": self.list_orders(),
                "paper_batches": batch_view,
                "presses": press_view,
                "limits": {
                    "pending_orders": LIMIT_PENDING_ORDERS,
                    "paper_batches": LIMIT_PAPER_BATCHES,
                    "presses": LIMIT_PRESSES,
                    "shifts_per_press": LIMIT_SHIFTS_PER_PRESS,
                    "cells_per_shift": LIMIT_CELLS_PER_SHIFT,
                },
            }

    # ============================================================ 印件：登记/换箱/交接/退回/召回

    def register_prints(self, order_id, first, last):
        """工人分次登记通过验收的印件（首尾均含的份号区间）。

        只能登记已领纸锁机订单的份号（1..印数），同一份只能登记一次；
        纸批/印机班次以实际领料记录为准；登记后印件在散放区。
        """
        with self._lock:
            result = self.prints.register(order_id, first, last)
            self._persist()
            return result

    def move_prints(self, items, to):
        """把在手印件从散放区或指定箱移入另一箱，或拆回散放区。

        items: [{"order_id", "first", "last"} 或 {"order_id", "copies": [...]}]
        to:    {"box": "箱号"} 或 {"loose": true}
        整笔原子：任何一份不在工坊手上，整笔不生效。换箱不改来源。
        """
        with self._lock:
            result = self.prints.move(items, to)
            self._persist()
            return result

    def handover(self, handover_id, recipient, items):
        """办理一张交接单：所有份号都在指定位置且可交出时整单才成立。

        items 每组须带 "from"（{"box": ...} 或 {"loose": true}）指明交出
        位置；命中仍有效质检通知的印件禁止交出。
        同一交接单号相同内容重送返回首次办理结果；换内容重用单号拒绝。
        """
        with self._lock:
            result = self.prints.handover(handover_id, recipient, items)
            self._persist()
            return result

    def return_prints(self, return_id, handover_id, items, to):
        """办理一张退回单：允许部分退回，每份必须仍在原交接的收件人手上。

        to 是工坊接收位置（箱或散放区）；退回后符合放行条件的印件可再
        交给其他人。同一退回单号相同内容重送返回首次办理结果。
        """
        with self._lock:
            result = self.prints.return_prints(return_id, handover_id,
                                               items, to)
            self._persist()
            return result

    def issue_notice(self, notice_id, scope):
        """质检以新编号发出通知。

        scope: {"batch_id": ...} 该纸批全部印件，
        或 {"order_id": ..., "first": f, "last": l} 该领料订单的份号区间。
        通知覆盖发出后才登记的印件（动态命中）。
        """
        with self._lock:
            result = self.prints.issue_notice(notice_id, scope)
            self._persist()
            return result

    def revoke_notice(self, notice_id):
        """按编号撤销一条通知；只解除它自己的影响。"""
        with self._lock:
            result = self.prints.revoke_notice(notice_id)
            self._persist()
            return result

    # ------------------------------------------------------------ 印件查询

    def list_prints(self, order_id=None):
        """全部已登记印件（可按订单过滤），含来源、位置与是否被扣留。"""
        with self._lock:
            return self.prints.list_prints(order_id=order_id)

    def inventory(self):
        """在手/交出总览：哪些还在自己手上（按箱/散放区），
        哪些要找哪次交接的收件人取回（按交接单与收件人）。"""
        with self._lock:
            return self.prints.inventory()

    def get_handover(self, handover_id):
        with self._lock:
            return self.prints.get_handover(handover_id)

    def list_handovers(self):
        with self._lock:
            return self.prints.list_handovers()

    def get_return(self, return_id):
        with self._lock:
            return self.prints.get_return(return_id)

    def list_returns(self):
        with self._lock:
            return self.prints.list_returns()

    def get_notice(self, notice_id):
        """通知详情；仍有效的通知附当前清单（在手须扣留 + 仍待收回）。"""
        with self._lock:
            return self.prints.get_notice(notice_id)

    def list_notices(self):
        with self._lock:
            return self.prints.list_notices()

    # ============================================================ 寄售：分账条款

    def set_point_terms(self, recipient, commission_bp):
        """为展点设置佣金比例（0..10000 的整数万分比）；修改只影响新成交。"""
        with self._lock:
            result = self.consignment.set_point_terms(recipient, commission_bp)
            self._persist()
            return result

    def set_order_terms(self, order_id, author, royalty_bp):
        """为订单设置作者与稿酬比例（万分比）；修改只影响新成交。"""
        with self._lock:
            result = self.consignment.set_order_terms(order_id, author,
                                                      royalty_bp)
            self._persist()
            return result

    def get_point_terms(self, recipient):
        with self._lock:
            return self.consignment.get_point_terms(recipient)

    def list_point_terms(self):
        with self._lock:
            return self.consignment.list_point_terms()

    def get_order_terms(self, order_id):
        with self._lock:
            return self.consignment.get_order_terms(order_id)

    def list_order_terms(self):
        with self._lock:
            return self.consignment.list_order_terms()

    # ============================================================ 寄售：成交

    def record_sale(self, sale_id, recipient, items, total_received):
        """展点报一笔成交（整单原子、单号幂等）。

        items: [{"order_id", "copy_no", "handover_id", "list_price"}]；
        total_received 为整单实收（正整数分，不得超过标价合计）。
        只有仍由该展点按所填交接单实际保管、未售出且无有效质检通知、
        并已有适用分账条款的印件才能成交。
        """
        with self._lock:
            result = self.consignment.record_sale(sale_id, recipient, items,
                                                  total_received)
            self._persist()
            return result

    def get_sale(self, sale_id):
        """成交单详情：每份的成交金额及展点/作者/工坊三个归属的金额。"""
        with self._lock:
            return self.consignment.get_sale(sale_id)

    def list_sales(self):
        with self._lock:
            return self.consignment.list_sales()

    # ============================================================ 寄售：退款

    def record_refund(self, refund_id, sale_id, items):
        """展点登记买家退货（整单原子、单号幂等）。

        items 为本次实际收回的份号组（{"order_id","first","last"} 或
        {"order_id","copies":[...]}）。每份只能在仍属该次成交时退一次，
        按原先分给该份的实收与原分账金额冲回；退款使该份回到原交接在
        展点的保管状态，命中质检也能收回。
        """
        with self._lock:
            result = self.consignment.record_refund(refund_id, sale_id, items)
            self._persist()
            return result

    def get_refund(self, refund_id):
        with self._lock:
            return self.consignment.get_refund(refund_id)

    def list_refunds(self):
        with self._lock:
            return self.consignment.list_refunds()

    # ============================================================ 寄售：结账

    def close_statement(self, statement_id, period=None):
        """财务以结账单号结束当前账期并开启下一期（从第一期起顺序结账）。

        纳入截至本次结账仍未入账、未退款且无有效质检通知的成交份，以及
        本期发生的跨期退款冲销；结账单按展点、作者和工坊给出带符号的
        金额与组成明细。同一结账单号相同内容重送返回首次办理结果。
        """
        with self._lock:
            result = self.consignment.close_statement(statement_id, period)
            self._persist()
            return result

    def get_statement(self, statement_id):
        with self._lock:
            return self.consignment.get_statement(statement_id)

    def list_statements(self):
        with self._lock:
            return self.consignment.list_statements()

    def get_period(self):
        """当前开放账期与待结概况（待结成交份/受通知暂缓/待冲销）。"""
        with self._lock:
            return self.consignment.get_period()

    # ============================================================ 内部机制

    def _get_batch(self, batch_id):
        b = self.batches.get(str(batch_id))
        if b is None:
            raise NotFound(f"无此纸批: {batch_id}")
        return b

    def _get_shift(self, press_id, shift):
        for ps in self.shifts:
            if ps.press_id == str(press_id) and ps.shift == int(shift):
                return ps
        raise NotFound(f"无此印机班次: {press_id}/{shift}")

    def _locked_allocations(self):
        """全部已领料锁机的固定占用（求解器只能绕开，不能改动）。"""
        return [o.fulfillment for o in self.orders.values()
                if o.is_fulfilled and o.fulfillment]

    def _locked_cells(self, key):
        out = set()
        for a in self._locked_allocations():
            if (a["press_id"], a["shift"]) == key:
                out.update(a["cells"])
        return out

    def _replan(self, release_reason):
        """对全部待领料订单重排。

        返回 (fits, released_orders)：
        - fits=True 时全部待领料订单都有新承诺；
        - fits=False 时按确认先后逐单优先保留，无法保全的订单被解除。
        已领料订单的固定占用始终作为硬约束参与。
        """
        active = sorted((o for o in self.orders.values() if o.is_active),
                        key=lambda o: (o.seq, o.order_id))
        locked = self._locked_allocations()
        batches = list(self.batches.values())
        sol = find_schedule(active, batches, self.shifts, locked)
        if sol is not None:
            for o in active:
                o.plan = sol[o.order_id]
            return True, []

        kept, released = [], []
        for o in active:  # 确认先后逐单尝试保留
            if find_schedule(kept + [o], batches, self.shifts,
                             locked) is not None:
                kept.append(o)
            else:
                o.status = Order.RELEASED
                o.plan = None
                o.released_reason = release_reason
                released.append(o)
        if kept:
            sol = find_schedule(kept, batches, self.shifts, locked)
            for o in kept:
                o.plan = sol[o.order_id]
        return False, released

    # ------------------------------------------------------------ 持久化

    def _to_state(self):
        return {
            "version": STATE_VERSION,
            "seq_counter": self.seq_counter,
            "orders": {k: o.to_dict() for k, o in self.orders.items()},
            "batches": {k: b.to_dict() for k, b in self.batches.items()},
            "shifts": [ps.to_dict() for ps in self.shifts],
            "idempotency": self.idempotency,
            "prints": self.prints.to_state(),
            "consignment": self.consignment.to_state(),
        }

    def _persist(self):
        tmp = self.dir / (STATE_FILE + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(self._to_state(), ensure_ascii=False, indent=1))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_path)

    def _load(self):
        st = json.loads(self.state_path.read_text(encoding="utf-8"))
        if st.get("version") != STATE_VERSION:
            raise SchedulingError(
                f"不支持的排产状态版本: {st.get('version')}")
        self.seq_counter = int(st["seq_counter"])
        self.batches = {k: PaperBatch.from_dict(v)
                        for k, v in st["batches"].items()}
        self.shifts = sorted((PressShift.from_dict(v)
                              for v in st["shifts"]),
                             key=lambda x: (x.press_id, x.shift))
        self.orders = {k: Order.from_dict(v)
                       for k, v in st["orders"].items()}
        self.idempotency = st.get("idempotency", {})
        # 旧版状态文件没有印件段：直接以空台账启动，
        # 其中已有的领料记录可直接作为印件来源
        if "prints" in st:
            self.prints.load_state(st["prints"])
        # 旧版状态文件没有寄售段：直接以空结算台账启动，
        # 已有印件与交接记录可直接接入成交/退款/结账
        if "consignment" in st:
            self.consignment.load_state(st["consignment"])
