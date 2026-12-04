"""印件登记、换箱、交接、退回与质检召回。

在排产服务之上管理“已验收印件”的流转。一份印件用 (订单号, 份号) 标识，
纸批/印机班次以其订单的【实际领料记录】为准。每份在手印件恰有一个位置：
散放区或某个箱；交出后位置记为所属交接单；经寄售成交后位置记为
“已售”（含原交接单号与成交单号，由 consignment.py 维护），买家退货后
回到原交接的展点保管状态。

关键语义：
- 登记：工人分次按首尾均含的份号区间登记，同一份只能登记一次；
- 换箱：在手印件可在散放区与箱之间移动，换箱不改来源；
- 交接：整张交接单原子成立——所有份号都在指定位置且未命中有效质检通知；
- 退回：允许部分退回，每份必须仍在原交接的收件人手上；
- 单据幂等：同一单号相同内容重送返回首次办理结果，换内容重用单号拒绝；
- 质检通知：以新编号发出、可按编号撤销；按纸批或订单份号区间动态命中
  （含通知发出后才登记的印件），命中即禁止交出；退回与换箱照常办理；
  撤销一条通知只解除它自己的影响。

本模块自己不加锁：所有方法由 SchedulingService 在同一把锁内调用，
状态随排产状态一起整体原子落盘。
"""

import copy

from .model import NotFound, Rejected, SchedulingError

LOOSE = "loose"      # 散放区
BOX = "box"          # 指定箱
OUT = "handover"     # 已交出（位置记所属交接单号）
SOLD = "sold"        # 已售出（位置记原交接单号与成交单号，由寄售结算维护）


def _is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def copy_key(order_id, copy_no):
    return f"{order_id}:{copy_no}"


def parse_location(value, name="位置"):
    """解析 {"loose": true} 或 {"box": "箱号"} 为规范位置 dict。"""
    if not isinstance(value, dict):
        raise SchedulingError(
            f"{name}必须是对象：{{'loose': true}} 或 {{'box': '箱号'}}")
    if value.get("loose") is True and "box" not in value:
        return {"kind": LOOSE}
    if "box" in value and value.get("loose") is not True:
        box = value["box"]
        if isinstance(box, str) and box.strip():
            return {"kind": BOX, "box": box.strip()}
    raise SchedulingError(f"{name}必须是 {{'loose': true}} 或 {{'box': '箱号'}}")


def location_text(loc):
    if loc["kind"] == LOOSE:
        return "散放区"
    if loc["kind"] == BOX:
        return f"箱 {loc['box']}"
    if loc["kind"] == SOLD:
        return (f"已售出（交接单 {loc.get('handover_id')} / "
                f"成交单 {loc.get('sale_id')}）")
    return f"交接单 {loc.get('handover_id')}"


def _ref(order_id, copy_no):
    return {"order_id": order_id, "copy_no": copy_no}


def _expand_groups(items, need_from=False):
    """把提交的份号组展开为 [(order_id, copy_no, from_loc|None)]。

    每组形如 {"order_id": ..., "first": f, "last": l}（首尾均含）
    或 {"order_id": ..., "copies": [n, ...]}；交接时还需 "from" 位置。
    空列表、重复份号、非法份号都直接报错（入参非法）。
    """
    if not isinstance(items, list) or not items:
        raise SchedulingError("items 必须是非空列表")
    out = []
    seen = set()
    for group in items:
        if not isinstance(group, dict):
            raise SchedulingError("items 的每一项必须是对象")
        oid = group.get("order_id")
        if not isinstance(oid, str) or not oid.strip():
            raise SchedulingError("每一项必须含订单号 order_id")
        oid = oid.strip()
        from_loc = None
        if need_from:
            if "from" not in group:
                raise SchedulingError("交接每一项须指明交出位置 from")
            from_loc = parse_location(group["from"], "交出位置")
        if "copies" in group:
            raw = group["copies"]
            if not isinstance(raw, list) or not raw:
                raise SchedulingError("copies 必须是非空份号列表")
            nums = raw
        else:
            first, last = group.get("first"), group.get("last")
            if not _is_int(first) or not _is_int(last):
                raise SchedulingError(
                    "每一项须给 first/last 整数份号区间或 copies 份号列表")
            if first > last:
                raise SchedulingError("份号区间首尾倒置")
            nums = list(range(first, last + 1))
        for n in nums:
            if not _is_int(n) or n < 1:
                raise SchedulingError(f"份号必须是正整数: {n!r}")
            key = (oid, n)
            if key in seen:
                raise SchedulingError(f"份号重复提交: {oid} 第 {n} 份")
            seen.add(key)
            out.append((oid, n, from_loc))
    return out


