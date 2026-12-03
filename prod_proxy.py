# -*- coding: utf-8 -*-
"""生产站本地反向代理（svc_tray 把内网站点挂到桌面壁纸用）。

【为什么必须要有它】
被反代站点（示例：intranet.example.com）的会话 Cookie 是 `SameSite=lax`（实测：
`set-cookie: session_id=...; HttpOnly; Max-Age=600; Path=/; SameSite=lax`）。
面板把该站直接放进 iframe 时，iframe 属于【跨站】第三方上下文 → Lax Cookie **不会被发送**
→ 账号密码登录成功后 `location.href='/'` 立刻被弹回 `/login`（表现为"登进去又跳回来 / 退出不了"）。

把该站搬到 http://127.0.0.1:<port> 后，与本机面板 http://127.0.0.1:8766 属于【同站】
（SameSite 只比较 scheme + host，**不含端口**）→ Cookie 照常收发 → 密码登录可用，
而且完全不用改页面（实测该站页面只用 `/api/...`、`/static/...` 这类根相对路径，不写死域名）。

【只做这几件事】
  1. 反向转发到源站（HTTPS 直连 + SNI，Host 用原域名）
  2. Set-Cookie 归一化：去 Domain / 强制 Path=/ / 去 Secure / SameSite=None→Lax
     （去 Secure 才能落在 http://127.0.0.1 上；SameSite=None 必须配 Secure，故其一并改 Lax）
  3. Origin / Referer 改回真实源站（服务端若有 CSRF Origin 校验才不会被拒）
  4. Location 里指向源站的绝对地址 → 改写到本地端口
  5. 去掉 X-Frame-Options / HSTS / CSP 的 frame-ancestors+upgrade-insecure-requests
  6. WebSocket 升级原样隧道（页面可能有实时推送）

【正文一律原样透传】：不解压、不重写 HTML/JS（页面里没有写死域名），所以零 CPU 开销、不改内容。
响应统一 `Connection: close` + 流式转发（read1），因此 SSE / 长轮询也能正常透传。

模块内可起多个实例（配置挂在各自的 server 上）。
"""

from __future__ import annotations

import http.client
import select
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOP_BY_HOP = {"connection", "proxy-connection", "keep-alive", "transfer-encoding",
              "te", "trailer", "upgrade", "proxy-authenticate", "proxy-authorization"}

# 响应头里必须丢掉的：内嵌/安全相关的
DROP_RESP_HEADERS = {"x-frame-options", "strict-transport-security", "alt-svc",
                     "content-security-policy-report-only", "report-to", "nel",
                     "public-key-pins", "expect-ct"}

_SILENT = (lambda *a, **k: None)


# --------------------------------------------------------------------------- #
#  头部改写小工具（都不依赖配置，只有 location/origin 需要）
# --------------------------------------------------------------------------- #

def fix_set_cookie(v: str) -> str:
    """Set-Cookie 归一化，让它能在 http://127.0.0.1:<port> 上正常存取。"""
    out, has_path = [], False
    for raw in v.split(";"):
        p = raw.strip()
        if not p:
            continue
        low = p.lower()
        if low.startswith("domain="):
            continue                      # 去掉 Domain → 变成 host-only，127.0.0.1 才收得下
        if low.startswith("secure"):
            continue                      # 去掉 Secure → 否则 http 下会被拒
        if low.startswith("samesite="):
            out.append("SameSite=Lax")    # None 必须配 Secure，已去掉 → 一并改 Lax（同站场景等价）
            continue
        if low.startswith("path="):
            out.append("Path=/")
            has_path = True
            continue
        out.append(p)
    if not has_path:
        out.append("Path=/")
    return "; ".join(out)


def fix_location(v: str, cfg: dict) -> str:
    """把指向源站的绝对地址改到本地端口，避免跳出去变成跨站。"""
    h = cfg["origin_host"]
    for scheme in (cfg["origin_scheme"], "https", "http"):
        pre = f"{scheme}://{h}"
        if v.startswith(pre):
            return f"http://127.0.0.1:{cfg['local_port']}" + v[len(pre):]
    return v


def fix_csp(v: str) -> str:
    keep = []
    for d in v.split(";"):
        d = d.strip()
        if not d:
            continue
        low = d.lower()
        if low.startswith(("frame-ancestors", "upgrade-insecure-requests",
                           "report-uri", "report-to", "sandbox")):
            continue
        keep.append(d)
    return "; ".join(keep)


def fix_origin_ref(v: str, cfg: dict) -> str:
    """Origin/Referer 改回真实源站（服务端 CSRF 校验用）。"""
    base = f"http://127.0.0.1:{cfg['local_port']}"
    origin = f"{cfg['origin_scheme']}://{cfg['origin_host']}"
    if v == base or v.startswith(base + "/"):
        return origin + v[len(base):]
    return v


# --------------------------------------------------------------------------- #
#  代理 handler
# --------------------------------------------------------------------------- #

