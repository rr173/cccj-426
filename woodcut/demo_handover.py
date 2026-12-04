#!/usr/bin/env python3
"""端到端演示：印件登记、换箱、交接、退回与质检召回。

场景（接 demo_scheduling.py 的工坊）：
  0. 出图 -> 排产 -> 领料锁机（已有入口，印件以实际领料记录为来源）
  1. 工人分次登记通过验收的印件（份号区间，进散放区）
  2. 混装装箱：同一箱装着两张订单的印件；换箱不改来源
  3. 交接：整单原子成立——一份位置不符，整单不生效
  4. 交接单号幂等：相同内容重送返回首次结果，换内容重用单号拒绝
  5. 质检通知：按纸批发出，命中即禁交出；清单分列在手须扣留/仍待收回
  6. 部分退回：份号从原交接的待收回项移到实际接收位置
  7. 退回与换箱不受通知影响；退回后可再交给其他人（通知撤销后放行）
  8. 第二条通知（订单份号区间）演示“撤销只解除自己的影响”
  9. 跨重启保留：台账、单据、通知与幂等记录全部恢复
"""

import shutil
from pathlib import Path

from woodcut import LocalTransport, ManualClock, ReviewService, RunService
from woodcut.sample import sample_program
from woodcut.scheduling import Rejected, SchedulingService

DATA = Path(__file__).parent / "demo_data"
SCHED_DIR = DATA / "handover_disk"
RUN_DIR = DATA / "run_disk"
REVIEW_DIR = DATA / "review_disk"

LOOSE = {"loose": True}


def box(name):
    return {"box": name}


def banner(t):
    print("\n" + "=" * 70)
    print(t)
    print("=" * 70)


def show_inventory(svc):
    inv = svc.inventory()
    print("  在手：")
    loose = ", ".join(f"{c['order_id']}#{c['copy_no']}"
                      + ("(扣)" if c["blocked"] else "")
                      for c in inv["in_hand"]["loose"]) or "无"
    print(f"    散放区: {loose}")
    for b, copies in sorted(inv["in_hand"]["boxes"].items()):
        txt = ", ".join(f"{c['order_id']}#{c['copy_no']}"
                        + ("(扣)" if c["blocked"] else "") for c in copies)
        print(f"    箱 {b}: {txt}")
    print("  交出：")
    if not inv["out"]:
        print("    无")
    for o in inv["out"]:
        txt = ", ".join(f"{c['order_id']}#{c['copy_no']}"
                        + ("(待召回)" if c["blocked"] else "")
                        for c in o["copies"])
        print(f"    交接单 {o['handover_id']} -> {o['recipient']}: {txt}")
    print(f"  合计: {inv['totals']}")


def show_notice(svc, nid):
    n = svc.get_notice(nid)
    tag = "有效" if n["active"] else "已撤销"
    print(f"  通知 {nid} [{tag}] 范围={n['scope']}")
    if n["active"]:
        d = n["detained"]
        loose = ", ".join(f"{c['order_id']}#{c['copy_no']}"
                          for c in d["loose"]) or "无"
        print(f"    在手须扣留 散放区: {loose}")
        for b, copies in sorted(d["boxes"].items()):
            txt = ", ".join(f"{c['order_id']}#{c['copy_no']}" for c in copies)
            print(f"    在手须扣留 箱 {b}: {txt}")
        for o in n["outstanding"]:
            txt = ", ".join(f"{c['order_id']}#{c['copy_no']}"
                            for c in o["copies"])
            print(f"    仍待收回 交接单 {o['handover_id']}"
                  f"（{o['recipient']}）: {txt}")


