"""
MineSkin API (v2) の小さなクライアント。

- リクエストは1つずつ順番に送ります（無料プランは同時に1つしか処理されないため）。
- 回数の上限 (HTTP 429) に当たったら、MineSkin が返す待ち時間だけ待って自動で再試行します。
  待ち時間がわからないときは 5 → 10 → 20 → 40 → 60 秒… と間隔を広げます。
- MineSkin 側の一時的なエラー (5xx) や通信エラーも、何回か間隔をあけて再試行します。
- API キーは任意です（環境変数 MINESKIN_KEY か、引数で渡す）。
"""
from __future__ import annotations

import os
import random
import threading
import time
from typing import Callable, Optional

import requests

API = os.environ.get("MINESKIN_API", "https://api.mineskin.org/v2/generate")
USER_AGENT = "headpaint/1.0"

MAX_TOTAL_WAIT = 15 * 60  # 上限待ちの合計がこれを超えたらあきらめる（秒）
MAX_SERVER_ERRORS = 5     # 5xx / 通信エラーの再試行回数

StatusCallback = Callable[[str, dict], None]


class MineSkinError(Exception):
    pass


_lock = threading.Lock()
_next_ok = 0.0  # 次のリクエストを送ってよい時刻 (time.time())


def find_value(obj):
    """レスポンス JSON の中から texture の value を探す。"""
    if isinstance(obj, dict):
        tex = obj.get("texture")
        if isinstance(tex, dict):
            data = tex.get("data", tex)
            if isinstance(data, dict) and isinstance(data.get("value"), str):
                return data["value"]
        for v in obj.values():
            found = find_value(v)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = find_value(v)
            if found:
                return found
    return None


def _json(resp):
    try:
        return resp.json()
    except ValueError:
        return {}


def _seconds_until(v: float, now: float) -> float:
    """リセット時刻らしき数値を「あと何秒」に直す（ミリ秒/秒のエポック、または相対秒）。"""
    if v > 1e12:
        return v / 1000 - now
    if v > 1e9:
        return v - now
    return v


def _wait_hint(resp) -> Optional[float]:
    """MineSkin が教えてくれる「次に送ってよいまでの秒数」を探す。"""
    now = time.time()
    h = resp.headers
    ra = h.get("Retry-After")
    if ra:
        try:
            return max(0.0, float(ra))
        except ValueError:
            pass
    body = _json(resp)
    rl = body.get("rateLimit") if isinstance(body, dict) else None
    if isinstance(rl, dict):
        nxt = rl.get("next")
        if isinstance(nxt, dict):
            if isinstance(nxt.get("relative"), (int, float)):
                return max(0.0, nxt["relative"] / 1000)
            if isinstance(nxt.get("absolute"), (int, float)):
                return max(0.0, _seconds_until(nxt["absolute"], now))
        delay = rl.get("delay")
        if isinstance(delay, dict):
            if isinstance(delay.get("seconds"), (int, float)):
                return max(0.0, float(delay["seconds"]))
            if isinstance(delay.get("millis"), (int, float)):
                return max(0.0, delay["millis"] / 1000)
    reset = h.get("X-RateLimit-Reset")
    if reset:
        try:
            return max(0.0, _seconds_until(float(reset), now))
        except ValueError:
            pass
    return None


def _backoff(n: int) -> float:
    return min(60.0, 5.0 * (2 ** n)) + random.uniform(0, 1.5)


def _is_validation(resp) -> bool:
    body = _json(resp)
    errs = body.get("errors") if isinstance(body, dict) else None
    return isinstance(errs, list) and any(
        isinstance(e, dict) and "validation" in str(e.get("code") or e.get("message") or "").lower() for e in errs
    )


