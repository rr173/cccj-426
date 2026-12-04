"""学生程序：给定的简单有限指令集。

程序是纯数据（JSON），解释器绝不 eval/exec 用户内容 —— 禁止运行用户上传代码。
有限性保障：指令条数上限、寄存器数量固定、repeat 单次次数上限、子程序嵌套
深度上限、全局步数上限。任何程序都在有限步内停下（成功或失败）。
"""

MAX_STEPS = 100_000   # 单次运行最多执行的指令条数
MAX_DEPTH = 8         # 子程序嵌套调用最大深度
MAX_REPEAT = 1_000    # repeat 单次最大次数
NUM_REGS = 16         # 整数寄存器数量 r0..r15
MAX_INSTRS = 5_000    # 程序最大指令条数

ARITH_FNS = ("add", "sub", "mul", "div", "mod", "min", "max")
COND_FNS = ("eq", "ne", "lt", "le", "gt", "ge")

_OPS = ("set", "add", "fill", "copy", "mov", "arith",
        "paint", "clock", "query", "if", "repeat", "call")

_FIELDS = {
    "set":    {"op", "x", "y", "color"},
    "add":    {"op", "x", "y", "delta"},
    "fill":   {"op", "x0", "y0", "x1", "y1", "color"},
    "copy":   {"op", "sx", "sy", "dx", "dy", "w", "h"},
    "mov":    {"op", "dst", "src"},
    "arith":  {"op", "dst", "fn", "a", "b"},
    "paint":  {"op", "dst", "slot"},
    "clock":  {"op", "dst"},
    "query":  {"op", "dst", "key"},
    "if":     {"op", "cond", "then", "else"},
    "repeat": {"op", "count", "body"},
    "call":   {"op", "name"},
}


class ProgramError(Exception):
    """程序不合法或触发运行限制。"""


# ---------------------------------------------------------------- 校验

def _is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def _validate_expr(node, where):
    if _is_int(node):
        return
    if isinstance(node, dict) and len(node) == 1:
        (k, v), = node.items()
        if k == "lit" and _is_int(v):
            return
        if k == "reg" and _is_int(v) and 0 <= v < NUM_REGS:
            return
        if k == "neg":
            _validate_expr(v, where)
            return
        if k in ARITH_FNS and isinstance(v, list) and len(v) == 2:
            _validate_expr(v[0], where)
            _validate_expr(v[1], where)
            return
    raise ProgramError(f"非法表达式 @{where}: {node!r}")


def _validate_reg_field(instr, where):
    dst = instr.get("dst")
    if not _is_int(dst) or not 0 <= dst < NUM_REGS:
        raise ProgramError(f"非法寄存器 @{where}: {dst!r}")


def _validate_block(block, subs, where, budget):
    if not isinstance(block, list):
        raise ProgramError(f"指令块必须是列表 @{where}")
    for i, instr in enumerate(block):
        budget[0] += 1
        if budget[0] > MAX_INSTRS:
            raise ProgramError("程序过大（指令条数超限）")
        _validate_instr(instr, subs, f"{where}[{i}]", budget)


def _validate_instr(instr, subs, where, budget):
    if not isinstance(instr, dict) or "op" not in instr:
        raise ProgramError(f"指令必须是含 op 的对象 @{where}")
    op = instr["op"]
    if op not in _OPS:
        raise ProgramError(f"未知指令 {op!r} @{where}（只允许给定的有限指令集）")
    extra = set(instr) - _FIELDS[op]
    if extra:
        raise ProgramError(f"指令 {op} 含多余字段 {sorted(extra)} @{where}")

    def exprs(*names):
        for n in names:
            if n not in instr:
                raise ProgramError(f"指令 {op} 缺少字段 {n} @{where}")
            _validate_expr(instr[n], where)

    if op == "set":
        exprs("x", "y", "color")
    elif op == "add":
        exprs("x", "y", "delta")
    elif op == "fill":
        exprs("x0", "y0", "x1", "y1", "color")
    elif op == "copy":
        exprs("sx", "sy", "dx", "dy", "w", "h")
    elif op == "mov":
        _validate_reg_field(instr, where)
        exprs("src")
    elif op == "arith":
        _validate_reg_field(instr, where)
        if instr.get("fn") not in ARITH_FNS:
            raise ProgramError(f"非法算术操作 @{where}: {instr.get('fn')!r}")
        exprs("a", "b")
    elif op == "paint":
        _validate_reg_field(instr, where)
        exprs("slot")
    elif op == "clock":
        _validate_reg_field(instr, where)
    elif op == "query":
        _validate_reg_field(instr, where)
        exprs("key")
    elif op == "if":
        cond = instr.get("cond")
        if not isinstance(cond, dict) or set(cond) != {"fn", "a", "b"} \
                or cond.get("fn") not in COND_FNS:
            raise ProgramError(f"非法条件 @{where}: {cond!r}")
        _validate_expr(cond["a"], where)
        _validate_expr(cond["b"], where)
        if "then" not in instr:
            raise ProgramError(f"if 缺少 then @{where}")
        _validate_block(instr["then"], subs, where + ".then", budget)
        if "else" in instr:
            _validate_block(instr["else"], subs, where + ".else", budget)
    elif op == "repeat":
        exprs("count")
        if "body" not in instr:
            raise ProgramError(f"repeat 缺少 body @{where}")
        _validate_block(instr["body"], subs, where + ".body", budget)
    elif op == "call":
        name = instr.get("name")
        if not isinstance(name, str) or name not in subs:
            raise ProgramError(f"未知子程序 @{where}: {name!r}")