class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "svcTrayProdProxy/1.0"
    sys_version = ""

    @property
    def cfg(self) -> dict:
        return self.server.cfg     # type: ignore[attr-defined]

    # 静音：默认会往 stderr 打每条请求，别污染管家日志
    def log_message(self, fmt, *args):
        return

    # ---------------- 请求体 ----------------
    def _read_body(self):
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            buf = []
            while True:
                line = self.rfile.readline(65536)
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    n = int(line.split(b";")[0], 16)
                except ValueError:
                    break
                if n == 0:
                    self.rfile.readline(65536)
                    break
                buf.append(self.rfile.read(n))
                self.rfile.read(2)
            return b"".join(buf)
        cl = self.headers.get("Content-Length")
        if cl:
            try:
                return self.rfile.read(int(cl))
            except ValueError:
                return b""
        return None

    def _upstream_headers(self, body_len):
        cfg = self.cfg
        h = {}
        for k, v in self.headers.items():
            low = k.lower()
            if low in HOP_BY_HOP or low == "host":
                continue
            if low in ("origin", "referer"):
                v = fix_origin_ref(v, cfg)
            h[k] = v
        h["Host"] = cfg["origin_host"]
        if body_len is not None:
            h["Content-Length"] = str(body_len)
        return h

    # ---------------- 响应 ----------------
    def _relay(self, resp):
        cfg = self.cfg
        self.send_response_only(resp.status, resp.reason)
        for k, v in resp.getheaders():
            low = k.lower()
            if low in DROP_RESP_HEADERS or low in ("connection", "keep-alive",
                                                   "transfer-encoding", "content-length"):
                continue
            if low == "set-cookie":
                v = fix_set_cookie(v)
            elif low == "location":
                v = fix_location(v, cfg)
            elif low == "content-security-policy":
                v = fix_csp(v)
                if not v:
                    continue
            try:
                self.send_header(k, v)
            except Exception:
                pass
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if self.command == "HEAD":
            return
        while True:
            try:
                chunk = resp.read1(65536)
            except Exception:
                break
            if not chunk:
                break
            try:
                self.wfile.write(chunk)
                self.wfile.flush()
            except Exception:
                break

    def _fail(self, code, msg):
        try:
            body = ('{"error":' + repr(msg) + '}').encode("utf-8")
            self.send_response_only(code, "Proxy Error")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            pass
        self.close_connection = True

    # ---------------- WebSocket 隧道 ----------------
    def _tunnel(self, conn, hdrs):
        conn.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
        for k, v in hdrs.items():
            if k.lower() == "content-length":
                continue
            conn.putheader(k, v)
        conn.putheader("Connection", "Upgrade")
        conn.putheader("Upgrade", "websocket")
        conn.endheaders()
        resp = conn.getresponse()
        if resp.status != 101:
            self._relay(resp)
            return
        self.send_response_only(101, resp.reason)
        for k, v in resp.getheaders():
            self.send_header(k, v)
        self.end_headers()
        self.close_connection = True
        a, b = self.connection, conn.sock
        try:
            while True:
                try:
                    r, _, _ = select.select([a, b], [], [], 120)
                except Exception:
                    break
                if not r:
                    continue
                if a in r:
                    d = a.recv(65536)
                    if not d:
                        break
                    b.sendall(d)
                if b in r:
                    d = b.recv(65536)
                    if not d:
                        break
                    a.sendall(d)
        except Exception:
            pass
        finally:
            try:
                a.close()
            except Exception:
                pass

    # ---------------- 入口 ----------------
    def _serve(self):
        cfg = self.cfg
        t0 = time.time()
        body = self._read_body()
        hdrs = self._upstream_headers(len(body) if body is not None else None)
        is_ws = (self.headers.get("Upgrade") or "").lower() == "websocket"
        conn = None
        try:
            conn = http.client.HTTPSConnection(
                cfg["origin_host"], 443, timeout=60,
                context=ssl.create_default_context())
            conn.connect()
            if is_ws:
                self._tunnel(conn, hdrs)
                return
            conn.request(self.command, self.path, body=body, headers=hdrs)
            self._relay(conn.getresponse())
        except Exception as e:
            cfg["log"](f"反代出错 {self.command} {self.path}: {e!r}")
            self._fail(502, str(e))
        finally:
            try:
                if conn:
                    conn.close()
            except Exception:
                pass
            dt = time.time() - t0
            if dt > 3:
                cfg["log"](f"反代慢请求 {self.command} {self.path} {dt:.1f}s")

    def do_GET(self):     self._serve()
    def do_HEAD(self):    self._serve()
    def do_POST(self):    self._serve()
    def do_PUT(self):     self._serve()
    def do_PATCH(self):   self._serve()
    def do_DELETE(self):  self._serve()
    def do_OPTIONS(self): self._serve()


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        return   # 连接被浏览器提前掐断是常态，别刷日志


# --------------------------------------------------------------------------- #
#  对外入口
# --------------------------------------------------------------------------- #

def start(origin_url: str, port: int, log=None) -> int:
    """起一个本地反代；port=0 → 自动挑空闲端口。返回实际监听端口。"""
    scheme, _, rest = origin_url.partition("://")
    host = (rest or origin_url).split("/")[0]
    srv = _Server(("127.0.0.1", port), _Handler)
    srv.cfg = {                       # type: ignore[attr-defined]
        "origin_host": host,
        "origin_scheme": scheme or "https",
        "local_port": srv.server_address[1],
        "log": log or _SILENT,
    }
    srv.cfg["log"](f"反代已启动 {origin_url} → http://127.0.0.1:{srv.cfg['local_port']}/")
    threading.Thread(target=srv.serve_forever, daemon=True,
                     name="prod-proxy").start()
    return srv.cfg["local_port"]