def _error_message(resp) -> str:
    """エラーの詳細（コード・メッセージ・項目名）をできるだけ全部まとめる。"""
    parts = []

    def add(x):
        if x is None:
            return
        if isinstance(x, str):
            if x.strip():
                parts.append(x.strip())
        elif isinstance(x, list):
            for v in x:
                add(v)
        elif isinstance(x, dict):
            head = ": ".join(str(v) for v in (x.get("code"), x.get("message")) if v)
            where = x.get("path") or x.get("param") or x.get("field") or ""
            if isinstance(where, list):
                where = ".".join(map(str, where))
            parts.append(f"{where} – {head}" if where else head)
            for k in ("details", "issues", "errors"):
                add(x.get(k))

    body = _json(resp)
    if isinstance(body, dict):
        add(body.get("errors"))
        if not parts:
            add(body.get("error") or body.get("message"))
        for k in ("details", "issues"):
            add(body.get(k))
    seen = []
    for p in parts:
        if p and p not in seen:
            seen.append(p)
    return " / ".join(seen) or resp.text[:300]


def generate(
    png: bytes,
    key: Optional[str] = None,
    on_status: Optional[StatusCallback] = None,
    name: str = "headpaint",
    variant: str = "classic",
    visibility: str = "unlisted",
) -> str:
    """PNG を MineSkin に送り、署名付きテクスチャの value (base64) を返す。"""
    global _next_ok
    key = key or os.environ.get("MINESKIN_KEY") or None
    say = on_status or (lambda state, info: None)
    headers = {"User-Agent": USER_AGENT}
    if key:
        headers["Authorization"] = f"Bearer {key}"

    waited = 0.0
    limit_hits = 0
    server_errors = 0
    # 送る項目の候補。MineSkin に validation_error で断られたら、項目を減らして送り直す
    forms = [
        {"variant": variant, "visibility": visibility if key else "public"},
        {"variant": variant},
        {},
    ]
    form = 0
    pending_reason = None  # 次の待機の理由（上限に当たった直後なら "limit"）

    while True:
        with _lock:
            # 前回のリクエストで「次は○秒後」と言われていたら待つ
            pause = _next_ok - time.time()
            if pause > 0:
                say("waiting", {"seconds": pause, "attempt": max(limit_hits, 1), "reason": pending_reason or "pace"})
                time.sleep(pause)
            pending_reason = None
            say("working", {"attempt": limit_hits + server_errors + 1})
            try:
                resp = requests.post(
                    API,
                    headers=headers,
                    files={"file": ("head.png", png, "image/png")},
                    data=forms[form],
                    timeout=180,
                )
            except requests.RequestException as e:
                resp = None
                net_error = e

            if resp is not None and resp.ok:
                value = find_value(_json(resp))
                hint = _wait_hint(resp)
                if hint:
                    _next_ok = time.time() + hint
                elif resp.headers.get("X-RateLimit-Remaining") == "0":
                    _next_ok = time.time() + 60
                if not value:
                    raise MineSkinError(f"テクスチャ値が見つかりません: {resp.text[:300]}")
                return value

        # ---- ここから失敗時の処理（ロックの外で待つ） ----
        if resp is None or resp.status_code >= 500:
            server_errors += 1
            if server_errors > MAX_SERVER_ERRORS:
                why = str(net_error) if resp is None else f"HTTP {resp.status_code}"
                raise MineSkinError(f"MineSkin に接続できませんでした（{why}）。時間をおいて試してください。")
            wait = _backoff(server_errors - 1)
            say("waiting", {"seconds": wait, "attempt": server_errors, "reason": "server"})
            time.sleep(wait)
            continue

        if resp.status_code == 429:
            limit_hits += 1
            hint = _wait_hint(resp)
            wait = (hint + random.uniform(0.5, 1.5)) if hint is not None else _backoff(limit_hits - 1)
            if waited + wait > MAX_TOTAL_WAIT:
                raise MineSkinError("回数の上限が続いているため中止しました。しばらくしてから試してください。")
            waited += wait
            with _lock:
                _next_ok = max(_next_ok, time.time() + wait)
            pending_reason = "limit"
            continue  # 次のループの先頭で _next_ok まで待つ

        if resp.status_code == 400 and _is_validation(resp) and form < len(forms) - 1:
            form += 1
            continue

        if resp.status_code in (401, 403):
            raise MineSkinError(
                "MineSkin に拒否されました。API キーが必要か、キーが間違っています。"
                "https://account.mineskin.org/keys で無料のキーを発行してください。"
                f"（{_error_message(resp)}）"
            )

        raise MineSkinError(f"MineSkin エラー {resp.status_code}: {_error_message(resp)}")
