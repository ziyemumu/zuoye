# -*- coding: utf-8 -*-
"""SlowQuery Lab web server (Python stdlib only).

启动：
    python app.py            # http://127.0.0.1:8765
    python app.py --port 9000 --open
环境变量（或项目根目录 .env）：
    LLM_API_KEY / LLM_BASE_URL / LLM_MODEL
    PORT / HOST
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import socket
import sys
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

import engine
import ragen

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
MAX_BODY = 256 * 1024

MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".md": "text/markdown; charset=utf-8",
    ".woff2": "font/woff2",
}


class Handler(BaseHTTPRequestHandler):
    server_version = "SlowQueryLab/1.0"
    protocol_version = "HTTP/1.1"

    # ---- helpers ---------------------------------------------------------
    def _send(self, status: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"ok": False, "error": message})

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            raise ValueError("请求体不是合法的 JSON")
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return data

    def log_message(self, fmt, *args):  # noqa: N802
        # 安静一些，仅保留必要日志
        if "/api/health" in (self.path or ""):
            return
        sys.stderr.write("%s - %s\n" % (self.log_date_time_string(), fmt % args))

    # ---- static ----------------------------------------------------------
    def _serve_static(self, rel: str) -> bool:
        target = (STATIC_DIR / rel).resolve()
        try:
            target.relative_to(STATIC_DIR.resolve())
        except ValueError:
            return False
        if not target.is_file():
            return False
        data = target.read_bytes()
        ctype = MIME.get(target.suffix.lower()) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        self._send(200, data, ctype)
        return True

    # ---- GET -------------------------------------------------------------
    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        try:
            if path in ("/", "/index.html"):
                if not self._serve_static("index.html"):
                    self._error(404, "前端文件缺失：static/index.html")
                return
            if path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
                return
            if path.startswith("/static/"):
                if not self._serve_static(path[len("/static/"):]):
                    self._error(404, "资源不存在")
                return
            if path == "/api/health":
                self._json(200, {
                    "ok": True,
                    "llm": ragen.llm_status(),
                    "kb_chunks": ragen.get_kb()["chunk_count"],
                    "budget": engine.BUDGET,
                })
                return
            if path == "/api/overview":
                data = engine.get_overview()
                data["llm"] = ragen.llm_status()
                data["kb_chunk_count"] = ragen.get_kb()["chunk_count"]
                self._json(200, {"ok": True, "data": data})
                return
            if path == "/api/kb":
                self._json(200, {"ok": True, "data": ragen.get_kb()})
                return
            self._error(404, "未找到资源：" + path)
        except Exception as e:  # pragma: no cover
            traceback.print_exc()
            self._error(500, f"服务器内部错误：{type(e).__name__}: {e}")

    # ---- POST ------------------------------------------------------------
    def do_POST(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        try:
            body = self._read_json()
            if path == "/api/diagnose":
                ticket_id = str(body.get("ticket_id", ""))
                result = engine.diagnose(ticket_id, body.get("tags"), str(body.get("note", "")))
                self._json(200, {"ok": True, "data": result})
                return
            if path == "/api/simulate":
                result = engine.simulate(body.get("indexes"), body.get("rewrites"))
                self._json(200, {"ok": True, "data": result})
                return
            if path == "/api/review":
                result = ragen.review(body.get("indexes"), body.get("rewrites"))
                self._json(200, {"ok": True, "data": result})
                return
            self._error(404, "未找到接口：" + path)
        except ValueError as e:
            self._error(400, str(e))
        except Exception as e:  # pragma: no cover
            traceback.print_exc()
            self._error(500, f"服务器内部错误：{type(e).__name__}: {e}")


def _lan_ip() -> str | None:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.3)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return None


def main() -> None:
    parser = argparse.ArgumentParser(description="SlowQuery Lab server")
    parser.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8765")))
    parser.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    args = parser.parse_args()

    print("[SlowQuery Lab] 准备数据集与基线（首次需要几秒）...")
    engine.generate_base_db()
    engine.get_baseline()
    kb = ragen.get_kb()
    status = ragen.llm_status()
    print(f"[SlowQuery Lab] 数据就绪：{engine.BASE_DB}  知识库切片：{kb['chunk_count']}  评审模式：{status['mode_label']}")

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    local_url = f"http://127.0.0.1:{args.port}"
    lan = _lan_ip()
    print("=" * 62)
    print("  SlowQuery Lab 已启动")
    print(f"  本机访问：{local_url}")
    if lan and args.host in ("0.0.0.0", "::"):
        print(f"  局域网：  http://{lan}:{args.port}")
    print(f"  评审模式：{status['mode_label']}")
    if not status["configured"]:
        print("  提示：复制 .env.example 为 .env 并填入 LLM_API_KEY 即可启用大模型评审；")
        print("        不配置时仍可使用完整的“规则引擎 + BM25 检索”评审流程。")
    print("  按 Ctrl+C 停止服务")
    print("=" * 62)
    if args.open:
        webbrowser.open(local_url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[SlowQuery Lab] 已停止")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
