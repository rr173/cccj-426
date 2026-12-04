"""排产域模型与硬性约束。

硬性规则（来自工坊约定）：
- 每份印品用一张纸，印数 quantity 即本单用纸张数；
- 整单必须用同一个纸批；
- 必须在一台印机的同一个班次占用足量【连续】作业格；
- 纸类须同时被订单（可用纸类）、纸批、印机班次（允许纸类）接受；
- 纸批最早可用班次 <= 排产班次，且班次落在订单可接受 [shift_start, shift_end] 内；
- 成品实际画布宽/高、不同非零色号数须满足印机班次的上限；
- 纸张与格位都不能超用（由 planner 在资源计数上统一保证）。
"""

# 本地工坊规模上限
LIMIT_PENDING_ORDERS = 12   # 最多同时 12 张待领料订单
LIMIT_PAPER_BATCHES = 8     # 最多 8 个可用纸批
LIMIT_PRESSES = 3           # 最多 3 台印机
LIMIT_SHIFTS_PER_PRESS = 4  # 每台印机 4 个开放班次
LIMIT_CELLS_PER_SHIFT = 12  # 每班最多 12 格


class SchedulingError(Exception):
    """排产服务错误（入参不合法、对象不存在等）。"""


class Rejected(SchedulingError):
    """业务拒绝：当前状态下该操作不被允许（如排不下、领料安排不可用）。"""


class NotFound(SchedulingError):
    """引用的对象不存在（HTTP 入口映射为 404）。"""


def _is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def _require_int(value, name):
    if not _is_int(value):
        raise SchedulingError(f"{name} 必须是整数")
    return int(value)


def artwork_spec(record):
    """从一份【成功出图】运行记录取成品的实际规格。

    返回 {"width", "height", "colors"}：
    - width/height 是成品的实际画布尺寸；
    - colors 是画布上不同的非零色号数（0 视为留白，不计色号）。
    引用的记录必须 status=success 且带画布，否则不允许下单。
    """
    if not isinstance(record, dict):
        raise SchedulingError("运行记录必须是对象")
    if record.get("status") != "success" or record.get("canvas") is None:
        raise SchedulingError(
            f'运行 {record.get("run_id")!r} 不是成功出图记录，不能据此下单')
    rows = record["canvas"]
    if not isinstance(rows, list) or not rows or not all(
            isinstance(r, list) and r for r in rows):
        raise SchedulingError("运行记录的画布不合法")
    height = len(rows)
    width = len(rows[0])
    if any(len(r) != width for r in rows):
        raise SchedulingError("画布行宽不一致")
    nonzero = set()
    for r in rows:
        for v in r:
            if not _is_int(v):
                raise SchedulingError("画布色号必须是整数")
            if v != 0:
                nonzero.add(int(v))
    return {"width": width, "height": height, "colors": len(nonzero)}


class PaperBatch:
    """纸批：纸类、总张数、剩余未被领用的张数、最早可用班次。"""

    def __init__(self, batch_id, paper_type, sheets, earliest_shift,
                 scrapped=False):
        self.batch_id = str(batch_id)
        self.paper_type = str(paper_type)
        self.sheets = _require_int(sheets, "纸张数")
        if self.sheets <= 0:
            raise SchedulingError("纸张数必须为正")
        self.remaining = self.sheets
        self.earliest_shift = _require_int(earliest_shift, "最早可用班次")
        self.scrapped = bool(scrapped)

    def to_dict(self):
        return {"batch_id": self.batch_id, "paper_type": self.paper_type,
                "sheets": self.sheets, "remaining": self.remaining,
                "earliest_shift": self.earliest_shift,
                "scrapped": self.scrapped}

    @classmethod
    def from_dict(cls, d):
        b = cls(d["batch_id"], d["paper_type"], d["sheets"],
                d["earliest_shift"], d.get("scrapped", False))
        b.remaining = int(d["remaining"])
        return b


