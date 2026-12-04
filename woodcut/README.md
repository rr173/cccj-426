# 木刻设计课 · 数字雕版运行服务

学员提交一组**可顺序及嵌套调用的简单指令**（纯数据 JSON，非代码），运行服务在
**有限大小的整点画布**上解释执行并出图。程序可取服务器给的**颜料替换号**与
**整数电话钟**，可向教师独立的**模拟审核端**查询数字并据以改画。每次成功出图
都会产出一份**自包含运行记录**，固定画布、经过的读操作与读到的值，支持事后
**离线可核重放**与**伪造/遗漏检测**。

## 运行

```bash
cd woodcut                # 本目录
python3 demo.py           # 端到端演示全部关键语义（含 ASCII 出图）
python3 tests.py          # 22 个单元测试
python3 -m woodcut demo_data/run_disk/runs/A.json   # 阅览员离线核验某份记录

# 工坊排产后端（在现有出图服务之上新增，独立磁盘）
python3 demo_scheduling.py     # 排产端到端演示（确认/报废/领料/重启）
python3 tests_scheduling.py    # 42 个排产单元测试（含 HTTP 与并发）
python3 -m woodcut.scheduling.api --disk demo_data/scheduling_disk \
        --runs demo_data/run_disk/runs --port 8080   # HTTP 入口
```

仅依赖 Python 3 标准库。

## 需求 → 机制对照

