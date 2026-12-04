#!/usr/bin/env python3
"""端到端演示：寄售结算——条款、成交、退款、按期结账。

场景（接 demo_handover.py 的工坊与展点）：
  0. 出图 -> 排产 -> 领料锁机 -> 登记印件 -> 交接给两个展点
  1. 设置分账条款：展点佣金比例、订单作者与稿酬比例（整数万分比）
  2. 展点报成交：多份一单、整单优惠，按标价占比分摊实收并三段分账
  3. 成交单号幂等：重送返回首次结果，换内容重用拒绝
  4. 质检通知命中已售印件：单列“联系买家”清单；买家退货回到待收回
  5. 第 1 期结账：受通知暂缓与未入账就退的份都不计入
  6. 撤销通知后第 2 期结账：暂缓份入账
  7. 修改条款不影响已成交的退款；已入账的份退货 -> 第 3 期跨期冲销
  8. 跨重启保留：账目、账期与幂等记录全部恢复
"""

import shutil
from pathlib import Path

from woodcut import LocalTransport, ManualClock, ReviewService, RunService
from woodcut.sample import sample_program
from woodcut.scheduling import Rejected, SchedulingService

DATA = Path(__file__).parent / "demo_data"
SCHED_DIR = DATA / "consignment_disk"
RUN_DIR = DATA / "run_disk"
REVIEW_DIR = DATA / "review_disk"

LOOSE = {"loose": True}


def banner(t):
    print("\n" + "=" * 70)
    print(t)
    print("=" * 70)


def yuan(cents):
    return f"{cents / 100:.2f}元"


def show_sale(svc, sale_id):
    s = svc.get_sale(sale_id)
    print(f"  成交单 {s['sale_id']}（{s['recipient']}，第{s['period']}期）"
          f" 实收 {yuan(s['total_received'])} / 标价合计 {yuan(s['total_list'])}")
    for it in s["items"]:
        print(f"    {it['order_id']}#{it['copy_no']} 标价{it['list_price']} "
              f"-> 分摊{it['allocated']}：展点{it['commission']} "
              f"作者({it['author']}){it['royalty']} 工坊{it['workshop']}"
              f"  [{it['status']}]")
    t = s["totals"]
    print(f"    合计：分摊{t['allocated']} 展点{t['commission']} "
          f"作者{t['royalty']} 工坊{t['workshop']}")


def show_statement(st):
    print(f"  结账单 {st['statement_id']}（第 {st['period']} 期）"
          f" 成交入账 {st['sales_count']} 份，退款冲销 {st['reversals_count']} 份")
    for e in st["entries"]:
        if e["kind"] == "sale":
            print(f"    +成交 {e['sale_id']} {e['order_id']}#{e['copy_no']}"
                  f"（{e['recipient']} / {e['author']}）"
                  f" 实收{e['gross']} 展点{e['commission']}"
                  f" 作者{e['royalty']} 工坊{e['workshop']}")
        else:
            print(f"    -冲销 {e['refund_id']}（原成交 {e['sale_id']} "
                  f"{e['order_id']}#{e['copy_no']}，原结账单 "
                  f"{e['original_statement_id']}）"
                  f" 实收{e['gross']} 展点{e['commission']}"
                  f" 作者{e['royalty']} 工坊{e['workshop']}")
    t = st["totals"]
    print(f"    本期净额：实收{t['gross']} 展点{t['commission']}"
          f" 作者{t['royalty']} 工坊{t['workshop']}")
    for r, v in sorted(st["parties"]["recipients"].items()):
        print(f"    展点对账 {r}: 经手{v['gross']} 留佣{v['commission']}")
    for a, v in sorted(st["parties"]["authors"].items()):
        print(f"    作者对账 {a}: 对应实收{v['gross']} 稿酬{v['royalty']}")
    w = st["parties"]["workshop"]
    print(f"    工坊对账: 对应实收{w['gross']} 自留{w['share']}")


