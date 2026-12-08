"""
ヘッドペイントのローカルサーバー。
ブラウザで塗った絵を MineSkin に送り、署名付きテクスチャの値を返します。

使い方:
  pip install -r requirements.txt
  python headpaint_server.py
  → ブラウザで http://localhost:8765 が開きます。

API キー（任意）は環境変数 MINESKIN_KEY か、ページの入力欄で指定します。
"""
from __future__ import annotations

import json
import os
import queue
import threading
import time
import uuid
import webbrowser
from urllib.parse import parse_qs, urlparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import mineskin

HOST = "127.0.0.1"
PORT = int(os.environ.get("HEADPAINT_PORT", "8765"))
HERE = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(HERE, "index.html")
MAX_PNG = 1_000_000
JOB_TTL = 30 * 60

jobs: dict[str, dict] = {}
jobs_lock = threading.Lock()
work: "queue.Queue[str]" = queue.Queue()
order: list[str] = []  # 待ち行列の並び（表示用）


def update(job_id: str, **kw):
    with jobs_lock:
        if job_id in jobs:
            jobs[job_id].update(kw)


def worker():
    while True:
        job_id = work.get()
        with jobs_lock:
            job = jobs.get(job_id)
            if job_id in order:
                order.remove(job_id)
        if not job:
            continue

        def on_status(state, info, job_id=job_id):
            if state == "waiting":
                update(job_id, state="waiting", wait_until=time.time() + info["seconds"],
                       attempt=info.get("attempt", 1), reason=info.get("reason"))
                label = {"limit": "回数の上限", "server": "MineSkin の一時的なエラー", "pace": "間隔調整"}.get(info.get("reason"), "待機")
                print(f"[{job_id[:6]}] {label}のため {info['seconds']:.0f} 秒待ちます")
            else:
                update(job_id, state="working", wait_until=None)
                print(f"[{job_id[:6]}] MineSkin に送信中…")

        try:
            value = mineskin.generate(job["png"], key=job["key"], on_status=on_status, name=job["name"])
            update(job_id, state="done", value=value, png=None, key=None)
            print(f"[{job_id[:6]}] 完了")
        except Exception as e:
            update(job_id, state="error", error=str(e), png=None, key=None)
            print(f"[{job_id[:6]}] 失敗: {e}")


def cleanup():
    now = time.time()
    with jobs_lock:
        for k in [k for k, j in jobs.items() if now - j["created"] > JOB_TTL and j["state"] in ("done", "error")]:
            del jobs[k]


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def do_GET(self):
        if self.path.split("?")[0] in ("/", "/index.html"):
            with open(PAGE, "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if self.path.startswith("/api/job/"):
            job_id = self.path.rsplit("/", 1)[-1]
            with jobs_lock:
                job = jobs.get(job_id)
                if not job:
                    return self._json(404, {"state": "error", "error": "ジョブが見つかりません"})
                out = {"state": job["state"], "attempt": job.get("attempt", 1), "reason": job.get("reason")}
                if job["state"] == "queued":
                    out["ahead"] = order.index(job_id) if job_id in order else 0
                if job["state"] == "waiting" and job.get("wait_until"):
                    out["wait"] = max(0, round(job["wait_until"] - time.time()))
                if job["state"] == "done":
                    out["value"] = job["value"]
                if job["state"] == "error":
                    out["error"] = job["error"]
            return self._json(200, out)
        self._send(404, b"not found", "text/plain")

    def do_POST(self):
        url = urlparse(self.path)
        if url.path != "/api/generate":
            return self._json(404, {"error": "not found"})
        name = (parse_qs(url.query).get("name") or ["headpaint"])[0].strip()[:20] or "headpaint"
        n = int(self.headers.get("Content-Length", "0") or 0)
        if not 0 < n <= MAX_PNG:
            return self._json(400, {"error": "画像のサイズが不正です"})
        png = self.rfile.read(n)
        if not png.startswith(b"\x89PNG"):
            return self._json(400, {"error": "PNG 画像ではありません"})
        cleanup()
        job_id = uuid.uuid4().hex
        with jobs_lock:
            jobs[job_id] = {"state": "queued", "png": png, "created": time.time(),
                            "key": (self.headers.get("X-Mineskin-Key") or "").strip() or None, "name": name}
            order.append(job_id)
        work.put(job_id)
        self._json(202, {"id": job_id})

    def log_message(self, *args):
        pass


def main():
    if not os.path.exists(PAGE):
        raise SystemExit(f"{PAGE} が見つかりません。同じフォルダに置いてください。")
    threading.Thread(target=worker, daemon=True).start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    url = f"http://localhost:{PORT}"
    print(f"{url} で起動しました（Ctrl+C で終了）")
    if os.environ.get("HEADPAINT_NO_BROWSER") != "1":
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
