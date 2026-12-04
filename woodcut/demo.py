#!/usr/bin/env python3
"""端到端演示：数字雕版运行服务的全部关键语义。

场景：
  0. 运行服务与审核端各自落盘（两块磁盘）
  1. 运行 A：成功出图 —— 固定画布、读操作与读到的值
  2. 运行 B：教师在运行中更换挥发的答复
  3. 运行 C：审核实际作答而回包丢失 → 失败 → 恢复（延续原回答，不重复消耗序号）
  4. 教师校正新答案，旧答复不变
  5. 运行 D：独立新运行拿当前答复；程序按先前返回值决定是否再查询
  6. 旧成品离线可核重放（不访问原审核服务）
  7. 伪造答复 → 阅览员可见差异
  8. 遗漏答复 → 阅览员可见差异
"""

import copy
import hashlib
import json
import shutil
from pathlib import Path

from woodcut import (LocalTransport, LossyTransport, ManualClock, ReviewService,
                     RunService, diff_records, verify_record)
from woodcut.sample import sample_program

DATA = Path(__file__).parent / "demo_data"
REVIEW_DIR = DATA / "review_disk"   # 审核端的磁盘
RUN_DIR = DATA / "run_disk"         # 运行服务的磁盘

PAINT = [36, 90, 200, 150]
CLOCK_VALUE = 1_700_000_007


def banner(title):
    print("\n" + "=" * 68)
    print(title)
    print("=" * 68)


def show_reads(record):
    print(f"  运行 {record['run_id']} 状态={record['status']}"
          + (f" 错误={record['error']}" if record["error"] else ""))
    for i, e in enumerate(record["reads"]):
        if e["kind"] == "clock":
            print(f"    读#{i} 电话钟            值={e['value']}")
        else:
            print(f"    读#{i} 查询 key={e['key']}  seq={e['seq']}  值={e['value']}"
                  f"  (req={e['req']})")
    print(f"  record_hash = {record['record_hash'][:16]}...")


def show_canvas(record):
    from woodcut.canvas import Canvas
    c = Canvas.from_rows(record["canvas"], record["params"]["palette"])
    for line in c.render_ascii().splitlines():
        print("    " + line)


