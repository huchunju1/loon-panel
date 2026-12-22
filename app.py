#!/usr/bin/env python3
"""Loon 面板 — iPhone Loon MCP 网页仪表盘后端（仅标准库）。

浏览器 -> 本服务（NAS Docker, :8899）-> Loon MCP（Tailscale HTTPS 直连）。
MCP Key 只存在服务端 data/config.json（600 权限），不下发前端。
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
STATIC = BASE / "static"
DATA = Path(os.environ.get("LOON_PANEL_DATA", BASE / "data"))
CONFIG_PATH = DATA / "config.json"
PORT = int(os.environ.get("LOON_PANEL_PORT", "8899"))
DEFAULT_MCP_URL = "https://你的节点名.你的tailnet.ts.net/mcp"

# Loon 运行模式：0=分流(rule) 1=全局(global) 2=直连(direct)
MODE_MAP = {"rule": 0, "global": 1, "direct": 2}
DEFAULT_CLASH_URL = "http://192.168.1.1:9090"

_sessions: set[str] = set()
_subs_cache: dict = {"at": 0.0, "data": None}
_lock = threading.Lock()


# ---------------------------------------------------------------- config
def load_config():
    try:
        return json.loads(CONFIG_PATH.read_text("utf-8"))
    except Exception:
        return None


def save_config(cfg):
    DATA.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False), "utf-8")
    os.chmod(CONFIG_PATH, 0o600)


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 200_000)
    return f"pbkdf2${salt.hex()}${dk.hex()}"


def check_password(pw: str, stored: str) -> bool:
    try:
        _, salt_hex, dk_hex = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt_hex), 200_000)
        return hmac.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False


# ---------------------------------------------------------------- MCP client
class MCPError(Exception):
    pass


def mcp_call(tool: str, args: dict | None = None, timeout: int = 20):
    cfg = load_config()
    if not cfg:
        raise MCPError("未配置")
    body = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": tool, "arguments": args or {}},
    }).encode()
    req = urllib.request.Request(cfg["mcp_url"], data=body, method="POST", headers={
        "Authorization": f"Bearer {cfg['mcp_key']}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout,
                                    context=ssl.create_default_context()) as resp:
            text = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise MCPError(f"MCP HTTP {e.code}")
    except Exception as e:
        raise MCPError(f"MCP 连接失败: {e}")
    data = parse_rpc(text)
    if data.get("error"):
        raise MCPError(str(data["error"].get("message", "MCP 错误")))
    result = data.get("result") or {}
    if result.get("isError"):
        raise MCPError(text_of(result) or "MCP 工具返回错误")
    sc = result.get("structuredContent")
    if isinstance(sc, dict):
        return sc
    t = text_of(result)
    if t:
        try:
            return json.loads(t)
        except Exception:
            return {"text": t}
    return {}


def parse_rpc(text: str) -> dict:
    raw = (text or "").strip()
    if not raw:
        raise MCPError("MCP 空响应")
    if raw.startswith("{"):
        return json.loads(raw)
    for line in raw.splitlines():  # SSE
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload.startswith("{"):
                obj = json.loads(payload)
                if obj.get("result") or obj.get("error"):
                    return obj
    raise MCPError("无法解析 MCP 响应")


def text_of(result: dict) -> str:
    for c in result.get("content") or []:
        if isinstance(c, dict) and c.get("type") == "text":
            return c.get("text") or ""
    return ""


# ---------------------------------------------------------------- subscriptions
def fetch_subs():
    with _lock:
        if _subs_cache["data"] is not None and time.time() - _subs_cache["at"] < 1800:
            return _subs_cache["data"]
    # 分页读配置全文
    profile, offset, revision = "", 0, ""
    for page in range(8):
        args = {} if page == 0 else {"offset": offset, "revision": revision}
        r = mcp_call("loon_profile_get", args)
        revision = revision or str(r.get("revision") or "")
        if isinstance(r.get("content"), str):
            profile += r["content"]
        if not r.get("hasMore"):
            break
        nxt = r.get("offset")
        offset = nxt if isinstance(nxt, int) and nxt > offset else offset + len(r.get("content") or "")
    subs = parse_remote_proxy(profile)
    # 上次成功值持久化，查询失败/限流时回退显示并标记 stale
    cache_path = DATA / "subs-cache.json"
    try:
        last_good = json.loads(cache_path.read_text("utf-8"))
    except Exception:
        last_good = {}
    out = []
    for name, url in subs:
        info = fetch_sub_info(name, url)
        if info.get("total") is not None:
            last_good[name] = {k: info.get(k) for k in ("used", "total", "remaining", "expire")}
            last_good[name]["at"] = time.time()
        elif name in last_good:
            info.update(last_good[name])
            info["stale"] = True
        out.append(info)
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(last_good, ensure_ascii=False), "utf-8")
    except Exception:
        pass
    with _lock:
        _subs_cache.update(at=time.time(), data=out)
    return out


def parse_remote_proxy(profile: str):
    subs, section = [], ""
    for raw in profile.splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line.lower()
            continue
        if section != "[remote proxy]" or "=" not in line:
            continue
        name, rest = line.split("=", 1)
        parts = [p.strip() for p in rest.split(",")]
        url = parts[0] if parts else ""
        if not re.match(r"https?://", url):
            continue
        if any(re.match(r"enabled\s*=\s*false", p, re.I) for p in parts):
            continue
        subs.append((name.strip() or "订阅", url))
    return subs


def fetch_sub_info(name: str, url: str) -> dict:
    info = {"name": name, "used": None, "total": None, "remaining": None, "expire": None}
    # 订阅链接可能含未编码中文，urllib 会 ascii 编码失败，先 quote
    p = urllib.parse.urlsplit(url)
    url = urllib.parse.urlunsplit((p.scheme, p.netloc,
                                    urllib.parse.quote(p.path),
                                    urllib.parse.quote(p.query, safe="=&%"),
                                    p.fragment))
    header = ""
    last_err = None
    try:  # 单次请求，避免触发订阅方限流(429)
        req = urllib.request.Request(url, headers={"User-Agent": "Loon/5.0 (iPhone; iOS 18.0)"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            header = resp.headers.get("subscription-userinfo") or ""
            resp.read(1024)  # 不需要正文，读一点即弃
        if not header:
            last_err = "响应无 subscription-userinfo 头"
    except Exception as e:
        last_err = str(e)
    try:
        if not header:
            raise RuntimeError(last_err or "查询失败")
        fields = {}
        for chunk in header.split(";"):
            if "=" in chunk:
                k, v = chunk.split("=", 1)
                try:
                    fields[k.strip().lower()] = float(v.strip())
                except ValueError:
                    pass
        if fields:
            used = fields.get("upload", 0) + fields.get("download", 0)
            total = fields.get("total") or None
            info.update(used=used, total=total,
                        remaining=(total - used) if total else None,
                        expire=fields.get("expire") or None)
    except Exception as e:
        info["error"] = str(e)
    return info


# ---------------------------------------------------------------- topology
def _topo_column(counter: dict, cap: int = 12):
    """{name:(bytes,count)} -> (sorted top list, set of kept names); rest merged into 其他."""
    items = sorted(counter.items(), key=lambda kv: -kv[1][0])
    kept, other_b, other_c = [], 0, 0
    for name, (b, c) in items:
        if len(kept) < cap:
            kept.append({"name": name, "bytes": b, "count": c})
        else:
            other_b += b
            other_c += c
    if other_c:
        kept.append({"name": "其他", "bytes": other_b, "count": other_c})
    return kept, {x["name"] for x in kept}


def _aggregate_topology(rows):
    """rows: [(col1, col2, col3, bytes)] -> topology payload columns+links."""
    cols = [dict(), dict(), dict()]
    links = [dict(), dict()]
    for a, b, c, nbytes in rows:
        for i, name in enumerate((a, b, c)):
            cur = cols[i].setdefault(name, [0, 0])
            cur[0] += nbytes
            cur[1] += 1
        for i, pair in enumerate(((a, b), (b, c))):
            cur = links[i].setdefault(pair, [0, 0])
            cur[0] += nbytes
            cur[1] += 1
    col_lists, kept_sets = [], []
    for counter in cols:
        lst, kept = _topo_column(counter)
        col_lists.append(lst)
        kept_sets.append(kept)

    def map_name(name, kept):
        return name if name in kept else "其他"

    link_lists = []
    for i, link in enumerate(links):
        merged = {}
        for (frm, to), (b, c) in link.items():
            key = (map_name(frm, kept_sets[i]), map_name(to, kept_sets[i + 1]))
            cur = merged.setdefault(key, [0, 0])
            cur[0] += b
            cur[1] += c
        link_lists.append(sorted(
            ({"from": f, "to": t, "bytes": b, "count": c}
             for (f, t), (b, c) in merged.items()),
            key=lambda x: -x["bytes"]))
    return col_lists, link_lists


def clash_topology():
    cfg = load_config() or {}
    secret = (cfg.get("clash_secret") or "").strip()
    if not secret:
        return {"needsConfig": True,
                "clashUrl": cfg.get("clash_url") or DEFAULT_CLASH_URL}
    url = (cfg.get("clash_url") or DEFAULT_CLASH_URL).rstrip("/")
    device_names = cfg.get("device_names") or {}
    req = urllib.request.Request(url + "/connections", headers={
        "Authorization": f"Bearer {secret}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise MCPError(f"Clash API HTTP {e.code}（Secret 可能不对）")
    except Exception as e:
        raise MCPError(f"Clash API 连接失败: {e}")
    conns = data.get("connections") or []
    rows = []
    for conn in conns:
        meta = conn.get("metadata") or {}
        ip = meta.get("sourceIP") or "未知设备"
        device = device_names.get(ip) or ip
        rule = conn.get("rulePayload") or conn.get("rule") or "Match"
        chains = conn.get("chains") or []
        exit_node = chains[-1] if chains else "DIRECT"
        nbytes = (conn.get("upload") or 0) + (conn.get("download") or 0)
        rows.append((str(device), str(rule), str(exit_node), nbytes))
    (devices, rules, exits), (links1, links2) = _aggregate_topology(rows)
    return {"downloadTotal": data.get("downloadTotal") or 0,
            "uploadTotal": data.get("uploadTotal") or 0,
            "active": len(conns), "devices": devices, "rules": rules,
            "exits": exits, "links1": links1, "links2": links2}


def loon_topology():
    # loon_request_list limit 上限 50，游标分页拉 4 页
    items, cursor = [], None
    for _ in range(4):
        args = {"limit": 50}
        if cursor:
            args["cursor"] = cursor
        r = mcp_call("loon_request_list", args)
        batch = r.get("items") or []
        items.extend(batch)
        cursor = r.get("nextCursor")
        if not cursor or not batch:
            break
    rows, down_total, up_total = [], 0, 0
    for it in items:
        host = it.get("host") or "未知域名"
        policy = it.get("policy") or "取消/拦截"
        path = it.get("policyPath") or ""
        exit_node = path.split("▶")[-1].strip() if path else policy
        down, up = it.get("downloadBytes") or 0, it.get("uploadBytes") or 0
        down_total += down
        up_total += up
        rows.append((str(host), str(policy), str(exit_node) or policy, down + up))
    (devices, rules, exits), (links1, links2) = _aggregate_topology(rows)
    return {"downloadTotal": down_total, "uploadTotal": up_total,
            "active": len(items), "devices": devices, "rules": rules,
            "exits": exits, "links1": links1, "links2": links2}


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "LoonPanel/1.0"

    def log_message(self, fmt, *args):  # 只打路径，不打查询串里的敏感值
        print(f"{self.address_string()} {self.command} {urllib.parse.urlparse(self.path).path}")

    # ---- helpers
    def send_json(self, obj, code=200, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def authed(self):
        cookie = self.headers.get("Cookie") or ""
        m = re.search(r"loon_session=([^;]+)", cookie)
        return bool(m and m.group(1) in _sessions)

    # ---- routing
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path, q = u.path, urllib.parse.parse_qs(u.query)
        if path in ("/", "/index.html"):
            return self.serve_static("index.html", "text/html; charset=utf-8")
        if path == "/api/state":
            cfg = load_config()
            return self.send_json({"needsSetup": cfg is None,
                                   "authed": self.authed(),
                                   "defaultMcpUrl": DEFAULT_MCP_URL})
        if not path.startswith("/api/"):
            return self.send_json({"error": "not found"}, 404)
        if not self.authed():
            return self.send_json({"error": "未登录"}, 401)
        try:
            if path == "/api/status":
                return self.send_json(mcp_call("loon_status"))
            if path == "/api/policies":
                return self.send_json(mcp_call("loon_policy_list", {"limit": 100}))
            if path == "/api/policy":
                return self.send_json(self.policy_detail(q.get("group", [""])[0]))
            if path == "/api/stats":
                return self.send_json(mcp_call("loon_request_stats"))
            if path == "/api/request-status":
                return self.send_json(mcp_call("loon_request_status"))
            if path == "/api/top":
                by = q.get("by", ["node"])[0]
                if by not in ("node", "policy", "domain"):
                    by = "node"
                return self.send_json(mcp_call("loon_request_top",
                                               {"groupBy": by, "limit": 30}))
            if path == "/api/memory":
                return self.send_json(mcp_call("loon_memory"))
            if path == "/api/subs":
                return self.send_json({"items": fetch_subs()})
            if path == "/api/rule-stats":
                return self.send_json(mcp_call("loon_rule_stats"))
            if path == "/api/rules":
                args = {"limit": self.int_param(q, "limit", 100, 1, 500),
                        "offset": self.int_param(q, "offset", 0, 0, 10_000_000)}
                source = (q.get("source", [""])[0] or "").strip()
                if source:
                    args["source"] = source
                return self.send_json(mcp_call("loon_rule_list", args))
            if path == "/api/rule-search":
                keyword = (q.get("keyword", [""])[0] or "").strip()
                if not keyword:
                    return self.send_json({"error": "缺 keyword"}, 400)
                return self.send_json(mcp_call("loon_rule_search", {
                    "keyword": keyword,
                    "limit": self.int_param(q, "limit", 100, 1, 500),
                    "offset": self.int_param(q, "offset", 0, 0, 10_000_000)}))
            if path == "/api/rule-match":
                host = (q.get("host", [""])[0] or "").strip()
                if not host:
                    return self.send_json({"error": "缺 host"}, 400)
                return self.send_json(mcp_call("loon_rule_match", {"host": host}))
            if path == "/api/requests":
                return self.send_json(mcp_call("loon_request_list", {
                    "limit": self.int_param(q, "limit", 50, 1, 200)}))
            if path == "/api/dns":
                host = (q.get("host", [""])[0] or "").strip()
                if not host:
                    return self.send_json({"error": "缺 host"}, 400)
                dtype = (q.get("type", ["all"])[0] or "all").strip()
                if dtype not in ("A", "AAAA", "all"):
                    return self.send_json({"error": "type 须为 A/AAAA/all"}, 400)
                return self.send_json(mcp_call("loon_dns_query",
                                               {"host": host, "type": dtype}))
            if path == "/api/mitm":
                return self.send_json(mcp_call("loon_mitm_status"))
            if path == "/api/logs":
                return self.send_json(mcp_call("loon_log_list"))
            if path == "/api/topology/clash":
                return self.send_json(clash_topology())
            if path == "/api/topology/loon":
                return self.send_json(loon_topology())
            return self.send_json({"error": "not found"}, 404)
        except MCPError as e:
            return self.send_json({"error": str(e)}, 502)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        body = self.read_json()
        if path == "/api/setup":
            if load_config() is not None:
                return self.send_json({"error": "已配置"}, 409)
            url = (body.get("mcp_url") or DEFAULT_MCP_URL).strip()
            key = (body.get("mcp_key") or "").strip()
            pw = body.get("panel_password") or ""
            if not key or len(pw) < 4:
                return self.send_json({"error": "MCP Key 必填，面板密码至少 4 位"}, 400)
            save_config({"mcp_url": url, "mcp_key": key,
                         "panel_password_hash": hash_password(pw)})
            return self.send_json({"ok": True})
        if path == "/api/login":
            cfg = load_config()
            if not cfg:
                return self.send_json({"error": "尚未配置"}, 409)
            if not check_password(body.get("password") or "", cfg["panel_password_hash"]):
                return self.send_json({"error": "密码错误"}, 401)
            token = secrets.token_urlsafe(32)
            _sessions.add(token)
            return self.send_json({"ok": True}, headers={
                "Set-Cookie": f"loon_session={token}; HttpOnly; Path=/; SameSite=Lax; Max-Age=2592000"})
        if path == "/api/logout":
            cookie = self.headers.get("Cookie") or ""
            m = re.search(r"loon_session=([^;]+)", cookie)
            if m:
                _sessions.discard(m.group(1))
            return self.send_json({"ok": True}, headers={
                "Set-Cookie": "loon_session=; HttpOnly; Path=/; Max-Age=0"})
        if not path.startswith("/api/"):
            return self.send_json({"error": "not found"}, 404)
        if not self.authed():
            return self.send_json({"error": "未登录"}, 401)
        try:
            if path == "/api/select":
                group, node = body.get("group") or "", body.get("node") or ""
                if not group or not node:
                    return self.send_json({"error": "缺 group/node"}, 400)
                code = (f"var ok = $config.setSelectPolicy({json.dumps(group)}, {json.dumps(node)});"
                        f"var now = $config.getSelectedPolicy({json.dumps(group)});"
                        f"$done({{ok: !!ok, selected: now ? String(now) : ''}});")
                return self.send_json(self.script_result(code))
            if path == "/api/mode":
                mode = body.get("mode") or ""
                if mode not in MODE_MAP:
                    return self.send_json({"error": "mode 须为 rule/global/direct"}, 400)
                code = f"var ok = $config.setRunningModel({MODE_MAP[mode]}); $done({{ok: !!ok}});"
                return self.send_json(self.script_result(code))
            if path == "/api/settings/clash":
                cfg = load_config()
                if not cfg:
                    return self.send_json({"error": "尚未配置"}, 409)
                url = (body.get("url") or "").strip()
                secret = (body.get("secret") or "").strip()
                if url:
                    if not re.match(r"https?://", url):
                        return self.send_json({"error": "地址须以 http:// 或 https:// 开头"}, 400)
                    cfg["clash_url"] = url.rstrip("/")
                if secret:
                    cfg["clash_secret"] = secret
                if "device_names" in body:
                    names = body.get("device_names")
                    if isinstance(names, str):
                        try:
                            names = json.loads(names) if names.strip() else {}
                        except Exception:
                            return self.send_json({"error": "设备名映射须为 JSON 对象"}, 400)
                    if not isinstance(names, dict):
                        return self.send_json({"error": "设备名映射须为 JSON 对象"}, 400)
                    cfg["device_names"] = {str(k): str(v) for k, v in names.items()}
                save_config(cfg)
                return self.send_json({"ok": True})
            if path == "/api/benchmark":
                group = body.get("group") or ""
                if not group:
                    return self.send_json({"error": "缺 group"}, 400)
                return self.send_json(mcp_call("loon_benchmark_group",
                                               {"group": group}, timeout=60))
            return self.send_json({"error": "not found"}, 404)
        except MCPError as e:
            return self.send_json({"error": str(e)}, 502)

    @staticmethod
    def int_param(q, name, default, lo, hi):
        try:
            return max(lo, min(hi, int(q.get(name, [default])[0])))
        except (TypeError, ValueError):
            return default

    def policy_detail(self, group: str):
        items, offset, selected, gtype = [], 0, None, ""
        for _ in range(10):
            r = mcp_call("loon_policy_get", {"group": group, "limit": 100, "offset": offset})
            gtype = gtype or str(r.get("type") or "")
            selected = selected or r.get("selected")
            batch = r.get("items") or []
            items.extend(batch)
            if not r.get("hasMore"):
                break
            nxt = r.get("offset")
            offset = nxt if isinstance(nxt, int) and nxt > offset else offset + len(batch)
        return {"name": group, "type": gtype, "selected": selected, "items": items}

    def script_result(self, code: str):
        r = mcp_call("loon_script_run", {"code": code, "timeout": 10}, timeout=25)
        return r.get("result", r) if isinstance(r, dict) else {"result": r}

    def serve_static(self, name, ctype):
        p = STATIC / name
        if not p.is_file():
            return self.send_json({"error": "static missing"}, 500)
        body = p.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    DATA.mkdir(parents=True, exist_ok=True)
    print(f"Loon 面板监听 0.0.0.0:{PORT}，数据目录 {DATA}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