def _scope_matches(scope, rec):
    if scope["kind"] == "batch":
        return rec["batch_id"] == scope["batch_id"]
    return (rec["order_id"] == scope["order_id"]
            and scope["first"] <= rec["copy_no"] <= scope["last"])


class PrintDesk:
    """印件台账：登记、位置、交接单、退回单、质检通知。

    get_order: order_id -> Order|None；has_batch: batch_id -> bool。
    状态全部是 JSON 可序列化的 dict，随排产状态整体落盘。
    """

    def __init__(self, get_order, has_batch):
        self._get_order = get_order
        self._has_batch = has_batch
        self.copies = {}      # "订单号:份号" -> 印件记录
        self.handovers = {}   # 交接单号 -> {"request","result", 单据字段...}
        self.returns = {}     # 退回单号 -> {"request","result", 单据字段...}
        self.notices = {}     # 通知编号 -> {"notice_id","scope","active","seq"}
        self.seq = 0

    # ============================================================ 登记

    def register(self, order_id, first, last):
        """分次登记通过验收的印件；登记后进入散放区。"""
        if not _is_int(first) or not _is_int(last):
            raise SchedulingError("份号区间 first/last 必须是整数")
        order_id = str(order_id)
        if first < 1 or first > last:
            raise SchedulingError("份号区间须满足 1 <= first <= last")
        order = self._get_order(order_id)
        if order is None:
            raise NotFound(f"无此订单: {order_id}")
        if not order.is_fulfilled or not order.fulfillment:
            raise Rejected(f"订单 {order_id} 尚未领纸锁机，不能登记印件")
        if last > order.quantity:
            raise SchedulingError(
                f"份号超出订单印数：{order_id} 印数为 {order.quantity}，"
                f"份号须在 1..{order.quantity} 内")
        dup = [n for n in range(first, last + 1)
               if copy_key(order_id, n) in self.copies]
        if dup:
            raise Rejected(
                f"同一份只能登记一次，以下份号已登记: {order_id} 第 {dup} 份")
        ful = order.fulfillment  # 纸批/印机班次以实际领料记录为准
        source = {"batch_id": ful["batch_id"],
                  "paper_type": ful.get("paper_type"),
                  "press_id": ful["press_id"], "shift": ful["shift"]}
        self.seq += 1
        made = []
        for n in range(first, last + 1):
            rec = {"order_id": order_id, "copy_no": n, **source,
                   "location": {"kind": LOOSE}, "seq": self.seq}
            self.copies[copy_key(order_id, n)] = rec
            made.append(rec)
        return {"order_id": order_id, "first": first, "last": last,
                "count": len(made), "source": dict(source),
                "copies": [self._copy_view(r) for r in made]}

    # ============================================================ 换箱

    def move(self, items, to):
        """把在手印件移入另一箱或拆回散放区；换箱不改来源。整笔原子。"""
        to_loc = parse_location(to, "接收位置")
        pairs = _expand_groups(items)
        recs = []
        for oid, n, _ in pairs:
            rec = self.copies.get(copy_key(oid, n))
            if rec is None:
                raise Rejected(f"印件未登记: {oid} 第 {n} 份，整笔不生效")
            if rec["location"]["kind"] in (OUT, SOLD):
                raise Rejected(
                    f"印件 {oid} 第 {n} 份"
                    f"{'已售出' if rec['location']['kind'] == SOLD else '已随交接单 ' + rec['location']['handover_id'] + ' 交出'}，"
                    f"不在工坊手上，不能换箱（须先退回），整笔不生效")
            recs.append(rec)
        moved = []
        for rec in recs:
            old = dict(rec["location"])
            rec["location"] = dict(to_loc)
            moved.append({"order_id": rec["order_id"],
                          "copy_no": rec["copy_no"],
                          "from": old, "to": dict(to_loc)})
        return {"to": dict(to_loc), "to_text": location_text(to_loc),
                "count": len(moved), "moved": moved}

    # ============================================================ 交接

    def handover(self, handover_id, recipient, items):
        """办理交接单：所有份号都在指定位置且可交出时，整单才成立。"""
        hid = str(handover_id).strip()
        if not hid:
            raise SchedulingError("交接单号不能为空")
        if not isinstance(recipient, str) or not recipient.strip():
            raise SchedulingError("收件人不能为空")
        recipient = recipient.strip()
        pairs = _expand_groups(items, need_from=True)
        canonical = {
            "recipient": recipient,
            "items": [{"order_id": oid, "copy_no": n, "from": fl}
                      for oid, n, fl in
                      sorted(pairs, key=lambda p: (p[0], p[1]))],
        }
        prior = self.handovers.get(hid)
        if prior is not None:
            if prior["request"] == canonical:
                return copy.deepcopy(prior["result"])  # 重送：返回首次办理结果
            raise Rejected(f"交接单号 {hid} 已用于不同内容的交接单，"
                           f"换内容重用单号须拒绝")
        recs = []
        for oid, n, from_loc in pairs:
            rec = self.copies.get(copy_key(oid, n))
            if rec is None:
                raise Rejected(f"印件未登记: {oid} 第 {n} 份，整单不成立")
            if rec["location"] != from_loc:
                raise Rejected(
                    f"印件 {oid} 第 {n} 份不在指定位置：当前在"
                    f"{location_text(rec['location'])}，交接单要求从"
                    f"{location_text(from_loc)}交出，整单不成立")
            if self.blocked(rec):
                raise Rejected(
                    f"印件 {oid} 第 {n} 份命中仍有效的质检通知，"
                    f"禁止交出，整单不成立")
            recs.append(rec)
        self.seq += 1
        for rec in recs:
            rec["location"] = {"kind": OUT, "handover_id": hid}
        result = {"accepted": True, "handover_id": hid, "recipient": recipient,
                  "count": len(canonical["items"]),
                  "copies": [_ref(it["order_id"], it["copy_no"])
                             for it in canonical["items"]],
                  "items": copy.deepcopy(canonical["items"])}
        self.handovers[hid] = {
            "handover_id": hid, "recipient": recipient,
            "items": canonical["items"], "seq": self.seq,
            "request": canonical, "result": result,
        }
        return copy.deepcopy(result)

    # ============================================================ 退回

    def return_prints(self, return_id, handover_id, items, to):
        """办理退回单：允许部分退回，每份必须仍在原交接的收件人手上。"""
        rid = str(return_id).strip()
        if not rid:
            raise SchedulingError("退回单号不能为空")
        hid = str(handover_id).strip()
        to_loc = parse_location(to, "接收位置")
        pairs = _expand_groups(items)
        canonical = {
            "handover_id": hid,
            "to": to_loc,
            "items": [_ref(oid, n)
                      for oid, n, _ in sorted(pairs,
                                              key=lambda p: (p[0], p[1]))],
        }
        prior = self.returns.get(rid)
        if prior is not None:
            if prior["request"] == canonical:
                return copy.deepcopy(prior["result"])
            raise Rejected(f"退回单号 {rid} 已用于不同内容的退回单，"
                           f"换内容重用单号须拒绝")
        hd = self.handovers.get(hid)
        if hd is None:
            raise NotFound(f"无此交接单: {hid}")
        recs = []
        for oid, n, _ in pairs:
            rec = self.copies.get(copy_key(oid, n))
            if rec is None:
                raise Rejected(f"印件未登记: {oid} 第 {n} 份，整单不成立")
            if rec["location"] != {"kind": OUT, "handover_id": hid}:
                raise Rejected(
                    f"印件 {oid} 第 {n} 份不在交接单 {hid} 的收件人手上"
                    f"（当前在{location_text(rec['location'])}），"
                    f"不能由此单退回，整单不成立")
            recs.append(rec)
        self.seq += 1
        for rec in recs:
            rec["location"] = dict(to_loc)
        result = {"accepted": True, "return_id": rid, "handover_id": hid,
                  "recipient": hd["recipient"],
                  "count": len(canonical["items"]),
                  "copies": copy.deepcopy(canonical["items"]),
                  "to": dict(to_loc), "to_text": location_text(to_loc),
                  "outstanding": self._outstanding(hid)}
        self.returns[rid] = {
            "return_id": rid, "handover_id": hid,
            "recipient": hd["recipient"],
            "items": canonical["items"], "to": to_loc, "seq": self.seq,
            "request": canonical, "result": result,
        }
        return copy.deepcopy(result)

    # ============================================================ 质检通知

    def issue_notice(self, notice_id, scope):
        """质检以新编号发出通知；通知覆盖发出后才登记的印件（动态命中）。"""
        nid = str(notice_id).strip()
        if not nid:
            raise SchedulingError("通知编号不能为空")
        if nid in self.notices:
            raise Rejected(f"通知编号 {nid} 已存在，质检通知须以新编号发出")
        scope = self._parse_scope(scope)
        self.seq += 1
        notice = {"notice_id": nid, "scope": scope, "active": True,
                  "seq": self.seq}
        self.notices[nid] = notice
        return self._notice_view(notice)

    def revoke_notice(self, notice_id):
        """按编号撤销；只解除该通知自己的影响（其他有效通知照常命中）。"""
        nid = str(notice_id).strip()
        notice = self.notices.get(nid)
        if notice is None:
            raise NotFound(f"无此通知: {nid}")
        notice["active"] = False
        return self._notice_view(notice)

    def _parse_scope(self, scope):
        if not isinstance(scope, dict):
            raise SchedulingError("通知范围 scope 必须是对象")
        has_batch = "batch_id" in scope
        has_order = "order_id" in scope
        if has_batch == has_order:
            raise SchedulingError(
                "通知范围须且只须给 batch_id 或 order_id 之一")
        if has_batch:
            bid = str(scope["batch_id"]).strip()
            if not self._has_batch(bid):
                raise NotFound(f"无此纸批: {bid}")
            return {"kind": "batch", "batch_id": bid}
        oid = str(scope["order_id"]).strip()
        order = self._get_order(oid)
        if order is None:
            raise NotFound(f"无此订单: {oid}")
        if not order.is_fulfilled:
            raise Rejected(f"订单 {oid} 尚未领纸锁机，不能对其发质检通知")
        first, last = scope.get("first"), scope.get("last")
        if not _is_int(first) or not _is_int(last) \
                or first < 1 or first > last:
            raise SchedulingError(
                "订单通知范围须给 1 <= first <= last 的份号区间")
        if last > order.quantity:
            raise SchedulingError(
                f"份号超出订单印数：{oid} 印数为 {order.quantity}")
        return {"kind": "order", "order_id": oid,
                "first": first, "last": last}

    def blocked(self, rec):
        """命中任何仍有效的通知即禁止交出/成交。"""
        return any(n["active"] and _scope_matches(n["scope"], rec)
                   for n in self.notices.values())

    # ============================================================ 查询

    def list_prints(self, order_id=None):
        recs = sorted(self.copies.values(),
                      key=lambda r: (r["order_id"], r["copy_no"]))
        if order_id is not None:
            recs = [r for r in recs if r["order_id"] == str(order_id)]
        return [self._copy_view(r) for r in recs]

    def inventory(self):
        """在手/交出/已售总览：哪些还在自己手上（按箱/散放区），
        哪些要找哪次交接的收件人取回（按交接单与收件人），
        哪些已经售出（按成交单，需联系买家而非找展点取回）。"""
        loose, boxes, out_map, sold_map = [], {}, {}, {}
        blocked_in = blocked_out = 0
        for rec in sorted(self.copies.values(),
                          key=lambda r: (r["order_id"], r["copy_no"])):
            blocked = self.blocked(rec)
            ref = {"order_id": rec["order_id"], "copy_no": rec["copy_no"],
                   "blocked": blocked}
            loc = rec["location"]
            if loc["kind"] == LOOSE:
                loose.append(ref)
                blocked_in += blocked
            elif loc["kind"] == BOX:
                boxes.setdefault(loc["box"], []).append(ref)
                blocked_in += blocked
            elif loc["kind"] == SOLD:
                sold_map.setdefault((loc["sale_id"], loc["handover_id"]),
                                    []).append(ref)
            else:
                out_map.setdefault(loc["handover_id"], []).append(ref)
                blocked_out += blocked
        out = [{"handover_id": hid,
                "recipient": self.handovers[hid]["recipient"],
                "copies": refs}
               for hid, refs in sorted(out_map.items())]
        sold = [{"sale_id": sid, "handover_id": hid,
                 "recipient": self.handovers[hid]["recipient"],
                 "copies": refs}
                for (sid, hid), refs in sorted(sold_map.items())]
        in_hand = sum(len(v) for v in boxes.values()) + len(loose)
        out_count = sum(len(refs) for refs in out_map.values())
        return {
            "in_hand": {"loose": loose, "boxes": boxes},
            "out": out,
            "sold": sold,
            "totals": {"registered": len(self.copies), "in_hand": in_hand,
                       "out": out_count,
                       "blocked_in_hand": blocked_in,
                       "blocked_out": blocked_out},
        }

    def get_handover(self, handover_id):
        hd = self.handovers.get(str(handover_id).strip())
        if hd is None:
            raise NotFound(f"无此交接单: {handover_id}")
        return self._handover_view(hd)

    def list_handovers(self):
        return [self._handover_view(hd) for hd in
                sorted(self.handovers.values(),
                       key=lambda h: (h["seq"], h["handover_id"]))]

    def get_return(self, return_id):
        rt = self.returns.get(str(return_id).strip())
        if rt is None:
            raise NotFound(f"无此退回单: {return_id}")
        return self._return_view(rt)

    def list_returns(self):
        return [self._return_view(rt) for rt in
                sorted(self.returns.values(),
                       key=lambda r: (r["seq"], r["return_id"]))]

    def get_notice(self, notice_id):
        notice = self.notices.get(str(notice_id).strip())
        if notice is None:
            raise NotFound(f"无此通知: {notice_id}")
        return self._notice_view(notice)

    def list_notices(self):
        return [self._notice_view(n) for n in
                sorted(self.notices.values(),
                       key=lambda n: (n["seq"], n["notice_id"]))]

    # ------------------------------------------------------------ 视图组装

    def _copy_view(self, rec):
        loc = rec["location"]
        return {"order_id": rec["order_id"], "copy_no": rec["copy_no"],
                "batch_id": rec["batch_id"], "paper_type": rec["paper_type"],
                "press_id": rec["press_id"], "shift": rec["shift"],
                "location": dict(loc),
                "location_text": location_text(loc),
                "held": loc["kind"] in (LOOSE, BOX),
                "consigned": loc["kind"] == OUT,
                "sold": loc["kind"] == SOLD,
                "sale_id": loc.get("sale_id") if loc["kind"] == SOLD else None,
                "blocked": self.blocked(rec)}

    def _outstanding(self, handover_id):
        """该交接单仍在收件人手上、尚未退回的份号。"""
        hd = self.handovers[handover_id]
        out = []
        for it in hd["items"]:
            rec = self.copies.get(copy_key(it["order_id"], it["copy_no"]))
            if rec is not None and rec["location"] == \
                    {"kind": OUT, "handover_id": handover_id}:
                out.append(_ref(it["order_id"], it["copy_no"]))
        return out

    def _handover_view(self, hd):
        returned_by = {}
        for rt in self.returns.values():
            if rt["handover_id"] == hd["handover_id"]:
                for it in rt["items"]:
                    returned_by[(it["order_id"], it["copy_no"])] = \
                        rt["return_id"]
        outstanding, sold, returned = [], [], []
        for it in hd["items"]:
            key = (it["order_id"], it["copy_no"])
            rec = self.copies.get(copy_key(*key))
            loc = rec["location"] if rec is not None else None
            if loc == {"kind": OUT, "handover_id": hd["handover_id"]}:
                outstanding.append(_ref(*key))
            elif loc is not None and loc.get("kind") == SOLD \
                    and loc.get("handover_id") == hd["handover_id"]:
                sold.append({**_ref(*key), "sale_id": loc["sale_id"]})
            else:
                returned.append({**_ref(*key),
                                 "return_id": returned_by.get(key)})
        return {"handover_id": hd["handover_id"],
                "recipient": hd["recipient"],
                "items": copy.deepcopy(hd["items"]), "seq": hd["seq"],
                "outstanding": outstanding, "sold": sold,
                "returned": returned,
                "done": not outstanding and not sold}

    def _return_view(self, rt):
        return {"return_id": rt["return_id"],
                "handover_id": rt["handover_id"],
                "recipient": rt["recipient"],
                "items": copy.deepcopy(rt["items"]),
                "to": dict(rt["to"]), "to_text": location_text(rt["to"]),
                "seq": rt["seq"]}

    def _notice_view(self, notice):
        view = {"notice_id": notice["notice_id"],
                "scope": dict(notice["scope"]),
                "active": notice["active"], "seq": notice["seq"]}
        if notice["active"]:
            view["detained"], view["outstanding"], view["sold"] = \
                self._notice_listing(notice["scope"])
        else:  # 已撤销：不再有当前清单
            view["detained"] = {"loose": [], "boxes": {}}
            view["outstanding"] = []
            view["sold"] = []
        return view

    def _notice_listing(self, scope):
        """有效通知的当前清单：在手须扣留（按箱/散放区）+
        仍待收回（按交接单与收件人）+ 已售须联系买家（按成交单，
        附原交接单号）。动态计算：退回的份号自然从待收回移到实际
        接收位置；买家退货的份号从已售回到待收回。"""
        loose, boxes, out_map, sold_map = [], {}, {}, {}
        for rec in sorted(self.copies.values(),
                          key=lambda r: (r["order_id"], r["copy_no"])):
            if not _scope_matches(scope, rec):
                continue
            ref = _ref(rec["order_id"], rec["copy_no"])
            loc = rec["location"]
            if loc["kind"] == LOOSE:
                loose.append(ref)
            elif loc["kind"] == BOX:
                boxes.setdefault(loc["box"], []).append(ref)
            elif loc["kind"] == SOLD:
                sold_map.setdefault((loc["sale_id"], loc["handover_id"]),
                                    []).append(ref)
            else:
                out_map.setdefault(loc["handover_id"], []).append(ref)
        outstanding = [{"handover_id": hid,
                        "recipient": self.handovers[hid]["recipient"],
                        "copies": refs}
                       for hid, refs in sorted(out_map.items())]
        sold = [{"sale_id": sid, "handover_id": hid,
                 "recipient": self.handovers[hid]["recipient"],
                 "copies": refs}
                for (sid, hid), refs in sorted(sold_map.items())]
        return {"loose": loose, "boxes": boxes}, outstanding, sold

    # ------------------------------------------------------------ 持久化

    def to_state(self):
        return {"seq": self.seq, "copies": self.copies,
                "handovers": self.handovers, "returns": self.returns,
                "notices": self.notices}

    def load_state(self, st):
        self.seq = int(st.get("seq", 0))
        self.copies = dict(st.get("copies", {}))
        self.handovers = dict(st.get("handovers", {}))
        self.returns = dict(st.get("returns", {}))
        self.notices = dict(st.get("notices", {}))
