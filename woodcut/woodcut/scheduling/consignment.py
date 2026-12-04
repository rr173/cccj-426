"""寄售结算：分账条款、成交、退款与按期结账。

木刻工坊把版画交给展点寄售。本模块在印件台账（prints.py）之上记录钱账：

- **分账条款**：工坊为每个展点设佣金比例、为每张订单设作者与稿酬比例，
  比例均为 0..10000 的整数万分比；修改条款只影响新成交（成交时把比例与
  作者快照进成交单）。
- **成交**：展点报一笔成交（成交单号、展点、每份的订单号/份号/交接单号/
  单份标价、整单实收）。只有仍由该展点按所填交接单实际保管、未售出且没
  有有效质检通知的印件才能成交，且每份都必须已有适用的分账条款。整单实
  收按各份标价占比分摊：先取整到分，剩余的分依小数余数从大到小逐份分配，
  余数相同按订单号字典序、再按份号数值从小到大。每份先以分得的实收乘展
  点佣金比例取整，再以扣除佣金的余额乘作者稿酬比例取整，剩余归工坊。
- **退款**：买家把印件交回原出售展点后，展点以退款单号 + 原成交单号 +
  本次实际收回的份号登记退款。每份只能在它仍属该次成交时退一次，按原先
  分给该份的实收与原分账金额冲回（即使条款已变）；命中质检也能收回。退
  款使该份回到原交接在展点的保管状态，后续能否再售看当时的通知。
- **结账**：财务以结账单号结束当前账期并开启下一期（从第一期起顺序结
  账）。每张结账单纳入截至该次结账仍未入账、未退款且无有效质检通知的成
  交份，以及自上次结账以来发生的跨期退款冲销（已入账的份退款时，按原分
  账金额和原收款方逐项冲减退款发生期的余额，不改旧账单）。受通知暂缓的
  份留到以后再判；其中已退款的份取消待结，结账单无需计入。结账单按展点、
  作者和工坊给出带符号的金额与组成明细，允许本期余额为负。

所有金额是整数分。成交/退款/结账各自按单号幂等：相同内容重送返回首次
办理结果，换内容重用单号拒绝。任一份办不成时整单不生效。

本模块自己不加锁：所有方法由 SchedulingService 在同一把锁内调用，
状态随排产/印件状态一起整体原子落盘。
"""

import copy

from .model import NotFound, Rejected, SchedulingError
from .prints import (OUT, SOLD, _expand_groups, copy_key, location_text)

MAX_BP = 10000   # 比例上限：10000 万分比 = 100%


def _is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def _check_bp(value, name):
    if not _is_int(value) or not (0 <= value <= MAX_BP):
        raise SchedulingError(f"{name}必须是 0..{MAX_BP} 的整数万分比: {value!r}")
    return int(value)


def _ref(order_id, copy_no):
    return {"order_id": order_id, "copy_no": copy_no}


def _parse_sale_items(items):
    """把成交明细展开为 [(order_id, copy_no, handover_id, list_price)]。

    每项形如 {"order_id", "copy_no", "handover_id", "list_price"}；
    结果按 (订单号, 份号) 排序，空列表/重复份号/非法字段直接报错。
    """
    if not isinstance(items, list) or not items:
        raise SchedulingError("items 必须是非空列表")
    out = []
    seen = set()
    for it in items:
        if not isinstance(it, dict):
            raise SchedulingError("成交明细的每一项必须是对象")
        oid = it.get("order_id")
        if not isinstance(oid, str) or not oid.strip():
            raise SchedulingError("每一项必须含订单号 order_id")
        oid = oid.strip()
        n = it.get("copy_no")
        if not _is_int(n) or n < 1:
            raise SchedulingError(f"份号必须是正整数: {n!r}")
        hid = it.get("handover_id")
        if not isinstance(hid, str) or not hid.strip():
            raise SchedulingError("每一项必须含交接单号 handover_id")
        hid = hid.strip()
        price = it.get("list_price")
        if not _is_int(price) or price <= 0:
            raise SchedulingError(f"单份标价必须是正整数分: {price!r}")
        key = (oid, n)
        if key in seen:
            raise SchedulingError(f"份号重复提交: {oid} 第 {n} 份")
        seen.add(key)
        out.append((oid, n, hid, price))
    out.sort(key=lambda p: (p[0], p[1]))
    return out