class PressShift:
    """某台印机某个开放班次：连续编号作业格、允许纸类、画布/色号上限。"""

    def __init__(self, press_id, shift, cells, allowed_papers,
                 max_width, max_height, max_colors):
        self.press_id = str(press_id)
        self.shift = _require_int(shift, "班次")
        self.cells = _require_int(cells, "作业格数")
        if not (1 <= self.cells <= LIMIT_CELLS_PER_SHIFT):
            raise SchedulingError(
                f"每班作业格数须在 1..{LIMIT_CELLS_PER_SHIFT} 之间")
        if not isinstance(allowed_papers, list) or not allowed_papers:
            raise SchedulingError("允许纸类必须是非空列表")
        self.allowed_papers = []
        for p in allowed_papers:
            p = str(p)
            if p not in self.allowed_papers:
                self.allowed_papers.append(p)
        self.max_width = _require_int(max_width, "最大画布宽")
        self.max_height = _require_int(max_height, "最大画布高")
        self.max_colors = _require_int(max_colors, "最大非零色号数")
        if min(self.max_width, self.max_height, self.max_colors) <= 0:
            raise SchedulingError("画布/色号上限必须为正")

    @property
    def key(self):
        return self.press_id, self.shift

    def accepts_paper(self, paper_type):
        return paper_type in self.allowed_papers

    def accepts_artwork(self, spec):
        return (spec["width"] <= self.max_width
                and spec["height"] <= self.max_height
                and spec["colors"] <= self.max_colors)

    def to_dict(self):
        return {"press_id": self.press_id, "shift": self.shift,
                "cells": self.cells, "allowed_papers": list(self.allowed_papers),
                "max_width": self.max_width, "max_height": self.max_height,
                "max_colors": self.max_colors}

    @classmethod
    def from_dict(cls, d):
        return cls(d["press_id"], d["shift"], d["cells"], d["allowed_papers"],
                   d["max_width"], d["max_height"], d["max_colors"])


class Order:
    """排产订单：引用一份成功出图记录，附印数/纸类/班次窗口/所需作业格数。

    状态机：
      active    待领料（已确认，尚未领料）；可能被级联解除 -> released
      fulfilled 已领料锁机（承诺已兑现，结果永久固定）
      released  被解除（确认时即排不下，或后续报废导致无法保全）；
                解除可查，补货不会自动恢复
    """

    ACTIVE = "active"
    FULFILLED = "fulfilled"
    RELEASED = "released"

    def __init__(self, order_id, run_id, quantity, paper_types,
                 shift_start, shift_end, cells_needed, artwork, seq,
                 status=ACTIVE, released_reason=None,
                 plan=None, fulfillment=None):
        self.order_id = str(order_id)
        self.run_id = str(run_id)
        self.quantity = _require_int(quantity, "印数")
        if self.quantity <= 0:
            raise SchedulingError("印数必须为正")
        if not isinstance(paper_types, list) or not paper_types:
            raise SchedulingError("可用纸类必须是非空列表")
        self.paper_types = []
        for p in paper_types:
            p = str(p)
            if p not in self.paper_types:
                self.paper_types.append(p)
        self.shift_start = _require_int(shift_start, "起始班次")
        self.shift_end = _require_int(shift_end, "结束班次")
        if self.shift_end < self.shift_start:
            raise SchedulingError("结束班次不得早于起始班次")
        self.cells_needed = _require_int(cells_needed, "所需作业格数")
        if not (1 <= self.cells_needed <= LIMIT_CELLS_PER_SHIFT):
            raise SchedulingError(
                f"所需作业格数须在 1..{LIMIT_CELLS_PER_SHIFT} 之间")
        if not isinstance(artwork, dict):
            raise SchedulingError("成品规格缺失")
        self.artwork = dict(artwork)  # 下单时固定的实际画布尺寸/色号数快照
        self.seq = int(seq)           # 确认先后序号（逐单优先保留的依据）
        self.status = status
        self.released_reason = released_reason
        # 软排产承诺（待领料订单当前可执行的安排；领料后不再变化）
        self.plan = plan
        # 实际领料与锁机结果（永久固定，重排/报废不得改写）
        self.fulfillment = fulfillment

    @property
    def is_active(self):
        return self.status == self.ACTIVE

    @property
    def is_fulfilled(self):
        return self.status == self.FULFILLED

    def shift_acceptable(self, shift):
        return self.shift_start <= shift <= self.shift_end

    def to_dict(self):
        return {"order_id": self.order_id, "run_id": self.run_id,
                "quantity": self.quantity, "paper_types": list(self.paper_types),
                "shift_start": self.shift_start, "shift_end": self.shift_end,
                "cells_needed": self.cells_needed, "artwork": dict(self.artwork),
                "seq": self.seq, "status": self.status,
                "released_reason": self.released_reason,
                "plan": (dict(self.plan) if self.plan else None),
                "fulfillment": (dict(self.fulfillment)
                                if self.fulfillment else None)}

    @classmethod
    def from_dict(cls, d):
        return cls(d["order_id"], d["run_id"], d["quantity"], d["paper_types"],
                   d["shift_start"], d["shift_end"], d["cells_needed"],
                   d["artwork"], d["seq"], d["status"],
                   d.get("released_reason"), d.get("plan"),
                   d.get("fulfillment"))
