"""示例学员程序：日出山峦（木刻课第 3 课）。

用到的能力：
- paint：取服务器给的颜料替换号；
- clock：读整数电话钟（决定山形相位与飞鸟位置）；
- query：向审核端查询数字（太阳半径、光芒长度）并据此改画；
- if：基于上一次查询的返回值决定是否做下一次查询；
- call/repeat：子程序嵌套与有界循环。
"""


def sample_program():
    return {
        "name": "lesson-03-sun-hills",
        "main": [
            {"op": "clock", "dst": 0},                    # r0 = 电话钟
            {"op": "paint", "dst": 1, "slot": 0},         # r1 = 天空色
            {"op": "fill", "x0": 0, "y0": 0, "x1": 31, "y1": 31,
             "color": {"reg": 1}},
            {"op": "query", "dst": 2, "key": 1},          # r2 = 太阳半径（审核端）
            {"op": "if", "cond": {"fn": "ge", "a": {"reg": 2}, "b": 5},
             "then": [{"op": "query", "dst": 3, "key": 2}],   # 半径够大才问光芒
             "else": [{"op": "mov", "dst": 3, "src": 0}]},
            {"op": "call", "name": "sun"},
            {"op": "call", "name": "hills"},
            {"op": "call", "name": "birds"},
        ],
        "subs": {
            "sun": [
                {"op": "paint", "dst": 4, "slot": 2},     # r4 = 太阳色
                {"op": "mov", "dst": 5, "src": {"neg": {"reg": 2}}},
                {"op": "repeat",
                 "count": {"add": [{"mul": [2, {"reg": 2}]}, 1]},
                 "body": [
                     {"op": "arith", "dst": 6, "fn": "sub", "a": {"reg": 2},
                      "b": {"max": [{"reg": 5}, {"neg": {"reg": 5}}]}},
                     {"op": "fill",
                      "x0": {"sub": [24, {"reg": 6}]},
                      "y0": {"add": [8, {"reg": 5}]},
                      "x1": {"add": [24, {"reg": 6}]},
                      "y1": {"add": [8, {"reg": 5}]},
                      "color": {"reg": 4}},
                     {"op": "arith", "dst": 5, "fn": "add",
                      "a": {"reg": 5}, "b": 1},
                 ]},
                {"op": "if", "cond": {"fn": "gt", "a": {"reg": 3}, "b": 0},
                 "then": [
                     {"op": "paint", "dst": 7, "slot": 3},  # r7 = 光芒色
                     {"op": "mov", "dst": 8, "src": 1},
                     {"op": "repeat", "count": {"reg": 3}, "body": [
                         {"op": "set",
                          "x": {"add": [{"add": [{"reg": 2}, {"reg": 8}]}, 26]},
                          "y": 8, "color": {"reg": 7}},
                         {"op": "set",
                          "x": {"sub": [22, {"add": [{"reg": 2}, {"reg": 8}]}]},
                          "y": 8, "color": {"reg": 7}},
                         {"op": "arith", "dst": 8, "fn": "add",
                          "a": {"reg": 8}, "b": 1},
                     ]},
                 ]},
            ],
            "hills": [
                {"op": "paint", "dst": 9, "slot": 1},     # r9 = 山色
                {"op": "arith", "dst": 10, "fn": "mod", "a": {"reg": 0}, "b": 8},
                {"op": "mov", "dst": 11, "src": 0},
                {"op": "repeat", "count": 16, "body": [
                    {"op": "fill",
                     "x0": {"add": [{"reg": 11}, {"reg": 10}]},
                     "y0": {"sub": [31, {"reg": 11}]},
                     "x1": 31, "y1": 31, "color": {"reg": 9}},
                    {"op": "arith", "dst": 11, "fn": "add",
                     "a": {"reg": 11}, "b": 1},
                ]},
                {"op": "paint", "dst": 9, "slot": 3},
                {"op": "mov", "dst": 11, "src": 0},
                {"op": "repeat", "count": 10, "body": [
                    {"op": "fill", "x0": 0,
                     "y0": {"sub": [31, {"reg": 11}]},
                     "x1": {"add": [6, {"reg": 11}]},
                     "y1": 31, "color": {"reg": 9}},
                    {"op": "arith", "dst": 11, "fn": "add",
                     "a": {"reg": 11}, "b": 1},
                ]},
            ],
            "birds": [
                {"op": "mov", "dst": 12, "src": 0},
                {"op": "repeat", "count": 4, "body": [
                    {"op": "arith", "dst": 13, "fn": "mod",
                     "a": {"add": [{"mul": [3, {"reg": 0}]},
                                   {"mul": [5, {"reg": 12}]}]},
                     "b": 32},
                    {"op": "set", "x": {"reg": 13},
                     "y": {"add": [4, {"reg": 12}]}, "color": 0},
                    {"op": "set", "x": {"add": [{"reg": 13}, 1]},
                     "y": {"add": [5, {"reg": 12}]}, "color": 0},
                    {"op": "arith", "dst": 12, "fn": "add",
                     "a": {"reg": 12}, "b": 1},
                ]},
            ],
        },
    }