def answers_digest(review):
    blob = json.dumps(review.all_answers(), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()


def main():
    shutil.rmtree(DATA, ignore_errors=True)
    banner("0. 初始化：运行服务与审核端各自一块磁盘")
    review = ReviewService(REVIEW_DIR)
    review.set_policy({"default": 0, "table": {"1": 6, "2": 3}})
    clock = ManualClock(CLOCK_VALUE)
    transport = LossyTransport(LocalTransport(review))
    svc = RunService(RUN_DIR, transport, clock)
    print(f"  审核端磁盘: {REVIEW_DIR}")
    print(f"  运行服务磁盘: {RUN_DIR}")
    print(f"  初始答复策略 v{review.policy_version}: {review.policy}")

    # ------------------------------------------------------------ 运行 A
    banner("1. 运行 A：成功出图（画布 + 读操作 + 读到的值全部固定）")
    prog = sample_program()
    rec_a = svc.start_run(prog, paint=PAINT, run_id="A")
    assert rec_a["status"] == "success", rec_a["error"]
    show_reads(rec_a)
    show_canvas(rec_a)
    assert [e["kind"] for e in rec_a["reads"]] == ["clock", "query", "query"]
    assert rec_a["reads"][0]["value"] == CLOCK_VALUE          # 电话钟取值已记录
    assert [e["seq"] for e in rec_a["reads"][1:]] == [1, 2]   # 每次作答消耗一个序号

    # ------------------------------------------------------------ 运行 B
    banner("2. 运行 B：教师在运行中更换挥发的答复")
    def teacher_acts_mid_run(req_id, key, resp):
        if req_id == "B:1":  # 第一次查询刚作答，教师立刻改策略
            review.set_policy({"default": 0, "table": {"1": 6, "2": 9}})
            print(f"  [教师] 在 {req_id} 作答后更换策略 -> "
                  f"{review.policy} (v{review.policy_version})")
    svc.transport = LossyTransport(LocalTransport(review, on_response=teacher_acts_mid_run))
    rec_b = svc.start_run(prog, paint=PAINT, run_id="B")
    assert rec_b["status"] == "success", rec_b["error"]
    show_reads(rec_b)
    assert rec_b["reads"][1]["value"] == 6 and rec_b["reads"][2]["value"] == 9
    print("  同一运行内：第一次查询拿到旧答复 6，第二次拿到新答复 9")

    # ------------------------------------------------------------ 运行 C
    banner("3. 运行 C：审核实际作答而回包丢失 → 失败 → 恢复")
    svc.max_retries = 0
    svc.transport = LossyTransport(LocalTransport(review), drop_always={"C:2"})
    rec_c = svc.start_run(prog, paint=PAINT, run_id="C")
    print(f"  第一次尝试: 状态={rec_c['status']} 错误={rec_c['error']}")
    assert rec_c["status"] == "failed"
    lost = review.get_by_req("C:2")
    print(f"  审核端日志里该答复已落盘: {lost}  （序号 {lost['seq']} 已永久消耗）")
    assert lost is not None
    seq_before = review.next_seq

    print("  -- 模拟两个服务各自重启（从各自磁盘恢复）--")
    review2 = ReviewService(REVIEW_DIR)
    svc2 = RunService(RUN_DIR, LocalTransport(review2), clock)  # 网络已恢复
    rec_c2 = svc2.resume_run("C")
    show_reads(rec_c2)
    assert rec_c2["status"] == "success", rec_c2["error"]
    assert rec_c2["reads"][2]["seq"] == lost["seq"], "同一逻辑查询不得再次消耗序号"
    assert rec_c2["reads"][2]["value"] == lost["answer"], "必须延续原回答"
    assert review2.next_seq == seq_before, "恢复不得额外消耗序号"
    assert rec_c2["canvas"] == rec_b["canvas"], "延续原回答(6/9) ⇒ 与 B 出图一致"
    print(f"  恢复后出图与 B 完全一致（同样的答复序列 6/9）；"
          f"审核端序号仍停在 {review2.next_seq}（未重复消耗）")
    svc = svc2
    review = review2

    # ------------------------------------------------------------ 教师校正
    banner("4. 教师校正审核端的新答案，旧答复不变")
    digest_before = answers_digest(review)
    review.set_policy({"default": 0, "table": {"1": 2, "2": 1}})
    print(f"  校正后策略 v{review.policy_version}: {review.policy}")
    assert answers_digest(review) == digest_before, "旧答复一字未改"
    print("  已落盘的全部旧答复逐字节未变 ✓")

    # ------------------------------------------------------------ 运行 D
    banner("5. 运行 D：独立新运行拿当前答复；按先前返回值决定是否再查")
    rec_d = svc.start_run(prog, paint=PAINT, run_id="D")
    assert rec_d["status"] == "success", rec_d["error"]
    show_reads(rec_d)
    show_canvas(rec_d)
    assert rec_d["reads"][1]["value"] == 2, "新运行拿当前答复"
    assert len(rec_d["reads"]) == 2, "半径 2 < 5 ⇒ 程序决定不再做第二次查询"
    print("  程序基于先前返回值（2<5）跳过了第二次查询 ✓")

    # ------------------------------------------------------------ 离线重放
    banner("6. 旧成品离线可核重放（不访问原审核服务）")
    res = verify_record(rec_a)   # 校验器只拿到记录，无审核端、无电话钟
    assert res.ok, res.errors
    print("  核验通过：重放输出与记录完全一致")
    print(f"  重放画布散列 = {hashlib.sha256(json.dumps(res.replayed_rows).encode()).hexdigest()[:16]}...")

    # ------------------------------------------------------------ 伪造
    banner("7. 伪造答复 → 阅览员可见差异")
    forged = copy.deepcopy(rec_a)
    forged["reads"][1]["value"] = 2   # 把“太阳半径=6”伪造成 2
    res_f = verify_record(forged)
    assert not res_f.ok
    print("  核验失败，差异如下：")
    for e in res_f.errors:
        print(f"    - {e}")
    d = diff_records(rec_a, forged)
    print(f"  记录对比: {d['read_diffs'][0]}")
    n = sum(1 for y in range(32) for x in range(32)
            if rec_a["canvas"][y][x] != res_f.replayed_rows[y][x])
    print(f"  伪造记录重放出的画布与原件不同的像素数: {n}"
          "（伪造答复 ⇒ 重放输出改变，无处遁形）")

    # ------------------------------------------------------------ 遗漏
    banner("8. 遗漏答复 → 阅览员可见差异")
    omitted = copy.deepcopy(rec_a)
    del omitted["reads"][2]           # 抹掉第二次查询的答复
    res_o = verify_record(omitted)
    assert not res_o.ok
    print("  核验失败，差异如下：")
    for e in res_o.errors:
        print(f"    - {e}")

    banner("9. 两块磁盘上的文件")
    for d in (REVIEW_DIR, RUN_DIR):
        print(f"  {d}/")
        for p in sorted(d.rglob("*")):
            if p.is_file():
                print(f"    {p.relative_to(d)}")

    print("\n全部演示断言通过 ✓")


if __name__ == "__main__":
    main()
