#!/usr/bin/env python3
"""端到端演示：工坊排产后端的全部关键语义。

场景：
  0. 出图服务先产出成功记录，排产服务用独立磁盘挂载它
  1. 工坊登记纸批与印机开放班次
  2. 确认新单：只在“现有待领料单 + 新单能同时排下”时成立，排不下即解除
  3. 随时查看可执行排产（纸批/印机/班次/连续作业格，纸张与格位不超用）
  4. 库管报废纸批：立即生效；保不住全部单时按确认先后逐单优先保留
  5. 补货不会自动恢复已解除单
  6. 工人领料锁机：实际可用且别人仍排得下才扣纸锁格；请求幂等、换安排拒绝
  7. 已领料结果永久固定：之后报废/重排不改写、不释放已用纸张与格位
  8. 跨重启保留（含幂等领料记录）
"""

import shutil
from pathlib import Path

from woodcut import LocalTransport, ManualClock, ReviewService, RunService
from woodcut.sample import sample_program
from woodcut.scheduling import SchedulingService, Rejected

DATA = Path(__file__).parent / "demo_data"
SCHED_DIR = DATA / "scheduling_disk"
RUN_DIR = DATA / "run_disk"
REVIEW_DIR = DATA / "review_disk"


def banner(t):
    print("\n" + "=" * 70)
    print(t)
    print("=" * 70)


def show(svc):
    view = svc.schedule()
    print("  排产：")
    for o in view["orders"]:
        tag = {"active": "待领料", "fulfilled": "已锁机",
               "released": "已解除"}[o["status"]]
        line = f"    {o['order_id']} [{tag}] 引用 {o['run_id']} 印 {o['quantity']}"
        if o["plan"]:
            p = o["plan"]
            line += (f" -> 纸批 {p['batch_id']}({p['paper_type']}) "
                     f"印机 {p['press_id']} 班次 {p['shift']} "
                     f"格 {p['cells'][0]}..{p['cells'][-1]}")
        if o["status"] == "released":
            line += f"  原因: {o['released_reason']}"
        print(line)
    print("  纸批：")
    for b in view["paper_batches"]:
        print(f"    {b['batch_id']} {b['paper_type']} 总 {b['sheets']} "
              f"剩 {b['remaining']} 已领 {b['consumed']} 预留 {b['reserved']}"
              + ("  [已报废]" if b["scrapped"] else ""))
    print("  印机格位：")
    for pr in view["presses"]:
        for sh in pr["shifts"]:
            occ = ", ".join(f"格{c['cell']}={c['order_id']}"
                            + ("(锁)" if c["locked"] else "(排)")
                            for c in sh["occupied"]) or "全空"
            print(f"    {pr['press_id']} 班次{sh['shift']} "
                  f"({sh['cells']}格): {occ}")


