"""整数时钟（“电话钟”）。取值属于外部读取，必须计入运行记录。"""

import time


class ManualClock:
    """可控制的模拟电话钟（演示与测试用）。"""

    def __init__(self, value=0):
        self.value = int(value)

    def now(self):
        return self.value

    def set(self, value):
        self.value = int(value)

    def tick(self, delta=1):
        self.value += int(delta)


class SystemClock:
    def now(self):
        return int(time.time())
