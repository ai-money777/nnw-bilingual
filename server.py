#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NetNewsWire 中英对照 —— 本地翻译服务

监听 127.0.0.1:8765，供 NetNewsWire 自定义主题里的 JavaScript 调用。
支持任何 OpenAI 兼容的 /chat/completions 接口：
  - OpenCode Go   https://opencode.ai/inference/go/openai/v1  deepseek-v4.1-flash
  - DeepSeek      https://api.deepseek.com            deepseek-chat
  - OpenAI        https://api.openai.com/v1           gpt-4o-mini
  - 硅基流动       https://api.siliconflow.cn/v1       Qwen/Qwen2.5-7B-Instruct
  - Ollama 本地    http://localhost:11434/v1           qwen2.5:7b
  - 任何兼容网关

OpenCode Go 订阅：api_key 留空时，会自动读取
  OPENCODE_GO_API_KEY / OPENCODE_API_KEY 环境变量，或本机 OpenCode 已登录的
  ~/.local/share/opencode/auth.json（opencode-go）。

配置：~/.nnw-translate/config.json
缓存：~/.nnw-translate/cache.db（同一段落只翻一次）

用法：
    python3 server.py                 # 正式运行
    python3 server.py --mock          # 假翻译，用于验证链路
    python3 server.py --port 8765     # 指定端口（需同时改主题里的地址）
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = os.path.expanduser("~")
CONFIG_DIR = os.path.join(HOME, ".nnw-translate")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
CACHE_PATH = os.path.join(CONFIG_DIR, "cache.db")
CERT_DIR = os.path.join(CONFIG_DIR, "certs")
LOG_DIR = os.path.join(CONFIG_DIR, "logs")
OPENCODE_AUTH_PATH = os.path.join(HOME, ".local", "share", "opencode", "auth.json")

# OpenCode Go 用 User-Agent 识别客户端，用 x-opencode-session 复用路由与 prompt 缓存
USER_AGENT = "nnw-bilingual/1.0"
OPENCODE_SESSION = "ses_nnw_" + uuid.uuid4().hex

DEFAULT_CONFIG = {
    # OpenAI 兼容接口的地址（不要带 /chat/completions）
    "base_url": "https://api.deepseek.com",
    "api_key": "",
    "model": "deepseek-chat",
    # 一次发给模型的段落数。长文建议 8～16
    "batch_size": 16,
    # 单段文字超过这个长度会被截断
    "max_text_chars": 4000,
    "temperature": 0.2,
    # 单次上游请求超时 / 尝试次数 / 重试退避
    "upstream_timeout": 60,
    "upstream_attempts": 2,
    "retry_delay": 0.5,
    # 坏 JSON / 空译文拆分兜底的总时长与最多上游调用次数
    "fallback_budget": 20,
    "fallback_max_calls": 12,
}

MOCK = False
LOCK = threading.Lock()


# ---------------------------------------------------------------- 配置 / 缓存

def is_opencode_go(cfg):
    return "opencode.ai/inference/go" in str(cfg.get("base_url", ""))


def is_configured(cfg):
    return MOCK or bool(cfg.get("api_key")) or "localhost" in str(cfg.get("base_url", ""))


def opencode_go_key():
    """从环境变量或 OpenCode 的本地登录态取 OpenCode Go 订阅 key。"""
    for env in ("OPENCODE_GO_API_KEY", "OPENCODE_API_KEY"):
        if os.environ.get(env):
            return os.environ[env]
    # OpenCode v2 把凭据存在 opencode.db 的 credential 表（integration_id='opencode'）
    db_path = os.path.join(HOME, ".local", "share", "opencode", "opencode.db")
    if os.path.exists(db_path):
        try:
            con = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
            try:
                rows = con.execute(
                    "SELECT value FROM credential WHERE active = 1 "
                    "AND integration_id IN ('opencode', 'opencode-go') "
                    "ORDER BY time_updated DESC"
                ).fetchall()
            finally:
                con.close()
            for (raw,) in rows:
                try:
                    val = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(val, dict):
                    key = val.get("key") or val.get("access") or val.get("token")
                    if key:
                        return str(key)
        except sqlite3.Error:
            pass
    # 旧版 OpenCode 存在 auth.json
    try:
        with open(OPENCODE_AUTH_PATH, "r", encoding="utf-8") as f:
            auth = json.load(f)
    except (OSError, ValueError):
        return ""
    entry = auth.get("opencode-go") if isinstance(auth, dict) else None
    if isinstance(entry, dict):
        return str(entry.get("key") or entry.get("access") or "")
    return ""


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                cfg.update(data)
    except (OSError, ValueError):
        pass
    # 环境变量优先（方便临时覆盖）
    for env, key in (("NNW_TRANSLATE_API_KEY", "api_key"),
                     ("NNW_TRANSLATE_BASE_URL", "base_url"),
                     ("NNW_TRANSLATE_MODEL", "model")):
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    # OpenCode Go 订阅：没单独填 key 时复用本机 OpenCode 的登录态
    if not cfg.get("api_key") and is_opencode_go(cfg):
        cfg["api_key"] = opencode_go_key()
    return cfg


