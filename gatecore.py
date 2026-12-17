#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gatecore — 自研 VPN Gate 家宽出口核心 v1（纯 Python 标准库，零依赖）

功能：拉取 VPN Gate 公开节点列表 → 探测/排序（历史数据加权）→ OpenVPN 隧道管理
     → 本地混合网关（SOCKS5 + HTTP，同口，出站绑定 tun 设备）
     → Web 控制面板（状态/按国家筛选/节点实测/一键切换/模式选择）
     → 健康检查与自动切换（智能自动 / 固定国家 / 固定 IP 三种模式）

设计原则：全源码可审计；状态全在 DATA_DIR 的 JSON 文件里；不碰系统其它服务。
运行：sudo python3 gatecore.py serve   （tun 与 SO_BINDTODEVICE 需要 root）
"""
import base64, bisect, csv, hashlib, io, ipaddress, json, math, os, random, re
from array import array
import signal, socket, ssl, struct, subprocess, sys, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("GATECORE_DATA", BASE)
API_URLS = [
    "https://www.vpngate.net/api/iphone/",   # 官方主源（https）
    "http://www.vpngate.net/api/iphone/",    # 官方备用路径（http）
    # 第三方镜像：GitHub + jsDelivr 转存的官方 CSV（每小时更新）。官方每次只返回
    # 全部志愿者的一小部分子集，各快照差异很大，多源并集能显著扩大节点池。
    "https://cdn.jsdelivr.net/gh/GeorgeXie2333/vpngate-list-mirror@latest/data/vpngate.csv",
    "https://fastly.jsdelivr.net/gh/GeorgeXie2333/vpngate-list-mirror@latest/data/vpngate.csv",
]
POOL_TTL = 172800   # 累积池：保留最后在线 48 小时内的节点
POOL_MAX = 1200     # 累积池上限，超出丢最久未见的（1200 约 16 MB 池文件，小机内存可承受）
TUN_DEV = os.environ.get("GATECORE_TUN", "geotun0")
EXIT_CHECK_URL = "http://ip-api.com/json/?fields=status,query,country,countryCode,isp,org"

def p(*names): return os.path.join(DATA, *names)

# ---------------------------------------------------------------- config/state
def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f: return json.load(f)
    except Exception: return default

def save_json(path, obj):
    # 临时名带 pid+线程号：面板/健康/轮探等多个线程（及 CLI 进程）会并发存同一文件，
    # 共用同一个 .tmp 时 os.replace 会互相抢文件（ENOENT），甚至覆盖彼此内容。
    tmp = "%s.tmp.%d.%d" % (path, os.getpid(), threading.get_ident())
    with open(tmp, "w", encoding="utf-8") as f: json.dump(obj, f, ensure_ascii=False, indent=1)
    # 保留属主与权限: 原文件在则跟随原文件, 否则跟随所在目录。
    # 否则 root 保存会把属主翻转, 低权限进程 (如守候巡查) 读不到文件时
    # 可能误判"配置不存在"而重建凭据 (2026-11-22 实际发生过)。
    try:
        ref = path if os.path.exists(path) else os.path.dirname(path)
        st = os.stat(ref)
        os.chown(tmp, st.st_uid, st.st_gid)
        if os.path.exists(path): os.chmod(tmp, st.st_mode & 0o7777)
    except Exception: pass
    os.replace(tmp, path)

def get_config():
    path = p("config.json")
    if not os.path.exists(path):
        cfg = {
            "gateway_port": int(os.environ.get("GATECORE_PORT", "18500")),
            "gateway_user": "gate",
            "gateway_pass": hashlib.sha256(os.urandom(32)).hexdigest()[:16],
            "panel_port": int(os.environ.get("GATECORE_PANEL_PORT", "18787")),
            "panel_bind": os.environ.get("GATECORE_PANEL_BIND", "127.0.0.1"),
            "panel_path": hashlib.sha256(os.urandom(32)).hexdigest()[:10],
            "panel_user": "admin",
            "panel_pass": hashlib.sha256(os.urandom(32)).hexdigest()[:16],
        }
        save_json(path, cfg)
        try: os.chmod(path, 0o600)
        except Exception: pass
        print("[config] 已生成 config.json（网关/面板凭据在内，0600）", flush=True)
        return cfg
    cfg = load_json(path, None)
    if cfg is None:
        # 文件存在却读不到/解析失败 (如权限被改、内容损坏): 宁可报错退出,
        # 绝不静默重建一份新凭据——那会让网关与客户端凭据悄无声息地分家。
        raise SystemExit("[config] config.json 存在但无法读取或解析, 拒绝静默重建: " + path)
    return cfg

def get_state():
    return load_json(p("state.json"), {"mode": "manual", "cc": "", "current": None,
                                       "fail_count": 0, "events": [],
                                       "watch": [], "watch_interval": 900, "watch_hits": [],
                                       "favorites": [], "fav_status": {}})
def set_state(st): save_json(p("state.json"), st)

def add_event(msg):
    st = get_state()
    st.setdefault("events", []).append({"t": time.strftime("%H:%M:%S"), "msg": msg})
    st["events"] = st["events"][-50:]
    set_state(st)
    print("[event]", msg, flush=True)

# ---------------------------------------------------------------- panel live（进度 / 指标 / 节点缓存 / JSON 载荷）
PROGRESS = {"active": False, "step": "idle", "detail": "", "t": 0}
def set_progress(step, detail=""):
    PROGRESS.update({"active": True, "step": step, "detail": detail, "t": time.time()})
def clear_progress(ok=True, msg=""):
    PROGRESS.update({"active": False, "step": "done" if ok else "fail", "detail": msg, "t": time.time()})

METRICS = []
METRICS_LOCK = threading.Lock()
def metrics_add(web_ms=None, speed_mbps=None):
    """出口指标环形缓存（最近 200 个采样点，仅内存，重启重新累计）：
    健康检查每 30 秒给 web_ms，测速每 10 分钟给 speed_mbps，缺项沿用上一点。"""
    with METRICS_LOCK:
        last = METRICS[-1] if METRICS else {}
        METRICS.append({"t": time.strftime("%H:%M:%S"),
                        "web_ms": web_ms if web_ms is not None else last.get("web_ms"),
                        "speed_mbps": speed_mbps if speed_mbps is not None else last.get("speed_mbps"),
                        "sm": speed_mbps is not None})
        del METRICS[:-200]

_NODES_CACHE = {"t": 0, "nodes": None}
def cached_nodes():
    """enrich 后的节点列表缓存 30 秒：面板实时推送与节点接口共用，
    避免每次推送都对全池重新分类（1 GB 小机上这是面板侧最大的 CPU 项）。"""
    if _NODES_CACHE["nodes"] is None or time.time() - _NODES_CACHE["t"] > 30:
        _NODES_CACHE["nodes"] = enrich(fetch_nodes()); _NODES_CACHE["t"] = time.time()
    return _NODES_CACHE["nodes"]

def node_payload(n, hist, prb, favset, cur):
    e = hist.get(node_key(n), {})
    tot = e.get("ok", 0) + e.get("fail", 0)
    pe = prb.get(n["ip"]) or {}
    return {"ip": n["ip"], "cc": n["cc"], "country": n.get("country", ""), "isp": n.get("isp") or "",
            "res": n.get("residential"), "proto": n.get("proto", ""), "ping": n.get("ping"),
            "speed": round((n.get("speed") or 0) / 1e6), "sessions": n.get("sessions"),
            "rank": n.get("rank"), "ms": e.get("ms"),
            "rate": (round(e["ok"] * 100 / tot) if tot else None),
            "probe_ok": pe.get("ok"), "probe_ms": pe.get("ms"), "purity": n.get("purity"),
            "premium": bool(n.get("premium")),
            "fav": n["ip"] in favset, "cur": bool(cur) and n["ip"] == cur.get("ip")}

def status_payload():
    """面板实时状态 JSON：当前连接、切换进度、池统计、国家分布、冷备队列、
    最近事件与指标序列。SSE 推送与 /api/status 共用。"""
    st = get_state(); cur = st.get("current")
    nodes = cached_nodes()
    by_ip = {n["ip"]: n for n in nodes}
    prb = get_probe()
    alive = sum(1 for v in prb.values() if v.get("ok") is True)
    by_cc = {}
    for n in nodes:
        a = by_cc.setdefault(n["cc"], {"cc": n["cc"], "name": n.get("country", ""), "total": 0, "res": 0})
        a["total"] += 1
        if n.get("residential") is True: a["res"] += 1
    pvals = [n["purity"] for n in nodes if n.get("purity") is not None]
    stats = {"total": len(nodes), "res": sum(1 for n in nodes if n.get("residential") is True),
             "countries": len(by_cc), "watch": len(st.get("watch", [])),
             "alive": alive, "probed": len(prb),
             "premium": sum(1 for n in nodes if n.get("premium")),
             "purity_avg": (round(sum(pvals) / len(pvals)) if pvals else None)}
    fstat = st.get("fav_status", {})
    queue = []
    pos = 0
    for ip in [x for x in st.get("favorites", []) if x]:
        nd = by_ip.get(ip); fs = fstat.get(ip, {})
        is_cur = bool(cur) and ip == cur.get("ip")
        if not is_cur: pos += 1
        queue.append({"ip": ip, "cur": is_cur, "pos": 0 if is_cur else pos,
                      "cc": nd["cc"] if nd else None,
                      "isp": ((nd.get("isp") or "")[:16] if nd else None), "inpool": bool(nd),
                      "purity": nd.get("purity") if nd else None,
                      "ok": fs.get("ok"), "ms": fs.get("ms")})
    with METRICS_LOCK: metrics = list(METRICS[-60:])
    purity_detail = None
    if cur:
        ex_ip = (cur.get("exit") or {}).get("ip") or cur.get("ip")
        nd_cur = by_ip.get(cur.get("ip"))
        sc, ded, grade = purity_of(ex_ip, nd_cur.get("residential") if nd_cur else None)
        purity_detail = {"score": sc, "grade": grade, "ded": ded,
                         "lists_ts": _PURITY["fetched_ts"] or None}
    return {"mode": st.get("mode", "manual"), "cc": st.get("cc", ""), "current": cur,
            "progress": dict(PROGRESS), "stats": stats,
            "by_cc": sorted(by_cc.values(), key=lambda a: -a["total"])[:8],
            "queue": queue, "purity": purity_detail, "events": (st.get("events", [])[-15:])[::-1], "metrics": metrics}

# ---------------------------------------------------------------- node list
def _fetch_one(url):
    """抓一个源的 CSV 并解析成节点行；失败抛异常，由调用方容忍。"""
    req = urllib.request.Request(url, headers={"User-Agent": "gatecore/1.0"})
    raw = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "replace")
    lines = [l for l in raw.splitlines() if l and not l.startswith("*")]
    if len(lines) < 2: raise RuntimeError("API 返回异常")
    hdr = lines[0].lstrip("#").split(",")
    rows = []
    for r in csv.DictReader(io.StringIO("\n".join(lines[1:])), fieldnames=hdr):
        try:
            cfg_b64 = r.get("OpenVPN_ConfigData_Base64") or ""
            if not cfg_b64: continue
            rows.append({
                "host": r["HostName"], "ip": r["IP"],
                "hostname": r["HostName"], "operator": r.get("Operator", ""),
                "score": int(r["Score"]), "ping": int(r["Ping"]),
                "speed": int(r["Speed"]), "cc": r["CountryShort"],
                "country": r["CountryLong"], "sessions": int(r["NumVpnSessions"]),
                "uptime": int(r["Uptime"]), "cfg": cfg_b64,
            })
        except Exception: continue
    return rows

def fetch_nodes(force=False):
    """多源抓取 + 累积池。官方每次只返回全部志愿者的一小部分子集，各源、各时刻的
    快照差异很大，所以抓取结果按 IP 并入持久池（nodes.json）：见过的节点保留
    first_seen/last_seen，只淘汰 48 小时未再出现的。返回整个池（新鲜的在前）。
    全部源失败时沿用旧池；无池可用才抛异常。"""
    cache = p("nodes.json")
    pool = load_json(cache, [])
    if not isinstance(pool, list): pool = []
    if not force and pool and os.path.exists(cache) and time.time() - os.path.getmtime(cache) < 900:
        return pool
    now = int(time.time())
    results = {}
    def grab(url):
        try: results[url] = _fetch_one(url)
        except Exception as ex: results[url] = ex
    threads = [threading.Thread(target=grab, args=(u,)) for u in API_URLS]
    for t in threads: t.start()
    for t in threads: t.join()
    fresh = []
    for u in API_URLS:
        r = results.get(u)
        if isinstance(r, list): fresh.extend(r)
        else: print("[fetch] 源失败 %s: %s" % (u, r), flush=True)
    if not fresh:
        if pool:
            print("[fetch] 全部源失败，沿用累积池（%d 个）" % len(pool), flush=True)
            return pool
        raise RuntimeError("API 返回异常（全部源失败）")
    by_ip = {}
    for n in pool:
        n.setdefault("first_seen", now); n.setdefault("last_seen", now)
        by_ip[n["ip"]] = n
    for row in fresh:
        ip = row["ip"]
        if ip in by_ip:
            keep = by_ip[ip]; fs = keep.get("first_seen", now)
            keep.update(row); keep["first_seen"] = fs; keep["last_seen"] = now
        else:
            row["first_seen"] = now; row["last_seen"] = now
            by_ip[ip] = row
    merged = [n for n in by_ip.values() if now - n.get("last_seen", now) <= POOL_TTL]
    merged.sort(key=lambda n: -n.get("last_seen", now))
    merged = merged[:POOL_MAX]
    save_json(cache, merged)
    return merged

def parse_remote(cfg_text):
    """从 .ovpn 文本里取 (remote_host, port, proto, has_tls_auth)"""
    host = port = None; proto = "udp"; tls = False
    for line in cfg_text.splitlines():
        s = line.strip()
        if s.startswith("remote "):
            parts = s.split()
            if len(parts) >= 2: host = parts[1]
            if len(parts) >= 3:
                try: port = int(parts[2])
                except Exception: pass
        elif s.startswith("proto "):
            proto = s.split()[1].lower()
        elif s.startswith(("tls-auth", "tls-crypt")):
            tls = True
    return host, port, proto, tls

def node_key(n): return "%s|%s" % (n["ip"], n.get("port") or "")

def enrich(nodes):
    """解码配置，补上 port/proto/tls 字段（缓存解码结果）"""
    cache = load_json(p("endpoints.json"), {})
    dirty = False
    for n in nodes:
        k = n["ip"]
        if k in cache:
            n.update(cache[k]); continue
        try:
            text = base64.b64decode(n["cfg"]).decode("utf-8", "replace")
            host, port, proto, tls = parse_remote(text)
            info = {"port": port, "proto": proto, "tls": tls, "remote_host": host}
        except Exception:
            info = {"port": None, "proto": "udp", "tls": False, "remote_host": None}
        cache[k] = info; n.update(info); dirty = True
    if dirty: save_json(p("endpoints.json"), cache)
    return classify_nodes(nodes)

# ---------------------------------------------------------------- residential classification
# 分类逻辑（多信号、可解释）：
#   项目/学术 → 非家宽：hostname 以 public-vpn- 开头，或 operator 含 "Academic Use Only"/"Nobori"
#   机房 → 非家宽：ip-api 的 isp/org/as 命中数据中心/云/大学关键词
#   家宽：hostname 为 vpn<纯数字>（志愿者匿名主机名），或 operator 形如 "XXX's owner"（个人桌面）
#   其余 → 未知（不奖不罚）
DC_KEYWORDS = ["softether", "university", "academic", "data center", "datacenter",
               "hosting", "cloud", "amazon", "google llc", "microsoft", "oracle",
               "digitalocean", "linode", "vultr", "hetzner", "ovh", "contabo",
               "leaseweb", "choopa", "m247", "datacamp", "server"]
PREFER_RES = os.environ.get("GATECORE_PREFER_RES", "1") != "0"

def _isp_lookup(ips):
    """ip-api 批量查归属（isp/org/as + proxy/hosting 标记），结果缓存 24h 到 isp.json。
    proxy/hosting 是精品层判定的一道门：双 False 才算未被风控库登记为代理/机房。"""
    cache = load_json(p("isp.json"), {})
    now = int(time.time())
    todo = [ip for ip in ips if ip not in cache or "proxy" not in cache[ip]
            or now - cache[ip].get("ts", 0) > 86400]
    for i in range(0, len(todo), 100):
        chunk = todo[i:i + 100]
        try:
            body = json.dumps([{"query": ip, "fields": "status,query,isp,org,as,proxy,hosting"} for ip in chunk]).encode()
            req = urllib.request.Request("http://ip-api.com/batch", data=body,
                                         headers={"Content-Type": "application/json", "User-Agent": "gatecore/1.0"})
            for item in json.loads(urllib.request.urlopen(req, timeout=25).read().decode()):
                if item.get("status") == "success":
                    cache[item["query"]] = {"isp": item.get("isp", ""), "org": item.get("org", ""),
                                            "as": item.get("as", ""), "proxy": item.get("proxy"),
                                            "hosting": item.get("hosting"), "ts": now}
        except Exception as ex:
            print("[classify] ip-api 查询失败:", ex, flush=True)
    save_json(p("isp.json"), cache)
    return cache

def classify_nodes(nodes):
    """给每个节点打上 residential ∈ {True, False, None} + 归属信息，并同步家宽清单"""
    isp = _isp_lookup([n["ip"] for n in nodes])
    for n in nodes:
        info = isp.get(n["ip"], {})
        n["isp"], n["org"], n["as"] = info.get("isp", ""), info.get("org", ""), info.get("as", "")
        n["proxy"], n["hosting"] = info.get("proxy"), info.get("hosting")
        hn = (n.get("hostname") or "").lower(); op = (n.get("operator") or "").lower()
        blob = (n["isp"] + " " + n["org"] + " " + n["as"]).lower()
        if hn.startswith("public-vpn-") or "academic use only" in op or "nobori" in op:
            n["residential"], n["cls_reason"] = False, "项目方学术服务器"
        elif any(k in blob for k in DC_KEYWORDS):
            n["residential"], n["cls_reason"] = False, "机房/云归属"
        elif re.fullmatch(r"vpn\d+", hn) or "'s owner" in op:
            n["residential"], n["cls_reason"] = True, "志愿者个人设备"
        else:
            n["residential"], n["cls_reason"] = None, "信号不足"
    purity_attach(nodes)
    premium_attach(nodes)
    sync_residential(nodes)
    return nodes

def sync_residential(nodes):
    """把真正的家宽节点同步成独立清单 residential.json（按评分排序）"""
    hist = get_history()
    res = []
    for n in nodes:
        if n.get("residential") is True:
            res.append({"ip": n["ip"], "cc": n["cc"], "country": n["country"],
                        "isp": n.get("isp", ""), "org": n.get("org", ""),
                        "hostname": n.get("hostname", ""), "operator": n.get("operator", ""),
                        "proto": n.get("proto", ""), "port": n.get("port"),
                        "score": n["score"], "ping": n["ping"],
                        "speed_mbps": round(n["speed"] / 1e6, 1), "sessions": n["sessions"],
                        "rank": rank_score(n, hist)})
    res.sort(key=lambda x: -x["rank"])
    save_json(p("residential.json"), {"updated": time.strftime("%Y-%m-%d %H:%M:%S"),
                                      "count": len(res), "nodes": res})
    return res

# ---------------------------------------------------------------- IP 纯净度质检
# 模型参考公开透明的 IP 质检口径（黑名单命中 / 同 /24 邻居污染 / 网络类型，
# 带硬上限封顶，证据不足不出分），但分数由 gatecore 按下方常数自算，
# 与任何第三方检测站的数字不保证一致。名单运行时从公开源下载到 DATA/purity/
# 缓存（不随仓库分发）：ipsum（stamparm 聚合黑名单，带命中源计数）、
# Spamhaus DROP（高危网段）、Tor 出口列表。bitwire 聚合表有 340 万条且
# 数据为 CC BY-NC-SA，体积与许可都不适合 1 GB 小机，故不接入。
# 内存形态：排序 uint32 数组 + 二分查找，三份名单合计约 2 MB。
PURITY_SOURCES = [
    ("ipsum.txt", "https://raw.githubusercontent.com/stamparm/ipsum/master/ipsum.txt"),
    ("drop.txt", "https://www.spamhaus.org/drop/drop.txt"),
    ("tor.txt", "https://check.torproject.org/torbulkexitlist"),
]
PURITY_TTL = 86400          # 名单每日刷新
PURITY_STALE = 7 * 86400    # 超过 7 天未更新视为证据不足，不出分
_PURITY = {"ready": False, "fetched_ts": 0, "ipsum_ips": None, "ipsum_cnt": None,
           "net24_keys": None, "net24_cnt": None, "drop_lo": None, "drop_hi": None,
           "tor_ips": None}
_PURITY_LOCK = threading.Lock()

def _ip2int(ip):
    try:
        a, b, c, d = ip.split(".")
        return (int(a) << 24) | (int(b) << 16) | (int(c) << 8) | int(d)
    except Exception:
        return None

def _purity_dir():
    d = p("purity")
    try: os.makedirs(d, exist_ok=True)
    except Exception: pass
    return d

def _parse_purity_texts(ipsum_text, drop_text, tor_text):
    """把三份名单文本解析成紧凑数组结构；纯函数，供逻辑测试直接驱动。"""
    pairs = []
    net24 = {}
    for line in ipsum_text.splitlines():
        if not line or line.startswith("#"): continue
        parts = line.split()
        if len(parts) < 2: continue
        v = _ip2int(parts[0])
        if v is None: continue
        try: cnt = int(parts[1])
        except Exception: continue
        pairs.append((v, min(cnt, 255)))
        k = v >> 8
        net24[k] = net24.get(k, 0) + 1
    pairs.sort()
    ipsum_ips = array("I", [x[0] for x in pairs])
    ipsum_cnt = array("B", [x[1] for x in pairs])
    keys = sorted(net24)
    net24_keys = array("I", keys)
    net24_cnt = array("H", [min(net24[k], 65535) for k in keys])
    drop = []
    for line in drop_text.splitlines():
        line = line.strip()
        if not line or line.startswith(";"): continue
        net = line.split(";")[0].strip()
        try:
            n = ipaddress.ip_network(net)
            if n.version == 4:
                drop.append((int(n.network_address), int(n.broadcast_address)))
        except Exception: continue
    drop.sort()
    drop_lo = array("I", [x[0] for x in drop])
    drop_hi = array("I", [x[1] for x in drop])
    tor = sorted(v for v in (_ip2int(l.strip()) for l in tor_text.splitlines()) if v is not None)
    return {"ipsum_ips": ipsum_ips, "ipsum_cnt": ipsum_cnt,
            "net24_keys": net24_keys, "net24_cnt": net24_cnt,
            "drop_lo": drop_lo, "drop_hi": drop_hi, "tor_ips": array("I", tor)}

def _purity_load_disk():
    """从 DATA/purity/ 缓存解析名单进内存；无缓存返回 False。绝不联网。"""
    d = _purity_dir()
    meta = load_json(os.path.join(d, "meta.json"), {})
    texts = {}
    for name, _url in PURITY_SOURCES:
        try:
            with open(os.path.join(d, name), "r", encoding="utf-8", errors="replace") as f:
                texts[name] = f.read()
        except Exception:
            texts[name] = ""
    if not texts["ipsum.txt"] or not texts["drop.txt"]:
        return False
    parsed = _parse_purity_texts(texts["ipsum.txt"], texts["drop.txt"], texts["tor.txt"])
    with _PURITY_LOCK:
        _PURITY.update(parsed)
        _PURITY["fetched_ts"] = int(meta.get("fetched_ts") or 0)
        _PURITY["ready"] = len(parsed["ipsum_ips"]) > 1000
    return _PURITY["ready"]

def purity_refresh():
    """下载三份名单刷新缓存（ipsum/drop 必须成功，tor 可缺）。失败保留旧缓存。"""
    d = _purity_dir()
    got = {}
    for name, url in PURITY_SOURCES:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "gatecore/1.0"})
            raw = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")
            if len(raw) < 200: raise RuntimeError("名单过小")
            got[name] = raw
        except Exception as ex:
            print("[purity] 名单下载失败 %s: %s" % (name, ex), flush=True)
    if "ipsum.txt" not in got or "drop.txt" not in got:
        return False
    for name, raw in got.items():
        tmp = os.path.join(d, name + ".tmp.%d" % os.getpid())
        with open(tmp, "w", encoding="utf-8") as f: f.write(raw)
        os.replace(tmp, os.path.join(d, name))
    save_json(os.path.join(d, "meta.json"), {"fetched_ts": int(time.time())})
    ok = _purity_load_disk()
    if ok:
        print("[purity] 名单已刷新：ipsum %d 条，DROP %d 段，Tor %d 个" % (
            len(_PURITY["ipsum_ips"]), len(_PURITY["drop_lo"]), len(_PURITY["tor_ips"])), flush=True)
    return ok

def ensure_purity():
    """确保名单已进内存（只读磁盘缓存，绝不阻塞连接路径去联网下载）。"""
    if _PURITY["ready"]: return True
    with _PURITY_LOCK:
        if _PURITY["ready"]: return True
    try: return _purity_load_disk()
    except Exception: return False

def purity_loop():
    """后台维护名单：启动时无缓存或过期则下载，之后每日刷新。"""
    time.sleep(15)
    while True:
        try:
            ensure_purity()
            if not _PURITY["ready"] or time.time() - _PURITY["fetched_ts"] > PURITY_TTL:
                purity_refresh()
        except Exception as ex:
            print("[purity] error:", ex, flush=True)
        time.sleep(6 * 3600)

def _in_sorted(arr, v):
    i = bisect.bisect_left(arr, v)
    return i if i < len(arr) and arr[i] == v else -1

def purity_grade(score):
    if score is None: return None
    for lo, name in ((90, "极度纯净"), (80, "纯净"), (65, "中性"),
                     (50, "偏杂"), (30, "风险偏高")):
        if score >= lo: return name
    return "极高风险"

def purity_of(ip, residential=None):
    """给单个 IP 打纯净度分。返回 (score|None, 扣分账单 list, grade|None)。
    名单缺失或过期超过 7 天 → 证据不足，不出分（不把没查到包装成满分）。"""
    if not ensure_purity() or time.time() - _PURITY["fetched_ts"] > PURITY_STALE:
        return (None, ["黑名单数据缺失或过期，证据不足"], None)
    v = _ip2int(ip or "")
    if v is None:
        return (None, ["非 IPv4 地址，未评分"], None)
    ded = []
    score = 100
    cap = 100
    hit = False
    # Spamhaus DROP：高危网段，硬封顶
    lo, hi = _PURITY["drop_lo"], _PURITY["drop_hi"]
    i = bisect.bisect_right(lo, v) - 1
    if i >= 0 and lo[i] <= v <= hi[i]:
        cap = min(cap, 10); hit = True; ded.append("命中 Spamhaus DROP 高危网段，封顶 10")
    # Tor 出口
    if _in_sorted(_PURITY["tor_ips"], v) >= 0:
        cap = min(cap, 25); hit = True; ded.append("Tor 出口节点，封顶 25")
    # ipsum 黑名单命中（按命中源计数分档）
    self_hit = 0
    j = _in_sorted(_PURITY["ipsum_ips"], v)
    if j >= 0:
        self_hit = 1; hit = True
        c = _PURITY["ipsum_cnt"][j]
        if c >= 5:
            score -= 55; cap = min(cap, 35); ded.append("黑名单命中（%d 个源），-55 且封顶 35" % c)
        elif c >= 3:
            score -= 40; ded.append("黑名单命中（%d 个源），-40" % c)
        else:
            score -= 25; ded.append("黑名单命中（%d 个源），-25" % c)
    # 同 /24 邻居污染
    nb = 0
    k = _in_sorted(_PURITY["net24_keys"], v >> 8)
    if k >= 0: nb = max(0, _PURITY["net24_cnt"][k] - self_hit)
    if nb >= 1: hit = True
    if nb >= 50:
        score -= 25; cap = min(cap, 50); ded.append("同 /24 网段 %d 个黑名单邻居，-25 且封顶 50" % nb)
    elif nb >= 10:
        score -= 15; cap = min(cap, 75); ded.append("同 /24 网段 %d 个黑名单邻居，-15 且封顶 75" % nb)
    elif nb >= 3:
        score -= 8; ded.append("同 /24 网段 %d 个黑名单邻居，-8" % nb)
    elif nb >= 1:
        score -= 3; ded.append("同 /24 网段 %d 个黑名单邻居，-3" % nb)
    # 网络类型（复用家宽分类结论）
    if residential is True:
        ded.append("家宽归属，不扣分")
    elif residential is False:
        score -= 15; ded.append("机房/项目归属，-15")
    else:
        score -= 4; ded.append("归属未确认家宽，-4")
    if not hit:
        ded.insert(0, "公开黑名单与同网段邻居均无命中")
    final = max(0, min(cap, score))
    return (final, ded, purity_grade(final))

def purity_attach(nodes):
    """给全池节点挂 purity 分（无名单时为 None）。1200 次二分查找，开销可忽略。"""
    if not ensure_purity() or time.time() - _PURITY["fetched_ts"] > PURITY_STALE:
        for n in nodes: n["purity"] = None
        return nodes
    for n in nodes:
        n["purity"] = purity_of(n["ip"], n.get("residential"))[0]
    return nodes

def premium_attach(nodes):
    """精品层判定（四门全过）：家宽归属 + ip-api proxy/hosting 双干净（未被风控库
    登记为代理/机房）+ 纯净度 >=90 + 可达轮探绿。自动选节点优先精品层，精品
    候选全灭才回落普通层（防降级、不断网优先）；面板以金色徽标标注、可筛选。
    轮探未覆盖到的节点暂不算精品，轮探扫过后自动入层。"""
    prb = get_probe()
    for n in nodes:
        pv = n.get("purity")
        n["premium"] = bool(n.get("residential") is True
                            and n.get("proxy") is False and n.get("hosting") is False
                            and pv is not None and pv >= 90
                            and (prb.get(n["ip"]) or {}).get("ok") is True)
    return nodes

# ---------------------------------------------------------------- history & ranking
def get_history(): return load_json(p("history.json"), {})
def hist_update(key, ok, ms=None):
    h = get_history(); e = h.get(key, {"ok": 0, "fail": 0, "ms": None, "last_ok": 0})
    if ok:
        e["ok"] += 1; e["last_ok"] = int(time.time())
        e["ms"] = ms if e["ms"] is None else round(e["ms"] * 0.6 + ms * 0.4, 1)
    else: e["fail"] += 1
    h[key] = e; save_json(p("history.json"), h)

def hist_latency(key, ms):
    """记录某节点的经隧道实测时延（EWMA 平滑），供排序小权重参考。"""
    if not key or not ms: return
    h = get_history(); e = h.get(key, {"ok": 0, "fail": 0, "ms": None, "last_ok": 0})
    e["lat"] = int(ms) if not e.get("lat") else int(round(0.5 * e["lat"] + 0.5 * ms))
    h[key] = e; save_json(p("history.json"), h)

def rank_score(n, hist):
    """可解释的排序分：API 评分/速度/延迟 + 历史成功率加权（越用越准）"""
    s = math.log10(max(n["score"], 1)) * 100
    s += min(n["speed"] / 1e6, 300) / 3.0
    s -= n["ping"] * 0.5
    if PREFER_RES:
        if n.get("residential") is True: s += 70
        elif n.get("residential") is False: s -= 50
    if n.get("premium"): s += 40  # 精品层：进候选池与同档排序的优先权（试连顺序另有硬分层）
    pv = n.get("purity")
    if pv is not None: s += max(-20.0, min(8.0, (pv - 80) * 0.4))  # 纯净度：同档微调，不压可达性与家宽优先
    if str(n.get("proto", "")).startswith("udp"): s += 15  # UDP 节点免 TCP-over-TCP 闷死
    e = hist.get(node_key(n))
    if e:
        total = e["ok"] + e["fail"]
        if total: s += (e["ok"] / total) * 60 - (e["fail"] / total) * 30
        if e["ms"] is not None: s -= min(e["ms"], 3000) * 0.01
        if e.get("lat"): s += max(-20.0, min(20.0, (110.0 - e["lat"]) * 0.2))  # 经隧道实测时延：±20 封顶，只做同档微调
        if time.time() - e.get("last_ok", 0) > 86400 and e["ok"]: s -= 10
    return round(s, 1)

def rank(nodes, cc=None):
    hist = get_history()
    out = [n for n in nodes if (not cc or n["cc"] == cc)]
    for n in out: n["rank"] = rank_score(n, hist)
    return sorted(out, key=lambda x: -x["rank"])

# ---------------------------------------------------------------- probing
def probe_node(n, timeout=3.0):
    """轻量实测：TCP 配置→TCP 连接计时；UDP 配置→OpenVPN hard-reset 握手计时。
    返回 (ok, ms, note)。tls-auth 的 UDP 节点无法裸探，返回 (None, None, 'tls')。"""
    host = n.get("remote_host") or n["ip"]; port = n.get("port")
    if not port: return (None, None, "noport")
    try: addr = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)[0][4]
    except Exception: addr = (n["ip"], port)
    if str(n.get("proto", "")).startswith("tcp"):
        t0 = time.time()
        try:
            s = socket.create_connection(addr, timeout=timeout); s.close()
            return (True, round((time.time() - t0) * 1000), "tcp")
        except Exception as ex: return (False, None, "tcp:%s" % type(ex).__name__)
    if n.get("tls"): return (None, None, "tls")
    pkt = bytes([0x38]) + os.urandom(8) + b"\x00" + b"\x00\x00\x00\x00"
    t0 = time.time()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(timeout)
        s.sendto(pkt, addr)
        data, _ = s.recvfrom(64); s.close()
        if data: return (True, round((time.time() - t0) * 1000), "udp")
        return (False, None, "udp-empty")
    except Exception as ex: return (False, None, "udp:%s" % type(ex).__name__)

# ---------------------------------------------------------------- openvpn manager
class Tunnel:
    def __init__(self):
        self.proc = None; self.lock = threading.Lock()
    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try: self.proc.wait(timeout=8)
            except Exception:
                self.proc.kill()
        self.proc = None
        # 跨进程兜底：CLI 与守护进程是两个进程，self.proc 够不着对方拉起的 openvpn，
        # 而对端死后 openvpn 会软重启死循环、一直占着 tun 设备，后续连接全灭。
        # pid 文件实测为空、不可靠；按命令行特征（本核心专属的 config 路径）扫杀才稳，
        # 其它 OpenVPN 实例用的是别的 config 路径，不会误伤。
        try:
            pat = "openvpn --config " + p("current.ovpn")
            out = subprocess.run(["pgrep", "-f", pat], capture_output=True, text=True, timeout=5).stdout.split()
            for pid_s in out:
                try: os.kill(int(pid_s), signal.SIGTERM)
                except Exception: pass
            for _ in range(16):
                if not os.path.exists("/sys/class/net/" + TUN_DEV): break
                time.sleep(0.5)
            out = subprocess.run(["pgrep", "-f", pat], capture_output=True, text=True, timeout=5).stdout.split()
            for pid_s in out:
                try: os.kill(int(pid_s), signal.SIGKILL)
                except Exception: pass
        except Exception: pass
        for _ in range(10):
            if not os.path.exists("/sys/class/net/" + TUN_DEV): break
            time.sleep(0.5)
    def start(self, n, timeout=20):
        self.stop()
        text = base64.b64decode(n["cfg"]).decode("utf-8", "replace")
        lines = []
        for line in text.splitlines():
            s = line.strip()
            if s.startswith(("dev ", "dev-type", "redirect-gateway", "route ", "dhcp-option")): continue
            lines.append(line)
        lines += ["dev " + TUN_DEV, "dev-type tun", "route-nopull",
                  "auth-nocache", "server-poll-timeout 10", "connect-timeout 10",
                  "connect-retry 1 2", "mssfix 1360", "verb 3"]
        cfg_path = p("current.ovpn")
        with open(cfg_path, "w", encoding="utf-8") as f: f.write("\n".join(lines) + "\n")
        os.chmod(cfg_path, 0o600)
        log = open(p("openvpn.log"), "wb")  # 每轮截断：否则上一轮的 Completed 标记会让就绪判断假阳性
        self.proc = subprocess.Popen(
            ["openvpn", "--config", cfg_path, "--writepid", p("openvpn.pid")],
            stdout=log, stderr=log)
        t0 = time.time()
        while time.time() - t0 < timeout:
            if self.proc.poll() is not None: return False
            try:
                with open(p("openvpn.log"), "rb") as f:
                    ready = b"Initialization Sequence Completed" in f.read()
                if ready and os.path.exists("/sys/class/net/" + TUN_DEV): return True
            except Exception: pass
            time.sleep(0.7)
        return False

TUNNEL = Tunnel()

# ---------------------------------------------------------------- DNS via tunnel device
def dns_query_a(hostname, server="1.1.1.1", timeout=4.0):
    """经 tun 设备发 DNS 查询取 A 记录（避免本机解析泄漏/污染），失败返回 None"""
    tid = random.randint(0, 65535)
    q = struct.pack(">HHHHHH", tid, 0x0100, 1, 0, 0, 0)
    for part in hostname.rstrip(".").split("."):
        q += bytes([len(part)]) + part.encode()
    q += b"\x00" + struct.pack(">HH", 1, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(timeout)
    try:
        s.setsockopt(socket.SOL_SOCKET, 25, TUN_DEV.encode() + b"\x00")  # SO_BINDTODEVICE
        s.sendto(q, (server, 53))
        data, _ = s.recvfrom(2048)
    except Exception: return None
    finally: s.close()
    try:
        ancount = struct.unpack(">H", data[6:8])[0]
        off = 12
        def skip_name(off):
            while True:
                ln = data[off]
                if ln == 0: return off + 1
                if ln & 0xC0 == 0xC0: return off + 2
                off += ln + 1
        off = skip_name(off) + 4
        for _ in range(ancount):
            off = skip_name(off)
            rtype, _cls, _ttl, rdlen = struct.unpack(">HHIH", data[off:off + 10]); off += 10
            rdata = data[off:off + rdlen]; off += rdlen
            if rtype == 1 and rdlen == 4: return socket.inet_ntoa(rdata)
        return None
    except Exception: return None

_dns_cache = {}
_dns_lock = threading.Lock()

def resolve(host):
    """域名解析只走隧道内 DNS（fail-closed）：1.1.1.1、8.8.8.8 都失败就抛错，
    绝不回退本机系统解析，避免域名从宿主机网络泄漏出去。
    成功结果缓存 120 秒——重复连接同一域名免再付一轮隧道 DNS 往返。"""
    try:
        ipaddress.ip_address(host); return host
    except Exception: pass
    now = time.time()
    with _dns_lock:
        ent = _dns_cache.get(host)
        if ent and ent[1] > now: return ent[0]
    for server in ("1.1.1.1", "8.8.8.8"):
        ip = dns_query_a(host, server=server)
        if ip:
            with _dns_lock:
                if len(_dns_cache) > 512: _dns_cache.clear()
                _dns_cache[host] = (ip, now + 120)
            return ip
    raise ConnectionError("DNS fail-closed: %s" % host)

# ---------------------------------------------------------------- gateway (SOCKS5 + HTTP mixed)
def bound_socket(host, port, timeout=15):
    ip = resolve(host) if not _is_ip(host) else host
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM); s.settimeout(timeout)
    s.setsockopt(socket.SOL_SOCKET, 25, TUN_DEV.encode() + b"\x00")
    s.connect((ip, port)); s.settimeout(None)
    return s

def _is_ip(h):
    try: ipaddress.ip_address(h); return True
    except Exception: return False

def relay(a, b):
    def pump(src, dst):
        try:
            while True:
                data = src.recv(65536)
                if not data: break
                dst.sendall(data)
        except Exception: pass
        try: dst.shutdown(socket.SHUT_WR)
        except Exception: pass
    t = threading.Thread(target=pump, args=(a, b), daemon=True); t.start()
    pump(b, a)

def _recv_exact(conn, n):
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk: raise ConnectionError("eof")
        buf += chunk
    return buf

def handle_udp_associate(conn):
    """SOCKS5 UDP ASSOCIATE：为本条控制连接开专属 UDP 中继口，出站 UDP 绑定
    tun 设备（与 TCP 同一条隧道）；控制连接断开即销毁关联。
    仅支持 FRAG=0 与 IPv4/域名目标（IPv6 目标丢弃，与 TCP 侧行为一致）。"""
    relay_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    relay_sock.bind(("127.0.0.1", 0)); relay_sock.settimeout(1.0)
    relay_port = relay_sock.getsockname()[1]
    out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    out.setsockopt(socket.SOL_SOCKET, 25, TUN_DEV.encode() + b"\x00")
    out.settimeout(1.0)
    stop = threading.Event(); client_addr = [None]
    def to_remote():
        while not stop.is_set():
            try: data, addr = relay_sock.recvfrom(65536)
            except socket.timeout: continue
            except Exception: break
            if client_addr[0] is None: client_addr[0] = addr
            if addr != client_addr[0]: continue
            try:
                if len(data) < 4 or data[0] != 0 or data[1] != 0 or data[2] != 0: continue
                atyp = data[3]; off = 4
                if atyp == 1:
                    host = socket.inet_ntoa(data[off:off + 4]); off += 4
                elif atyp == 3:
                    ln = data[off]; off += 1
                    host = data[off:off + ln].decode(); off += ln
                else: continue
                dport = struct.unpack(">H", data[off:off + 2])[0]; off += 2
                out.sendto(data[off:], (resolve(host), dport))
            except Exception: continue
    def to_client():
        while not stop.is_set():
            try: data, (src_ip, src_port) = out.recvfrom(65536)
            except socket.timeout: continue
            except Exception: break
            if client_addr[0] is None: continue
            try:
                head = b"\x00\x00\x00\x01" + socket.inet_aton(src_ip) + struct.pack(">H", src_port)
                relay_sock.sendto(head + data, client_addr[0])
            except Exception: continue
    threading.Thread(target=to_remote, daemon=True).start()
    threading.Thread(target=to_client, daemon=True).start()
    conn.sendall(b"\x05\x00\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack(">H", relay_port))
    try:
        while conn.recv(4096): pass
    except Exception: pass
    stop.set()
    for s in (relay_sock, out):
        try: s.close()
        except Exception: pass

def handle_socks(conn, cfg):
    try:
        ver, nmethods = _recv_exact(conn, 2)
        methods = _recv_exact(conn, nmethods)
        if cfg.get("gateway_user"):
            if 0x02 not in methods: conn.sendall(b"\x05\xff"); return
            conn.sendall(b"\x05\x02")
            aver, ulen = _recv_exact(conn, 2)
            user = _recv_exact(conn, ulen).decode("utf-8", "replace")
            plen = _recv_exact(conn, 1)[0]
            pw = _recv_exact(conn, plen).decode("utf-8", "replace")
            if user != cfg["gateway_user"] or pw != cfg["gateway_pass"]:
                conn.sendall(b"\x01\x01"); return
            conn.sendall(b"\x01\x00")
        else:
            conn.sendall(b"\x05\x00")
        ver, cmd, _rsv, atyp = _recv_exact(conn, 4)
        if atyp == 1: host = socket.inet_ntoa(_recv_exact(conn, 4))
        elif atyp == 3:
            ln = _recv_exact(conn, 1)[0]; host = _recv_exact(conn, ln).decode()
        elif atyp == 4: host = socket.inet_ntop(socket.AF_INET6, _recv_exact(conn, 16))
        else: return
        port = struct.unpack(">H", _recv_exact(conn, 2))[0]
        if cmd == 3:
            handle_udp_associate(conn); return
        if cmd != 1: conn.sendall(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00"); return
        try: remote = bound_socket(host, port)
        except Exception:
            conn.sendall(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00"); return
        conn.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
        relay(conn, remote)
    except Exception: pass
    finally:
        try: conn.close()
        except Exception: pass

def handle_http(conn, first):
    try:
        data = first
        while b"\r\n\r\n" not in data and len(data) < 65536:
            chunk = conn.recv(65536)
            if not chunk: return
            data += chunk
        head, _, rest = data.partition(b"\r\n\r\n")
        lines = head.decode("iso-8859-1").split("\r\n")
        method, target, version = lines[0].split(" ", 2)
        if method.upper() == "CONNECT":
            host, _, prt = target.partition(":")
            remote = bound_socket(host, int(prt or 443))
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if rest: remote.sendall(rest)
            relay(conn, remote); return
        m = re.match(r"http://([^/:]+)(?::(\d+))?(/.*)?$", target)
        if not m: conn.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n"); return
        host, prt, path = m.group(1), int(m.group(2) or 80), m.group(3) or "/"
        remote = bound_socket(host, prt)
        out = ["%s %s %s" % (method, path, version)]
        for ln in lines[1:]:
            if ln.lower().startswith(("proxy-",)): continue
            out.append(ln)
        remote.sendall(("\r\n".join(out) + "\r\n\r\n").encode("iso-8859-1") + rest)
        relay(conn, remote)
    except Exception: pass
    finally:
        try: conn.close()
        except Exception: pass

def gateway_loop(cfg):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", cfg["gateway_port"])); srv.listen(128)
    print("[gateway] 127.0.0.1:%d （出站绑定 %s）" % (cfg["gateway_port"], TUN_DEV), flush=True)
    while True:
        conn, _ = srv.accept()
        def dispatch(c=conn):
            try:
                c.settimeout(20)
                first = c.recv(1, socket.MSG_PEEK)
                c.settimeout(None)
                if first == b"\x05": handle_socks(c, cfg)
                else:
                    data = c.recv(65536)
                    if data: handle_http(c, data)
            except Exception:
                try: c.close()
                except Exception: pass
        threading.Thread(target=dispatch, daemon=True).start()

# ---------------------------------------------------------------- exit check via own gateway
def exit_check(cfg, timeout=12):
    """经自己的 SOCKS 网关访问 ip-api，验证出口 IP/国家。返回 dict 或 None"""
    try:
        s = socket.create_connection(("127.0.0.1", cfg["gateway_port"]), timeout=timeout)
        s.settimeout(timeout)
        if cfg.get("gateway_user"):
            s.sendall(b"\x05\x01\x02")
            if s.recv(2) != b"\x05\x02": return None
            u = cfg["gateway_user"].encode(); pw = cfg["gateway_pass"].encode()
            s.sendall(b"\x01" + bytes([len(u)]) + u + bytes([len(pw)]) + pw)
            if s.recv(2) != b"\x01\x00": return None
        else:
            s.sendall(b"\x05\x01\x00"); s.recv(2)
        host = "ip-api.com"
        s.sendall(b"\x05\x01\x00\x03" + bytes([len(host)]) + host.encode() + struct.pack(">H", 80))
        rep = s.recv(10)
        if len(rep) < 2 or rep[1] != 0: return None
        s.sendall(b"GET /json/?fields=status,query,country,countryCode,isp,org HTTP/1.0\r\nHost: ip-api.com\r\n\r\n")
        buf = b""
        while b"\r\n\r\n" not in buf: 
            chunk = s.recv(4096)
            if not chunk: return None
            buf += chunk
        body = buf.split(b"\r\n\r\n", 1)[1]
        while True:
            try: return json.loads(body.decode("utf-8", "replace"))
            except Exception:
                chunk = s.recv(4096)
                if not chunk: return None
                body += chunk
    except Exception: return None

# ---------------------------------------------------------------- exit measurement（实测速度 / 网页延时）
def _socks_open(cfg, host, port, timeout=15):
    """经自家 SOCKS 网关开一条 TCP 流（域名形式，网关侧解析），失败返回 None"""
    try:
        s = socket.create_connection(("127.0.0.1", cfg["gateway_port"]), timeout=timeout)
        s.settimeout(timeout)
        if cfg.get("gateway_user"):
            s.sendall(b"\x05\x01\x02")
            if s.recv(2) != b"\x05\x02": s.close(); return None
            u = cfg["gateway_user"].encode(); pw = cfg["gateway_pass"].encode()
            s.sendall(b"\x01" + bytes([len(u)]) + u + bytes([len(pw)]) + pw)
            if s.recv(2) != b"\x01\x00": s.close(); return None
        else:
            s.sendall(b"\x05\x01\x00"); s.recv(2)
        s.sendall(b"\x05\x01\x00\x03" + bytes([len(host)]) + host.encode() + struct.pack(">H", port))
        rep = s.recv(10)
        if len(rep) < 2 or rep[1] != 0: s.close(); return None
        return s
    except Exception: return None

def measure_exit(cfg):
    """经隧道实测当前出口：网页延时 = 一次完整 ip-api 请求的耗时；实测速度 =
    经网关下载 1 MB 测试文件的吞吐（Cloudflare 测速端点优先，Tele2 备选）。
    返回 {"web_ms": int, "speed_mbps": float|缺省} 或 None（出口不通时）。"""
    t0 = time.time()
    info = exit_check(cfg)
    if not info or info.get("status") != "success": return None
    out = {"web_ms": int((time.time() - t0) * 1000)}
    for host, port, path, use_tls in (("speed.cloudflare.com", 443, "/__down?bytes=1000000", True),
                                      ("speedtest.tele2.net", 80, "/1MB.zip", False)):
        try:
            s = _socks_open(cfg, host, port, timeout=15)
            if s is None: continue
            if use_tls:
                s = ssl.create_default_context().wrap_socket(s, server_hostname=host)
            s.sendall(("GET %s HTTP/1.0\r\nHost: %s\r\nUser-Agent: gatecore/1.0\r\n\r\n" % (path, host)).encode())
            total = 0; buf = b""; body = False
            t1 = time.time(); deadline = t1 + 20
            while time.time() < deadline:
                chunk = s.recv(65536)
                if not chunk: break
                if not body:
                    buf += chunk
                    if b"\r\n\r\n" in buf:
                        body = True
                        total += len(buf.split(b"\r\n\r\n", 1)[1])
                    continue
                total += len(chunk)
            s.close()
            dt = time.time() - t1
            if total >= 100000 and dt > 0:
                out["speed_mbps"] = round(total * 8 / dt / 1e6, 1)
                break
        except Exception: continue
    return out

def speed_loop(cfg):
    """每 10 分钟经隧道实测一次速度/网页延时，写进 state.current.exit 供面板展示。
    只测量、不动隧道；未连接时跳过。测速流量约 1 MB/次。"""
    time.sleep(60)
    while True:
        try:
            if get_state().get("current"):
                r = measure_exit(cfg)
                if r:
                    st = get_state(); cur = st.get("current")
                    if cur:
                        ex = cur.get("exit") or {}
                        ex["web_ms"] = r["web_ms"]
                        if "speed_mbps" in r:
                            ex["speed_mbps"] = r["speed_mbps"]
                            ex["speed_t"] = time.strftime("%H:%M:%S")
                        cur["exit"] = ex; st["current"] = cur; set_state(st)
                        metrics_add(r.get("web_ms"), r.get("speed_mbps"))
                        print("[speed] 网页延时 %s ms，实测速度 %s" % (
                            r.get("web_ms"), ("%s Mbps" % r["speed_mbps"]) if "speed_mbps" in r else "未测出"), flush=True)
        except Exception as ex:
            print("[speed] error:", ex, flush=True)
        time.sleep(600)

# ---------------------------------------------------------------- connect logic
def _preprobe(cands, timeout=2.5):
    """并发轻量探测一池候选：明确无响应的本轮直接淘汰（省掉每个死节点一次
    完整握手超时）；有响应与探不了的（tls 等）保留，保持原有排序。
    探测失败不写历史惩罚——历史只记真实连接结果。"""
    results = {}
    def work(n):
        results[node_key(n)] = probe_node(n, timeout=timeout)
    threads = [threading.Thread(target=work, args=(n,), daemon=True) for n in cands]
    for t in threads: t.start()
    for t in threads: t.join(timeout + 2)
    resp, unk = [], []
    for n in cands:
        r = results.get(node_key(n))
        if r and r[0] is True: resp.append((n, r[1]))  # 带回探测时延，定本轮顺序
        elif r and r[0] is False: pass  # 本轮跳过
        else: unk.append(n)
    return resp, unk

def connect_node(cfg, target, cc_hint="", allow_fallback=True):
    """target: 具体节点 dict；或 None 表示按 cc_hint 自动选最优。逐个试候选，验出口。
    手动指定 target 时（allow_fallback）先并发预探测目标与同国备选：目标无响应
    直接跳过改试备选，目标隧道/验证失败也顺延备选，不让用户对着死节点干等
    一次完整握手超时再手动重选。固定 IP 模式传 allow_fallback=False，只试目标。"""
    with TUNNEL.lock:
        set_progress("start", "准备候选列表")
        nodes = enrich(fetch_nodes())
        hist = get_history()
        favs = [ip for ip in get_state().get("favorites", []) if ip]
        favset = set(favs)
        if target is not None and not allow_fallback:
            cands = [target]
        elif target is not None:
            ranked = rank(nodes, target["cc"])
            backups = [n for n in ranked if n["ip"] != target["ip"]]
            prem = [n for n in backups if n.get("premium")]
            res = [n for n in backups if n.get("residential") is True and not n.get("premium")]
            oth = [n for n in backups if n.get("residential") is not True]
            pool = [target] + ((prem[:5] + res[:3] + oth[:2]) if (prem or res) else backups[:6])
            set_progress("preprobe", "预探测目标与同国备选 %d 个" % len(pool))
            resp, unk = _preprobe(pool)
            resp_keys = {node_key(n) for n, _m in resp}
            unk_keys = {node_key(n) for n in unk}
            def _trial_key2(nm):
                n, pms = nm
                bonus = max(-20.0, min(20.0, (100.0 - pms) * 0.2)) if pms else 0.0
                return (0 if n.get("premium") else 1, -(rank_score(n, get_history()) + bonus))
            g_resp = [n for n, _m in sorted(((n, m) for n, m in resp if n["ip"] != target["ip"]),
                                            key=_trial_key2)]
            g_unk = sorted((n for n in unk if n["ip"] != target["ip"]),
                           key=lambda n: 0 if n.get("premium") else 1)
            if node_key(target) in resp_keys or node_key(target) in unk_keys:
                cands = [target] + g_resp + g_unk
            else:
                add_event("手动选的 %s 预探测无响应，自动改试同国（%s）其它节点"
                          % (target["ip"], target["cc"]))
                cands = g_resp + g_unk
            cands = cands[:6]
            if not cands: cands = [target]  # 全无响应时兜底硬试目标本身
        else:
            # 收藏优先（冷备队列）：收藏按名单顺序排在全局候选之前；带国家提示时
            # 本国收藏最先、全局本国候选其次、他国收藏垫底，全灭才轮到全局——不断网优先。
            by_ip = {n["ip"]: n for n in nodes}
            fav_nodes = [by_ip[ip] for ip in favs if ip in by_ip]
            if cc_hint:
                fav_in = [n for n in fav_nodes if n["cc"] == cc_hint]
                fav_out = [n for n in fav_nodes if n["cc"] != cc_hint]
            else:
                fav_in, fav_out = fav_nodes, []
            ranked = rank(nodes, cc_hint or None)
            prem = [n for n in ranked if n.get("premium") and n["ip"] not in favset]
            res = [n for n in ranked if n.get("residential") is True and not n.get("premium")
                   and n["ip"] not in favset]
            oth = [n for n in ranked if n.get("residential") is not True and n["ip"] not in favset]
            # 防降级：候选池先装精品、再装普通家宽、最后其它；试连顺序同样硬分层，
            # 精品候选全灭才轮到普通层——标准不降凑数，但不断网优先。
            pool = (prem[:6] + res[:4] + oth[:2]) if (prem or res) else [n for n in ranked if n["ip"] not in favset][:8]
            pool = fav_in + pool + fav_out
            set_progress("preprobe", "并发探测 %d 个候选" % len(pool))
            resp, unk = _preprobe(pool)
            resp_keys = {node_key(n) for n, _m in resp}
            unk_keys = {node_key(n) for n in unk}
            def _trial_key(nm):
                n, pms = nm
                bonus = max(-20.0, min(20.0, (100.0 - pms) * 0.2)) if pms else 0.0
                return (0 if n.get("premium") else 1, -(rank_score(n, get_history()) + bonus))
            g_resp = sorted(((n, m) for n, m in resp if n["ip"] not in favset), key=_trial_key)
            fav_in_trials = [n for n in fav_in
                             if node_key(n) in resp_keys or node_key(n) in unk_keys]
            fav_out_trials = [n for n in fav_out
                              if node_key(n) in resp_keys or node_key(n) in unk_keys]
            # 试连顺序与候选池保持一致：本国收藏 → 全局已响应 → 全局待试 → 他国收藏垫底。
            # （旧写法把他国收藏并进首段，选了 US 也会先连上 JP 收藏。）
            unk_sorted = sorted((n for n in unk if n["ip"] not in favset),
                                key=lambda n: 0 if n.get("premium") else 1)
            cands = (fav_in_trials + [n for n, _m in g_resp]
                     + unk_sorted + fav_out_trials)[:8]
            add_event("预探测：%d 个候选中 %d 个有响应、%d 个待试、%d 个无响应跳过"
                      % (len(pool), len(resp), len(unk), len(pool) - len(resp) - len(unk)))
            if favs:
                add_event("冷备队列：收藏 %d 个（池中 %d），本轮 %d 个进入候选"
                          % (len(favs), len(fav_nodes), len(fav_in_trials) + len(fav_out_trials)))
            if not cands: cands = pool[:3]  # 探测全灭时兜底硬试前三名
        if not cands:
            add_event("无可用候选（国家 %s）" % (cc_hint or "全部"))
            clear_progress(False, "无可用候选"); return False
        for i_try, n in enumerate(cands):
            set_progress("try", "第 %d/%d 个 · %s（%s）" % (i_try + 1, len(cands), n["ip"], n["cc"]))
            add_event("尝试连接 %s (%s, %s:%s/%s)…" % (n["ip"], n["cc"], n.get("remote_host") or n["ip"], n.get("port"), n.get("proto")))
            t0 = time.time()
            ok = TUNNEL.start(n)
            ms = round((time.time() - t0) * 1000)
            if not ok:
                hist_update(node_key(n), False); add_event("✗ %s 隧道建立失败" % n["ip"]); continue
            set_progress("verify", "隧道已通，验证出口 · %s" % n["ip"])
            info = exit_check(cfg)
            if not info or info.get("status") != "success":
                hist_update(node_key(n), False); add_event("✗ %s 出口验证失败" % n["ip"])
                TUNNEL.stop(); continue
            hist_update(node_key(n), True, ms)
            st = get_state()
            st["current"] = {"ip": n["ip"], "cc": n["cc"], "country": n["country"],
                             "port": n.get("port"), "proto": n.get("proto"),
                             "since": time.strftime("%Y-%m-%d %H:%M:%S"),
                             "since_ts": int(time.time()),
                             "exit": {"ip": info.get("query"), "cc": info.get("countryCode"),
                                      "country": info.get("country"), "isp": info.get("isp") or info.get("org"),
                                      "checked": time.strftime("%H:%M:%S"),
                                      "checked_ts": int(time.time())}}
            st["fail_count"] = 0
            set_state(st)
            try:  # 经隧道实测时延只是记账，绝不能影响已成功的连接
                t_d = time.time(); dip = dns_query_a("example.com"); dms = int((time.time() - t_d) * 1000)
                if dip and 0 < dms < 5000: hist_latency(node_key(n), dms)
            except Exception: pass
            if target is None and favset and n["ip"] not in favset:
                add_event("收藏节点均不可用，已回落全局排行")
            if target is None and not n.get("premium") and any(c.get("premium") for c in cands):
                add_event("精品候选均不可用，已回落普通层（防降级让位于不断网）")
            elif target is not None and n["ip"] != target["ip"]:
                add_event("手动目标 %s 不可用，已自动切换到同国节点 %s" % (target["ip"], n["ip"]))
            add_event("✓ 已连接 %s，出口 %s (%s, %s)" % (n["ip"], info.get("query"), info.get("country"), info.get("isp") or ""))
            clear_progress(True, "已连接 %s，出口 %s" % (n["ip"], info.get("query")))
            return True
        add_event("全部候选失败"); clear_progress(False, "全部候选失败"); return False

def disconnect():
    with TUNNEL.lock:
        TUNNEL.stop()
        st = get_state(); st["current"] = None; set_state(st)
    add_event("已断开")
    clear_progress(True, "已断开")

# ---------------------------------------------------------------- watch（只守候+通知，绝不自动连接）
def watch_check():
    """刷新列表，对守候国家做家宽出现检测：新节点出现 → 记录命中 + 面板事件。
    本函数只读列表与状态文件，绝不碰隧道与当前连接。"""
    st = get_state()
    watch = [c.upper() for c in st.get("watch", [])]
    if not watch: return
    nodes = enrich(fetch_nodes(force=True))
    hist = get_history()
    prev = load_json(p("watch_state.json"), {})
    hits = []
    for cc in watch:
        res = [n for n in nodes if n["cc"] == cc and n.get("residential") is True]
        res.sort(key=lambda n: -rank_score(n, hist))
        cur_ips = sorted(n["ip"] for n in res)
        old_ips = prev.get(cc, {}).get("ips", [])
        new_ips = [ip for ip in cur_ips if ip not in old_ips]
        if new_ips:
            top = next(n for n in res if n["ip"] == new_ips[0])
            hits.append({"t": time.strftime("%Y-%m-%d %H:%M:%S"), "cc": cc,
                         "ip": top["ip"], "isp": top.get("isp", ""), "count": len(res),
                         "notified": False})
        prev[cc] = {"ips": cur_ips, "count": len(res), "checked": time.strftime("%H:%M:%S")}
    save_json(p("watch_state.json"), prev)
    if hits:
        st = get_state()
        st.setdefault("watch_hits", []).extend(hits)
        st["watch_hits"] = st["watch_hits"][-30:]
        set_state(st)
        for h in hits:
            add_event("守候命中：%s 家宽节点出现（%s，%s），当前共 %d 个 — 仅通知，未自动连接"
                      % (h["cc"], h["ip"], h["isp"] or "未知ISP", h["count"]))

# ---------------------------------------------------------------- favorites probe（冷备队列状态）
def fav_probe():
    """定时轻探收藏节点，把存活/时延写进 state.fav_status 供面板冷备队列显示。
    只探测、不连接、不动隧道。"""
    st = get_state()
    favs = [ip for ip in st.get("favorites", []) if ip]
    if not favs: return
    nodes = enrich(fetch_nodes())
    by_ip = {n["ip"]: n for n in nodes}
    targets = [by_ip[ip] for ip in favs if ip in by_ip]
    resp, unk = _preprobe(targets, timeout=2.5) if targets else ([], [])
    rmap = {n["ip"]: m for n, m in resp}
    umap = {n["ip"] for n in unk}
    now = time.strftime("%H:%M:%S")
    status = {}
    for ip in favs:
        if ip in rmap: status[ip] = {"ok": True, "ms": rmap[ip], "inpool": True, "t": now}
        elif ip in umap: status[ip] = {"ok": None, "ms": None, "inpool": True, "t": now}
        elif ip in by_ip: status[ip] = {"ok": False, "ms": None, "inpool": True, "t": now}
        else: status[ip] = {"ok": False, "ms": None, "inpool": False, "t": now}
    st = get_state(); st["fav_status"] = status; set_state(st)

# ---------------------------------------------------------------- pool reachability sweep（全池可达轮探）
def get_probe():
    return load_json(p("probe.json"), {})

def probe_sweep(batch=48):
    """后台可达轮探一轮：挑最久未探的 batch 个节点并行 probe_node，结果写
    probe.json（{ip: {ok: True/False/None, ms, t}}），并清掉已离开池子的条目。
    只读池文件、不触发抓取、不动隧道；面板据此标注可达状态，免去逐个手点试错。"""
    pool = load_json(p("nodes.json"), None)
    if not pool: return 0
    nodes = enrich(pool)
    pr = get_probe()
    pool_ips = set(n["ip"] for n in nodes)
    for ip in list(pr):
        if ip not in pool_ips: del pr[ip]
    nodes.sort(key=lambda n: (pr.get(n["ip"]) or {}).get("t", 0))
    cands = nodes[:batch]
    results = {}
    def work(n):
        results[n["ip"]] = probe_node(n, timeout=2.5)
    threads = [threading.Thread(target=work, args=(n,), daemon=True) for n in cands]
    for t in threads: t.start()
    for t in threads: t.join(7)
    now = int(time.time())
    for n in cands:
        r = results.get(n["ip"])
        if r is None: continue
        ok, ms, note = r
        pr[n["ip"]] = {"ok": ok, "ms": ms, "t": now}
    save_json(p("probe.json"), pr)
    return len(cands)

def probe_loop():
    time.sleep(30)
    while True:
        try:
            did = probe_sweep()
            if did: print("[probe] 本轮轮探 %d 个节点" % did, flush=True)
        except Exception as ex:
            print("[probe] error:", ex, flush=True)
        time.sleep(60)

# ---------------------------------------------------------------- health loop
def health_loop(cfg):
    last_watch = 0
    last_fav = 0
    while True:
        time.sleep(30)
        try:
            stw = get_state()
            if stw.get("watch") and time.time() - last_watch >= int(stw.get("watch_interval", 900)):
                last_watch = time.time()
                try: watch_check()
                except Exception as ex: print("[watch] error:", ex, flush=True)
            if stw.get("favorites") and time.time() - last_fav >= 300:
                last_fav = time.time()
                try: fav_probe()
                except Exception as ex: print("[fav] error:", ex, flush=True)
            st = get_state(); cur = st.get("current")
            if not cur: 
                if st.get("mode") == "auto": connect_node(cfg, None, "")
                continue
            t_h = time.time()
            info = exit_check(cfg)
            if info and info.get("status") == "success":
                if st.get("fail_count"):
                    st["fail_count"] = 0; set_state(st)
                old_ex = cur.get("exit") or {}
                new_ex = {"ip": info.get("query"), "cc": info.get("countryCode"),
                          "country": info.get("country"), "isp": info.get("isp") or info.get("org"),
                          "checked": time.strftime("%H:%M:%S"),
                          "checked_ts": int(time.time()),
                          "web_ms": int((time.time() - t_h) * 1000)}
                if old_ex.get("speed_mbps") is not None:
                    new_ex["speed_mbps"] = old_ex["speed_mbps"]
                    new_ex["speed_t"] = old_ex.get("speed_t")
                cur["exit"] = new_ex
                st["current"] = cur; set_state(st)
                metrics_add(new_ex.get("web_ms"), None)
            else:
                st["fail_count"] = st.get("fail_count", 0) + 1; set_state(st)
                add_event("健康检查失败（%d/2）" % st["fail_count"])
                if st["fail_count"] >= 2:
                    mode = st.get("mode", "manual")
                    if mode == "fixed-ip":
                        nodes = enrich(fetch_nodes())
                        tgt = next((n for n in nodes if n["ip"] == cur["ip"]), None)
                        if tgt: connect_node(cfg, tgt, allow_fallback=False)
                    elif mode in ("auto", "fixed-country"):
                        connect_node(cfg, None, st.get("cc", "") if mode == "fixed-country" else "")
                    else:
                        add_event("手动模式：不自动切换，等面板操作")
                        st["fail_count"] = 0; set_state(st)
        except Exception as ex:
            print("[health] error:", ex, flush=True)

# ---------------------------------------------------------------- web panel
CSS = """
:root{--bg1:#e9f1f8;--bg2:#f7fafc;--card:#fff;--border:#e3eaf1;--text:#0f1f2e;--mut:#8494a3;--sub:#71808e;--input-bg:#fbfcfe;--input-bd:#cfdae4;--chip-bg:#eef4fb;--chip-tx:#20507e;--chip-g-bg:#e7f7ee;--chip-g-tx:#14713c;--row-bd:#f0f4f8;--hover:#f6fafd;--cur:#eef7ff;--pre-bg:#f4f8fb;--gray-btn:#edf2f7;--gray-tx:#27435c;--rank-bg:#f2f6fa;--badge-bg:#e7f7ee;--badge-tx:#14713c;--badge-dc-bg:#eef1f5;--badge-dc-tx:#66788a;--shadow:0 6px 24px rgba(31,68,120,.06);--menu-shadow:0 16px 40px rgba(15,31,46,.18)}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){--bg1:#0a101d;--bg2:#0d1524;--card:#141e2e;--border:#263650;--text:#e8f0f8;--mut:#8fa6bb;--sub:#7d93a9;--input-bg:#0f1929;--input-bd:#2c4258;--chip-bg:#1b2c44;--chip-tx:#9cc4ee;--chip-g-bg:#12382a;--chip-g-tx:#4ade80;--row-bd:#1d2c44;--hover:#182740;--cur:#16324f;--pre-bg:#0f1929;--gray-btn:#1d2c44;--gray-tx:#c6d6e6;--rank-bg:#1b2c44;--badge-bg:#12382a;--badge-tx:#4ade80;--badge-dc-bg:#22314a;--badge-dc-tx:#9db2c8;--shadow:0 6px 24px rgba(0,0,0,.35);--menu-shadow:0 16px 40px rgba(0,0,0,.5)}}
*{box-sizing:border-box}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'PingFang SC','Hiragino Sans GB','Microsoft YaHei',sans-serif;background:linear-gradient(180deg,var(--bg1) 0,var(--bg2) 260px);color:var(--text);margin:0;padding:20px 14px 44px}
.wrap{max-width:980px;margin:0 auto}
.top{display:flex;align-items:center;gap:11px;margin:2px 2px 16px}
.logo{width:36px;height:36px;border-radius:11px;background:linear-gradient(135deg,#0a84ff,#00b894);color:#fff;font-weight:700;display:flex;align-items:center;justify-content:center;font-size:18px;box-shadow:0 4px 14px rgba(10,132,255,.35)}
.top h1{font-size:19px;margin:0;letter-spacing:.2px}
.top .sub{color:var(--sub);font-size:12px;margin-top:1px}
.pill{margin-left:auto;background:var(--card);border:1px solid var(--border);color:var(--gray-tx);border-radius:999px;padding:4px 12px;font-size:12px;white-space:nowrap}
.usermenu{position:relative;flex:none}
.avatar{width:36px;height:36px;border-radius:50%;background:linear-gradient(135deg,#0a84ff,#00b894);color:#fff;font-weight:700;font-size:15px;border:0;cursor:pointer;padding:0;box-shadow:0 4px 14px rgba(10,132,255,.30)}
.menu{position:absolute;right:0;top:46px;width:288px;max-width:86vw;background:var(--card);border:1px solid var(--border);border-radius:16px;box-shadow:var(--menu-shadow);padding:16px;display:none;z-index:60}
.menu.open{display:block}
.menuhead{font-size:12px;color:var(--mut);margin-bottom:6px}
.menuhead b{color:var(--text);font-size:13px}
.menu form{display:block}
.menu label{display:block;margin:9px 0 4px}
.menu input{width:100%}
.menubtn{width:100%;margin-top:12px}
.logout{display:block;text-align:center;margin-top:12px;padding:8px;border:1px solid #f0c6c2;border-radius:10px;color:#d3382c;font-size:13px;font-weight:600;text-decoration:none;background:var(--card)}
.logout:hover{background:#fdf3f2}
.menu .note{margin-top:10px}
.pdot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px;vertical-align:1px}
.card{background:var(--card);border:1px solid var(--border);border-radius:18px;padding:18px 20px;margin:0 0 14px;box-shadow:var(--shadow);animation:cardin .3s ease}
@keyframes cardin{from{opacity:.4}to{opacity:1}}
.card h2{font-size:14px;margin:0 0 12px;color:var(--text);letter-spacing:.3px}
.hero{display:flex;gap:13px;align-items:flex-start;flex-wrap:wrap}
.dot{flex:none;width:12px;height:12px;border-radius:50%;background:#1db954;box-shadow:0 0 0 5px rgba(29,185,84,.16);margin-top:9px;animation:breathe 2.4s ease-in-out infinite}
@keyframes breathe{0%,100%{box-shadow:0 0 0 4px rgba(29,185,84,.18)}50%{box-shadow:0 0 0 8px rgba(29,185,84,.05)}}
.dot.off{background:#c3ced8;box-shadow:0 0 0 5px rgba(160,175,190,.18);animation:none}
.exitip{font-size:27px;font-weight:700;letter-spacing:.2px;font-variant-numeric:tabular-nums;line-height:1.15}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:9px}
.chip{background:var(--chip-bg);color:var(--chip-tx);border-radius:999px;padding:3px 10px;font-size:12px}
.chip.green{background:var(--chip-g-bg);color:var(--chip-g-tx)}
.meta{display:flex;flex-wrap:wrap;gap:8px 28px;margin-top:14px;border-top:1px dashed var(--border);padding-top:12px}
.meta div span{display:block;color:var(--mut);font-size:11px;margin-bottom:2px}
.meta div b{font-size:13px;font-weight:600}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(118px,1fr));gap:10px;margin:0 0 14px}
.stat{background:var(--card);border:1px solid var(--border);border-radius:16px;padding:12px 15px;box-shadow:var(--shadow)}
.stat b{display:block;font-size:20px;font-variant-numeric:tabular-nums;line-height:1.2}
.stat span{color:var(--mut);font-size:11px}
@media(max-width:640px){.exitip{font-size:23px}}
label{font-size:12px;color:var(--mut)}
input,select{padding:7px 10px;border:1px solid var(--input-bd);border-radius:10px;font-size:13px;background:var(--input-bg);color:var(--text)}
input:focus,select:focus{outline:2px solid rgba(10,132,255,.35);border-color:#0a84ff}
button{background:#0a84ff;color:#fff;border:0;border-radius:10px;padding:7px 14px;cursor:pointer;font-size:13px;font-weight:600;transition:filter .15s,transform .1s}
button:hover{filter:brightness(1.08)}
button:active{transform:scale(.97)}
button.gray{background:var(--gray-btn);color:var(--gray-tx)}
button.red{background:var(--card);color:#d3382c;border:1px solid #f0c6c2}
button.sm{padding:4px 11px;font-size:12px;border-radius:8px}
button.favb{background:#fff7e6;color:#a87b00;border:1px solid #ecd9a0}
@media (prefers-color-scheme:dark){button.favb{background:#3a2f10;color:#f5c542;border-color:#6b5a1e}}
form{display:inline}
.frow{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:7px 0}
.tblwrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:13px;min-width:780px}
table.plain{min-width:0}
th{color:var(--mut);font-weight:600;font-size:11px;text-align:left;padding:6px 8px;border-bottom:1px solid var(--border);white-space:nowrap}
td{padding:8px;border-bottom:1px solid var(--row-bd);white-space:nowrap;font-variant-numeric:tabular-nums}
tbody tr:hover td{background:var(--hover)}
tr.cur td{background:var(--cur)}
.badge{display:inline-block;background:var(--badge-bg);color:var(--badge-tx);border-radius:999px;padding:2px 9px;font-size:11px;font-weight:600}
.badge.dc{background:var(--badge-dc-bg);color:var(--badge-dc-tx)}
.badge.now{background:#0a84ff;color:#fff;margin-right:6px}
.badge.prem{background:#f5c542;color:#4a3500}
.rank{display:inline-block;min-width:30px;text-align:center;background:var(--rank-bg);border-radius:8px;padding:2px 6px;font-weight:600;color:var(--chip-tx)}
.pur{display:inline-block;min-width:30px;text-align:center;border-radius:8px;padding:2px 6px;font-weight:600}
.pur-g{background:var(--badge-bg);color:var(--badge-tx)}
.pur-m{background:#fdf3e0;color:#9a6a00}
.pur-b{background:#fdecea;color:#b3261e}
.mut{color:var(--mut);font-size:12px}
.note{color:var(--mut);font-size:12px;line-height:1.65;margin-top:10px}
pre{background:var(--pre-bg);border:1px solid var(--border);color:var(--mut);border-radius:12px;padding:12px 14px;font-size:12px;line-height:1.7;overflow:auto;max-height:200px;margin:0}
.hit{padding:5px 0;border-bottom:1px dashed var(--border);font-size:12.5px}
.hit:last-child{border-bottom:0}
.err{background:#fdf0ef;border-color:#f3d2cf;color:#a33327}
@media (prefers-color-scheme:dark){.err{background:#3d1713;border-color:#6e2a22;color:#f2a49c}}
.steps{display:flex;flex-wrap:wrap;gap:6px;margin:10px 0 4px}
.step{display:flex;align-items:center;gap:6px;font-size:12px;color:var(--mut);background:var(--pre-bg);border:1px solid var(--border);border-radius:999px;padding:5px 12px}
.step .n{display:inline-flex;width:16px;height:16px;border-radius:50%;background:var(--border);color:var(--mut);font-size:10px;align-items:center;justify-content:center;font-weight:700}
.step.on{color:var(--text);border-color:#0a84ff;font-weight:600}
.step.on .n{background:#0a84ff;color:#fff}
.step.done{color:var(--badge-tx)}
.step.done .n{background:#1db954;color:#fff}
.spin{width:14px;height:14px;border-radius:50%;border:2px solid var(--border);border-top-color:#0a84ff;animation:rot .7s linear infinite;flex:none}
@keyframes rot{to{transform:rotate(360deg)}}
#toasts{position:fixed;left:50%;bottom:26px;transform:translateX(-50%);z-index:200;display:flex;flex-direction:column;gap:8px;align-items:center;pointer-events:none}
.toast{background:#0f1f2e;color:#eaf2f9;font-size:13px;padding:10px 18px;border-radius:12px;box-shadow:0 10px 30px rgba(0,0,0,.3);opacity:0;transform:translateY(8px);transition:opacity .3s,transform .3s;max-width:86vw;text-align:center}
.toast.show{opacity:1;transform:none}
.toast.err{background:#a33327;color:#fff}
.vwrap{overflow-x:auto}
.vinner{min-width:780px}
.vhead,.vrow{display:grid;grid-template-columns:172px 74px 118px 52px 76px 70px 52px 120px 52px 52px 128px;gap:0;align-items:center}
.vhead{color:var(--mut);font-weight:600;font-size:11px;padding:6px 8px;border-bottom:1px solid var(--border)}
.vscroll{height:520px;overflow-y:auto;position:relative;outline:none}
.vspacer{position:relative;width:100%}
.vrow{position:absolute;left:0;right:0;height:45px;padding:0 8px;border-bottom:1px solid var(--row-bd);font-size:13px;font-variant-numeric:tabular-nums;white-space:nowrap}
.vrow:hover{background:var(--hover)}
.vrow.cur{background:var(--cur)}
.vrow>div{overflow:hidden;text-overflow:ellipsis;padding-right:6px}
.barrow{display:flex;align-items:center;gap:8px;font-size:12px;margin-top:6px}
.barrow .cc{width:86px;flex:none;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.bartrack{flex:1;height:8px;border-radius:4px;background:var(--pre-bg);overflow:hidden}
.barfill{height:100%;border-radius:4px;background:linear-gradient(90deg,#0a84ff,#00b894);width:0;transition:width 1s cubic-bezier(.22,1,.36,1)}
.barnum{width:36px;text-align:right;flex:none;color:var(--mut);font-variant-numeric:tabular-nums}
.loading{opacity:.45;pointer-events:none}
.fadeout{transition:opacity .8s;opacity:0}
.charthead{display:flex;align-items:baseline;gap:9px;margin-bottom:4px;flex-wrap:wrap}
.charthead span:first-child{font-size:12px;color:var(--mut)}
.charthead b{font-size:19px;font-variant-numeric:tabular-nums}
.charthead .mut{font-size:11px}
.barrow .cc{width:118px}
.barfill{min-width:3px}
@media(max-width:560px){.cname{display:none}.barrow .cc{width:62px}}
#loadbar{position:fixed;top:0;left:0;right:0;height:3px;z-index:300;opacity:0;transition:opacity .3s;background:linear-gradient(90deg,#0a84ff,#00b894,#0a84ff);background-size:200% 100%;pointer-events:none}
#loadbar.on{opacity:1;animation:barflow 1.1s linear infinite}
@keyframes barflow{from{background-position:0 0}to{background-position:200% 0}}
.ringwrap{position:relative;width:64px;height:82px;flex:none;margin-left:6px}
.ring{transform:rotate(-90deg)}
.ringbg{fill:none;stroke:var(--border);stroke-width:5}
.ringfg{fill:none;stroke-width:5;stroke-linecap:round;transition:stroke-dashoffset .9s cubic-bezier(.22,1,.36,1)}
.ringnum{position:absolute;top:0;left:0;right:0;height:64px;display:flex;align-items:center;justify-content:center;font-size:17px;font-weight:700;font-variant-numeric:tabular-nums}
.ringlab{position:absolute;left:0;right:0;bottom:1px;text-align:center;font-size:10px;color:var(--mut)}
.evrow{display:flex;gap:8px;align-items:flex-start;padding:5px 0;border-bottom:1px dashed var(--border);font-size:12.5px}
.evrow:last-child{border-bottom:0}
.evdot{width:7px;height:7px;border-radius:50%;flex:none;margin-top:5px}
.evt{color:var(--mut);font-variant-numeric:tabular-nums;flex:none}
.evmsg{flex:1;line-height:1.5}
.nctrl input[type=search]{flex:1;min-width:150px}
.gc-theme{width:36px;height:36px;border-radius:50%;background:var(--card);color:var(--text);border:1px solid var(--border);font-size:16px;padding:0;flex:none}
.exitip{cursor:pointer}
button:disabled{opacity:.55;cursor:wait}
#chartLat{touch-action:pan-y;cursor:crosshair}
.livebadge{display:inline-flex;align-items:center;gap:6px;font-size:11px;font-weight:400;color:var(--mut);vertical-align:middle;margin-left:6px}
.livedot{width:8px;height:8px;border-radius:50%;background:#1db954;flex:none;animation:livepulse 1.8s ease-in-out infinite}
@keyframes livepulse{0%,100%{box-shadow:0 0 0 0 rgba(29,185,84,.45)}55%{box-shadow:0 0 0 6px rgba(29,185,84,0)}}
.livedot.hit{animation:livehit .7s ease-out}
@keyframes livehit{0%{transform:scale(1)}35%{transform:scale(1.9)}100%{transform:scale(1)}}
.livedot.poll{background:#f59e0b}
.hbdot{display:inline-block;width:8px;height:8px;border-radius:50%;background:#1db954;margin-right:6px;vertical-align:1px}
.hbdot.hit{animation:livehit .7s ease-out}
.vrow .acts{display:flex;gap:6px;align-items:center;white-space:nowrap}
.vrow .acts form{flex:none}
:root[data-theme=dark]{--bg1:#0a101d;--bg2:#0d1524;--card:#141e2e;--border:#263650;--text:#e8f0f8;--mut:#8fa6bb;--sub:#7d93a9;--input-bg:#0f1929;--input-bd:#2c4258;--chip-bg:#1b2c44;--chip-tx:#9cc4ee;--chip-g-bg:#12382a;--chip-g-tx:#4ade80;--row-bd:#1d2c44;--hover:#182740;--cur:#16324f;--pre-bg:#0f1929;--gray-btn:#1d2c44;--gray-tx:#c6d6e6;--rank-bg:#1b2c44;--badge-bg:#12382a;--badge-tx:#4ade80;--badge-dc-bg:#22314a;--badge-dc-tx:#9db2c8;--shadow:0 6px 24px rgba(0,0,0,.35);--menu-shadow:0 16px 40px rgba(0,0,0,.5)}
:root[data-theme=light]{--bg1:#e9f1f8;--bg2:#f7fafc;--card:#fff;--border:#e3eaf1;--text:#0f1f2e;--mut:#8494a3;--sub:#71808e;--input-bg:#fbfcfe;--input-bd:#cfdae4;--chip-bg:#eef4fb;--chip-tx:#20507e;--chip-g-bg:#e7f7ee;--chip-g-tx:#14713c;--row-bd:#f0f4f8;--hover:#f6fafd;--cur:#eef7ff;--pre-bg:#f4f8fb;--gray-btn:#edf2f7;--gray-tx:#27435c;--rank-bg:#f2f6fa;--badge-bg:#e7f7ee;--badge-tx:#14713c;--badge-dc-bg:#eef1f5;--badge-dc-tx:#66788a;--shadow:0 6px 24px rgba(31,68,120,.06);--menu-shadow:0 16px 40px rgba(15,31,46,.18)}
"""

JS = """(function(){
"use strict";
var BASE=window.GCBASE||"";
function $(s,r){return (r||document).querySelector(s)}
function $$(s,r){return Array.prototype.slice.call((r||document).querySelectorAll(s))}
function esc(s){return String(s==null?"":s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;").replace(/'/g,"&#39;")}
function flag(cc){cc=(cc||"").toUpperCase();if(cc.length===2&&/^[A-Z]{2}$/.test(cc))return String.fromCodePoint(0x1F1E6+cc.charCodeAt(0)-65,0x1F1E6+cc.charCodeAt(1)-65);return ""}
function toast(msg,bad){var box=$("#toasts");if(!box)return;var t=document.createElement("div");t.className="toast"+(bad?" err":"");t.textContent=msg;box.appendChild(t);setTimeout(function(){t.classList.add("show")},10);setTimeout(function(){t.classList.remove("show");setTimeout(function(){t.remove()},350)},3200)}
var ACTNAME={"/switch":"切换","/fav":"收藏更新","/disconnect":"断开","/refresh":"刷新节点","/auto":"自动连接","/mode":"模式保存","/watch":"守候保存","/account_panel":"账号修改"};
function apiPost(path,fields){var body=new URLSearchParams();Object.keys(fields||{}).forEach(function(k){body.append(k,fields[k])});
  return fetch(BASE+"/api"+path,{method:"POST",headers:{"Content-Type":"application/x-www-form-urlencoded"},body:body.toString()})
    .then(function(r){return r.json().catch(function(){return {ok:r.ok}})})}
/* ---------- 表单拦截：全部走 API，零整页刷新 ---------- */
document.addEventListener("submit",function(e){
  var f=e.target;if(!f||!f.action)return;
  var u;try{u=new URL(f.action)}catch(_){return}
  if(u.pathname.indexOf(BASE+"/")!==0)return;
  var method=(f.method||"get").toUpperCase();
  if(method==="GET"){
    e.preventDefault();
    var ccIn=$("input[name=cc]",f);
    F.cc=ccIn?ccIn.value.toUpperCase():"";
    var r=$("input[name=res]",f),fv=$("input[name=fav]",f),al=$("input[name=alive]",f),pr=$("input[name=prem]",f);
    F.res=!!(r&&r.checked);F.fav=!!(fv&&fv.checked);F.alive=!!(al&&al.checked);F.prem=!!(pr&&pr.checked);
    loadNodes();return;
  }
  e.preventDefault();
  var path=u.pathname.slice(BASE.length);
  var fd=new FormData(f),fields={};fd.forEach(function(v,k){fields[k]=v});
  showBar(true);setTimeout(function(){if(!(window.__prevProg&&window.__prevProg.active))showBar(false)},6000);
  var btn=e.submitter;
  if(btn){var oldT=btn.textContent;btn.disabled=true;btn.textContent="处理中…";
    setTimeout(function(){btn.disabled=false;btn.textContent=oldT},4000);}
  apiPost(path,fields).then(function(r){
    if(r&&r.ok===false){toast(r.error||"操作失败",true);showBar(false)}
    else{if(path!=="/switch"&&path!=="/auto")toast((ACTNAME[path]||"操作")+"已提交");if(path==="/fav")loadNodes();if(path==="/switch"||path==="/auto"||path==="/disconnect")burstPoll();if(path==="/account_panel"){var m=$("#userMenu");if(m)m.classList.remove("open")}}
  }).catch(function(){toast("请求失败，请检查网络",true);showBar(false)});
});
/* ---------- 状态渲染 ---------- */
var MODES={"manual":"手动模式","auto":"智能自动","fixed-country":"固定国家","fixed-ip":"固定 IP"};
function qualityScore(ex){
  var lat=ex.web_ms,spd=ex.speed_mbps,ls=null,ss=null;
  if(lat!=null)ls=Math.max(0,Math.min(100,100-Math.max(0,lat-80)*(100/1420)));
  if(spd!=null)ss=Math.max(0,Math.min(100,spd*2));
  if(ls!=null&&ss!=null)return Math.round(ls*.6+ss*.4);
  if(ls!=null)return Math.round(ls);
  if(ss!=null)return Math.round(ss);
  return null;
}
function scoreColor(s){return s>=75?"#1db954":(s>=45?"#f59e0b":"#ef4444")}
function renderStatus(d){
  var box=$("#dynStatus");if(!box)return;
  var cur=d.current,pill=$(".pill");if(pill)pill.textContent=MODES[d.mode]||d.mode;
  if(cur){
    var ex=cur.exit||{};
    var speed=ex.speed_mbps!=null?esc(ex.speed_mbps)+" Mbps":"—";
    var web=ex.web_ms!=null?esc(ex.web_ms)+" ms":"—";
    var sc=qualityScore(ex);
    var ring="";
    if(sc!=null){
      var circ=2*Math.PI*26,off=circ*(1-sc/100);
      ring="<div class=ringwrap><svg class=ring width=64 height=64><circle class=ringbg cx=32 cy=32 r=26></circle>"
        +"<circle class=ringfg cx=32 cy=32 r=26 stroke='"+scoreColor(sc)+"' stroke-dasharray='"+circ.toFixed(1)+"' stroke-dashoffset='"+off.toFixed(1)+"'></circle></svg>"
        +"<div class=ringnum style='color:"+scoreColor(sc)+"'>"+sc+"</div><div class=ringlab>质量分</div></div>";
    }
    var pu=d.purity||{},pring="";
    if(pu.score!=null){
      var circ2=2*Math.PI*26,off2=circ2*(1-pu.score/100);
      pring="<div class=ringwrap title='"+esc((pu.ded||[]).join("；"))+"'><svg class=ring width=64 height=64><circle class=ringbg cx=32 cy=32 r=26></circle>"
        +"<circle class=ringfg cx=32 cy=32 r=26 stroke='"+scoreColor(pu.score)+"' stroke-dasharray='"+circ2.toFixed(1)+"' stroke-dashoffset='"+off2.toFixed(1)+"'></circle></svg>"
        +"<div class=ringnum style='color:"+scoreColor(pu.score)+"'>"+pu.score+"</div><div class=ringlab>纯净度</div></div>";
    }
    window.__curSinceTs=cur.since_ts||null;
    window.__checkedTs=ex.checked_ts||null;
    var dur=cur.since_ts?"<div><span>连接时长</span><b id=connDur>—</b></div>":"";
    box.innerHTML="<div class=card><div class=hero><div class=dot></div><div>"
      +"<div class=exitip id=exitIp title='点击复制出口 IP'>"+esc(ex.ip||"—")+"</div>"
      +"<div class=chips><span class='chip green'>已连接</span><span class=chip>"+flag(ex.cc||cur.cc)+" "+esc(ex.country||"")+"</span><span class=chip>"+esc(ex.isp||"")+"</span></div>"
      +"</div>"+ring+pring+"<form method=post action='"+BASE+"/disconnect' style='margin-left:auto'><button class=red>断开</button></form></div>"
      +"<div class=meta><div><span>经节点</span><b>"+esc(cur.ip||"")+"</b></div><div><span>节点归属</span><b>"+esc(cur.country||"")+"</b></div><div><span>连接自</span><b>"+esc(cur.since||"")+"</b></div>"+dur+"<div><span>健康心跳</span><b><span class=hbdot id=hbDot></span><span id=hbAgo>"+esc(ex.checked||"")+"</span></b></div><div><span>实测速度</span><b>"+speed+"</b></div><div><span>网页延时</span><b>"+web+"</b></div>"
      +"<div><span>出口纯净度</span><b>"+(pu.score!=null?pu.score+" 分 · "+esc(pu.grade||""):"证据不足")+"</b></div></div>"
      +(pu.ded&&pu.ded.length?"<div class=note>纯净度账单："+esc(pu.ded.join("；"))+(pu.lists_ts?"（黑名单数据更新于 "+new Date(pu.lists_ts*1000).toLocaleDateString()+"）":"")+"</div>":"")
      +"</div>";
    var ipEl=$("#exitIp");
    if(ipEl)ipEl.addEventListener("click",function(){
      var t=ipEl.textContent;
      if(navigator.clipboard)navigator.clipboard.writeText(t).then(function(){toast("出口 IP 已复制")}).catch(function(){});
    });
  }else{
    window.__curSinceTs=null;window.__checkedTs=null;
    box.innerHTML="<div class=card><div class=hero><div class='dot off'></div><div>"
      +"<div class=exitip>未连接</div><div class=chips><span class=chip>出口未建立</span></div>"
      +"<div class=mut style='margin-top:8px'>从下方节点列表选一个连接，或按国家自动选最优。</div></div></div></div>";
  }
}
function renderQueue(d){
  var box=$("#dynQueue");if(!box)return;
  if(!d.queue||!d.queue.length){box.innerHTML="";return}
  var rows=d.queue.map(function(q){
    var role=q.cur?"<span class='badge now'>主节点</span>":"<span class=mut>冷备 "+q.pos+"</span>";
    var place=q.cc?flag(q.cc)+" "+esc(q.cc):"—";
    var own=q.inpool?esc(q.isp||"")||"—":"已下线（池中无）";
    var live;
    if(q.ok===true)live="<span class=badge>在线 "+esc(q.ms)+" ms</span>";
    else if(q.ok===null&&("ok" in q))live="<span class=mut>待确认</span>";
    else if("ok" in q&&q.ok===false)live="<span class=mut>无响应</span>";
    else live="<span class=mut>未探测</span>";
    var sw=(!q.cur&&q.inpool)?"<form method=post action='"+BASE+"/switch'><input type=hidden name=ip value='"+esc(q.ip)+"'><button class=sm>切换</button></form> ":"";
    return "<tr"+(q.cur?" class=cur":"")+"><td>"+role+"</td><td><b>"+esc(q.ip)+"</b></td><td>"+place+"</td><td>"+own+"</td><td>"+live+"</td>"
      +"<td>"+sw+"<form method=post action='"+BASE+"/fav'><input type=hidden name=ip value='"+esc(q.ip)+"'><button class='sm red'>移除</button></form></td></tr>";
  }).join("");
  box.innerHTML="<div class=card><h2>冷备队列（收藏驱动）</h2><div class=tblwrap><table class=plain><tr><th>顺位</th><th>IP</th><th>国家</th><th>归属</th><th>状态</th><th></th></tr>"+rows+"</table></div>"
    +"<div class=note>智能自动 / 固定国家模式下，主节点断开时按此队列顺序从收藏中顺延连接；收藏全部不可用时回落全局排行，不断网优先。手动 / 固定 IP 模式不自动顺延。状态每 5 分钟轻探刷新。</div></div>";
}
function renderStats(d){
  var box=$("#dynStats");if(!box)return;var s=d.stats||{};
  box.innerHTML="<div class=stats>"
    +"<div class=stat><b>"+(s.total||0)+"</b><span>节点总数</span></div>"
    +"<div class=stat><b>"+(s.res||0)+"</b><span>其中家宽</span></div>"
    +"<div class=stat><b>"+(s.premium||0)+"</b><span>精品层</span></div>"
    +"<div class=stat><b>"+(s.countries||0)+"</b><span>覆盖国家</span></div>"
    +"<div class=stat><b>"+(s.alive||0)+"</b><span>池内可达（已探 "+(s.probed||0)+")</span></div>"
    +"<div class=stat><b>"+(s.watch||0)+"</b><span>守候国家</span></div>"
    +"<div class=stat><b>"+(s.purity_avg==null?"—":s.purity_avg)+"</b><span>全池平均纯净度</span></div></div>";
  var bars=$("#ccBars");
  if(bars&&d.by_cc&&d.by_cc.length){
    var max=d.by_cc[0].total||1;
    bars.innerHTML="<div class=note style='margin:12px 0 2px'>节点分布（按国家）</div>"+d.by_cc.map(function(a){
      return "<div class=barrow><div class=cc>"+flag(a.cc)+" <b>"+esc(a.cc)+"</b> <span class=cname>"+esc(a.name||"")+"</span></div><div class=bartrack><div class=barfill data-w='"+Math.round(a.total*100/max)+"%'></div></div><div class=barnum>"+a.total+"</div></div>";
    }).join("");
    setTimeout(function(){$$(".barfill",bars).forEach(function(b){b.style.width=b.getAttribute("data-w")})},60);
  }
}
function renderLog(d){
  var box=$("#dynLog");if(!box)return;
  var rows=(d.events||[]).map(function(e){
    var msg=String(e.msg||"");
    var c=msg.indexOf("✓")===0?"#1db954":(msg.indexOf("✗")===0?"#ef4444":"var(--border)");
    return "<div class=evrow><span class=evdot style='background:"+c+"'></span><span class=evt>"+esc(e.t)+"</span><span class=evmsg>"+esc(msg)+"</span></div>";
  }).join("");
  box.innerHTML="<div class=card><h2>事件</h2>"+(rows||"<div class=mut>暂无事件</div>")+"</div>";
}

/* ---------- 切换进度 ---------- */
var STEPDEF=[["start","准备"],["preprobe","预探测"],["try","试连节点"],["verify","验证出口"],["done","完成"]];
var lastProgKey="",progTimer=null;
function renderProgress(p){
  var w=$("#pgWrap");if(!w)return;
  var key=JSON.stringify(p||{});
  if(key===lastProgKey)return;lastProgKey=key;
  if(progTimer){clearTimeout(progTimer);progTimer=null}
  if(!p||p.step==="idle"){w.innerHTML="";return}
  if(p.active){
    var idx=0;STEPDEF.forEach(function(s,i){if(s[0]===p.step)idx=i});
    var steps=STEPDEF.slice(0,4).map(function(s,i){
      var cls=i<idx?"step done":(i===idx?"step on":"step");
      var n=i<idx?"✓":(i+1);
      return "<span class='"+cls+"'><span class=n>"+n+"</span>"+s[1]+"</span>";
    }).join("");
    w.innerHTML="<div class=card><h2 style='display:flex;align-items:center;gap:8px'><span class=spin></span>正在连接</h2><div class=steps>"+steps+"</div><div class=note id=pgDetail>"+esc(p.detail||"")+"</div></div>";
  }else{
    var ok=p.step==="done";
    w.innerHTML="<div class=card id=pgFinal><h2>"+(ok?"✓ ":"✗ ")+esc(p.detail||(ok?"已完成":"连接失败"))+"</h2></div>";
    progTimer=setTimeout(function(){var f=$("#pgFinal");if(f){f.classList.add("fadeout");setTimeout(function(){w.innerHTML="";lastProgKey=""},850)}},8000);
  }
}
/* ---------- 走势图（延时实时线可 scrub + 测速记录柱） ---------- */
function fitCanvas(cv,hCss){
  var dpr=window.devicePixelRatio||1;
  var w=cv.clientWidth||cv.parentNode.clientWidth||320;
  cv.style.height=hCss+"px";
  cv.width=Math.round(w*dpr);cv.height=Math.round(hCss*dpr);
  var ctx=cv.getContext("2d");ctx.setTransform(dpr,0,0,dpr,0,0);
  return {ctx:ctx,W:w,H:hCss};
}
function latColor(v){return v<300?"#1db954":(v<800?"#f59e0b":"#ef4444")}
function drawChart(m,scrubIdx){
  var card=$("#chartCard");if(!card)return;
  if(!m||m.length<2){card.style.display="none";return}
  card.style.display="";
  var dark=window.matchMedia&&window.matchMedia("(prefers-color-scheme: dark)").matches;
  var gridC=dark?"rgba(255,255,255,.08)":"rgba(15,31,46,.08)";
  var txC=dark?"#8fa6bb":"#8494a3";
  /* --- 网页延时 --- */
  var pts=m.filter(function(x){return x.web_ms!=null}).slice(-60);
  var latNow=$("#latNow"),latMeta=$("#latMeta"),cvL=$("#chartLat");
  if(cvL&&pts.length>=2){
    var last=pts[pts.length-1],vals=pts.map(function(x){return x.web_ms});
    var bkey=(window.__transport||"sse")+"|"+(last.t||"");
    if(window.__badgeKey!==bkey){
      var isNew=window.__badgeKey&&window.__badgeKey.split("|")[1]!==(last.t||"");
      window.__badgeKey=bkey;
      var lt3=$("#liveTxt"),ld=$("#liveDot");
      if(lt3)lt3.textContent=(window.__transport==="poll"?"轮询兜底":"实时")+" · 采样 30 秒 · 更新 "+(last.t||"");
      if(ld){ld.classList.toggle("poll",window.__transport==="poll");
        if(isNew){ld.classList.remove("hit");void ld.offsetWidth;ld.classList.add("hit")}}
    }
    var max=Math.max.apply(null,vals),avg=Math.round(vals.reduce(function(a,b){return a+b},0)/vals.length);
    if(latNow){latNow.textContent=last.web_ms+" ms";latNow.style.color=latColor(last.web_ms)}
    if(latMeta)latMeta.textContent="近 "+Math.round(pts.length/2)+" 分钟 · 平均 "+avg+" ms · 最高 "+max+" ms";
    var f=fitCanvas(cvL,96),ctx=f.ctx,W=f.W,H=f.H,padR=44,padB=14,plotW=W-padR,plotH=H-padB;
    var top=Math.max(100,Math.ceil(max*1.2/100)*100);
    window.__lat={pts:pts,top:top,plotW:plotW,plotH:plotH};
    ctx.font="10px sans-serif";ctx.fillStyle=txC;ctx.strokeStyle=gridC;ctx.lineWidth=1;
    [0,0.5,1].forEach(function(fr){
      var y=plotH*fr+0.5;
      ctx.beginPath();ctx.moveTo(0,y);ctx.lineTo(plotW,y);ctx.stroke();
      ctx.fillText(String(Math.round(top*(1-fr))),plotW+6,y+3);
    });
    function X(i){return i/(pts.length-1)*plotW}
    function Y(v){return plotH-(v/top)*plotH}
    var col=latColor(last.web_ms);
    ctx.beginPath();
    pts.forEach(function(p,i){var x=X(i),y=Y(p.web_ms);if(!i)ctx.moveTo(x,y);else{var px=X(i-1),py=Y(pts[i-1].web_ms);ctx.quadraticCurveTo(px,py,(px+x)/2,(py+y)/2)}});
    ctx.strokeStyle=col;ctx.lineWidth=2;ctx.stroke();
    ctx.lineTo(X(pts.length-1),plotH);ctx.lineTo(0,plotH);ctx.closePath();
    ctx.globalAlpha=.13;ctx.fillStyle=col;ctx.fill();ctx.globalAlpha=1;
    var lx=X(pts.length-1),ly=Y(last.web_ms),pr=3+1.6*Math.abs(Math.sin(Date.now()/450));
    ctx.beginPath();ctx.arc(lx,ly,pr+3,0,7);ctx.globalAlpha=.25;ctx.fillStyle=col;ctx.fill();ctx.globalAlpha=1;
    ctx.beginPath();ctx.arc(lx,ly,3.2,0,7);ctx.fillStyle=col;ctx.fill();
    ctx.fillStyle=txC;ctx.fillText(pts[0].t||"",0,H-2);
    var lt=last.t||"";ctx.fillText(lt,plotW-ctx.measureText(lt).width,H-2);
    if(scrubIdx!=null&&scrubIdx>=0&&scrubIdx<pts.length){
      var si=scrubIdx,sp=pts[si],sx=X(si),sy=Y(sp.web_ms);
      ctx.strokeStyle=dark?"rgba(255,255,255,.35)":"rgba(15,31,46,.3)";ctx.lineWidth=1;
      ctx.beginPath();ctx.moveTo(sx,0);ctx.lineTo(sx,plotH);ctx.stroke();
      ctx.beginPath();ctx.arc(sx,sy,4.5,0,7);ctx.fillStyle=latColor(sp.web_ms);ctx.fill();
      ctx.strokeStyle=dark?"#0d1524":"#fff";ctx.lineWidth=2;ctx.stroke();
      var label=(sp.t||"")+" · "+sp.web_ms+" ms";
      ctx.font="11px sans-serif";
      var tw=ctx.measureText(label).width+14,bx=Math.max(2,Math.min(plotW-tw-2,sx-tw/2)),by=sy>34?sy-32: sy+12;
      ctx.fillStyle=dark?"rgba(10,16,29,.92)":"rgba(15,31,46,.92)";
      ctx.beginPath();
      if(ctx.roundRect)ctx.roundRect(bx,by,tw,20,6);else ctx.rect(bx,by,tw,20);
      ctx.fill();
      ctx.fillStyle="#fff";ctx.fillText(label,bx+7,by+14);ctx.font="10px sans-serif";
    }
    if(!cvL.__scrub){
      cvL.__scrub=1;
      cvL.addEventListener("pointermove",function(e){
        var g=window.__lat;if(!g||!window.__lastMetrics)return;
        window.__scrubbing=true;
        var r=cvL.getBoundingClientRect(),x=e.clientX-r.left;
        var i=Math.round(x/g.plotW*(g.pts.length-1));
        i=Math.max(0,Math.min(g.pts.length-1,i));
        drawChart(window.__lastMetrics,i);
      });
      cvL.addEventListener("pointerleave",function(){window.__scrubbing=false;drawChart(window.__lastMetrics,-1)});
      cvL.addEventListener("pointerdown",function(e){cvL.dispatchEvent(new PointerEvent("pointermove",e))});
    }
  }
  /* --- 实测速度 --- */
  var spd=m.filter(function(x){return x.sm&&x.speed_mbps!=null}).slice(-10);
  var spdNow=$("#spdNow"),spdMeta=$("#spdMeta"),cvS=$("#chartSpd");
  if(spdNow){
    if(spd.length){var sl=spd[spd.length-1];spdNow.textContent=sl.speed_mbps+" Mbps";spdNow.style.color="#0a84ff";
      if(spdMeta)spdMeta.textContent="最近测速 "+(sl.t||"")+" · 共 "+spd.length+" 次（每 10 分钟一次）";}
    else{spdNow.textContent="—";if(spdMeta)spdMeta.textContent="等待首次测速（每 10 分钟一次）";}
  }
  if(cvS&&spd.length){
    var f2=fitCanvas(cvS,84),c2=f2.ctx,W2=f2.W,H2=f2.H,padB2=14,plotH2=H2-padB2;
    var smax=Math.max.apply(null,spd.map(function(x){return x.speed_mbps}))*1.25||1;
    var bw=Math.min(46,(W2/spd.length)*0.52),gap=W2/spd.length;
    c2.font="10px sans-serif";
    spd.forEach(function(p,i){
      var cx=gap*i+gap/2,bh=Math.max(3,(p.speed_mbps/smax)*plotH2),x0=cx-bw/2,y0=plotH2-bh;
      var gr=c2.createLinearGradient(0,y0,0,plotH2);gr.addColorStop(0,"#0a84ff");gr.addColorStop(1,"#00b894");
      c2.fillStyle=gr;
      c2.beginPath();
      if(c2.roundRect)c2.roundRect(x0,y0,bw,bh,[4,4,0,0]);else c2.rect(x0,y0,bw,bh);
      c2.fill();
      c2.fillStyle=dark?"#e8f0f8":"#0f1f2e";c2.textAlign="center";
      c2.fillText(String(p.speed_mbps),cx,y0-4);
      c2.fillStyle=txC;c2.fillText((p.t||"").slice(0,5),cx,H2-2);
      c2.textAlign="left";
    });
  }
  var note=$("#chartNote");
  if(note)note.textContent="延时每 30 秒采样（健康检查实测），手指在曲线上滑动可查任意点；速度每 10 分钟实测一次，只画真实测速。重启后重新累计。";
}
setInterval(function(){if(window.__lastMetrics&&!window.__scrubbing)drawChart(window.__lastMetrics)},900);

/* ---------- 节点虚拟列表（搜索 + 排序 + 当前置顶） ---------- */
var F={cc:"",res:false,fav:false,alive:false,prem:false,q:"",sort:"rank"},NODES=[],NODES_ALL=[],NTOTAL=0,NRES=0,ROW_H=45;
function nodeCell(n){
  if(n.ms!=null)return esc(n.ms)+" ms / "+(n.rate!=null?n.rate+"%":"—");
  if(n.probe_ok===true)return "<span class=badge>可达 "+esc(n.probe_ms)+" ms</span>";
  if(n.probe_ok===false)return "<span class=mut>不可达</span>";
  return "— / —";
}
function rowHtml(n){
  var dot=n.probe_ok===true?"<span class=pdot style='background:#1db954'></span>":(n.probe_ok===false?"<span class=pdot style='background:#d3382c'></span>":"<span class=pdot style='background:#c3ced8'></span>");
  var badge=n.res===true?"<span class=badge>家宽</span>":(n.res===false?"<span class='badge dc'>机房</span>":"<span class=mut>未知</span>");
  if(n.premium)badge+=" <span class='badge prem'>精品</span>";
  var now=n.cur?"<span class='badge now'>当前</span>":"";
  return "<div>"+dot+"<b>"+esc(n.ip)+"</b></div>"
    +"<div>"+flag(n.cc)+" "+esc(n.cc)+"</div>"
    +"<div>"+badge+" "+esc((n.isp||"").slice(0,16))+"</div>"
    +"<div>"+esc(n.proto||"")+"</div>"
    +"<div>"+esc(n.ping)+" ms</div>"
    +"<div>"+esc(n.speed)+" Mbps</div>"
    +"<div>"+esc(n.sessions)+"</div>"
    +"<div>"+nodeCell(n)+"</div>"
    +"<div>"+(n.purity==null?"<span class=mut>—</span>":"<span class='pur "+(n.purity>=80?"pur-g":(n.purity>=65?"pur-m":"pur-b"))+"'>"+esc(n.purity)+"</span>")+"</div>"
    +"<div><span class=rank>"+esc(n.rank)+"</span></div>"
    +"<div class=acts>"+now+(n.cur?"":"<form method=post action='"+BASE+"/switch'><input type=hidden name=ip value='"+esc(n.ip)+"'><button class=sm>切换</button></form>")
    +"<form method=post action='"+BASE+"/fav'><input type=hidden name=ip value='"+esc(n.ip)+"'><button class='sm favb'>"+(n.fav?"★":"☆")+"</button></form></div>";
}
function applyNS(){
  var q=F.q.trim().toLowerCase();
  var arr=NODES_ALL.filter(function(n){
    if(!q)return true;
    return n.ip.toLowerCase().indexOf(q)>=0||(n.isp||"").toLowerCase().indexOf(q)>=0||(n.country||"").toLowerCase().indexOf(q)>=0||n.cc.toLowerCase()===q;
  });
  function key(n){
    if(F.sort==="ping")return n.ping==null?1e9:n.ping;
    if(F.sort==="speed")return -(n.speed||0);
    if(F.sort==="rate")return -((n.rate==null?-1:n.rate));
    if(F.sort==="purity")return -((n.purity==null?-1:n.purity));
    return -(n.rank||0);
  }
  arr.sort(function(a,b){
    if(a.cur!==b.cur)return a.cur?-1:1;
    return key(a)-key(b);
  });
  NODES=arr;
  var sp=$("#vspacer");
  if(sp){sp.style.height=(NODES.length*ROW_H)+"px";sp.innerHTML="";renderRows()}
  var cnt=$("#ncount");
  if(cnt)cnt.textContent="显示 "+NODES.length+" / "+NTOTAL;
  var sc=$("#vscroll");if(sc&&F.q)sc.scrollTop=0;
}
function buildVList(){
  var box=$("#dynNodes");if(!box)return;
  var autoBtn=F.cc?"<form method=post action='"+BASE+"/auto'><input type=hidden name=cc value='"+esc(F.cc)+"'><button>连 "+esc(F.cc)+" 最优</button></form>":"";
  box.innerHTML="<div class=card><h2>节点（"+esc(F.cc||"全部")+"，共 "+NTOTAL+" 个，家宽 "+NRES+" 个）</h2><div class=frow>"+autoBtn+"</div>"
    +"<div class='frow nctrl'><input id=nsearch type=search placeholder='搜 IP / 运营商 / 国家…' value='"+esc(F.q)+"' autocomplete=off>"
    +"<select id=nsort><option value=rank>按评分</option><option value=ping>按延迟</option><option value=speed>按速度</option><option value=rate>按成功率</option><option value=purity>按纯净度</option></select>"
    +"<span class=mut id=ncount></span></div>"
    +"<div class=vwrap><div class=vinner><div class=vhead><div>IP</div><div>国家</div><div>归属</div><div>协议</div><div>API延迟</div><div>速度</div><div>在线</div><div>实测 / 成功率</div><div>纯净度</div><div>评分</div><div></div></div>"
    +"<div class=vscroll id=vscroll><div class=vspacer id=vspacer style='height:"+(NODES.length*ROW_H)+"px'></div></div></div></div>"
    +"<div class=note>归属按多信号判定；实测与成功率来自本机历史连接记录。IP 前圆点为后台可达轮探：绿 = 可达、红 = 不可达、灰 = 未探或探不了。金色「精品」= 家宽 + ip-api 双干净 + 纯净度 ≥90 + 可达四门全过，自动选节点优先精品层、全灭才回落普通层。当前节点自动置顶；列表为虚拟滚动，1200 个节点也不卡。</div></div>";
  var sc=$("#vscroll");
  sc.addEventListener("scroll",function(){requestAnimationFrame(renderRows)});
  var si=$("#nsearch"),so=$("#nsort"),tm=null;
  so.value=F.sort;
  si.addEventListener("input",function(){clearTimeout(tm);tm=setTimeout(function(){F.q=si.value;applyNS()},120)});
  so.addEventListener("change",function(){F.sort=so.value;applyNS()});
  applyNS();
}
function renderRows(){
  var sc=$("#vscroll"),sp=$("#vspacer");if(!sc||!sp)return;
  var start=Math.max(0,Math.floor(sc.scrollTop/ROW_H)-3);
  var count=Math.ceil(sc.clientHeight/ROW_H)+7;
  var end=Math.min(NODES.length,start+count);
  var html="";
  for(var i=start;i<end;i++){
    html+="<div class='vrow"+(NODES[i].cur?" cur":"")+"' style='top:"+(i*ROW_H)+"px'>"+rowHtml(NODES[i])+"</div>";
  }
  sp.innerHTML=html;
}
function loadNodes(){
  var box=$("#dynNodes");if(box)box.classList.add("loading");
  var qs="?limit=1500&offset=0"+(F.cc?"&cc="+encodeURIComponent(F.cc):"")+(F.res?"&res=1":"")+(F.fav?"&fav=1":"")+(F.alive?"&alive=1":"")+(F.prem?"&prem=1":"");
  fetch(BASE+"/api/nodes"+qs).then(function(r){return r.json()}).then(function(d){
    NODES_ALL=d.rows||[];NTOTAL=d.total||0;NRES=d.res||0;
    if(box)box.classList.remove("loading");
    buildVList();
  }).catch(function(){if(box)box.classList.remove("loading");toast("节点列表加载失败",true)});
}

/* ---------- 体验辅助：分段指纹 / 顶部进度条 / 主题 / 连接时长 ---------- */
var segFP={};
function seg(key,obj){var s=JSON.stringify(obj||null);if(segFP[key]===s)return false;segFP[key]=s;return true}
function showBar(on){var b=$("#loadbar");if(b)b.classList.toggle("on",!!on)}
function initTheme(){
  var saved=null;try{saved=localStorage.getItem("gc-theme")}catch(_){}
  if(saved)document.documentElement.setAttribute("data-theme",saved);
  var top=$(".top");if(!top)return;
  var btn=document.createElement("button");btn.type="button";btn.className="gc-theme";btn.title="主题：跟随系统 / 亮 / 暗";btn.textContent="◐";
  btn.addEventListener("click",function(){
    var cur=document.documentElement.getAttribute("data-theme");
    var next=cur===null?"dark":(cur==="dark"?"light":null);
    if(next)document.documentElement.setAttribute("data-theme",next);else document.documentElement.removeAttribute("data-theme");
    try{if(next)localStorage.setItem("gc-theme",next);else localStorage.removeItem("gc-theme")}catch(_){}
    toast(next==="dark"?"已切到暗色":(next==="light"?"已切到亮色":"主题跟随系统"));
    if(window.__lastMetrics)drawChart(window.__lastMetrics);
  });
  var menu=$(".usermenu");
  top.insertBefore(btn,menu||null);
}
setInterval(function(){
  var el=$("#connDur");
  if(el&&window.__curSinceTs){
    var s=Math.max(0,Math.floor(Date.now()/1000)-window.__curSinceTs);
    function p(n){return (n<10?"0":"")+n}
    el.textContent=p(Math.floor(s/3600))+":"+p(Math.floor(s%3600/60))+":"+p(s%60);
  }
  var hb=$("#hbAgo");
  if(hb&&window.__checkedTs){
    var ago=Math.max(0,Math.floor(Date.now()/1000)-window.__checkedTs);
    hb.textContent=ago<5?"刚刚":(ago<60?ago+" 秒前":Math.floor(ago/60)+" 分 "+(ago%60)+" 秒前");
    hb.style.color=ago>90?"#ef4444":"";
  }
},1000);

/* ---------- 实时通道（SSE + 静默看门狗 + 轮询兜底） ---------- */
var lastMsgAt=0,pollTimer=null,sseRetryAt=0;
function startStream(){
  if(!("EventSource" in window)){startPolling(3000);return}
  try{
    var es=new EventSource(BASE+"/api/stream");
    window.__es=es;lastMsgAt=Date.now();
    es.onopen=function(){lastMsgAt=Date.now()};
    es.onmessage=function(e){lastMsgAt=Date.now();window.__transport="sse";stopPolling();try{applyData(JSON.parse(e.data))}catch(_){}};
    es.onerror=function(){};
  }catch(_){startPolling(3000)}
}
function startPolling(ms){if(!pollTimer)pollTimer=setInterval(pollOnce,ms)}
function stopPolling(){if(pollTimer){clearInterval(pollTimer);pollTimer=null}}
setInterval(function(){
  var now=Date.now();
  if(window.__es&&window.__es.readyState===2){window.__es=null;sseRetryAt=now+15000;startPolling(3000);pollOnce();return}
  if(window.__es&&now-lastMsgAt>18000){
    try{window.__es.close()}catch(_){}
    window.__es=null;window.__transport="poll";sseRetryAt=now+30000;startPolling(3000);pollOnce();return;
  }
  if(!window.__es&&now>=sseRetryAt&&sseRetryAt>0)startStream();
},1000);
document.addEventListener("visibilitychange",function(){
  if(!document.hidden){pollOnce();lastMsgAt=Date.now()}
});
function pollOnce(){
  fetch(BASE+"/api/status").then(function(r){return r.json()}).then(function(d){applyData(d)}).catch(function(){});
}
function burstPoll(){
  var n=0;
  var t=setInterval(function(){
    n++;pollOnce();
    var p=window.__prevProg;
    if((p&&!p.active&&n>2)||n>30)clearInterval(t);
  },1200);
}

function applyData(d){
  if(!d)return;
  var pp=window.__prevProg||{active:false,step:"idle"};
  renderProgress(d.progress);
  if(d.progress&&d.progress.active)showBar(true);
  if(pp.active&&d.progress&&!d.progress.active){
    showBar(false);
    if(d.progress.step==="done")toast(d.progress.detail||"已完成");
    else if(d.progress.step==="fail")toast(d.progress.detail||"连接失败",true);
  }
  window.__prevProg=d.progress;
  if(seg("status",[d.current,d.mode,d.purity]))renderStatus(d);
  if(seg("queue",d.queue))renderQueue(d);
  if(seg("stats",[d.stats,d.by_cc]))renderStats(d);
  if(seg("log",d.events))renderLog(d);
  var cts=d.current&&d.current.exit?d.current.exit.checked_ts:null;
  if(cts){var chg=window.__cts&&window.__cts!==cts;window.__cts=cts;
    if(chg){var hd=$("#hbDot");if(hd){hd.classList.remove("hit");void hd.offsetWidth;hd.classList.add("hit")}}}
  window.__lastMetrics=d.metrics;drawChart(d.metrics);
}
/* ---------- 启动 ---------- */
(function init(){
  initTheme();
  var f=$$("form").filter(function(x){return (x.method||"get").toUpperCase()==="GET"})[0];
  if(f){
    var ccIn=$("input[name=cc]",f);if(ccIn)F.cc=ccIn.value.toUpperCase();
    var r=$("input[name=res]",f),fv=$("input[name=fav]",f),al=$("input[name=alive]",f),pr=$("input[name=prem]",f);
    F.res=!!(r&&r.checked);F.fav=!!(fv&&fv.checked);F.alive=!!(al&&al.checked);F.prem=!!(pr&&pr.checked);
  }
  loadNodes();
  startStream();
  pollOnce();
})();
})();
"""

def esc(x): return str(x if x is not None else "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;").replace("'", "&#39;")

def flag(cc):
    cc = (cc or "").upper()
    if len(cc) == 2 and cc.isalpha():
        return "".join(chr(0x1F1E6 + ord(c) - 65) for c in cc)
    return ""

class Panel(BaseHTTPRequestHandler):
    cfg = None
    def log_message(self, *a): pass
    def _auth_ok(self):
        h = self.headers.get("Authorization", "")
        if not h.startswith("Basic "): return False
        try:
            u, _, pw = base64.b64decode(h[6:]).decode().partition(":")
            return u == self.cfg["panel_user"] and pw == self.cfg["panel_pass"]
        except Exception: return False
    def _send(self, html, code=200):
        body = html.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)
    def _page(self, inner):
        return "<!DOCTYPE html><html lang=zh><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>gatecore 面板</title><style>%s</style></head><body>%s</body></html>" % (CSS, inner)
    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)
    def _done(self, base, api, msg="ok"):
        if api: self._json({"ok": True, "msg": msg}); return
        self.send_response(303)
        self.send_header("Location", base + "/")
        self.end_headers()
    def _api_nodes(self):
        from urllib.parse import urlparse, parse_qs
        q = parse_qs(urlparse(self.path).query)
        cc = (q.get("cc") or [""])[0].upper()
        res_only = (q.get("res") or [""])[0] == "1"
        fav_only = (q.get("fav") or [""])[0] == "1"
        alive_only = (q.get("alive") or [""])[0] == "1"
        prem_only = (q.get("prem") or [""])[0] == "1"
        try: offset = max(0, int((q.get("offset") or ["0"])[0]))
        except Exception: offset = 0
        try: limit = min(1500, max(1, int((q.get("limit") or ["400"])[0])))
        except Exception: limit = 400
        st = get_state(); cur = st.get("current")
        nodes = cached_nodes()
        ranked = rank(nodes, cc or None)
        res_ranked = sum(1 for n in ranked if n.get("residential") is True)
        if res_only: ranked = [n for n in ranked if n.get("residential") is True]
        if fav_only:
            favset0 = set(st.get("favorites", []))
            ranked = [n for n in ranked if n["ip"] in favset0]
        if alive_only:
            prb0 = get_probe()
            ranked = [n for n in ranked if (prb0.get(n["ip"]) or {}).get("ok") is True]
        if prem_only: ranked = [n for n in ranked if n.get("premium")]
        hist = get_history(); prb = get_probe(); favset = set(st.get("favorites", []))
        rows = [node_payload(n, hist, prb, favset, cur) for n in ranked[offset:offset + limit]]
        self._json({"total": len(ranked), "res": res_ranked, "cc": cc, "rows": rows})
    def _stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        last = None
        last_push = 0.0
        while True:
            try:
                payload = json.dumps(status_payload(), ensure_ascii=False, sort_keys=True)
                now = time.time()
                if payload != last or now - last_push >= 12:
                    self.wfile.write(("data: " + payload + "\n\n").encode("utf-8"))
                    last = payload
                    last_push = now
                else:
                    self.wfile.write(b": hb\n\n")
                self.wfile.flush()
                time.sleep(2)
            except Exception:
                return
    def do_GET(self):
        base = "/" + self.cfg["panel_path"]
        if not self.path.startswith(base):
            self._send("<h1>404</h1>", 404); return
        if self.path.split("?")[0] in (base + "/logout", base + "/logout/"):
            # 退出登录：强制回 401，浏览器随即丢弃本面板缓存的 Basic 凭据
            body = ("<!DOCTYPE html><html lang=zh><head><meta charset=utf-8><title>已退出</title></head>"
                    "<body style='font-family:sans-serif;text-align:center;padding:60px 20px;color:#0f1f2e'>"
                    "<h2>已退出登录</h2><p style='color:#71808e'>重新打开面板时将要求输入账号密码。</p>"
                    "<p><a href='%s/'>重新登录</a></p></body></html>" % base).encode("utf-8")
            self.send_response(401); self.send_header("WWW-Authenticate", 'Basic realm="gatecore"')
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body); return
        if not self._auth_ok():
            self.send_response(401); self.send_header("WWW-Authenticate", 'Basic realm="gatecore"')
            self.end_headers(); return
        _p = self.path.split("?")[0]
        if _p == base + "/api/status":
            self._json(status_payload()); return
        if _p == base + "/api/nodes":
            self._api_nodes(); return
        if _p == base + "/api/stream":
            self._stream(); return
        from urllib.parse import urlparse, parse_qs
        q = parse_qs(urlparse(self.path).query)
        cc = (q.get("cc") or [""])[0].upper()
        res_only = (q.get("res") or [""])[0] == "1"
        fav_only = (q.get("fav") or [""])[0] == "1"
        alive_only = (q.get("alive") or [""])[0] == "1"
        prem_only = (q.get("prem") or [""])[0] == "1"
        st = get_state(); cur = st.get("current")
        mode = st.get("mode", "manual")
        mode_label = {"manual": "手动模式", "auto": "智能自动", "fixed-country": "固定国家", "fixed-ip": "固定 IP"}.get(mode, mode)
        err_html = ""
        try:
            nodes = enrich(fetch_nodes())
            ranked = rank(nodes, cc or None)
            res_ranked = sum(1 for n in ranked if n.get("residential") is True)
            res_all = sum(1 for n in nodes if n.get("residential") is True)
            cc_all = len(set(n["cc"] for n in nodes))
            if res_only: ranked = [n for n in ranked if n.get("residential") is True]
            if fav_only:
                favset0 = set(st.get("favorites", []))
                ranked = [n for n in ranked if n["ip"] in favset0]
            if alive_only:
                prb0 = get_probe()
                ranked = [n for n in ranked if (prb0.get(n["ip"]) or {}).get("ok") is True]
            if prem_only: ranked = [n for n in ranked if n.get("premium")]
            prem_all = sum(1 for n in nodes if n.get("premium"))
        except Exception as ex:
            nodes = []; ranked = []; res_ranked = 0; res_all = 0; cc_all = 0; prem_all = 0
            err_html = "<div class='card err'>节点列表拉取失败：%s</div>" % esc(ex)
        top = """<div class=top><div class=logo>G</div><div><h1>gatecore</h1><div class=sub>家宽出口核心 · VPN Gate</div></div><span class=pill>%s</span></div>""" % esc(mode_label)
        uname = self.cfg["panel_user"]
        usermenu = """<div class=usermenu><button type=button class=avatar id=avatarBtn title='账号菜单'>%s</button>
        <div class=menu id=userMenu>
        <div class=menuhead>当前账号 <b>%s</b></div>
        <form method=post action='%s/account_panel'>
        <label>面板登录账号</label><input name=user value='%s' autocomplete=username>
        <label>新密码（至少 8 位）</label><input type=password name=pass1 autocomplete=new-password placeholder='输入新密码'>
        <label>再输一次</label><input type=password name=pass2 autocomplete=new-password placeholder='再输一次'>
        <button class=menubtn>修改账号密码</button></form>
        <a class=logout href='%s/logout'>退出登录</a>
        <div class=note>修改后，下次打开面板用新账号密码登录。网关凭据由安装时随机生成，不在此处修改（改它须同步客户端配置，见 config.json）。</div>
        </div></div>
        <script>var ab=document.getElementById('avatarBtn'),um=document.getElementById('userMenu');ab.addEventListener('click',function(e){e.stopPropagation();um.classList.toggle('open')});document.addEventListener('click',function(e){if(!um.contains(e.target))um.classList.remove('open')});document.addEventListener('keydown',function(e){if(e.key==='Escape')um.classList.remove('open')});</script>""" % (
            esc((uname[:1] or "G").upper()), esc(uname), base, esc(uname), base)
        # 头像菜单挂到顶栏右端（.top 是 flex，usermenu 插在 </div> 收尾之前）
        top = top[:-len("</div>")] + usermenu + "</div>"
        if cur:
            ex = cur.get("exit") or {}
            speed_s = ("%s Mbps" % ex.get("speed_mbps")) if ex.get("speed_mbps") is not None else "—"
            web_s = ("%s ms" % ex.get("web_ms")) if ex.get("web_ms") is not None else "—"
            status = """<div class=card><div class=hero><div class=dot></div><div>
            <div class=exitip>%s</div>
            <div class=chips><span class='chip green'>已连接</span><span class=chip>%s %s</span><span class=chip>%s</span></div>
            </div><form method=post action='%s/disconnect' style='margin-left:auto'><button class=red>断开</button></form></div>
            <div class=meta><div><span>经节点</span><b>%s</b></div><div><span>节点归属</span><b>%s</b></div><div><span>连接自</span><b>%s</b></div><div><span>最近验证</span><b>%s</b></div><div><span>实测速度</span><b>%s</b></div><div><span>网页延时</span><b>%s</b></div></div></div>""" % (
                esc(ex.get("ip", "—")), flag(cur.get("country", "")), esc(ex.get("country", "")),
                esc(ex.get("isp", "")), base,
                esc(cur.get("ip", "")), esc(cur.get("country", "")), esc(cur.get("since", "")), esc(ex.get("checked", "")),
                esc(speed_s), esc(web_s))
        else:
            status = """<div class=card><div class=hero><div class='dot off'></div><div>
            <div class=exitip>未连接</div>
            <div class=chips><span class=chip>出口未建立</span></div>
            <div class=mut style='margin-top:8px'>从下方节点列表选一个连接，或按国家自动选最优。</div>
            </div></div></div>"""
        stats = """<div class=stats><div class=stat><b>%d</b><span>节点总数</span></div><div class=stat><b>%d</b><span>其中家宽</span></div><div class=stat><b>%d</b><span>精品层</span></div><div class=stat><b>%d</b><span>覆盖国家</span></div><div class=stat><b>%d</b><span>守候国家</span></div></div>""" % (
            len(nodes), res_all, prem_all, cc_all, len(st.get("watch", [])))
        modes = "".join("<option value='%s'%s>%s</option>" % (v, " selected" if mode == v else "", label)
                        for v, label in [("manual", "手动（不自动切换）"), ("auto", "智能自动"), ("fixed-country", "固定国家"), ("fixed-ip", "固定 IP")])
        ctrl = """<div class=card><h2>控制</h2>
        <div class=frow><form method=post action='%s/mode'><label>模式</label> <select name=mode>%s</select>
        <label>国家</label> <input name=cc size=3 value='%s' placeholder='JP'> <button>保存模式</button></form>
        <form method=post action='%s/refresh'><button class=gray>刷新节点列表</button></form></div>
        <div class=frow><form method=get action='%s/'><label>筛选国家</label> <input name=cc size=3 value='%s' placeholder='JP/KR/US'>
        <label><input type=checkbox name=res value=1%s> 只看家宽</label>
        <label><input type=checkbox name=fav value=1%s> 只看收藏</label>
        <label><input type=checkbox name=alive value=1%s> 只看可达</label>
        <label><input type=checkbox name=prem value=1%s> 只看精品</label>
        <button class=gray>筛选</button></form></div></div>""" % (base, modes, esc(st.get("cc", "")), base, base, esc(cc), " checked" if res_only else "", " checked" if fav_only else "", " checked" if alive_only else "", " checked" if prem_only else "")
        wst = load_json(p("watch_state.json"), {})
        wrows = []
        for ccw in st.get("watch", []):
            info = wst.get(ccw, {})
            wstat = ("<span class=badge>已出现 %d 个家宽</span>" % info["count"]) if info.get("count") else "<span class=mut>守候中（暂无）</span>"
            wrows.append("<tr><td>%s %s</td><td>%s</td><td>%s</td></tr>" % (flag(ccw), esc(ccw), wstat, esc(info.get("checked", "—"))))
        hits_html = "".join("<div class=hit>%s · %s %s 家宽出现：<b>%s</b>（%s），共 %d 个</div>" % (
            esc(h["t"]), flag(h["cc"]), esc(h["cc"]), esc(h["ip"]), esc(h["isp"]), h["count"]) for h in st.get("watch_hits", [])[-5:][::-1])
        watch_card = """<div class=card><h2>守候（只通知，不自动连接）</h2>
        <div class=frow><form method=post action='%s/watch'><label>国家名单（逗号分隔）</label> <input name=watch size=18 value='%s' placeholder='SG,HK,TW'>
        <label>间隔</label> <select name=winterval>%s</select> <button>保存守候</button></form></div>
        <div class=tblwrap><table class=plain><tr><th>国家</th><th>状态</th><th>最近检查</th></tr>%s</table></div>%s</div>""" % (
            base, esc(",".join(st.get("watch", []))),
            "".join("<option value='%d'%s>%d 分钟</option>" % (v, " selected" if int(st.get("watch_interval", 900)) == v else "", v // 60) for v in (300, 900, 1800)),
            "".join(wrows), hits_html)
        favs_list = [ip for ip in st.get("favorites", []) if ip]
        queue_card = ""
        if favs_list:
            fstat = st.get("fav_status", {})
            by_ip = {n["ip"]: n for n in nodes}
            qrows = []
            pos = 0
            for ip in favs_list:
                nd = by_ip.get(ip)
                fs = fstat.get(ip, {})
                if cur and ip == cur.get("ip"):
                    role = "<span class='badge now'>主节点</span>"
                else:
                    pos += 1
                    role = "<span class=mut>冷备 %d</span>" % pos
                if nd:
                    place = "%s %s" % (flag(nd["cc"]), esc(nd["cc"]))
                    ownq = esc((nd.get("isp") or "")[:16]) or "—"
                else:
                    place = "—"; ownq = "已下线（池中无）"
                if fs.get("ok") is True: live = "<span class=badge>在线 %s ms</span>" % fs.get("ms")
                elif fs and fs.get("ok") is None: live = "<span class=mut>待确认</span>"
                elif fs: live = "<span class=mut>无响应</span>"
                else: live = "<span class=mut>未探测</span>"
                swq = "" if (cur and ip == cur.get("ip")) or not nd else ("<form method=post action='%s/switch'><input type=hidden name=ip value='%s'><button class=sm>切换</button></form> " % (base, esc(ip)))
                qrows.append("<tr%s><td>%s</td><td><b>%s</b></td><td>%s</td><td>%s</td><td>%s</td><td>%s<form method=post action='%s/fav'><input type=hidden name=ip value='%s'><button class='sm red'>移除</button></form></td></tr>" % (
                    " class=cur" if cur and ip == cur.get("ip") else "", role, esc(ip), place, ownq, live, swq, base, esc(ip)))
            queue_card = """<div class=card><h2>冷备队列（收藏驱动）</h2>
            <div class=tblwrap><table class=plain><tr><th>顺位</th><th>IP</th><th>国家</th><th>归属</th><th>状态</th><th></th></tr>%s</table></div>
            <div class=note>智能自动 / 固定国家模式下，主节点断开时按此队列顺序从收藏中顺延连接；收藏全部不可用时回落全局排行，不断网优先。手动 / 固定 IP 模式不自动顺延。状态每 5 分钟轻探刷新。</div></div>""" % "".join(qrows)
        hist = get_history()
        prb = get_probe()
        favset = set(st.get("favorites", []))
        rows = []
        for n in ranked[:60]:
            e = hist.get(node_key(n), {})
            tot = e.get("ok", 0) + e.get("fail", 0)
            rate = ("%d%%" % round(e["ok"] * 100 / tot)) if tot else "—"
            ms = e.get("ms"); ms = ("%s ms" % ms) if ms is not None else "—"
            if n.get("residential") is True: badge = "<span class=badge>家宽</span>"
            elif n.get("residential") is False: badge = "<span class='badge dc'>机房</span>"
            else: badge = "<span class=mut>未知</span>"
            own = badge + (" <span class='badge prem'>精品</span>" if n.get("premium") else "") + " " + esc((n.get("isp") or "")[:16])
            is_cur = bool(cur) and n["ip"] == cur.get("ip")
            now = "<span class='badge now'>当前</span>" if is_cur else ""
            pe = prb.get(n["ip"])
            if pe and pe.get("ok") is True:
                dot = "<span class=pdot style='background:#1db954' title='可达 · %s ms · %s 探测'></span>" % (pe.get("ms"), time.strftime("%H:%M", time.localtime(pe.get("t", 0))))
            elif pe and pe.get("ok") is False:
                dot = "<span class=pdot style='background:#d3382c' title='不可达 · %s 探测'></span>" % time.strftime("%H:%M", time.localtime(pe.get("t", 0)))
            elif pe:
                dot = "<span class=pdot style='background:#c3ced8' title='无法探测（tls-auth）'></span>"
            else:
                dot = "<span class=pdot style='background:#dbe4ec' title='未探测'></span>"
            if tot:
                cell = "%s / %s" % (ms, rate)
            elif pe and pe.get("ok") is True:
                cell = "<span class=badge>可达 %s ms</span>" % pe.get("ms")
            elif pe and pe.get("ok") is False:
                cell = "<span class=mut>不可达</span>"
            else:
                cell = "%s / %s" % (ms, rate)
            swform = "" if is_cur else ("<form method=post action='%s/switch'><input type=hidden name=ip value='%s'><button class=sm>切换</button></form> " % (base, esc(n["ip"])))
            rows.append("<tr%s><td>%s<b>%s</b></td><td>%s %s</td><td>%s</td><td>%s</td><td>%s ms</td><td>%s Mbps</td><td>%s</td><td>%s</td><td><span class=rank>%s</span></td>"
                        "<td>%s%s<form method=post action='%s/fav'><input type=hidden name=ip value='%s'><button class='sm favb'>%s</button></form></td></tr>" % (
                " class=cur" if is_cur else "", dot,
                esc(n["ip"]), flag(n["cc"]), esc(n["cc"]), own, esc(n.get("proto", "")), n["ping"], round(n["speed"] / 1e6),
                n["sessions"], cell, n["rank"], now, swform, base, esc(n["ip"]), "★" if n["ip"] in favset else "☆"))
        auto_btn = ""
        if cc:
            auto_btn = "<form method=post action='%s/auto'><input type=hidden name=cc value='%s'><button>连 %s 最优</button></form>" % (base, esc(cc), esc(cc))
        table = """<div class=card><h2>节点（%s，共 %d 个，家宽 %d 个%s）</h2><div class=frow>%s</div>
        <div class=tblwrap><table><tr><th>IP</th><th>国家</th><th>归属</th><th>协议</th><th>API延迟</th><th>速度</th><th>在线</th><th>实测 / 成功率</th><th>评分</th><th></th></tr>%s</table></div>
        <div class=note>归属按主机名 / 运营者 / ip-api 多信号判定：vpn+数字主机名或个人运营者 = 家宽，public-vpn 学术服务器与机房归属 = 机房。实测与成功率来自本机历史连接记录，越用越准；评分含家宽 / UDP / 实测时延加权。IP 前的圆点是后台可达轮探（约 25 分钟轮完一遍全池）：绿 = 可达、红 = 不可达、灰 = 未探或 tls-auth 探不了；没有历史记录的节点，实测列直接显示轮探结果，也可用「只看可达」先筛掉死节点。</div></div>""" % (
            esc(cc or "全部"), len(ranked), res_ranked, "" if cc else "，显示前 60", auto_btn, "".join(rows))
        ev = "\n".join("%s  %s" % (e["t"], e["msg"]) for e in st.get("events", [])[-15:][::-1])
        log = "<div class=card><h2>事件</h2><pre>%s</pre></div>" % esc(ev)
        inner = ("<div id=loadbar></div><div class=wrap>" + top + "<div id=pgWrap></div>"
                 + "<div id=dynStatus>" + status + "</div>"
                 + "<div id=chartCard class=card style='display:none'><h2>出口走势 <span class=livebadge><span class=livedot id=liveDot></span><span id=liveTxt>实时 · 采样 30 秒</span></span></h2>"
                 + "<div class=charthead><span>网页延时</span><b id=latNow>—</b><span class=mut id=latMeta></span></div><canvas id=chartLat style='width:100%'></canvas>"
                 + "<div class=charthead style='margin-top:14px'><span>实测速度</span><b id=spdNow>—</b><span class=mut id=spdMeta></span></div><canvas id=chartSpd style='width:100%'></canvas>"
                 + "<div id=ccBars></div><div class=note id=chartNote></div></div>"
                 + "<div id=dynQueue>" + queue_card + "</div>"
                 + "<div id=dynStats>" + stats + "</div>"
                 + err_html + ctrl + watch_card
                 + "<div id=dynNodes>" + table + "</div>"
                 + "<div id=dynLog>" + log + "</div></div><div id=toasts></div>")
        page = self._page(inner)
        page = page.replace("</body>", "<script>window.GCBASE='%s'</script><script>%s</script></body>" % (base, JS))
        self._send(page)

    def do_POST(self):
        base = "/" + self.cfg["panel_path"]
        if not self.path.startswith(base) or not self._auth_ok():
            self._send("<h1>403</h1>", 403); return
        from urllib.parse import urlparse, parse_qs
        action = urlparse(self.path).path[len(base):]
        api = action.startswith("/api/")
        if api: action = action[len("/api"):]
        ln = int(self.headers.get("Content-Length", 0))
        form = parse_qs(self.rfile.read(ln).decode("utf-8", "replace"))
        def val(k): return (form.get(k) or [""])[0].strip()
        cfg = self.cfg
        def bg(fn, *a):
            threading.Thread(target=fn, args=a, daemon=True).start()
            self._done(base, api)
        if action == "/disconnect": bg(disconnect)
        elif action == "/refresh": bg(lambda: fetch_nodes(force=True)); 
        elif action == "/auto": bg(connect_node, cfg, None, val("cc").upper())
        elif action == "/switch":
            ip = val("ip")
            nodes = enrich(fetch_nodes())
            tgt = next((n for n in nodes if n["ip"] == ip), None)
            if tgt: bg(connect_node, cfg, tgt)
            elif api: self._json({"ok": False, "error": "该节点已不在当前节点池中，无法切换"}, 400)
            else: self._done(base, api)
        elif action == "/mode":
            st = get_state(); st["mode"] = val("mode") or "manual"; st["cc"] = val("cc").upper(); set_state(st)
            add_event("模式设为 %s（国家 %s）" % (st["mode"], st["cc"] or "-"))
            self._done(base, api)
        elif action == "/watch":
            codes = [c for c in re.split(r"[,，\s]+", val("watch").upper()) if re.fullmatch(r"[A-Z]{2}", c)]
            st = get_state(); st["watch"] = codes
            try: st["watch_interval"] = int(val("winterval") or 900)
            except Exception: st["watch_interval"] = 900
            set_state(st)
            add_event("守候名单更新：%s（间隔 %d 分钟，仅通知不连接）" % (",".join(codes) or "空", st["watch_interval"] // 60))
            self._done(base, api)
        elif action == "/fav":
            ip = val("ip")
            st = get_state(); favs = [x for x in st.get("favorites", []) if x]
            removed = ip in favs
            if removed: favs.remove(ip)
            elif ip: favs.append(ip)
            st["favorites"] = favs; set_state(st)
            if removed: add_event("取消收藏 %s" % ip)
            elif ip: add_event("收藏节点 %s（冷备队列第 %d 位）" % (ip, len(favs)))
            self._done(base, api)
        elif action == "/account_panel":
            kind = "panel"
            nu, np1, np2 = val("user"), val("pass1"), val("pass2")
            err = None
            if not nu or len(nu) > 32 or ":" in nu or any(c.isspace() for c in nu):
                err = "用户名不合法：需 1–32 个字符，不能含空格或冒号。"
            elif len(np1) < 8 or len(np1) > 64:
                err = "密码长度需为 8–64 个字符。"
            elif np1 != np2:
                err = "两次输入的密码不一致。"
            if err:
                if api: self._json({"ok": False, "error": err}, 400)
                else: self._send(self._page("<div class=wrap><div class='card err'>%s</div><p><a href='%s/'>← 返回面板</a></p></div>" % (esc(err), base)))
            else:
                cfg[kind + "_user"] = nu; cfg[kind + "_pass"] = np1
                save_json(p("config.json"), cfg)
                try: os.chmod(p("config.json"), 0o600)
                except Exception: pass
                add_event("已修改面板凭据（用户 %s）" % nu)
                tip = "下次打开面板时，请用新账号密码登录。"
                if api: self._json({"ok": True, "msg": "面板凭据已修改，" + tip})
                else: self._send(self._page("<div class=wrap><div class=card><h2>✓ 已修改</h2><p>%s</p><p><a href='%s/'>← 返回面板</a></p></div></div>" % (tip, base)))
        else:
            self._send("<h1>404</h1>", 404)

# ---------------------------------------------------------------- CLI
def main():
    cfg = get_config()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "fetch":
        nodes = fetch_nodes(force=True)
        import collections
        print("节点 %d 个，国家 %d 个" % (len(nodes), len(set(collections.Counter(n['cc'] for n in nodes)))))
        print(collections.Counter(n["cc"] for n in nodes).most_common(10))
    elif cmd == "countries":
        nodes = enrich(fetch_nodes())
        agg = {}
        for n in nodes:
            a = agg.setdefault(n["cc"], {"name": n["country"], "total": 0, "res": 0})
            a["total"] += 1
            if n.get("residential") is True: a["res"] += 1
        print("可选国家（共 %d 个，节点 %d 个）：" % (len(agg), len(nodes)))
        for cc, a in sorted(agg.items(), key=lambda kv: -kv[1]["total"]):
            print("  %-3s %-24s %4d 个（家宽 %d）" % (cc, a["name"][:24], a["total"], a["res"]))
    elif cmd == "list":
        cc = (sys.argv[2] if len(sys.argv) > 2 else "").upper() or None
        for n in rank(enrich(fetch_nodes()), cc)[:10]:
            mark = "家宽" if n.get("residential") is True else ("机房" if n.get("residential") is False else "未知")
            print("%-16s %s %-4s [%s %s] ping=%-5s speed=%6.1fMbps sess=%-4s pur=%-4s rank=%s" % (
                n["ip"], n["cc"], n.get("proto"), mark, (n.get("isp") or "")[:14],
                n["ping"], n["speed"] / 1e6, n["sessions"],
                n.get("purity") if n.get("purity") is not None else "-", n["rank"]))
    elif cmd == "probe":
        cc = (sys.argv[2] if len(sys.argv) > 2 else "JP").upper()
        for n in rank(enrich(fetch_nodes()), cc)[:6]:
            ok, ms, note = probe_node(n)
            print("%-16s %s -> ok=%s ms=%s (%s)" % (n["ip"], n["cc"], ok, ms, note))
            if ok: hist_update(node_key(n), True, ms)
    elif cmd == "sync":
        nodes = enrich(fetch_nodes(force=True))
        import collections
        res = [n for n in nodes if n.get("residential") is True]
        dc = [n for n in nodes if n.get("residential") is False]
        unk = [n for n in nodes if n.get("residential") is None]
        print("总 %d | 家宽 %d | 机房/项目 %d | 未知 %d" % (len(nodes), len(res), len(dc), len(unk)))
        print("家宽国家分布:", collections.Counter(n["cc"] for n in res).most_common(10))
        print("已同步 residential.json（家宽 %d 个）" % len(res))
    elif cmd == "connect":
        cc = (sys.argv[2] if len(sys.argv) > 2 else "JP").upper()
        ok = connect_node(cfg, None, cc)
        print("CONNECT", "OK" if ok else "FAIL")
        st = get_state(); print(json.dumps(st.get("current"), ensure_ascii=False))
    elif cmd == "disconnect": disconnect()
    elif cmd == "check":
        info = exit_check(cfg)
        if info and info.get("status") == "success":
            nodes = enrich(fetch_nodes())
            cur_ip = (get_state().get("current") or {}).get("ip")
            nd = next((n for n in nodes if n["ip"] == cur_ip), None)
            sc, ded, grade = purity_of(info.get("query"), nd.get("residential") if nd else None)
            info["purity"] = sc; info["purity_grade"] = grade; info["purity_ded"] = ded
        print(json.dumps(info, ensure_ascii=False))
    elif cmd == "speedtest":
        print(json.dumps(measure_exit(cfg), ensure_ascii=False))
    elif cmd == "watchcheck":
        watch_check()
        st = get_state()
        print("watch:", st.get("watch"), "| hits:", len(st.get("watch_hits", [])))
        for h in st.get("watch_hits", [])[-5:]:
            print(h["t"], h["cc"], h["ip"], h["isp"], "NOTIFIED" if h["notified"] else "PENDING")
    elif cmd == "watchhits":
        st = get_state()
        print(json.dumps([h for h in st.get("watch_hits", []) if not h.get("notified")], ensure_ascii=False))
    elif cmd == "watchack":
        st = get_state(); n = 0
        for h in st.get("watch_hits", []):
            if not h.get("notified"): h["notified"] = True; n += 1
        set_state(st); print("acked", n)
    elif cmd == "watch":
        st = get_state(); wst = load_json(p("watch_state.json"), {})
        print("守候名单:", st.get("watch"), "| 间隔:", int(st.get("watch_interval", 900)) // 60, "分钟")
        for ccw in st.get("watch", []):
            info = wst.get(ccw, {})
            print(" ", ccw, "家宽", info.get("count", 0), "个 | 最近检查", info.get("checked", "—"))
    elif cmd == "purity":
        ensure_purity()
        if not _PURITY["ready"] or time.time() - _PURITY["fetched_ts"] > PURITY_TTL:
            purity_refresh()
        arg = sys.argv[2] if len(sys.argv) > 2 else None
        if arg:
            sc, ded, grade = purity_of(arg, None)
            print(json.dumps({"ip": arg, "purity": sc, "grade": grade, "ded": ded},
                             ensure_ascii=False))
        else:
            nodes = enrich(fetch_nodes())
            vals = sorted(n["purity"] for n in nodes if n.get("purity") is not None)
            if vals:
                print("全池纯净度：n=%d 中位 %d 平均 %.1f 最低 %d 最高 %d（>=80 共 %d 个）" % (
                    len(vals), vals[len(vals) // 2], sum(vals) / len(vals),
                    vals[0], vals[-1], sum(1 for v in vals if v >= 80)))
            else:
                print("全池纯净度：证据不足（名单缺失或过期）")
    elif cmd == "serve":
        # 启动对账：state 记着已连接、但 tun 设备不在 = 关机/重启前的残影连接，
        # 清掉让面板与状态如实显示未连接（手动模式下也不会因此自动连接）
        st0 = get_state()
        if st0.get("current") and not os.path.exists("/sys/class/net/" + TUN_DEV):
            st0["current"] = None; st0["fail_count"] = 0; set_state(st0)
            add_event("启动对账：无隧道设备，已清除残留的连接状态")
        print("[gatecore] 面板 http://%s:%d/%s/ （账号见 config.json）" % (
            cfg["panel_bind"], cfg["panel_port"], cfg["panel_path"]), flush=True)
        threading.Thread(target=gateway_loop, args=(cfg,), daemon=True).start()
        threading.Thread(target=health_loop, args=(cfg,), daemon=True).start()
        threading.Thread(target=speed_loop, args=(cfg,), daemon=True).start()
        threading.Thread(target=probe_loop, daemon=True).start()
        threading.Thread(target=purity_loop, daemon=True).start()
        threading.Thread(target=lambda: enrich(fetch_nodes()), daemon=True).start()
        Panel.cfg = cfg
        ThreadingHTTPServer((cfg["panel_bind"], cfg["panel_port"]), Panel).serve_forever()
    else:
        print(__doc__)

if __name__ == "__main__":
    main()
