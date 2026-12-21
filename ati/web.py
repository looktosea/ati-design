"""Local, read-only dashboard. No third-party dependencies or provider calls."""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .config import load_settings

ASSETS = Path(__file__).with_name('ui')


def _finite(value):
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_finite(v) for v in value]
    return value


def _empty_dashboard():
    return {
        "cutoff": None,
        "status": "NO_RUN",
        "strategies": {
            strategy: {"status": "NO_RUN", "candidates": []}
            for strategy in ("TR", "BR", "OR", "DV")
        },
        "watchlist": [],
    }


def read_dashboard(database_url, *, as_of=None):
    """Read one database snapshot without initializing or migrating it."""
    from .watchlist import dashboard_data

    if not database_url.startswith("sqlite:///"):
        raise ValueError("only sqlite:/// URLs are supported")
    path = Path(database_url[10:]).resolve()
    if not path.is_file():
        return {"mode": "local", **_empty_dashboard()}
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        return {"mode": "local", **dashboard_data(conn, as_of=as_of)}
    finally:
        conn.close()


def demo_dashboard():
    """Illustrative results independent of the user's database."""
    from .watchlist import OBSERVATION_PERIOD

    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    values = {
        "TR": {"status": "VALID", "candidates": [
            {"name": "示例证券 A", "security_id": "DEMO-A", "reason": "回调后重新站上成交均价"},
            {"name": "示例证券 B", "security_id": "DEMO-B", "reason": "趋势向上，尾盘相对强度转正"},
        ]},
        "BR": {"status": "VALID", "candidates": [
            {"name": "示例证券 A", "security_id": "DEMO-A", "reason": "突破前 20 个交易日高点"},
        ]},
        "OR": {"status": "NO_CANDIDATE", "candidates": []},
        "DV": {"status": "BLOCKED", "candidates": []},
    }
    observed = [
        {"name": "示例证券 A", "security_id": "DEMO-A", "strategy_ids": ["TR", "BR"]},
        {"name": "示例证券 B", "security_id": "DEMO-B", "strategy_ids": ["TR"]},
        {"name": "示例证券 C", "security_id": "DEMO-C", "strategy_ids": ["OR", "DV"]},
    ]
    return {
        "mode": "demo",
        "status": "VALID",
        "cutoff": f"{today}T14:50:00+08:00",
        "strategies": values,
        "watchlist": [
            {**row, "first_seen": str(today - timedelta(days=index * 2)),
             "last_seen": str(today - timedelta(days=index)),
             "expires_on": str(today - timedelta(days=index * 2) + OBSERVATION_PERIOD)}
            for index, row in enumerate(observed)
        ],
    }


def make_handler(database_url=None, demo_payload=None):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status, body, content_type):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status, payload):
            self._send(status, json.dumps(_finite(payload), ensure_ascii=False, allow_nan=False).encode(), 'application/json; charset=utf-8')

        def do_GET(self):
            # Loopback binding plus an exact host check prevents DNS rebinding.
            if self.headers.get('Host') not in {f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}'}:
                self._json(403, {'message':'请使用本机地址访问。'})
                return
            parsed = urlsplit(self.path)
            assets = {'/':('index.html','text/html'), '/app.js':('app.js','text/javascript'), '/style.css':('style.css','text/css')}
            if parsed.path in assets:
                name, mime = assets[parsed.path]
                self._send(200, (ASSETS / name).read_bytes(), mime + '; charset=utf-8')
            elif parsed.path == '/api/dashboard':
                try:
                    payload = demo_payload if demo_payload is not None else read_dashboard(database_url)
                    self._json(200, payload)
                except (sqlite3.Error, ValueError):
                    self._json(503, {'message':'暂时无法读取数据。请确认数据库已完成迁移，或稍后重试。'})
            else:
                self._json(404, {'message':'页面不存在。'})

        def log_message(self, *args):
            pass
    return Handler


def serve(*, demo=False, port=8765):
    if not 1 <= port <= 65535:
        raise ValueError('port must be between 1 and 65535')
    payload = demo_dashboard() if demo else None
    database_url = None if demo else load_settings().database_url
    with ThreadingHTTPServer(('127.0.0.1', port), make_handler(database_url, payload)) as server:
        print(f'ATI 客户工作台 http://127.0.0.1:{port} · {"合成演示" if demo else "本地只读"}', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
