"""回溯排产求解器。

判断一组待领料订单能否【同时】排下，并给出一份可执行排产：
- 每单选一个纸批 + 一个印机班次，占用该班次一段连续作业格；
- 纸批剩余张数、班次作业格均不得超用；
- 已领料锁机的占用（locked）视为固定占用，求解器只会绕开，绝不改动。

规模很小（<=12 单、<=8 纸批、3 印机 x 4 班次 x 12 格），但为了让
“排不下”也能被快速证伪（而不是在对称分支里爆炸），实现采用：
- 作业格用 12 位位掩码表示，连续空位用位运算一次求出；
- 入口先做总量边界检查（按纸类的纸张总量、作业格总量），明显不成立立即返回；
- MRV（可行候选最少者优先）+ 每步前向检查；
- 以（剩余订单、各纸批已用量、各班次占用掩码）为记忆键，失败状态不重复探索；
- 所有选择按确定性次序，同样输入得到同样排产。
"""

# 穷尽搜索的节点预算（本地规模下正常输入远不会触及；触及即保守判定排不下，
# 服务因此永远不会确认无法证明排得下的订单）。
NODE_BUDGET = 500_000


class SearchLimitExceeded(RuntimeError):
    """搜索超出节点预算（未能在预算内证明可排）。"""


def _first_free_block(mask, cell_count, need):
    """mask 中 bit(c-1)=1 表示格 c 被占；返回第一段长度 >= need 的连续空闲格。"""
    free = (~mask) & ((1 << cell_count) - 1)
    run = 0
    start_bit = 0
    bit = 1
    for i in range(cell_count):
        if free & bit:
            if run == 0:
                start_bit = i
            run += 1
            if run >= need:
                first = start_bit
                return [(c + 1) for c in range(first, first + need)]
        else:
            run = 0
        bit <<= 1
    return None


def _block_mask(start_cell, need):
    """起始格（1 基）起 need 个连续格的位掩码。"""
    first = start_cell - 1
    return ((1 << need) - 1) << first