def main():
    shutil.rmtree(SCHED_DIR, ignore_errors=True)
    shutil.rmtree(RUN_DIR, ignore_errors=True)
    shutil.rmtree(REVIEW_DIR, ignore_errors=True)

    banner("0. 出图 -> 排产 -> 领料锁机 -> 登记印件 -> 交接给展点")
    review = ReviewService(REVIEW_DIR)
    review.set_policy({"default": 1})
    run = RunService(RUN_DIR, LocalTransport(review), ManualClock(7))
    run.start_run(sample_program(), run_id="SUN")
    run.start_run(sample_program(), run_id="MOON")
    svc = SchedulingService(SCHED_DIR, run_service=run)
    svc.register_paper_batch("R1", "rice", 20, 1)
    svc.register_paper_batch("R2", "rice", 20, 1)
    svc.register_press("M1", 1, 12, ["rice"], 32, 32, 4)
    svc.submit_order("SUN", 5, ["rice"], 1, 1, 4, order_id="O1")
    svc.submit_order("MOON", 4, ["rice"], 1, 1, 3, order_id="O2")
    svc.pickup("O1", "R1", "M1", 1, 1)
    svc.pickup("O2", "R2", "M1", 1, 6)
    svc.register_prints("O1", 1, 5)
    svc.register_prints("O2", 1, 4)
    svc.handover("H1", "展点甲", [
        {"order_id": "O1", "first": 1, "last": 3, "from": LOOSE}])
    svc.handover("H2", "展点乙", [
        {"order_id": "O2", "first": 1, "last": 2, "from": LOOSE}])
    print("  O1#1..3 交接给展点甲（H1），O2#1..2 交接给展点乙（H2）")

    banner("1. 设置分账条款（整数万分比）")
    svc.set_point_terms("展点甲", 1000)     # 佣金 10%
    svc.set_point_terms("展点乙", 500)      # 佣金 5%
    svc.set_order_terms("O1", "作者A", 2000)   # 稿酬 20%
    svc.set_order_terms("O2", "作者B", 1000)   # 稿酬 10%
    print("  展点甲佣金 10%，展点乙佣金 5%；O1 作者A 稿酬 20%，O2 作者B 10%")

    banner("2. 展点报成交：多份一单、整单优惠，按标价占比分摊")
    s1 = svc.record_sale("S1", "展点甲", [
        {"order_id": "O1", "copy_no": 1, "handover_id": "H1",
         "list_price": 12000},
        {"order_id": "O1", "copy_no": 2, "handover_id": "H1",
         "list_price": 8000},
        {"order_id": "O1", "copy_no": 3, "handover_id": "H1",
         "list_price": 10000}], 25000)     # 标价合计 30000，整单实收 25000
    show_sale(svc, "S1")
    got = {i["copy_no"]: i["allocated"] for i in s1["items"]}
    assert got == {1: 10000, 2: 6667, 3: 8333}   # 余数 0/20000/10000，剩 1 分给 2 号
    svc.record_sale("S2", "展点乙", [
        {"order_id": "O2", "copy_no": 1, "handover_id": "H2",
         "list_price": 5000},
        {"order_id": "O2", "copy_no": 2, "handover_id": "H2",
         "list_price": 5000}], 9000)
    show_sale(svc, "S2")
    inv = svc.inventory()
    print("  总览：展点实物", inv["totals"]["out"], "份；已售",
          sum(len(g["copies"]) for g in inv["sold"]), "份（分列）")

    banner("3. 成交单号幂等：重送返回首次结果，换内容重用拒绝")
    again = svc.record_sale("S1", "展点甲", [
        {"order_id": "O1", "copy_no": 3, "handover_id": "H1",
         "list_price": 10000},
        {"order_id": "O1", "copy_no": 1, "handover_id": "H1",
         "list_price": 12000},
        {"order_id": "O1", "copy_no": 2, "handover_id": "H1",
         "list_price": 8000}], 25000)
    print("  相同内容重送 -> 返回首次办理结果:", again == s1)
    try:
        svc.record_sale("S1", "展点甲", [
            {"order_id": "O1", "copy_no": 1, "handover_id": "H1",
             "list_price": 12000}], 12000)
    except Rejected as e:
        print("  换内容重用单号 -> 拒绝:", e)
    try:
        svc.return_prints("RT0", "H1",
                          [{"order_id": "O1", "copies": [1]}], LOOSE)
    except Rejected as e:
        print("  已售出的份不能用工坊退回入口收回:", e)

    banner("4. 质检通知命中已售印件：单列联系买家；买家退货回到待收回")
    svc.issue_notice("N1", {"batch_id": "R1"})   # 命中 O1 全部印件
    n = svc.get_notice("N1")
    for g in n["sold"]:
        copies = ", ".join(f"{c['order_id']}#{c['copy_no']}"
                           for c in g["copies"])
        print(f"  需展点联系买家：成交单 {g['sale_id']}"
              f"（原交接 {g['handover_id']} / {g['recipient']}）: {copies}")
    rf1 = svc.record_refund("RF1", "S1", [{"order_id": "O1", "copies": [2]}])
    print(f"  买家退 O1#2（退款单 RF1）：按原分摊冲回 {rf1['total']}，"
          f"命中质检也能收回")
    n = svc.get_notice("N1")
    back = [f"{c['order_id']}#{c['copy_no']}"
            for g in n["outstanding"] for c in g["copies"]]
    print("  O1#2 回到通知的展点待收回清单:", back)

    banner("5. 第 1 期结账：受通知暂缓与未入账就退的份都不计入")
    st1 = svc.close_statement("ST1", period=1)
    show_statement(st1)
    assert st1["sales_count"] == 2            # 只有 S2 的两份
    assert st1["totals"]["gross"] == 9000
    p = svc.get_period()
    print(f"  当前账期第 {p['period']} 期；待结 {p['pending_sales']} 份"
          f"（受通知暂缓 {p['pending_held_by_notice']} 份）")

    banner("6. 撤销通知后第 2 期结账：暂缓份入账")
    svc.revoke_notice("N1")
    st2 = svc.close_statement("ST2")
    show_statement(st2)
    assert st2["totals"]["gross"] == 18333    # O1#1 的 10000 + O1#3 的 8333
    # 未入账就退的 O1#2 任何账单都不计入
    assert all((e["order_id"], e["copy_no"]) != ("O1", 2)
               for st in (st1, st2) for e in st["entries"])

    banner("7. 修改条款不影响已成交的退款；已入账的份退货跨期冲销")
    svc.set_point_terms("展点甲", 5000)          # 佣金改为 50%
    svc.set_order_terms("O1", "作者C", 0)        # 作者与稿酬比例也改
    rf2 = svc.record_refund("RF2", "S1", [{"order_id": "O1", "copies": [1]}])
    it = rf2["items"][0]
    print(f"  买家退 O1#1：仍按成交时金额冲回 实收{it['allocated']}"
          f" 展点{it['commission']} 作者({it['author']}){it['royalty']}"
          f" 工坊{it['workshop']}（原结账单 {it['settled_statement_id']}）")
    assert (it["commission"], it["royalty"], it["author"]) == (1000, 1800,
                                                              "作者A")
    # 退货后的 O1#2 按新条款再售
    svc.record_sale("S3", "展点甲", [
        {"order_id": "O1", "copy_no": 2, "handover_id": "H1",
         "list_price": 8000}], 8000)
    print("  O1#2 按新条款再售（成交单 S3，实收 8000）")
    st3 = svc.close_statement("ST3")
    show_statement(st3)
    assert st3["totals"] == {"gross": -2000, "commission": 3000,
                             "royalty": -1800, "workshop": -3200}
    print("  本期余额为负也允许；旧账单不被改写:",
          svc.get_statement("ST2") == st2)

    banner("8. 跨重启保留（账目/账期/幂等记录全部恢复）")
    svc2 = SchedulingService(SCHED_DIR, run_service=run)
    print("  重启后当前账期:", svc2.get_period()["period"])
    print("  重启后重送 S1 -> 返回首次办理结果:",
          svc2.record_sale("S1", "展点甲", [
              {"order_id": "O1", "copy_no": 1, "handover_id": "H1",
               "list_price": 12000},
              {"order_id": "O1", "copy_no": 2, "handover_id": "H1",
               "list_price": 8000},
              {"order_id": "O1", "copy_no": 3, "handover_id": "H1",
               "list_price": 10000}], 25000) == s1)
    print("  重启后重送 ST1 -> 返回首次办理结果:",
          svc2.close_statement("ST1", period=1) == st1)
    print("  重启后成交单数:", len(svc2.list_sales()),
          " 退款单数:", len(svc2.list_refunds()),
          " 结账单数:", len(svc2.list_statements()))
    show_sale(svc2, "S1")

    print("\n全部寄售结算演示断言通过 ✓")


if __name__ == "__main__":
    main()
