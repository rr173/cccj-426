"""运行服务与审核端之间的传输层。

默认实现为进程内直连；LossyTransport 用于模拟“审核实际作答而回包丢失”：
审核端已经处理并持久化了答复（序号已消耗），但回包被丢弃。
传输层可替换为 HTTP 等真实网络实现，语义不变。
"""


class PacketLost(Exception):
    """回包丢失：审核端可能已作答并消耗序号，但客户端未收到答复。"""


class LocalTransport:
    def __init__(self, review, on_response=None):
        self.review = review
        self.on_response = on_response  # 演示“教师在运行中更换答复”等旁路行为

    def query(self, req_id, key):
        resp = self.review.query(req_id, key)
        if self.on_response:
            self.on_response(req_id, key, resp)
        return resp


class LossyTransport:
    """包装另一传输层，按设定丢弃回包（审核端仍实际作答）。"""

    def __init__(self, inner, drop_once=(), drop_always=()):
        self.inner = inner
        self.drop_once = set(drop_once)     # 这些 req_id 的首个回包被丢弃
        self.drop_always = set(drop_always) # 这些 req_id 的回包总是丢弃
        self._dropped = set()

    def query(self, req_id, key):
        resp = self.inner.query(req_id, key)  # 审核端已作答、序号已消耗
        if req_id in self.drop_always or \
                (req_id in self.drop_once and req_id not in self._dropped):
            self._dropped.add(req_id)
            raise PacketLost(f"回包丢失: {req_id}")
        return resp
