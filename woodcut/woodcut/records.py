"""运行记录的规范化与散列工具。

记录自证结构：
- 每条读记录带链式校验和 chain（前一条的 chain 参与计算），改动任何一条都会被发现；
- record_hash 覆盖 run_id / program_hash / params / reads / status / canvas_hash，
  是整份记录的“指纹”，可对外公布锚定，事后比对即可看出记录是否被改动。
"""

import hashlib
import json

GENESIS = "woodcut-run-v1"


def canonical(obj):
    """确定性 JSON 序列化（键排序、紧凑分隔符）。"""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256hex(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def program_hash(program):
    return sha256hex(canonical(program))


def canvas_hash(rows):
    return sha256hex(canonical(rows))


def entry_core(entry):
    """读记录中参与链式校验和的部分（不含 chain 自身）。"""
    return {k: v for k, v in entry.items() if k != "chain"}


def initial_chain(run_id):
    return sha256hex(f"{GENESIS}|{run_id}")


def chain_hash(prev_chain, entry):
    return sha256hex(prev_chain + "|" + canonical(entry_core(entry)))


def compute_record_hash(record):
    return sha256hex(canonical({
        "run_id": record["run_id"],
        "program_hash": record["program_hash"],
        "params": record["params"],
        "reads": record["reads"],
        "status": record["status"],
        "error": record["error"],
        "canvas_hash": record["canvas_hash"],
    }))
