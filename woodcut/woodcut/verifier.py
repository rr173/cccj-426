"""离线可核重放校验器（阅览员工具）。

只依赖运行记录本身：不需要访问原审核服务，也不需要电话钟。
- 重放程序，读操作严格取自记录，核对“问题”是否一致；
- 重算链式校验和、画布散列、整体 record_hash；
- 伪造答复 → 重放画布与记录画布不符、链式校验和断裂；
- 遗漏答复 → 程序请求的读取与记录对不上（缺失或错位）。
差异会以可读形式列出，阅览员能直接看出问题所在。
"""

import json
from pathlib import Path

from .canvas import Canvas
from .program import Interpreter, ProgramError, validate_program
from .records import (canvas_hash, chain_hash, compute_record_hash,
                      entry_core, initial_chain, program_hash)


class RecordMismatch(Exception):
    """程序请求的读取与记录不符。"""


class VerifyResult:
    def __init__(self, errors, notes, replayed_rows):
        self.errors = errors
        self.notes = notes
        self.replayed_rows = replayed_rows

    @property
    def ok(self):
        return not self.errors

    def __bool__(self):
        return self.ok


class _ReplayReader:
    def __init__(self, entries):
        self.entries = entries
        self.idx = 0

    def read(self, kind, key):
        if self.idx >= len(self.entries):
            raise RecordMismatch(
                f"程序请求第 {self.idx} 次读取（{kind} key={key}），"
                f"但记录只有 {len(self.entries)} 条 —— 记录遗漏了答复")
        e = self.entries[self.idx]
        if e["kind"] != kind or (kind == "query" and e.get("key") != key):
            raise RecordMismatch(
                f"第 {self.idx} 次读取不符：程序请求 {kind} key={key}，"
                f"记录却是 {e['kind']} key={e.get('key')} —— 记录被改动或有遗漏")
        self.idx += 1
        return e["value"]


def _cell_diffs(a_rows, b_rows, limit=8):
    diffs = []
    total = 0
    for y in range(max(len(a_rows), len(b_rows))):
        ra = a_rows[y] if y < len(a_rows) else []
        rb = b_rows[y] if y < len(b_rows) else []
        for x in range(max(len(ra), len(rb))):
            va = ra[x] if x < len(ra) else None
            vb = rb[x] if x < len(rb) else None
            if va != vb:
                total += 1
                if len(diffs) < limit:
                    diffs.append((x, y, va, vb))
    return total, diffs


def verify_record(record):
    """核验一份运行记录。返回 VerifyResult。"""
    errors = []
    notes = []
    replayed = None

    try:
        validate_program(record["program"])
    except (ProgramError, KeyError, TypeError) as e:
        return VerifyResult([f"程序不合法: {e}"], notes, None)

    if program_hash(record["program"]) != record.get("program_hash"):
        errors.append("program_hash 与程序内容不符")

    # 链式校验和：任何一条读记录被改动都会断裂
    prev = initial_chain(record["run_id"])
    for i, e in enumerate(record["reads"]):
        want = chain_hash(prev, e)
        if e.get("chain") != want:
            errors.append(f"读记录 #{i} 的链式校验和不符（该条或其前文被改动）")
        prev = e.get("chain", want)

    if record["status"] != "success":
        notes.append("该记录是失败运行：仅校验读记录链与整体散列，不重放画布")
    else:
        p = record["params"]
        canvas = Canvas(p["width"], p["height"], p["palette"])
        reader = _ReplayReader(record["reads"])
        try:
            Interpreter(record["program"], canvas, p["paint"], reader.read).run()
            replayed = canvas.to_rows()
        except (RecordMismatch, ProgramError) as e:
            errors.append(f"重放失败: {e}")
        if replayed is not None:
            if reader.idx < len(record["reads"]):
                errors.append(
                    f"记录多出 {len(record['reads']) - reader.idx} 条程序未使用的"
                    f"读记录（首条多余 #{reader.idx}）—— 可能夹带或错位")
            if replayed != record["canvas"]:
                total, diffs = _cell_diffs(record["canvas"], replayed)
                detail = "; ".join(f"({x},{y}) 记录={a} 重放={b}"
                                   for x, y, a, b in diffs)
                errors.append(
                    f"重放画布与记录画布不符，共 {total} 处像素不同: {detail}"
                    + (" ..." if total > len(diffs) else ""))
        if canvas_hash(record["canvas"]) != record.get("canvas_hash"):
            errors.append("canvas_hash 与记录画布不符")

    if compute_record_hash(record) != record.get("record_hash"):
        errors.append("record_hash 校验失败（记录整体被改动）")

    return VerifyResult(errors, notes, replayed)


def diff_records(a, b):
    """对比两份记录（如原件与被质疑件），列出可读差异。"""
    out = {"run_ids": (a.get("run_id"), b.get("run_id")),
           "read_diffs": [], "canvas_diff_count": 0, "canvas_diffs": []}
    ra, rb = a.get("reads", []), b.get("reads", [])
    for i in range(max(len(ra), len(rb))):
        if i >= len(ra):
            out["read_diffs"].append(f"#{i}: 仅后者存在 {entry_core(rb[i])}")
        elif i >= len(rb):
            out["read_diffs"].append(f"#{i}: 仅前者存在 {entry_core(ra[i])}")
        elif entry_core(ra[i]) != entry_core(rb[i]):
            out["read_diffs"].append(
                f"#{i}: 前者={entry_core(ra[i])} 后者={entry_core(rb[i])}")
    ca, cb = a.get("canvas"), b.get("canvas")
    if ca and cb:
        total, diffs = _cell_diffs(ca, cb)
        out["canvas_diff_count"] = total
        out["canvas_diffs"] = diffs
    out["record_hash_equal"] = a.get("record_hash") == b.get("record_hash")
    return out


def main(argv):
    if len(argv) < 2:
        print("用法: python3 -m woodcut <运行记录.json> [...]")
        return 2
    rc = 0
    for path in argv[1:]:
        record = json.loads(Path(path).read_text(encoding="utf-8"))
        res = verify_record(record)
        print(f"{path}: {'OK 核验通过' if res.ok else 'FAIL 核验失败'}")
        for n in res.notes:
            print(f"  提示: {n}")
        for e in res.errors:
            print(f"  差异: {e}")
        if not res.ok:
            rc = 1
    return rc
