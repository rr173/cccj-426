"""排产服务的 HTTP 入口（仅用标准库，无需连接印机）。

路由（JSON 收发）：
  POST /batches                 登记纸批
  POST /presses                 登记印机开放班次
  POST /orders                  确认新单
  POST /batches/<id>/scrap      报废纸批剩余纸张
  POST /pickups                 工人领料锁机
  GET  /schedule                可执行排产视图（含纸张/格位占用）
  GET  /orders                  全部订单（含已解除）
  GET  /orders/<id>             单张订单
  GET  /released                被解除的订单
  GET  /health                  健康检查

印件交接与召回：
  POST /prints/registrations    登记通过验收的印件（份号区间，进散放区）
  POST /prints/moves            换箱/拆回散放区（整笔原子）
  POST /handovers               办理交接单（整单原子；单号幂等）
  POST /returns                 办理退回单（允许部分退回；单号幂等）
  POST /notices                 质检以新编号发出通知
  POST /notices/<id>/revoke     按编号撤销通知
  GET  /prints[?order_id=]      已登记印件（来源/位置/是否被扣留/是否已售）
  GET  /inventory               在手（按箱/散放区）、交出（按交接单/收件人）与已售总览
  GET  /handovers[/<id>]        交接单据（含待收回/已售/已退回明细）
  GET  /returns[/<id>]          退回单据
  GET  /notices[/<id>]          通知（有效通知附当前须扣留/待收回/已售须联系买家清单）

寄售结算：
  POST /terms/points            设置展点佣金比例 {"recipient","commission_bp"}
  POST /terms/orders            设置订单作者与稿酬比例 {"order_id","author","royalty_bp"}
  GET  /terms/points[?recipient=] / GET /terms/orders[?order_id=]  条款查询
  POST /sales                   成交 {"sale_id","recipient","items":[{...}],"total_received"}
  GET  /sales[/<id>]            成交单（每份成交金额及三个归属金额）
  POST /refunds                 退款 {"refund_id","sale_id","items":[份号组]}
  GET  /refunds[/<id>]          退款单
  POST /statements              结账 {"statement_id","period"?}（结束当前账期）
  GET  /statements[/<id>]       结账单（带符号金额与组成明细）
  GET  /period                  当前开放账期与待结概况

并发语义由 SchedulingService 的锁保证：每个请求在服务端串行原子办理，
查询只看到完整办理后的状态。状态全部落盘，重启 HTTP 进程后保留。
"""

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .model import NotFound, Rejected, SchedulingError
from .service import SchedulingService


