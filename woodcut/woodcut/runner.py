"""数字雕版运行服务（独立磁盘）。

- 学员提交程序（纯数据指令集），运行服务解释执行并出图；
- 运行中的一切外部读取（审核端查询、电话钟）按序计入运行记录，
  每条读取落盘后才继续 —— 已消耗序号的查询不会因崩溃而丢失记录；
- 成功出图的记录固定：画布、经过的读操作、读到的值；
- 失败运行可恢复（resume）：确定性重放前段记录（不重新消耗序号），
  从断点之后继续实况执行；回包丢失的查询凭 req_id 在审核端去重，
  拿到原回答，同一逻辑查询绝不再次消耗序号；
- 另一次独立新运行使用新的 run_id，自然拿到审核端当前答复。
"""

import json
import os
from pathlib import Path

from .canvas import Canvas
from .program import Interpreter, ProgramError, validate_program
from .records import (canvas_hash, chain_hash, compute_record_hash,
                      initial_chain, program_hash)
from .transport import PacketLost

DEFAULT_PAINT = [36, 90, 200, 150]  # 服务器给的颜料替换号（默认调色板）


class _LiveReader:
    """实况读取回调：先重放记录中已有的读取，再实况读取并立即落盘。"""

    def __init__(self, service, record):
        self.service = service
        self.record = record
        self.entries = record["reads"]
        self.idx = 0
        self.prev_chain = self.entries[-1]["chain"] if self.entries \
            else initial_chain(record["run_id"])

    def read(self, kind, key):
        if self.idx < len(self.entries):
            # 续跑：该读取在失败前已完成并记录，直接沿用原值（不再消耗序号）
            e = self.entries[self.idx]
            self.idx += 1
            if e["kind"] != kind or (kind == "query" and e.get("key") != key):
                raise ProgramError(
                    f"续跑时第 {self.idx - 1} 次读取与既有记录不符，记录可能被改动")
            return e["value"]

        if kind == "clock":
            core = {"kind": "clock", "value": int(self.service.clock.now())}
        else:
            req = f'{self.record["run_id"]}:{self.idx}'
            resp = self._query_with_retry(req, key)
            core = {"kind": "query", "key": int(key), "req": req,
                    "seq": resp["seq"], "value": int(resp["answer"])}
        core["chain"] = chain_hash(self.prev_chain, core)
        self.prev_chain = core["chain"]
        self.entries.append(core)
        self.idx += 1
        self.service._persist(self.record)  # 已消耗序号的读取立即落盘
        return core["value"]

    def _query_with_retry(self, req, key):
        attempts = self.service.max_retries + 1
        for i in range(attempts):
            try:
                return self.service.transport.query(req, key)
            except PacketLost:
                if i == attempts - 1:
                    raise


class RunService:
    def __init__(self, disk_dir, transport, clock,
                 width=32, height=32, palette=256, max_retries=1):
        self.dir = Path(disk_dir)
        self.runs_dir = self.dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.dir / "state.json"
        if self.state_path.exists():
            self.state = json.loads(self.state_path.read_text(encoding="utf-8"))
        else:
            self.state = {"run_counter": 0}
            self._save_state()
        self.transport = transport
        self.clock = clock
        self.width = int(width)
        self.height = int(height)
        self.palette = int(palette)
        self.max_retries = int(max_retries)

    # ------------------------------------------------------------ 对外操作

    def start_run(self, program, paint=None, run_id=None):
        """发起一次独立新运行（拿审核端当前答复）。"""
        validate_program(program)
        if paint is None:
            paint = list(DEFAULT_PAINT)
        paint = [int(v) for v in paint]
        if run_id is None:
            self.state["run_counter"] += 1
            run_id = f'run-{self.state["run_counter"]:04d}'
            self._save_state()
        if (self.runs_dir / f"{run_id}.json").exists():
            raise ValueError(f"运行号已存在: {run_id}")
        record = {
            "run_id": run_id,
            "program": program,
            "program_hash": program_hash(program),
            "params": {"paint": paint, "width": self.width,
                       "height": self.height, "palette": self.palette},
            "reads": [],
            "status": "running",
            "error": None,
            "canvas": None,
            "canvas_hash": None,
        }
        return self._execute(record)

    def resume_run(self, run_id):
        """恢复一次失败的出图。

        确定性重放失败前已记录的读取（沿用原回答、原电话钟取值，
        同一逻辑查询不再消耗序号），随后继续实况执行。
        """
        record = self.get_record(run_id)
        if record["status"] == "success":
            return record  # 已成功，无需恢复
        record["status"] = "running"
        record["error"] = None
        return self._execute(record)

    def get_record(self, run_id):
        path = self.runs_dir / f"{run_id}.json"
        if not path.exists():
            raise KeyError(f"无此运行: {run_id}")
        return json.loads(path.read_text(encoding="utf-8"))

    def list_runs(self):
        return sorted(p.stem for p in self.runs_dir.glob("*.json"))

    # ------------------------------------------------------------ 执行

    def _execute(self, record):
        p = record["params"]
        canvas = Canvas(p["width"], p["height"], p["palette"])
        reader = _LiveReader(self, record)
        interp = Interpreter(record["program"], canvas, p["paint"], reader.read)
        try:
            interp.run()
        except PacketLost as e:
            record["status"] = "failed"
            record["error"] = f"审核端回包丢失: {e}"
        except ProgramError as e:
            record["status"] = "failed"
            record["error"] = str(e)
        else:
            record["status"] = "success"
            record["error"] = None
            record["canvas"] = canvas.to_rows()
            record["canvas_hash"] = canvas_hash(record["canvas"])
        self._persist(record)
        return record

    # ------------------------------------------------------------ 持久化

    def _persist(self, record):
        record["record_hash"] = compute_record_hash(record)
        tmp = self.runs_dir / f'{record["run_id"]}.tmp'
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        os.replace(tmp, self.runs_dir / f'{record["run_id"]}.json')

    def _save_state(self):
        tmp = self.dir / "state.tmp"
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        os.replace(tmp, self.state_path)