def find_schedule(orders, batches, press_shifts, locked_allocations=()):
    """求一份把 orders 全部排下的方案。

    参数:
      orders: 待排订单列表（Order）
      batches/press_shifts: 当前纸批与印机班次
      locked_allocations: 已领料锁机的固定占用，每项
          {"batch_id", "press_id", "shift", "cells": [...]}
    返回:
      {order_id: {"batch_id", "paper_type", "press_id", "shift", "cells": [...]}}
    排不下（或预算内无法证明可排）时返回 None。
    """
    orders = list(orders)
    if not orders:
        return {}

    batch_ids = sorted(b.batch_id for b in batches)
    batch_idx = {bid: i for i, bid in enumerate(batch_ids)}
    batch_by_id = {b.batch_id: b for b in batches}
    batch_objs = [batch_by_id[bid] for bid in batch_ids]
    shift_keys = sorted((ps.press_id, ps.shift) for ps in press_shifts)
    shift_idx = {k: i for i, k in enumerate(shift_keys)}
    shift_by_key = {(ps.press_id, ps.shift): ps for ps in press_shifts}
    shift_objs = [shift_by_key[k] for k in shift_keys]

    # 固定占用先记账
    paper_used = [0] * len(batch_ids)
    occ = [0] * len(shift_keys)
    for alloc in locked_allocations:
        bi = batch_idx.get(alloc["batch_id"])
        si = shift_idx.get((alloc["press_id"], alloc["shift"]))
        if bi is None or si is None:
            return None
        ps = shift_objs[si]
        cells = list(alloc["cells"])
        if any(not (1 <= c <= ps.cells) for c in cells) or \
                len(set(cells)) != len(cells):
            return None
        m = 0
        for c in cells:
            m |= 1 << (c - 1)
        if occ[si] & m:
            return None  # 固定占用彼此重叠
        occ[si] |= m
        # 锁机占用的纸张是该单印数（每份印品一张纸），与作业格数无关
        paper_used[bi] += int(alloc.get("quantity", len(cells)))
    for bi, b in enumerate(batch_objs):
        if paper_used[bi] > b.remaining:
            return None

    # ------------------------------------------------ 入口边界检查
    # 1) 按纸类汇总：只对“单一可用纸类”的订单做精确需求累加（多纸类订单
    #    无法静态归属，跳过），与未报废纸批扣除固定占用后的可用总量比较
    demand_by_type = {}
    for o in orders:
        if len(o.paper_types) == 1:
            t = o.paper_types[0]
            demand_by_type[t] = demand_by_type.get(t, 0) + o.quantity
    supply_by_type = {}
    for bi, b in enumerate(batch_objs):
        if not b.scrapped:
            supply_by_type[b.paper_type] = \
                supply_by_type.get(b.paper_type, 0) + b.remaining - paper_used[bi]
    for t, need in demand_by_type.items():
        if need > supply_by_type.get(t, 0):
            return None

    # 2) 静态候选（纸类/班次窗口/最早班次/成品规格），并顺带做格位总量检查
    # 候选: order_id -> [(batch_idx, shift_idx), ...] 确定性次序
    cands = {}
    total_cell_demand = 0
    total_cell_supply = sum(ps.cells for ps in shift_objs) \
        - sum(bin(m).count("1") for m in occ)
    for o in orders:
        total_cell_demand += o.cells_needed
        opts = []
        for bi, b in enumerate(batch_objs):
            if b.scrapped or b.paper_type not in o.paper_types:
                continue
            for si, ps in enumerate(shift_objs):
                if not ps.accepts_paper(b.paper_type):
                    continue
                if not ps.accepts_artwork(o.artwork):
                    continue
                if not o.shift_acceptable(ps.shift):
                    continue
                if b.earliest_shift > ps.shift:
                    continue
                opts.append((bi, si))
        if not opts:
            return None
        opts.sort()
        cands[o.order_id] = opts
    if total_cell_demand > total_cell_supply:
        return None

    by_id = {o.order_id: o for o in orders}
    remaining = set(by_id)
    assignment = {}
    memo = set()
    nodes = [0]

    def option_feasible(o, bi, si):
        if paper_used[bi] + o.quantity > batch_objs[bi].remaining:
            return False
        return _first_free_block(occ[si], shift_objs[si].cells,
                                 o.cells_needed) is not None

    def state_key(rem):
        return (frozenset(rem), tuple(paper_used), tuple(occ))

    def backtrack():
        nodes[0] += 1
        if nodes[0] > NODE_BUDGET:
            raise SearchLimitExceeded()
        if not remaining:
            return True
        key = state_key(remaining)
        if key in memo:
            return False

        # MRV：当前可行候选最少的订单先排（平局按确认序号、订单号）
        pick = None
        pick_opts = None
        best = None
        for oid in remaining:
            o = by_id[oid]
            opts = [(bi, si) for bi, si in cands[oid]
                    if option_feasible(o, bi, si)]
            if not opts:
                memo.add(key)
                return False
            score = (len(opts), o.seq, oid)
            if best is None or score < best:
                best = score
                pick = oid
                pick_opts = opts

        order = by_id[pick]

        # 同 (纸批, 班次) 去重（cands 已唯一，这里仅防御），并按确定性顺序尝试
        seen_opt = set()
        for bi, si in pick_opts:
            if (bi, si) in seen_opt:
                continue
            seen_opt.add((bi, si))
            block = _first_free_block(occ[si], shift_objs[si].cells,
                                      order.cells_needed)
            m = _block_mask(block[0], order.cells_needed)
            occ[si] |= m
            paper_used[bi] += order.quantity
            remaining.remove(pick)
            assignment[pick] = (bi, si, block)

            # 前向检查：其余订单至少各有一个可行候选，否则立即剪枝
            dead = any(
                not any(option_feasible(by_id[oid], b2, s2)
                        for b2, s2 in cands[oid])
                for oid in remaining)
            if not dead and backtrack():
                return True

            del assignment[pick]
            remaining.add(pick)
            paper_used[bi] -= order.quantity
            occ[si] &= ~m

        memo.add(key)
        return False

    try:
        ok = backtrack()
    except SearchLimitExceeded:
        return None
    if not ok:
        return None

    out = {}
    for oid, (bi, si, block) in assignment.items():
        b = batch_objs[bi]
        ps = shift_objs[si]
        out[oid] = {"batch_id": b.batch_id, "paper_type": b.paper_type,
                    "press_id": ps.press_id, "shift": ps.shift,
                    "cells": block}
    return out