def main():
    shutil.rmtree(SCHED_DIR, ignore_errors=True)
    shutil.rmtree(RUN_DIR, ignore_errors=True)
    shutil.rmtree(REVIEW_DIR, ignore_errors=True)

    banner("0. 出图 -> 排产 -> 领料锁机（印件来源：实际领料记录）")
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
    svc.pickup("O1", "R1", "M1", 1, 1)     # O1 实际领 R1 / M1 班次1
    svc.pickup("O2", "R2", "M1", 1, 6)     # O2 实际领 R2 / M1 班次1
    print("  O1 印5（领 R1）、O2 印4（领 R2），均已锁机")

    banner("1. 分次登记通过验收的印件（份号区间，进散放区）")
    r = svc.register_prints("O1", 1, 3)
    print(f"  登记 O1 第1..3份 -> {r['count']} 份，来源 {r['source']}")
    svc.register_prints("O1", 4, 5)
    svc.register_prints("O2", 1, 4)
    try:
        svc.register_prints("O1", 3, 5)
    except Rejected as e:
        print("  重复登记被拒:", e)
    show_inventory(svc)

    banner("2. 混装装箱：同一箱装着两张订单的印件；换箱不改来源")
    svc.move_prints([{"order_id": "O1", "first": 1, "last": 3},
                     {"order_id": "O2", "first": 1, "last": 2}], box("B1"))
    svc.move_prints([{"order_id": "O1", "copies": [4, 5]}], box("B2"))
    p = svc.list_prints("O1")[0]
    print(f"  O1#1 在 {p['location_text']}，来源仍是 "
          f"{p['batch_id']}/{p['press_id']}班次{p['shift']}")
    show_inventory(svc)

    banner("3. 交接：整单原子成立——一份位置不符，整单不生效")
    try:
        svc.handover("H0", "展点甲", [
            {"order_id": "O1", "copies": [1], "from": box("B1")},
            {"order_id": "O1", "copies": [4], "from": box("B1")}])  # 4 在 B2
    except Rejected as e:
        print("  整单被拒:", e)
    assert svc.list_handovers() == []
    h = svc.handover("H1", "展点甲", [
        {"order_id": "O1", "first": 1, "last": 2, "from": box("B1")},
        {"order_id": "O2", "first": 1, "last": 2, "from": box("B1")}])
    print(f"  H1 成立：{h['count']} 份 -> {h['recipient']}（箱 B1 只交出一部分）")
    show_inventory(svc)

    banner("4. 交接单号幂等：重送返回首次结果，换内容重用拒绝")
    again = svc.handover("H1", "展点甲", [
        {"order_id": "O2", "first": 1, "last": 2, "from": box("B1")},
        {"order_id": "O1", "first": 1, "last": 2, "from": box("B1")}])
    print("  相同内容重送 -> 返回首次办理结果:", again == h)
    try:
        svc.handover("H1", "别人", [
            {"order_id": "O1", "copies": [3], "from": box("B1")}])
    except Rejected as e:
        print("  换内容重用单号 -> 拒绝:", e)

    banner("5. 质检通知（纸批 R1）：命中即禁交出；清单分两栏")
    svc.issue_notice("N1", {"batch_id": "R1"})
    show_notice(svc, "N1")
    try:
        svc.handover("H2", "展点乙", [
            {"order_id": "O1", "copies": [4], "from": box("B2")}])
    except Rejected as e:
        print("  命中通知禁交出:", e)
    r = svc.handover("H2", "展点乙", [
        {"order_id": "O2", "copies": [3, 4], "from": LOOSE}])
    print(f"  未命中的 O2 照常交出：H2 {r['count']} 份 -> 展点乙")

    banner("6. 部分退回：份号从待收回移到实际接收位置")
    rt = svc.return_prints("RT1", "H1",
                           [{"order_id": "O1", "first": 1, "last": 2}],
                           box("B9"))
    outstanding = ", ".join(f"{c['order_id']}#{c['copy_no']}"
                            for c in rt["outstanding"])
    print(f"  RT1 收回 {rt['count']} 份 -> 箱 B9；H1 仍待收回 {outstanding}")
    print("  退回单号幂等:",
          svc.return_prints("RT1", "H1",
                            [{"order_id": "O1", "first": 1, "last": 2}],
                            box("B9")) == rt)
    show_notice(svc, "N1")

    banner("7. 退回/换箱不受通知影响；撤销后退回件可再交给他人")
    svc.move_prints([{"order_id": "O1", "copies": [1]}], box("B2"))
    print("  通知有效期间换箱照常：O1#1 -> 箱 B2")
    svc.revoke_notice("N1")
    h3 = svc.handover("H3", "展点丙", [
        {"order_id": "O1", "copies": [1], "from": box("B2")}])
    print(f"  撤销 N1 后，退回件再交出：H3 {h3['count']} 份 -> 展点丙")
    hd = svc.get_handover("H1")
    print(f"  原交接单 H1 仍可查：待收回 {hd['outstanding']}，"
          f"已退回 {hd['returned']}")

    banner("8. 第二条通知（订单份号区间）：撤销只解除自己的影响")
    svc.issue_notice("N2", {"order_id": "O2", "first": 3, "last": 4})
    svc.issue_notice("N3", {"batch_id": "R2"})
    show_notice(svc, "N2")
    svc.revoke_notice("N2")
    blocked = [f"{p['order_id']}#{p['copy_no']}"
               for p in svc.list_prints() if p["blocked"]]
    print("  撤销 N2 后仍被 N3 扣留的印件:", blocked)
    svc.revoke_notice("N3")
    print("  再撤销 N3 后被扣留的印件:",
          [p for p in svc.list_prints() if p["blocked"]])

    banner("9. 跨重启保留（台账/单据/通知/幂等记录全部恢复）")
    svc2 = SchedulingService(SCHED_DIR, run_service=run)
    replay = svc2.handover("H1", "展点甲", [
        {"order_id": "O1", "first": 1, "last": 2, "from": box("B1")},
        {"order_id": "O2", "first": 1, "last": 2, "from": box("B1")}])
    print("  重启后重送 H1 -> 返回首次办理结果:", replay == h)
    print("  重启后交接单数:", len(svc2.list_handovers()),
          " 退回单数:", len(svc2.list_returns()),
          " 通知数:", len(svc2.list_notices()))
    show_inventory(svc2)

    print("\n全部印件交接/退回/召回演示断言通过 ✓")


if __name__ == "__main__":
    main()