def init_cache():
    os.makedirs(CONFIG_DIR, exist_ok=True)
    con = sqlite3.connect(CACHE_PATH, check_same_thread=False)
    with con:
        con.execute(
            """CREATE TABLE IF NOT EXISTS cache (
                   hash TEXT PRIMARY KEY,
                   src  TEXT NOT NULL,
                   dst  TEXT NOT NULL,
                   ts   INTEGER NOT NULL
               )"""
        )
    return con


def cache_key(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def cache_get_many(con, keys):
    if not keys:
        return {}
    placeholders = ",".join(["?"] * len(keys))
    with LOCK:
        rows = con.execute(
            "SELECT hash, dst FROM cache WHERE hash IN (%s)" % placeholders,
            list(keys),
        ).fetchall()
    return {h: d for h, d in rows if isinstance(d, str) and d.strip()}


def cache_put_many(con, rows):
    """一次事务写入多条非空译文；空译文不进入缓存。"""
    now = int(time.time())
    clean = [(key, src, dst) for key, src, dst in rows
             if isinstance(dst, str) and dst.strip()]
    if not clean:
        return
    with LOCK, con:
        con.executemany(
            "INSERT OR REPLACE INTO cache (hash, src, dst, ts) VALUES (?, ?, ?, ?)",
            [(key, src, dst, now) for key, src, dst in clean],
        )
        con.commit()


# ---------------------------------------------------------------- 翻译引擎

SYSTEM_PROMPT = (
    "你是专业的英译中翻译引擎。把用户给出的英文段落逐段翻译成简体中文。\n"
    "规则：\n"
    "1) 严格输出 JSON 对象：{\"translations\": [\"中文1\", \"中文2\", ...]}，"
    "数组长度与顺序必须与输入完全一致。\n"
    "2) 不要合并、不要拆分、不要省略任何一段。\n"
    "3) 术语、专有名词、产品名、代码可以保留英文，必要时在括号里补中文；"
    "人名地名按通用译法。\n"
    "4) 语言自然、简洁，像科普译者写的，不要翻译腔。\n"
    "5) 不要输出 JSON 以外的任何内容。"
)


def call_llm(cfg, texts):
    """调用 OpenAI 兼容接口，返回与 texts 等长的中文列表。"""
    payload = {
        "model": cfg["model"],
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps({"texts": texts}, ensure_ascii=False)},
        ],
        "temperature": float(cfg.get("temperature", 0.2)),
        "max_tokens": 8000,
    }
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if cfg.get("api_key"):
        headers["Authorization"] = "Bearer " + cfg["api_key"]
    if is_opencode_go(cfg):
        headers["x-opencode-session"] = OPENCODE_SESSION

    url = cfg["base_url"].rstrip("/") + "/chat/completions"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    timeout = float(cfg.get("upstream_timeout", 60))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = data["choices"][0]["message"]["content"]
    return parse_translations(content, len(texts))


def parse_translations(content, expected):
    content = content.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", content, re.S)
    if m:
        content = m.group(1).strip()
    try:
        obj = json.loads(content)
    except ValueError:
        # 有些模型会在 JSON 前后多说一句话，尽量截取第一个 { 到最后一个 }
        start, end = content.find("{"), content.rfind("}")
        if start == -1 or end == -1:
            raise
        obj = json.loads(content[start:end + 1])
    out = obj.get("translations") if isinstance(obj, dict) else obj
    if not isinstance(out, list):
        raise ValueError("bad translations payload")
    out = [x.strip() if isinstance(x, str) else "" for x in out]
    if len(out) != expected:
        raise ValueError("length mismatch: %d != %d" % (len(out), expected))
    return out


def _is_payload_error(err):
    return isinstance(err, (ValueError, KeyError, IndexError, TypeError))


def _translate_group(cfg, chunk, attempts, delay, deadline, budget, allow_retry):
    """调用上游；坏 JSON/长度错误时拆小批次，整体服务错误直接返回 None。"""
    if not chunk:
        return []
    tries = attempts if allow_retry else 1
    last_err = None
    for attempt in range(tries):
        if budget[0] <= 0 or time.monotonic() >= deadline:
            break
        budget[0] -= 1
        try:
            out = call_llm(cfg, chunk)
            if not isinstance(out, list) or len(out) != len(chunk):
                raise ValueError("length mismatch")
            return [str(x).strip() if isinstance(x, str) else "" for x in out]
        except Exception as e:  # noqa: BLE001
            last_err = e
            if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403):
                break
            sleep_for = delay * (attempt + 1)
            if attempt + 1 < tries and time.monotonic() + sleep_for < deadline:
                time.sleep(sleep_for)
    if len(chunk) > 1 and _is_payload_error(last_err) and time.monotonic() < deadline and budget[0] > 0:
        mid = len(chunk) // 2
        left = _translate_group(cfg, chunk[:mid], attempts, delay, deadline, budget, False)
        right = _translate_group(cfg, chunk[mid:], attempts, delay, deadline, budget, False)
        if left is None and right is None:
            return None
        left = left if left is not None else [""] * mid
        right = right if right is not None else [""] * (len(chunk) - mid)
        return left + right
    return None