def make_handler(service):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # 安静一点；测试不需要访问日志
            pass

        def _send(self, code, payload):
            body = json.dumps(payload, ensure_ascii=False,
                              indent=1).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            raw = self.rfile.read(n)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise SchedulingError("请求体必须是合法 JSON")
            if not isinstance(data, dict):
                raise SchedulingError("请求体必须是 JSON 对象")
            return data

        def do_GET(self):
            path = urlparse(self.path).path.rstrip("/") or "/"
            try:
                if path == "/health":
                    self._send(200, {"ok": True})
                elif path == "/schedule":
                    self._send(200, service.schedule())
                elif path == "/orders":
                    self._send(200, {"orders": service.list_orders()})
                elif path == "/released":
                    self._send(200, {"orders": service.list_released()})
                elif path.startswith("/orders/"):
                    self._send(200, service.get_order(path.split("/")[2]))
                elif path == "/prints":
                    q = parse_qs(urlparse(self.path).query)
                    oid = q.get("order_id", [None])[0]
                    self._send(200, {"prints": service.list_prints(oid)})
                elif path == "/inventory":
                    self._send(200, service.inventory())
                elif path == "/handovers":
                    self._send(200, {"handovers": service.list_handovers()})
                elif path.startswith("/handovers/"):
                    self._send(200, service.get_handover(path.split("/")[2]))
                elif path == "/returns":
                    self._send(200, {"returns": service.list_returns()})
                elif path.startswith("/returns/"):
                    self._send(200, service.get_return(path.split("/")[2]))
                elif path == "/notices":
                    self._send(200, {"notices": service.list_notices()})
                elif path.startswith("/notices/"):
                    self._send(200, service.get_notice(path.split("/")[2]))
                elif path == "/terms/points":
                    q = parse_qs(urlparse(self.path).query)
                    recipient = q.get("recipient", [None])[0]
                    if recipient is None:
                        self._send(200, {"terms": service.list_point_terms()})
                    else:
                        self._send(200, service.get_point_terms(recipient))
                elif path == "/terms/orders":
                    q = parse_qs(urlparse(self.path).query)
                    oid = q.get("order_id", [None])[0]
                    if oid is None:
                        self._send(200, {"terms": service.list_order_terms()})
                    else:
                        self._send(200, service.get_order_terms(oid))
                elif path == "/sales":
                    self._send(200, {"sales": service.list_sales()})
                elif path.startswith("/sales/"):
                    self._send(200, service.get_sale(path.split("/")[2]))
                elif path == "/refunds":
                    self._send(200, {"refunds": service.list_refunds()})
                elif path.startswith("/refunds/"):
                    self._send(200, service.get_refund(path.split("/")[2]))
                elif path == "/statements":
                    self._send(200, {"statements": service.list_statements()})
                elif path.startswith("/statements/"):
                    self._send(200, service.get_statement(path.split("/")[2]))
                elif path == "/period":
                    self._send(200, service.get_period())
                else:
                    self._send(404, {"error": "无此路由", "path": path})
            except NotFound as e:
                self._send(404, {"error": str(e)})
            except SchedulingError as e:
                self._send(400, {"error": str(e)})

        def do_POST(self):
            path = urlparse(self.path).path.rstrip("/") or "/"
            try:
                data = self._read_json()
                if path == "/batches":
                    self._send(201, service.register_paper_batch(
                        data["batch_id"], data["paper_type"],
                        data["sheets"], data["earliest_shift"]))
                elif path == "/presses":
                    self._send(201, service.register_press(
                        data["press_id"], data["shift"], data["cells"],
                        data["allowed_papers"], data["max_width"],
                        data["max_height"], data["max_colors"]))
                elif path == "/orders":
                    self._send(200, service.submit_order(
                        data["run_id"], data["quantity"],
                        data["paper_types"], data["shift_start"],
                        data["shift_end"], data["cells_needed"],
                        data.get("order_id")))
                elif path.startswith("/batches/") and path.endswith("/scrap"):
                    batch_id = path.split("/")[2]
                    self._send(200, service.scrap_paper_batch(batch_id))
                elif path == "/pickups":
                    self._send(200, service.pickup(
                        data["order_id"], data["batch_id"],
                        data["press_id"], data["shift"], data["start_cell"]))
                elif path == "/prints/registrations":
                    self._send(200, service.register_prints(
                        data["order_id"], data["first"], data["last"]))
                elif path == "/prints/moves":
                    self._send(200, service.move_prints(
                        data["items"], data["to"]))
                elif path == "/handovers":
                    self._send(200, service.handover(
                        data["handover_id"], data["recipient"],
                        data["items"]))
                elif path == "/returns":
                    self._send(200, service.return_prints(
                        data["return_id"], data["handover_id"],
                        data["items"], data["to"]))
                elif path == "/notices":
                    self._send(200, service.issue_notice(
                        data["notice_id"], data["scope"]))
                elif path.startswith("/notices/") and path.endswith("/revoke"):
                    self._send(200, service.revoke_notice(path.split("/")[2]))
                elif path == "/terms/points":
                    self._send(200, service.set_point_terms(
                        data["recipient"], data["commission_bp"]))
                elif path == "/terms/orders":
                    self._send(200, service.set_order_terms(
                        data["order_id"], data["author"], data["royalty_bp"]))
                elif path == "/sales":
                    self._send(200, service.record_sale(
                        data["sale_id"], data["recipient"], data["items"],
                        data["total_received"]))
                elif path == "/refunds":
                    self._send(200, service.record_refund(
                        data["refund_id"], data["sale_id"], data["items"]))
                elif path == "/statements":
                    self._send(200, service.close_statement(
                        data["statement_id"], data.get("period")))
                else:
                    self._send(404, {"error": "无此路由", "path": path})
            except NotFound as e:
                self._send(404, {"error": str(e)})
            except Rejected as e:
                self._send(409, {"error": str(e)})
            except (KeyError, TypeError) as e:
                self._send(400, {"error": f"缺少或非法字段: {e}"})
            except SchedulingError as e:
                self._send(400, {"error": str(e)})

    return Handler


def build_server(disk_dir, runs_dir=None, run_service=None,
                 record_loader=None, host="127.0.0.1", port=8080):
    service = SchedulingService(disk_dir, run_service=run_service,
                                runs_dir=runs_dir,
                                record_loader=record_loader)
    httpd = ThreadingHTTPServer((host, port), make_handler(service))
    httpd.scheduling_service = service
    return httpd


def main(argv=None):
    ap = argparse.ArgumentParser(description="木刻工坊排产 HTTP 服务")
    ap.add_argument("--disk", required=True, help="排产服务磁盘目录")
    ap.add_argument("--runs", help="出图服务 runs 目录（读取成功出图记录）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    args = ap.parse_args(argv)
    httpd = build_server(args.disk, runs_dir=args.runs,
                         host=args.host, port=args.port)
    print(f"排产服务监听 http://{args.host}:{args.port}  磁盘={args.disk}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
