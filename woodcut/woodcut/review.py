"""教师独立的模拟审核端（独立磁盘）。

核心语义：
- 每次“实际作答”永久消耗一个查询序号 seq（单调递增，消耗了就不回收）；
- 回答先持久化到 append-only 的 answers.jsonl，再返回 —— 因此可以模拟
  “审核实际作答而回包丢失”：答复已落盘，但客户端没收到；
- 客户端为同一运行中的同一逻辑查询携带固定 req_id（run_id:读序号），
  审核端按 req_id 幂等去重：重发返回原回答，不再消耗新序号；
- 教师可随时更换/校正答复策略（volatile），只影响将来的回答，
  已落盘的旧答复一字不改。
"""

import json
import os
from pathlib import Path


class ReviewService:
    def __init__(self, disk_dir):
        self.dir = Path(disk_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.answers_path = self.dir / "answers.jsonl"
        self.state_path = self.dir / "state.json"

        self.answers = {}  # seq -> 答复记录
        self.reqs = {}     # req_id -> seq
        if self.answers_path.exists():
            for line in self.answers_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    rec = json.loads(line)
                    self.answers[rec["seq"]] = rec
                    self.reqs[rec["req_id"]] = rec["seq"]

        if self.state_path.exists():
            st = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.next_seq = int(st["next_seq"])
            self.policy_version = int(st["policy_version"])
            self.policy = st["policy"]
        else:
            self.next_seq = 1
            self.policy_version = 1
            self.policy = {"default": 0, "table": {}}
            self._save_state()
        if self.answers:
            self.next_seq = max(self.next_seq, max(self.answers) + 1)

    # ------------------------------------------------------------ 查询

    def query(self, req_id, key):
        """处理一次查询。返回 {seq, req_id, key, answer, policy_version}。"""
        key = int(key)
        if req_id in self.reqs:
            # 同一逻辑查询重发（回包丢失后的重试 / 失败运行的恢复）：
            # 返回原回答，不再消耗序号。
            return dict(self.answers[self.reqs[req_id]])
        seq = self.next_seq
        rec = {
            "seq": seq,
            "req_id": req_id,
            "key": key,
            "answer": self._answer(key),
            "policy_version": self.policy_version,
        }
        # 先落盘（实际作答即永久消耗序号），再返回。
        with open(self.answers_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        self.answers[seq] = rec
        self.reqs[req_id] = seq
        self.next_seq = seq + 1
        self._save_state()
        return dict(rec)

    def _answer(self, key):
        return int(self.policy.get("table", {}).get(
            str(key), self.policy.get("default", 0)))

    # ------------------------------------------------------------ 教师操作

    def set_policy(self, policy):
        """教师校正答复策略：只影响将来的回答，不改变已落盘的旧答复。"""
        if not isinstance(policy, dict):
            raise ValueError("策略必须是对象")
        self.policy = {
            "default": int(policy.get("default", 0)),
            "table": {str(k): int(v) for k, v in policy.get("table", {}).items()},
        }
        self.policy_version += 1
        self._save_state()

    # ------------------------------------------------------------ 审计

    def get_by_seq(self, seq):
        rec = self.answers.get(int(seq))
        return dict(rec) if rec else None

    def get_by_req(self, req_id):
        seq = self.reqs.get(req_id)
        return dict(self.answers[seq]) if seq is not None else None

    def all_answers(self):
        return [dict(self.answers[s]) for s in sorted(self.answers)]

    def _save_state(self):
        tmp = self.dir / "state.tmp"
        tmp.write_text(json.dumps({
            "next_seq": self.next_seq,
            "policy_version": self.policy_version,
            "policy": self.policy,
        }, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.state_path)
