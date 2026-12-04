"""工坊排产后端。

- model:       域模型（纸批、印机班次、订单、成品规格）与硬性约束判定
- planner:     回溯排产求解（整单一纸批、一机一班次连续作业格、纸张/格位不超用）
- prints:      印件台账（登记、换箱、交接、退回、质检召回通知）
- consignment: 寄售结算（分账条款、成交、退款、按期结账）
- service:     可调用的排产服务入口（确认、报废、领料、排产视图、印件流转、
               寄售结算，落盘、跨重启保留）
- api:         标准库 HTTP 入口（无需连接印机）
"""

from .model import (LIMIT_CELLS_PER_SHIFT, LIMIT_PAPER_BATCHES,
                    LIMIT_PENDING_ORDERS, LIMIT_PRESSES, LIMIT_SHIFTS_PER_PRESS,
                    NotFound, Order, PaperBatch, PressShift, Rejected,
                    SchedulingError, artwork_spec)
from .planner import find_schedule
from .service import SchedulingService

__all__ = [
    "Order", "PaperBatch", "PressShift", "Rejected", "NotFound",
    "SchedulingError", "artwork_spec", "find_schedule", "SchedulingService",
    "LIMIT_PENDING_ORDERS", "LIMIT_PAPER_BATCHES", "LIMIT_PRESSES",
    "LIMIT_SHIFTS_PER_PRESS", "LIMIT_CELLS_PER_SHIFT",
]