class ConsignmentDesk:
    """寄售结算台账：条款、成交单、退款单、结账单与当前账期。

    prints: PrintDesk（印件位置与质检命中判定）；get_order: order_id ->
    Order|None。状态全部是 JSON 可序列化的 dict，随排产状态整体落盘。
    """

    def __init__(self, prints, get_order):
        self._prints = prints
        self._get_order = get_order
        self.point_terms = {}   # 展点 -> {"recipient","commission_bp","seq"}
        self.order_terms = {}   # 订单号 -> {"order_id","author","royalty_bp","seq"}
        self.sales = {}         # 成交单号 -> 成交单（含幂等快照）
        self.refunds = {}       # 退款单号 -> 退款单（含幂等快照）
        self.statements = {}    # 结账单号 -> 结账单（含幂等快照）
        self.period = 1         # 当前开放账期（从第一期起顺序结账）
        self.seq = 0

    # ============================================================ 分账条款

    def set_point_terms(self, recipient, commission_bp):
        """为展点设置佣金比例（万分比）；修改只影响新成交。"""
        if not isinstance(recipient, str) or not recipient.strip():
            raise SchedulingError("展点不能为空")
        recipient = recipient.strip()
        commission_bp = _check_bp(commission_bp, "展点佣金比例")
        self.seq += 1
        terms = {"recipient": recipient, "commission_bp": commission_bp,
                 "seq": self.seq}
        self.point_terms[recipient] = terms
        return dict(terms)

    def set_order_terms(self, order_id, author, royalty_bp):
        """为订单设置作者与稿酬比例（万分比）；修改只影响新成交。"""
        oid = str(order_id).strip()
        if not oid:
            raise SchedulingError("订单号不能为空")
        if self._get_order(oid) is None:
            raise NotFound(f"无此订单: {oid}")
        if not isinstance(author, str) or not author.strip():
            raise SchedulingError("作者不能为空")
        author = author.strip()
        royalty_bp = _check_bp(royalty_bp, "作者稿酬比例")
        self.seq += 1
        terms = {"order_id": oid, "author": author,
                 "royalty_bp": royalty_bp, "seq": self.seq}
        self.order_terms[oid] = terms
        return dict(terms)

    def get_point_terms(self, recipient):
        terms = self.point_terms.get(str(recipient).strip())
        if terms is None:
            raise NotFound(f"展点尚未设置佣金条款: {recipient}")
        return dict(terms)

    def list_point_terms(self):
        return [dict(t) for t in sorted(self.point_terms.values(),
                                        key=lambda t: (t["seq"], t["recipient"]))]

    def get_order_terms(self, order_id):
        terms = self.order_terms.get(str(order_id).strip())
        if terms is None:
            raise NotFound(f"订单尚未设置作者稿酬条款: {order_id}")
        return dict(terms)

    def list_order_terms(self):
        return [dict(t) for t in sorted(self.order_terms.values(),
                                        key=lambda t: (t["seq"], t["order_id"]))]

    # ============================================================ 成交

    def record_sale(self, sale_id, recipient, items, total_received):
        """办理一张成交单：整单原子成立，单号幂等。

        只有仍由该展点按所填交接单实际保管、未售出且没有有效质检通知、
        且已有适用分账条款的印件才能成交；任一份不满足整单不生效。
        """
        sid = str(sale_id).strip()
        if not sid:
            raise SchedulingError("成交单号不能为空")
        if not isinstance(recipient, str) or not recipient.strip():
            raise SchedulingError("展点不能为空")
        recipient = recipient.strip()
        if not _is_int(total_received) or total_received <= 0:
            raise SchedulingError("整单实收必须是正整数分")
        parsed = _parse_sale_items(items)
        total_list = sum(price for _, _, _, price in parsed)
        if total_received > total_list:
            raise SchedulingError(
                f"整单实收 {total_received} 分超过标价合计 {total_list} 分")
        canonical = {
            "recipient": recipient,
            "total_received": total_received,
            "items": [{"order_id": oid, "copy_no": n, "handover_id": hid,
                       "list_price": price}
                      for oid, n, hid, price in parsed],
        }
        prior = self.sales.get(sid)
        if prior is not None:
            if prior["request"] == canonical:
                return copy.deepcopy(prior["result"])  # 重送：返回首次办理结果
            raise Rejected(f"成交单号 {sid} 已用于不同内容的成交单，"
                           f"换内容重用单号须拒绝")

        point = self.point_terms.get(recipient)
        if point is None:
            raise Rejected(f"展点 {recipient} 尚未设置佣金条款，不能成交")
        commission_bp = point["commission_bp"]

        # ---- 逐份校验：登记、条款、保管状态、质检通知（全通过才改状态）----
        checked = []
        for oid, n, hid, price in parsed:
            rec = self._prints.copies.get(copy_key(oid, n))
            if rec is None:
                raise Rejected(f"印件未登记: {oid} 第 {n} 份，整单不生效")
            terms = self.order_terms.get(oid)
            if terms is None:
                raise Rejected(
                    f"订单 {oid} 尚未设置作者与稿酬条款，整单不生效")
            if rec["location"] != {"kind": OUT, "handover_id": hid}:
                raise Rejected(
                    f"印件 {oid} 第 {n} 份并非仍由展点按交接单 {hid} 保管"
                    f"（当前在{location_text(rec['location'])}），整单不生效")
            hd = self._prints.handovers.get(hid)
            if hd is None or hd["recipient"] != recipient:
                raise Rejected(
                    f"交接单 {hid} 的收件人不是展点 {recipient}，整单不生效")
            if self._prints.blocked(rec):
                raise Rejected(
                    f"印件 {oid} 第 {n} 份命中仍有效的质检通知，"
                    f"不能成交，整单不生效")
            checked.append((oid, n, hid, price, terms))

        # ---- 按标价占比分摊实收：先取整，剩余的分按小数余数从大到小、
        #      余数相同按订单号字典序、再按份号数值逐份分配 ----
        raw = [total_received * price for _, _, _, price, _ in checked]
        allocated = [v // total_list for v in raw]
        leftover = total_received - sum(allocated)
        order = sorted(range(len(checked)),
                       key=lambda i: (-(raw[i] % total_list),
                                      checked[i][0], checked[i][1]))
        for i in order[:leftover]:
            allocated[i] += 1

        # ---- 逐份三段分账（成交时快照条款与作者）----
        self.seq += 1
        sale_items = []
        for (oid, n, hid, price, terms), amount in zip(checked, allocated):
            commission = amount * commission_bp // MAX_BP
            royalty = (amount - commission) * terms["royalty_bp"] // MAX_BP
            sale_items.append({
                "order_id": oid, "copy_no": n, "handover_id": hid,
                "list_price": price, "allocated": amount,
                "author": terms["author"],
                "commission_bp": commission_bp,
                "royalty_bp": terms["royalty_bp"],
                "commission": commission, "royalty": royalty,
                "workshop": amount - commission - royalty,
                "status": "sold", "refund_id": None, "statement_id": None,
            })
        for oid, n, hid, _, _ in checked:
            rec = self._prints.copies[copy_key(oid, n)]
            rec["location"] = {"kind": SOLD, "handover_id": hid,
                               "sale_id": sid}
        totals = self._sum(sale_items)
        result = {"accepted": True, "sale_id": sid, "recipient": recipient,
                  "period": self.period, "count": len(sale_items),
                  "total_received": total_received, "total_list": total_list,
                  "totals": totals, "items": copy.deepcopy(sale_items)}
        self.sales[sid] = {
            "sale_id": sid, "recipient": recipient, "period": self.period,
            "total_received": total_received, "total_list": total_list,
            "items": sale_items, "totals": totals, "seq": self.seq,
            "request": canonical, "result": result,
        }
        return copy.deepcopy(result)

    # ============================================================ 退款

    def record_refund(self, refund_id, sale_id, items):
        """办理一张退款单：每份只能在仍属该次成交时退一次，整单原子。

        按原先分给该份的实收与原分账金额冲回（不受当前条款与质检通知
        影响）；退款使该份回到原交接在展点的保管状态。
        """
        rid = str(refund_id).strip()
        if not rid:
            raise SchedulingError("退款单号不能为空")
        sid = str(sale_id).strip()
        pairs = sorted(_expand_groups(items), key=lambda p: (p[0], p[1]))
        canonical = {"sale_id": sid,
                     "items": [_ref(oid, n) for oid, n, _ in pairs]}
        prior = self.refunds.get(rid)
        if prior is not None:
            if prior["request"] == canonical:
                return copy.deepcopy(prior["result"])
            raise Rejected(f"退款单号 {rid} 已用于不同内容的退款单，"
                           f"换内容重用单号须拒绝")
        sale = self.sales.get(sid)
        if sale is None:
            raise NotFound(f"无此成交单: {sid}")
        by_key = {(it["order_id"], it["copy_no"]): it
                  for it in sale["items"]}
        picked = []
        for oid, n, _ in pairs:
            it = by_key.get((oid, n))
            if it is None:
                raise Rejected(
                    f"印件 {oid} 第 {n} 份不属于成交单 {sid}，整单不生效")
            if it["status"] != "sold":
                raise Rejected(
                    f"印件 {oid} 第 {n} 份已随退款单 {it['refund_id']} 退过，"
                    f"每份只能在仍属该次成交时退一次，整单不生效")
            picked.append(it)

        self.seq += 1
        refund_items = []
        for it in picked:
            it["status"] = "refunded"
            it["refund_id"] = rid
            rec = self._prints.copies[copy_key(it["order_id"], it["copy_no"])]
            rec["location"] = {"kind": OUT, "handover_id": it["handover_id"]}
            refund_items.append({
                "order_id": it["order_id"], "copy_no": it["copy_no"],
                "handover_id": it["handover_id"], "author": it["author"],
                "allocated": it["allocated"], "commission": it["commission"],
                "royalty": it["royalty"], "workshop": it["workshop"],
                "settled_statement_id": it["statement_id"],
            })
        total = sum(i["allocated"] for i in refund_items)
        result = {"accepted": True, "refund_id": rid, "sale_id": sid,
                  "recipient": sale["recipient"], "period": self.period,
                  "count": len(refund_items), "total": total,
                  "items": copy.deepcopy(refund_items)}
        self.refunds[rid] = {
            "refund_id": rid, "sale_id": sid,
            "recipient": sale["recipient"], "period": self.period,
            "items": refund_items, "total": total, "seq": self.seq,
            "request": canonical, "result": result,
        }
        return copy.deepcopy(result)

    # ============================================================ 结账

    def close_statement(self, statement_id, period=None):
        """以结账单号结束当前账期并开启下一期（从第一期起顺序结账）。

        纳入：截至本次结账仍未入账、未退款且无有效质检通知的成交份，
        以及本期发生的跨期退款冲销（已入账的份按原分账金额与原收款方
        逐项冲减本期余额，不改旧账单）。受通知暂缓的份留到以后再判。
        """
        stid = str(statement_id).strip()
        if not stid:
            raise SchedulingError("结账单号不能为空")
        if period is not None and not _is_int(period):
            raise SchedulingError("账期必须是整数")
        canonical = {"period": period}
        prior = self.statements.get(stid)
        if prior is not None:
            if prior["request"] == canonical:
                return copy.deepcopy(prior["result"])
            raise Rejected(f"结账单号 {stid} 已用于不同内容的结账单，"
                           f"换内容重用单号须拒绝")
        if period is not None and period != self.period:
            raise Rejected(
                f"当前开放账期是第 {self.period} 期，不能结第 {period} 期")

        entries = []
        # ---- 未入账、未退款、无有效质检通知的成交份（受通知的暂缓）----
        for sale in sorted(self.sales.values(),
                           key=lambda s: (s["seq"], s["sale_id"])):
            for it in sale["items"]:
                if it["status"] != "sold" or it["statement_id"] is not None:
                    continue
                rec = self._prints.copies.get(
                    copy_key(it["order_id"], it["copy_no"]))
                if rec is not None and self._prints.blocked(rec):
                    continue  # 受通知暂缓，留到以后的账期再判
                it["statement_id"] = stid
                entries.append({
                    "kind": "sale", "sale_id": sale["sale_id"],
                    "order_id": it["order_id"], "copy_no": it["copy_no"],
                    "handover_id": it["handover_id"],
                    "recipient": sale["recipient"], "author": it["author"],
                    "gross": it["allocated"], "commission": it["commission"],
                    "royalty": it["royalty"], "workshop": it["workshop"],
                })
        # ---- 本期发生的跨期退款冲销（未入账就退的份取消待结，不计入）----
        for refund in sorted(self.refunds.values(),
                             key=lambda r: (r["seq"], r["refund_id"])):
            if refund["period"] != self.period:
                continue
            for ri in refund["items"]:
                if ri["settled_statement_id"] is None:
                    continue
                entries.append({
                    "kind": "reversal", "refund_id": refund["refund_id"],
                    "sale_id": refund["sale_id"],
                    "order_id": ri["order_id"], "copy_no": ri["copy_no"],
                    "handover_id": ri["handover_id"],
                    "recipient": refund["recipient"], "author": ri["author"],
                    "original_statement_id": ri["settled_statement_id"],
                    "gross": -ri["allocated"],
                    "commission": -ri["commission"],
                    "royalty": -ri["royalty"],
                    "workshop": -ri["workshop"],
                })

        totals = {"gross": sum(e["gross"] for e in entries),
                  "commission": sum(e["commission"] for e in entries),
                  "royalty": sum(e["royalty"] for e in entries),
                  "workshop": sum(e["workshop"] for e in entries)}
        recipients, authors = {}, {}
        for e in entries:
            r = recipients.setdefault(e["recipient"],
                                      {"gross": 0, "commission": 0})
            r["gross"] += e["gross"]
            r["commission"] += e["commission"]
            a = authors.setdefault(e["author"], {"gross": 0, "royalty": 0})
            a["gross"] += e["gross"]
            a["royalty"] += e["royalty"]
        parties = {"recipients": recipients, "authors": authors,
                   "workshop": {"gross": totals["gross"],
                                "share": totals["workshop"]}}
        self.seq += 1
        result = {
            "statement_id": stid, "period": self.period,
            "sales_count": sum(1 for e in entries if e["kind"] == "sale"),
            "reversals_count": sum(1 for e in entries
                                   if e["kind"] == "reversal"),
            "entries": copy.deepcopy(entries), "totals": dict(totals),
            "parties": copy.deepcopy(parties), "seq": self.seq,
        }
        self.statements[stid] = {
            "statement_id": stid, "period": self.period,
            "entries": entries, "totals": totals, "parties": parties,
            "seq": self.seq, "request": canonical, "result": result,
        }
        self.period += 1
        return copy.deepcopy(result)

    # ============================================================ 查询

    def get_sale(self, sale_id):
        sale = self.sales.get(str(sale_id).strip())
        if sale is None:
            raise NotFound(f"无此成交单: {sale_id}")
        return self._sale_view(sale)

    def list_sales(self):
        return [self._sale_view(s) for s in
                sorted(self.sales.values(),
                       key=lambda s: (s["seq"], s["sale_id"]))]

    def get_refund(self, refund_id):
        refund = self.refunds.get(str(refund_id).strip())
        if refund is None:
            raise NotFound(f"无此退款单: {refund_id}")
        return self._refund_view(refund)

    def list_refunds(self):
        return [self._refund_view(r) for r in
                sorted(self.refunds.values(),
                       key=lambda r: (r["seq"], r["refund_id"]))]

    def get_statement(self, statement_id):
        st = self.statements.get(str(statement_id).strip())
        if st is None:
            raise NotFound(f"无此结账单: {statement_id}")
        return self._statement_view(st)

    def list_statements(self):
        return [self._statement_view(s) for s in
                sorted(self.statements.values(),
                       key=lambda s: (s["period"], s["statement_id"]))]

    def get_period(self):
        """当前开放账期与待结概况（财务对账用）。"""
        pending = held = 0
        for sale in self.sales.values():
            for it in sale["items"]:
                if it["status"] == "sold" and it["statement_id"] is None:
                    pending += 1
                    rec = self._prints.copies.get(
                        copy_key(it["order_id"], it["copy_no"]))
                    if rec is not None and self._prints.blocked(rec):
                        held += 1
        reversals = sum(
            1 for r in self.refunds.values() if r["period"] == self.period
            for i in r["items"] if i["settled_statement_id"] is not None)
        return {"period": self.period,
                "closed_statements": len(self.statements),
                "pending_sales": pending,
                "pending_held_by_notice": held,
                "pending_reversals": reversals}

    # ------------------------------------------------------------ 视图组装

    @staticmethod
    def _sum(items):
        return {"allocated": sum(i["allocated"] for i in items),
                "commission": sum(i["commission"] for i in items),
                "royalty": sum(i["royalty"] for i in items),
                "workshop": sum(i["workshop"] for i in items)}

    def _sale_view(self, sale):
        return {"sale_id": sale["sale_id"], "recipient": sale["recipient"],
                "period": sale["period"],
                "total_received": sale["total_received"],
                "total_list": sale["total_list"], "count": len(sale["items"]),
                "totals": dict(sale["totals"]),
                "items": copy.deepcopy(sale["items"]), "seq": sale["seq"]}

    def _refund_view(self, refund):
        return {"refund_id": refund["refund_id"],
                "sale_id": refund["sale_id"],
                "recipient": refund["recipient"],
                "period": refund["period"], "total": refund["total"],
                "count": len(refund["items"]),
                "items": copy.deepcopy(refund["items"]), "seq": refund["seq"]}

    def _statement_view(self, st):
        return {"statement_id": st["statement_id"], "period": st["period"],
                "sales_count": sum(1 for e in st["entries"]
                                   if e["kind"] == "sale"),
                "reversals_count": sum(1 for e in st["entries"]
                                       if e["kind"] == "reversal"),
                "entries": copy.deepcopy(st["entries"]),
                "totals": dict(st["totals"]),
                "parties": copy.deepcopy(st["parties"]),
                "seq": st["seq"]}

    # ------------------------------------------------------------ 持久化

    def to_state(self):
        return {"seq": self.seq, "period": self.period,
                "point_terms": self.point_terms,
                "order_terms": self.order_terms,
                "sales": self.sales, "refunds": self.refunds,
                "statements": self.statements}

    def load_state(self, st):
        self.seq = int(st.get("seq", 0))
        self.period = int(st.get("period", 1))
        self.point_terms = dict(st.get("point_terms", {}))
        self.order_terms = dict(st.get("order_terms", {}))
        self.sales = dict(st.get("sales", {}))
        self.refunds = dict(st.get("refunds", {}))
        self.statements = dict(st.get("statements", {}))