def main():
    shutil.rmtree(SCHED_DIR, ignore_errors=True)
    shutil.rmtree(RUN_DIR, ignore_errors=True)
    shutil.rmtree(REVIEW_DIR, ignore_errors=True)
    banner("0. 出图服务产出成功记录；排产服务用独立磁盘挂载它")
    review = ReviewService(REVIEW_DIR)
    review.set_policy({"default": 1, "table": {"1": 3, "2": 4}})
    run = RunService(RUN_DIR, LocalTransport(review), ManualClock(7))
    rec = run.start_run(sample_program(), run_id="SUN")
    print(f"  出图 {rec['run_id']} 成功：画布 {len(rec['canvas'][0])}x"
          f"{len(rec['canvas'])}")

    svc = SchedulingService(SCHED_DIR, run_service=run)

    banner("1. 登记纸批与印机开放班次")
    svc.register_paper_batch("R1", "rice", 20, 1)   # 宣纸 20 张，班次1 起可用
    svc.register_paper_batch("R2", "rice", 20, 2)   # 宣纸 20 张，班次2 起可用
    svc.register_paper_batch("H1", "hemp", 10, 1)   # 麻纸 10 张
    # SUN 成品实际画布 32x32、4 个非零色号
    svc.register_press("M1", 1, 12, ["rice", "hemp"], 32, 32, 4)
    svc.register_press("M1", 2, 12, ["rice", "hemp"], 32, 32, 4)
    print("  2 个宣纸批 + 1 个麻纸批；印机 M1 开放班次 1、2，每班 12 格")

    banner("2. 确认订单：能与全部现有待领料单同时排下才确认")
    r = svc.submit_order("SUN", 5, ["rice"], 1, 2, 4, order_id="O1")
    print(f"  O1 印5/需4格: accepted={r['accepted']}")
    r = svc.submit_order("SUN", 5, ["rice"], 1, 2, 4, order_id="O2")
    print(f"  O2 印5/需4格: accepted={r['accepted']}")
    r = svc.submit_order("SUN", 50, ["rice"], 1, 2, 4, order_id="O3")
    print(f"  O3 印50（宣纸总量不足）: accepted={r['accepted']} "
          f"-> {r['order']['status']}，可在解除列表查询")
    assert [o["order_id"] for o in svc.list_released()] == ["O3"]

    banner("3. 随时可执行的排产（纸张、格位均不超用）")
    show(svc)

    banner("4. 报废 R2：立即生效；保不住时按确认先后逐单优先保留")
    # 先把 R1 用一张大单占紧，再报废 R2 制造保全压力
    svc.submit_order("SUN", 12, ["rice"], 1, 2, 6, order_id="O4")
    print("  新增 O4 印12/需6格（与 O1、O2 同时排下才确认）")
    res = svc.scrap_paper_batch("R2")
    print(f"  报废 R2 后 schedule_fits={res['schedule_fits']}，"
          f"被解除: {[o['order_id'] for o in res['released']]}")
    show(svc)

    banner("5. 补货登记新纸批，已解除订单不会自动恢复")
    svc.register_paper_batch("R9", "rice", 100, 1)
    print("  补货 R9=100 张；O3 仍是:",
          svc.get_order("O3")["status"], "（需重新下单，不自动恢复）")

    banner("6. 领料锁机：可用且别人仍排得下才扣纸锁格；幂等、换安排拒绝")
    p1 = svc.pickup("O1", "R1", "M1", 1, 1)
    print("  O1 领料 R1/M1班次1/起始格1 ->",
          f"锁定格 {p1['fulfillment']['cells']}，扣纸 {p1['fulfillment']['quantity']} 张")
    p2 = svc.pickup("O1", "R1", "M1", 1, 1)
    print("  相同请求重送 -> 幂等返回原结果:", p2 == p1)
    try:
        svc.pickup("O1", "R9", "M1", 2, 1)
    except Rejected as e:
        print("  换成别的安排 -> 拒绝:", e)
    show(svc)

    banner("7. 已领料结果永久固定：再报废 R1 也不改写、不释放")
    before = svc.get_order("O1")["fulfillment"]
    svc.scrap_paper_batch("R1")
    after = svc.get_order("O1")
    print("  O1 状态:", after["status"], " 锁机结果不变:",
          after["fulfillment"] == before)
    r1 = next(b for b in svc.schedule()["paper_batches"]
              if b["batch_id"] == "R1")
    print(f"  R1 已报废 remaining={r1['remaining']}，但已领 {r1['consumed']} "
          "张与锁格均未被释放")

    banner("8. 跨重启保留（状态落单文件，重启后恢复，含幂等记录）")
    svc2 = SchedulingService(SCHED_DIR, run_service=run)
    again = svc2.pickup("O1", "R1", "M1", 1, 1)
    print("  重启后重放 O1 相同领料请求，返回原结果:",
          again["fulfillment"] == before)
    print("  重启后订单数:", len(svc2.list_orders()),
          " 解除单数:", len(svc2.list_released()))

    print("\n全部排产演示断言通过 ✓")


if __name__ == "__main__":
    main()