def validate_program(prog):
    """校验程序结构与指令集合法性；不合法时抛 ProgramError。"""
    if not isinstance(prog, dict):
        raise ProgramError("程序必须是对象")
    extra = set(prog) - {"name", "main", "subs"}
    if extra:
        raise ProgramError(f"程序含多余顶层字段: {sorted(extra)}")
    if "main" not in prog:
        raise ProgramError("程序缺少 main")
    subs = prog.get("subs", {})
    if not isinstance(subs, dict) or not all(isinstance(k, str) for k in subs):
        raise ProgramError("subs 必须是 {名字: 指令块}")
    budget = [0]
    _validate_block(prog["main"], subs, "main", budget)
    for name, body in subs.items():
        _validate_block(body, subs, f"subs.{name}", budget)


# ---------------------------------------------------------------- 解释器

def _tdiv(a, b):
    """向零取整除法；b 为 0 时定义为 0（保证确定性、不崩溃）。"""
    if b == 0:
        return 0
    q = abs(a) // abs(b)
    return q if (a < 0) == (b < 0) else -q


def _tmod(a, b):
    if b == 0:
        return 0
    return a - _tdiv(a, b) * b


class Interpreter:
    """确定性解释器。所有外部读取都经过 read(kind, key) 回调：

    - read("query", key) -> int   向审核端查询一个数字（消耗查询序号）
    - read("clock", None) -> int  读整数电话钟
    运行服务与校验器各自提供该回调，从而实现 实况 / 续跑 / 重放 三种模式。
    """

    def __init__(self, program, canvas, paint, read):
        self.program = program
        self.canvas = canvas
        self.paint = [int(v) for v in paint]
        self.read = read
        self.regs = [0] * NUM_REGS
        self.steps = 0

    def run(self):
        self._block(self.program["main"], 0)

    def _reg(self, i):
        if not _is_int(i) or not 0 <= i < NUM_REGS:
            raise ProgramError(f"非法寄存器: {i!r}")
        return i

    def _eval(self, node):
        if _is_int(node):
            return node
        if isinstance(node, dict) and len(node) == 1:
            (k, v), = node.items()
            if k == "lit":
                return int(v)
            if k == "reg":
                return self.regs[self._reg(v)]
            if k == "neg":
                return -self._eval(v)
            if k in ARITH_FNS and isinstance(v, list) and len(v) == 2:
                a = self._eval(v[0])
                b = self._eval(v[1])
                if k == "add":
                    return a + b
                if k == "sub":
                    return a - b
                if k == "mul":
                    return a * b
                if k == "div":
                    return _tdiv(a, b)
                if k == "mod":
                    return _tmod(a, b)
                if k == "min":
                    return min(a, b)
                if k == "max":
                    return max(a, b)
        raise ProgramError(f"非法表达式: {node!r}")

    def _block(self, block, depth):
        for instr in block:
            self._instr(instr, depth)

    def _instr(self, instr, depth):
        self.steps += 1
        if self.steps > MAX_STEPS:
            raise ProgramError("步数超限（程序不终止）")
        op = instr["op"]
        ev = self._eval

        if op == "set":
            self.canvas.set(ev(instr["x"]), ev(instr["y"]), ev(instr["color"]))
        elif op == "add":
            self.canvas.add(ev(instr["x"]), ev(instr["y"]), ev(instr["delta"]))
        elif op == "fill":
            self.canvas.fill(ev(instr["x0"]), ev(instr["y0"]),
                             ev(instr["x1"]), ev(instr["y1"]), ev(instr["color"]))
        elif op == "copy":
            self.canvas.copy(ev(instr["sx"]), ev(instr["sy"]), ev(instr["dx"]),
                             ev(instr["dy"]), ev(instr["w"]), ev(instr["h"]))
        elif op == "mov":
            self.regs[self._reg(instr["dst"])] = ev(instr["src"])
        elif op == "arith":
            self.regs[self._reg(instr["dst"])] = ev(
                {instr["fn"]: [instr["a"], instr["b"]]})
        elif op == "paint":
            slot = ev(instr["slot"])
            self.regs[self._reg(instr["dst"])] = \
                self.paint[slot] if 0 <= slot < len(self.paint) else 0
        elif op == "clock":
            self.regs[self._reg(instr["dst"])] = int(self.read("clock", None))
        elif op == "query":
            self.regs[self._reg(instr["dst"])] = int(self.read("query", ev(instr["key"])))
        elif op == "if":
            cond = instr["cond"]
            a = ev(cond["a"])
            b = ev(cond["b"])
            fn = cond["fn"]
            ok = {"eq": a == b, "ne": a != b, "lt": a < b,
                  "le": a <= b, "gt": a > b, "ge": a >= b}[fn]
            self._block(instr["then"] if ok else instr.get("else", []), depth)
        elif op == "repeat":
            n = ev(instr["count"])
            if n < 0:
                n = 0
            if n > MAX_REPEAT:
                raise ProgramError("repeat 次数超限")
            for _ in range(n):
                self._block(instr["body"], depth)
        elif op == "call":
            if depth + 1 > MAX_DEPTH:
                raise ProgramError("子程序嵌套深度超限")
            name = instr["name"]
            sub = self.program.get("subs", {}).get(name)
            if sub is None:
                raise ProgramError(f"未知子程序: {name!r}")
            self._block(sub, depth + 1)
        else:
            raise ProgramError(f"未知指令: {op!r}")