def _translate_with_retry(cfg, chunk):
    if not chunk:
        return []
    attempts = max(1, int(cfg.get("upstream_attempts", 2)))
    delay = max(0.0, float(cfg.get("retry_delay", 0.5)))
    budget = [max(1, int(cfg.get("fallback_max_calls", 12)))]
    deadline = time.monotonic() + float(cfg.get("fallback_budget", 20))
    out = _translate_group(cfg, chunk, attempts, delay, deadline, budget, True)
    if out is None:
        return [""] * len(chunk)
    # 只有模型明确返回了数组、但个别位置为空时，才单独补试这些位置。
    for i, val in enumerate(out):
        if val:
            continue
        if budget[0] <= 0 or time.monotonic() >= deadline:
            break
        sub = _translate_group(cfg, [chunk[i]], 1, delay, deadline, budget, False)
        if sub and sub[0]:
            out[i] = sub[0]
    return out


def translate_batch(cfg, texts, con):
    results = [""] * len(texts)
    keys = [cache_key(t) for t in texts]
    cached = cache_get_many(con, set(keys))
    todo = []
    for i, key in enumerate(keys):
        if key in cached:
            results[i] = cached[key]
        else:
            todo.append(i)

    if todo:
        batch_size = max(1, int(cfg.get("batch_size", 16)))
        for start in range(0, len(todo), batch_size):
            idx = todo[start:start + batch_size]
            chunk = [texts[i] for i in idx]
            translated = _translate_with_retry(cfg, chunk)
            rows = []
            for i, src, dst in zip(idx, chunk, translated):
                if isinstance(dst, str) and dst.strip():
                    results[i] = dst
                    rows.append((cache_key(src), src, dst))
            cache_put_many(con, rows)

    return results


def mock_translate(texts):
    return ["【测试译文 %d】%s" % (i + 1, t[:24]) for i, t in enumerate(texts)]


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "NNWTranslate/1.0"
    con = None
    cfg = None

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        # 从公网 https 页面请求本机地址时，Chrome/WebKit 的私有网络访问预检需要这个
        self.send_header("Access-Control-Allow-Private-Network", "true")

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            with open(os.path.join(LOG_DIR, "requests.log"), "a", encoding="utf-8") as f:
                f.write("%s [http] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))
        except Exception:
            pass

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        if self.path.split("?")[0] == "/health":
            self._json(200, {
                "ok": True,
                "engine": "mock" if MOCK else ("opencode-go" if is_opencode_go(self.cfg) else "openai-compatible"),
                "configured": is_configured(self.cfg),
                "model": self.cfg.get("model"),
            })
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path.split("?")[0] != "/translate":
            self._json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            texts = body.get("texts") or []
            if not isinstance(texts, list):
                raise ValueError("texts 必须是数组")
            texts = [str(t)[: int(self.cfg.get("max_text_chars", 4000))] for t in texts]
            if not texts:
                self._json(200, {"translations": []})
                return
            if MOCK:
                out = mock_translate(texts)
            elif not is_configured(self.cfg):
                self._json(503, {"error": "没有配置 API key，请编辑 ~/.nnw-translate/config.json"})
                return
            else:
                out = translate_batch(self.cfg, texts, self.con)
                if not any(isinstance(x, str) and x.strip() for x in out):
                    self._json(502, {"error": "翻译失败：上游未返回有效译文"})
                    return
            self._json(200, {"translations": out})
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8")[:400]
            except Exception:
                pass
            tip = ""
            if e.code in (401, 403):
                tip = "（API key 无效或没有权限）"
                if "api_key_expired" in detail:
                    tip = "（OpenCode Go API key 已过期，请到 OpenCode Console 重新生成并写入配置）"
            elif e.code == 429:
                tip = "（请求太频繁或额度用尽）"
            self._json(502, {"error": "上游 API 错误 %s%s %s" % (e.code, tip, detail)})
        except Exception as e:  # noqa: BLE001
            self._json(500, {"error": str(e)})


def main():
    global MOCK
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--mock", action="store_true", help="使用假翻译，验证链路")
    args = ap.parse_args()

    MOCK = args.mock
    os.makedirs(LOG_DIR, exist_ok=True)
    Handler.cfg = load_config()
    Handler.con = init_cache()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)

    scheme = "http"
    cert = os.path.join(CERT_DIR, "server.pem")
    key = os.path.join(CERT_DIR, "server.key")
    if os.path.exists(cert) and os.path.exists(key):
        import ssl
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        scheme = "https"

    configured = is_configured(Handler.cfg)
    print("NNW 中英对照服务已启动: %s://%s:%d  model=%s  key=%s"
          % (scheme, args.host, args.port, Handler.cfg.get("model"),
             "已配置" if configured else "未配置"), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止", flush=True)


if __name__ == "__main__":
    main()