| 需求 | 机制 |
|---|---|
| 简单有限指令集、禁止运行用户代码 | 程序是 JSON 数据；`program.py` 只认 12 种指令，字段白名单校验，绝不 eval/exec；步数/深度/循环/寄存器均有上限，保证有限终止 |
| 顺序与嵌套调用 | `call`（子程序，深度≤8）、`repeat`（≤1000 次）、`if` 条件块 |
| 颜料替换号、整数时钟 | `paint` 指令读服务器给的替换号（作为运行参数固定进记录）；`clock` 指令读电话钟，取值计入读记录 |
| 向审核端查询数字并改画 | `query` 指令把审核端答复写入寄存器，后续指令据以作画 |
| 教师在运行中更换挥发的答复 | 审核端答复策略 volatile，每次查询按**当前**策略作答（demo 第 2 节演示运行中改策略） |
| 每次实际回答永久消耗一个查询序号 | 审核端 `seq` 单调递增，答复先落盘 append-only 日志再返回；消耗了就不回收 |
| 成功出图固定画布/读操作/读到的值 | 运行记录含画布全量、`reads` 列表（kind/key/seq/value）、链式校验和与 `record_hash` |
| 恢复失败出图：延续已消耗序号的查询和原回答 | 每条读取落盘后才继续；恢复时确定性重放既有读取（不再消耗序号），断点后继续实况执行 |
| 同一逻辑查询不得再次消耗序号 | 逻辑查询的幂等键 `req_id = run_id:读序号`，审核端按 req_id 去重返回原回答 |
| 审核实际作答而回包丢失 | `LossyTransport` 在审核端落盘后丢弃回包；重试/恢复凭 req_id 拿到原回答 |
| 独立新运行拿当前答复 | 新 run_id ⇒ 新 req_id ⇒ 按当前策略作答、消耗新序号 |
| 旧成品离线可核重放 | `verifier.py` 只读记录：重放程序、读操作取自记录，输出与记录画布逐像素比对 |
| 阅览员看出伪造或遗漏 | 链式校验和断裂、读取序列错位/缺失、重放画布不符、`record_hash` 不符，均逐条列出差异 |
| 电话钟取值也要记录 | `clock` 读取与查询一样进入 `reads` 并参与链式校验和 |
| 教师校正新答案不改旧答复 | `set_policy` 只换策略（版本号+1），answers.jsonl 一字不改（demo 第 4 节逐字节比对） |
| 运行服务与审核台各自磁盘 | `run_disk/`（runs/*.json）与 `review_disk/`（answers.jsonl + state.json）分离，各自可独立重启恢复 |
| 测试程序按先前返回值决定是否再查 | `if` 读取寄存器中的查询结果，条件执行下一次 `query`（demo 第 5 节：答复 2<5 时跳过第二次查询） |

## 指令集（`woodcut/program.py`）

画布指令：`set` `add` `fill` `copy`（越界自动裁剪，颜色对色域取模）
寄存器：`mov` `arith`（add/sub/mul/div/mod/min/max，除零定义为 0）
外部输入：`paint`（颜料替换号）`clock`（电话钟）`query`（审核端查询）
控制流：`if`（eq/ne/lt/le/gt/ge）`repeat`（有界）`call`（嵌套子程序）

表达式：整数字面量、`{"reg":n}`、`{"neg":e}`、`{"add":[e,e]}` 等二元运算。
寄存器固定 16 个；程序总指令数、执行步数均有上限。

## 运行记录格式（`run_disk/runs/<run_id>.json`）

```json
{
  "run_id": "A",
  "program": { ... },                // 自包含，重放不依赖外部
  "program_hash": "...",
  "params": {"paint": [36,90,200,150], "width": 32, "height": 32, "palette": 256},
  "reads": [
    {"kind": "clock", "value": 1700000007, "chain": "..."},
    {"kind": "query", "key": 1, "req": "A:1", "seq": 1, "value": 6, "chain": "..."}
  ],
  "status": "success", "error": null,
  "canvas": [[...]], "canvas_hash": "...",
  "record_hash": "..."               // 覆盖以上全部关键字段，可对外公布锚定
}
```

## 故障与恢复语义

- 运行中任何异常（回包丢失、步数超限等）→ 记录标记 `failed`，已消耗序号的
  读取已落盘；
- `resume_run(run_id)` 从头确定性重放：既有读取直接沿用记录值（程序路径因此
  与失败前完全一致），第一条未记录的读取才实况执行；若该查询当时已消耗序号
  但回包丢失，审核端凭同一 req_id 返回原回答；
- 恢复可跨进程重启：两个服务各自从自己的磁盘恢复状态。

## 边界与说明

- 传输层为可替换接口：默认进程内直连 + 丢包模拟；换成 HTTP 等真实网络不改变
  幂等与序号语义；
- 记录的自证能力来自散列链与 `record_hash`：改动任何已固定内容都会被核验发现。
  若需抵御“整份记录重做”，应将 `record_hash` 向阅览员公布锚定（或再加签名）；
- 除零、越界、负数循环次数等都有确定定义，程序行为只取决于程序本身、颜料
  替换号与记录中的读取值 —— 这是可核重放的基础。

---

# 工坊排产后端（`woodcut.scheduling`）

木刻课成品交工坊印制。排产服务挂载在现有出图服务之上：订单**引用一份已有的
成功出图记录**，用成品的**实际画布尺寸**与画布上**不同的非零色号数**判定印机
能否承接。排产服务使用自己的磁盘（单文件 `scheduling_state.json` 原子落盘），
与出图服务、审核端的磁盘相互独立，状态跨进程重启保留。

## 领域与硬约束

- **纸批** `PaperBatch`：纸类、总张数/剩余张数、最早可用班次；库管可报废其
  剩余纸张（已领用的不受影响）。
- **印机开放班次** `PressShift`：某台印机某班次的连续编号作业格（1..N，每班
  ≤12）、允许纸类、最大画布宽/高、最大非零色号数。
- **订单** `Order`：引用 `run_id`，给印数（每份印品用一张纸）、可用纸类、
  可接受起止班次（含两端）、所需作业格数。
- 整单必须**用同一纸批**、在**一台印机的同一班次**占用**足量连续作业格**；
  纸类须同时被订单/纸批/班次接受；纸批最早班次 ≤ 排产班次；成品规格 ≤ 班次
  上限；纸张与格位都不能超用。
- 规模上限：同时 ≤12 张待领料单、≤8 个可用纸批、3 台印机各 4 个开放班次、
  每班 ≤12 格。

## 关键语义 → 机制

| 语义 | 机制 |
|---|---|
| 只确认真正排得下的单 | `submit_order` 调回溯求解器，仅当“现有待领料单 + 新单”**同时**可排才置 `active`，否则置 `released`（可查、补货不自动恢复） |
| 待领料单可换纸批/机位 | 求解器把全部待领料单一起重排，不固定旧承诺；已领料锁机的占用作为固定硬约束只绕开不改 |
| 随时看到可执行排产 | `schedule()` 给出每单的纸批/印机/班次/连续格，及每批纸的已领/预留/可用、每格属主与锁定标记 |
| 报废必须生效 | `scrap_paper_batch` 立即标记报废并清零剩余；触发保全重排 |
| 无法保全时按确认先后逐单优先 | `_replan` 按 `seq` 逐单尝试：仅当加入该单后仍能排下所有已保留单才保留，否则解除该单 |
| 领料只在实际可用且别人仍排得下时兑现 | `pickup` 先校验纸类/窗口/最早班次/规格/格位/纸张，再把本次占用当固定占用求解其余单；通过才扣纸锁格 |
| 领料请求幂等、换安排拒绝 | 按 `order_id` 存请求指纹：相同请求返回原结果（不重复扣纸），不同安排直接拒绝 |
| 锁机结果永久固定 | fulfillment 落盘；后续重排/报废不改写，已用纸张与格位不重新释放 |
| 并发结果对应某个串行顺序、查询只见完整状态 | 所有入口在同一把可重入锁内原子办理，每次办理整体原子落盘 |
| 跨重启保留 | 构造时从 `scheduling_state.json` 恢复全部订单/纸批/班次/幂等记录 |

排产求解器（`planner.py`）用位掩码表示作业格、MRV + 前向检查 + 失败记忆化做
回溯；入口先做按纸类的纸张总量与格位总量边界检查。对“排不下”也能快速穷尽
证伪；测试中与暴力枚举在 300 个小实例上逐一比对一致。超出搜索预算时保守判定
排不下——服务永远不会确认它无法证明排得下的订单。

## Python 入口

```python
from woodcut.scheduling import SchedulingService

svc = SchedulingService("sched_disk", run_service=run_service)  # 也可 runs_dir=/record_loader=
svc.register_paper_batch("R1", "rice", 20, earliest_shift=1)
svc.register_press("M1", shift=1, cells=12, allowed_papers=["rice"],
                   max_width=32, max_height=32, max_colors=4)

svc.submit_order(run_id="SUN", quantity=5, paper_types=["rice"],
                 shift_start=1, shift_end=2, cells_needed=4, order_id="O1")
svc.schedule()                       # 可执行排产视图
svc.scrap_paper_batch("R2")          # 报废剩余 + 保全重排
svc.pickup("O1", "R1", "M1", 1, start_cell=1)   # 领料锁机（幂等）
svc.list_released()                  # 被解除的订单永久可查
```

## HTTP 入口（仅标准库，无需连接印机）

`python3 -m woodcut.scheduling.api --disk <排产磁盘> --runs <出图runs目录> --port 8080`

| 方法/路径 | 作用 |
|---|---|
| `POST /batches` | 登记纸批 |
| `POST /presses` | 登记印机开放班次 |
| `POST /orders` | 确认新单（排不下返回 200 且 `accepted=false`） |
| `POST /batches/<id>/scrap` | 报废纸批剩余纸张并保全重排 |
| `POST /pickups` | 工人领料锁机（业务拒绝返回 409） |
| `GET /schedule` | 可执行排产视图（含纸张/格位占用） |
| `GET /orders`、`GET /orders/<id>`、`GET /released` | 查询 |

并发由服务端锁串行化：每个请求原子办理，查询只看到完整办理后的状态。
