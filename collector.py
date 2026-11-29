#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
IPTV 直播源自动采集器
=====================================================================
流程：拉取 GitHub 公开源 → 解析 m3u / txt → 去重清洗 → 真实拉流测速
      → 剔除失效 / 卡顿 / 点播 / 伪源 → 按频道类型分类 → 输出 live.txt

用法：
    python collector.py                # 采集 + 测速 + 输出
    python collector.py --no-probe     # 只采集不测速（快，但源质量不保证）
    python collector.py --push         # 输出后自动 git commit & push
    python collector.py --mode strict  # 只保留名称标注 1080P/4K 的源
=====================================================================
"""

from __future__ import annotations

import argparse
import json
import random
import re
import subprocess
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin

import requests
from requests.adapters import HTTPAdapter

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None


# =====================================================================
# 常量
# =====================================================================

VERSION = "1.0.0"

UA_POOL = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "VLC/3.0.20 LibVLC/3.0.20",
    "ExoPlayerLib/2.19.1",
    "okhttp/4.12.0",
    "Dalvik/2.1.0 (Linux; U; Android 9; TV Build/PPR1)",
]

SCHEME_RE = re.compile(r"^https?://", re.I)
ATTR_RE = re.compile(r'([A-Za-z0-9_\-]+)\s*=\s*"([^"]*)"')

# 名称里的画质标签，例：(1080p) [HD] 【超清】
TAG_STRIP_RE = re.compile(
    r"[\[\(（【]\s*(?:4k|8k|uhd|fhd|hd|sd|hq|2160p?|1080p?|720p?|576p?|480p?"
    r"|超清|高清|标清|蓝光|原画|not\s*24\s*/\s*7|geo-?blocked)\s*[\]\)）】]",
    re.I,
)
EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F000-\U0001F2FF\uFE0F]"
)
SPACE_RE = re.compile(r"[\s\u3000]+")

# 分辨率权重：显式 1080/4K 优先，未标注的排中间（很多优质源不标分辨率）
RES_RANK = {"4K": 4, "1080P": 3, "": 2, "720P": 1}

DEFAULT_CONFIG = {
    "sources": [],
    "output": {
        "live_txt": "live.txt",
        "live_txt_format": "m3u",
        "m3u": "live.m3u",
        "split_dir": "channels",
        "encoding": "utf-8",
        "max_sources_per_channel": 2,
    },
    "filter": {
        "resolution_mode": "prefer",
        "exclude_keywords": [],
        "drop_geo_blocked": True,
        "exclude_vod_files": True,
        "low_priority_domains": [],
    },
    "probe": {
        "enabled": True,
        "workers": 64,
        "timeout": 10,
        "retries": 1,
        "direct_connection": True,
        "sample_bytes": 262144,
        "min_kbps": 300,
        "min_kbps_floor": 120,
        "stream_ratio": 0.85,
        "min_kbps_by_res": {"4K": 1500, "1080P": 500, "720P": 300},
        "max_total": 1500,
        "core_per_channel": 6,
        "tail_per_channel": 2,
        "tail_categories": ["地方台", "其他"],
        "tail_quota": 0.25,
        "exclude_vod": True,
    },
    "categories": [],
    "fallback_category": "其他",
}


# =====================================================================
# 小工具
# =====================================================================

def setup_stdout() -> None:
    """Windows 控制台中文不乱码"""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def die(msg: str, code: int = 1) -> None:
    print(f"\n[错误] {msg}", flush=True)
    sys.exit(code)


def deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def short_err(exc: Exception) -> str:
    name = type(exc).__name__
    if "Timeout" in name:
        return "超时"
    if "ConnectionError" in name:
        return "连接失败"
    if "SSL" in name:
        return "SSL 错误"
    if "InvalidURL" in name or "MissingSchema" in name:
        return "URL 非法"
    return name[:24]


def speed_text(kbps: float) -> str:
    if kbps >= 8000:            # 本机/CDN 太快，测到的是封顶值
        return ">8MB/s"
    return f"{kbps / 1024:.1f}MB/s" if kbps >= 1024 else f"{kbps:.0f}KB/s"


def clean_url(u: str) -> str:
    return (u or "").strip().rstrip("?&").strip()


def url_key(u: str) -> str:
    """http 与 https 视为同一条，避免同一线路重复输出"""
    return re.sub(r"^https?://", "", clean_url(u)).lower()


# =====================================================================
# 数据结构
# =====================================================================

@dataclass
class Channel:
    name: str
    url: str
    group: str = ""
    logo: str = ""
    source: str = ""
    resolution: str = ""
    key: str = ""
    category: str = ""
    ok: bool = False
    kbps: float = 0.0
    ttfb_ms: int = 0
    note: str = ""
    seq: int = 0


@dataclass
class ProbeResult:
    ok: bool
    kbps: float = 0.0
    ttfb_ms: int = 0
    note: str = ""
    duration: float = 0.0     # 分片时长（秒），用于判断能否实时跟上
    body_time: float = 0.0    # 分片实际下载耗时（秒）
    nbytes: int = 0


# =====================================================================
# HTTP
# =====================================================================

_tls = threading.local()


def get_session(direct: bool = False) -> requests.Session:
    """direct=True 时忽略系统代理，直连 —— 直播源走代理基本全废，测速必须直连"""
    attr = "session_direct" if direct else "session"
    sess = getattr(_tls, attr, None)
    if sess is None:
        sess = requests.Session()
        sess.trust_env = not direct
        if direct:
            sess.proxies.clear()
        sess.headers.update({
            "User-Agent": random.choice(UA_POOL),
            "Accept": "*/*",
            "Connection": "keep-alive",
        })
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=0)
        sess.mount("http://", adapter)
        sess.mount("https://", adapter)
        setattr(_tls, attr, sess)
    return sess


def fetch_prefix(sess: requests.Session, url: str, nbytes: int, timeout: float):
    """拉取前 nbytes 字节，返回 (data, ttfb, body_time, err, ctype)

    ttfb      首字节耗时（秒）
    body_time 去掉首包等待后的纯传输耗时（秒），用它算速度更接近真实吞吐
    """
    t0 = time.perf_counter()
    buf = bytearray()
    ttfb = 0.0
    body_t0 = 0.0
    ctype = ""
    err = ""
    try:
        with sess.get(
            url,
            stream=True,
            timeout=(min(timeout, 6.0), timeout),
            allow_redirects=True,
        ) as r:
            ctype = (r.headers.get("content-type") or "").lower()
            if r.status_code >= 400:
                return b"", 0.0, 0.0, f"HTTP {r.status_code}", ctype
            for chunk in r.iter_content(16384):
                if not chunk:
                    continue
                if not buf:
                    ttfb = time.perf_counter() - t0
                    body_t0 = time.perf_counter()
                buf += chunk
                if len(buf) >= nbytes:
                    break
                if time.perf_counter() - t0 > timeout * 2:
                    break
    except requests.exceptions.ReadTimeout:
        return bytes(buf), ttfb, 0.0, "读取超时", ctype
    except requests.exceptions.ConnectTimeout:
        return bytes(buf), ttfb, 0.0, "连接超时", ctype
    except requests.RequestException as e:
        return bytes(buf), ttfb, 0.0, short_err(e), ctype
    body_time = max(time.perf_counter() - body_t0, 0.0) if body_t0 else 0.0
    return bytes(buf), ttfb, body_time, err, ctype


def kbps_of(nbytes: int, seconds: float) -> float:
    if seconds < 0.02:          # 本机缓存/局域网，快到无法测，给个高值
        return nbytes / 1024.0 / 0.02
    return nbytes / 1024.0 / seconds


# =====================================================================
# 解析
# =====================================================================

def detect_format(text: str) -> str:
    head = text[:8192].upper()
    if "#EXTM3U" in head or "#EXTINF" in head:
        return "m3u"
    return "txt"


def parse_m3u(text: str, source: str):
    out = []
    cur = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        upper = line.upper()
        if upper.startswith("#EXTINF"):
            body = line.split(":", 1)[1] if ":" in line else ""
            meta, _, title = body.rpartition(",")
            if not _:
                meta, title = body, ""
            attrs = {k.lower(): v for k, v in ATTR_RE.findall(meta)}
            cur = {"title": title.strip(), "attrs": attrs}
            continue
        if line.startswith("#"):
            continue
        if cur is None:
            continue
        a = cur["attrs"]
        out.append(Channel(
            name=cur["title"] or a.get("tvg-name", ""),
            url=line,
            group=a.get("group-title", ""),
            logo=a.get("tvg-logo", ""),
            source=source,
        ))
        cur = None
    return out


def parse_txt(text: str, source: str):
    out = []
    group = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        low = line.lower()
        if low.endswith("#genre#"):
            group = line.rsplit(",", 1)[0].strip().strip("#").strip()
            continue
        if "," not in line:
            continue
        name, rest = line.split(",", 1)
        name = name.strip()
        urls = [p.strip() for p in re.split(r"[#|]", rest) if p.strip()]
        urls = [u for u in urls if SCHEME_RE.match(u)]
        for u in urls:
            out.append(Channel(name=name, url=u, group=group, source=source))
    return out


def parse_source(text: str, source: str):
    fmt = detect_format(text)
    chs = parse_m3u(text, source) if fmt == "m3u" else parse_txt(text, source)
    return chs, fmt


# =====================================================================
# 清洗 / 归并
# =====================================================================

def clean_name(name: str) -> str:
    s = TAG_STRIP_RE.sub(" ", name or "")
    s = EMOJI_RE.sub(" ", s)
    s = s.replace("\U0001f4fa", " ").replace("\u25b6", " ")
    s = SPACE_RE.sub(" ", s).strip(" -_|·•・")
    return s.strip()


def detect_res(name: str) -> str:
    """只从频道名判断，不看分组名（分组叫"高清"不代表真 1080P）"""
    t = name.lower()
    if re.search(r"(?<![0-9])(?:2160p?|4k|8k|uhd|超高清)", t):
        return "4K"
    if re.search(r"(?<![0-9])(?:1080p?|fhd|full\s*hd|全高清)", t):
        return "1080P"
    if re.search(r"(?<![0-9])(?:720p?|高清)", t):
        return "720P"
    return ""


def channel_key(name: str) -> str:
    s = clean_name(name).lower()
    s = re.sub(r"[\s\-_·•・]+", "", s)
    m = re.match(r"^cctv(\d{1,2}\+?)", s)
    if m:
        return f"cctv{m.group(1)}"
    s = re.sub(r"(高清|超清|标清|蓝光|4k|8k|uhd|fhd|hd|1080p?|720p?)$", "", s)
    return s or name.strip().lower()


def guess_category(ch: Channel, categories, fallback: str) -> str:
    hay = f"{ch.name} {ch.group}".lower()
    for cat in categories:
        for kw in cat.get("match") or []:
            if kw and kw.lower() in hay:
                return cat.get("name", fallback)
    return fallback


def normalize(raw: list, cfg: dict):
    """清洗 + 过滤 + 去重，返回 (channels, stats)"""
    f = cfg["filter"]
    mode = str(f.get("resolution_mode", "prefer")).lower()
    exclude = [k.lower() for k in (f.get("exclude_keywords") or []) if k]
    categories = cfg["categories"]
    fallback = cfg.get("fallback_category", "其他")

    seen_url = set()
    out = []
    dropped = defaultdict(int)
    seq = 0

    for ch in raw:
        raw_name = ch.name or ""
        url = clean_url(ch.url)
        if not SCHEME_RE.match(url):
            dropped["非 http 协议"] += 1
            continue
        if not raw_name.strip():
            dropped["无名称"] += 1
            continue
        low = raw_name.lower()
        if f.get("drop_geo_blocked", True) and ("geo-blocked" in low or "geo blocked" in low):
            dropped["地区锁"] += 1
            continue
        if any(k in low for k in exclude):
            dropped["黑名单词"] += 1
            continue
        # 上游源常把"更新时间"当成一个频道塞进来，清掉
        if "更新时间" in (ch.group or "") or re.match(
            r"^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}", raw_name.strip()
        ):
            dropped["时间戳伪频道"] += 1
            continue
        # 抖音/短视频链接混在直播源里：能播，但不是直播
        if f.get("exclude_vod_files", True) and re.search(
            r"\.(mp4|mkv|avi|mov|m4v|wmv)(\?|#|$)", url, re.I
        ):
            dropped["点播视频"] += 1
            continue

        name = clean_name(raw_name)
        if not name:
            dropped["名称清洗后为空"] += 1
            continue

        res = detect_res(raw_name)
        if mode == "strict" and res not in ("1080P", "4K"):
            dropped["非 1080P/4K"] += 1
            continue

        key = url_key(url)
        if key in seen_url:
            dropped["URL 重复"] += 1
            continue
        seen_url.add(key)

        seq += 1
        ch.name = name
        ch.url = url
        ch.resolution = res
        ch.key = channel_key(name)
        ch.category = guess_category(ch, categories, fallback)
        ch.seq = seq
        out.append(ch)

    return out, dropped


def pick_candidates(chs: list, pc: dict) -> list:
    """挑选要测速的候选源

    关键点：按"轮次"取，先保证每个频道至少测 1 个源，
    否则名额会被前几个频道（尤其地方台）的备用源吃光，央视/卫视反而测不到。
    """
    total = int(pc.get("max_total", 1500))
    core_per = int(pc.get("core_per_channel", 6))
    tail_per = int(pc.get("tail_per_channel", 2))
    tail_quota = float(pc.get("tail_quota", 0.25))
    tail_names = set(pc.get("tail_categories") or ["地方台", "其他"])

    core = [c for c in chs if (c.category or "") not in tail_names]
    tail = [c for c in chs if (c.category or "") in tail_names]

    def round_pick(lst: list, cap: int, per: int) -> list:
        if cap <= 0 or not lst:
            return []
        by_key = defaultdict(list)
        for c in lst:
            by_key[c.key].append(c)
        for cs in by_key.values():
            cs.sort(key=lambda c: (-RES_RANK.get(c.resolution, 2), c.seq))

        picked = []
        rnd = 0
        while len(picked) < cap and rnd < per:
            added = False
            for cs in by_key.values():
                if rnd < len(cs):
                    picked.append(cs[rnd])
                    added = True
                    if len(picked) >= cap:
                        break
            if not added:
                break
            rnd += 1
        return picked

    core_cap = total if not tail else int(total * (1 - tail_quota))
    picked = round_pick(core, core_cap, core_per)
    picked += round_pick(tail, total - len(picked), tail_per)
    return picked


# =====================================================================
# 测速
# =====================================================================

def pick_variants(text: str, base: str):
    """master playlist → [(bandwidth, url)]，按码率降序"""
    out = []
    bw = 0
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.upper().startswith("#EXT-X-STREAM-INF"):
            m = re.search(r"BANDWIDTH=(\d+)", s, re.I)
            bw = int(m.group(1)) if m else 0
        elif not s.startswith("#"):
            out.append((bw, urljoin(base, s)))
            bw = 0
    out.sort(key=lambda x: x[0], reverse=True)
    return out


def first_segment(text: str, base: str):
    """返回 (分片地址, 该分片时长秒数)"""
    dur = 0.0
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.upper().startswith("#EXTINF"):
            m = re.search(r"#EXTINF:\s*([\d.]+)", s, re.I)
            dur = float(m.group(1)) if m else 0.0
            continue
        if s.startswith("#"):
            continue
        return urljoin(base, s), dur
    return None, 0.0


def is_vod(text: str) -> bool:
    up = text.upper()
    if "#EXT-X-PLAYLIST-TYPE:VOD" in up:
        return True
    if "#EXT-X-ENDLIST" in up:
        total = sum(float(x) for x in re.findall(r"#EXTINF:\s*([\d.]+)", text))
        if total > 3600:
            return True
    return False


def probe_hls(sess, url: str, nbytes: int, timeout: float, exclude_vod: bool) -> ProbeResult:
    data, ttfb, _bt, err, _ct = fetch_prefix(sess, url, 262144, timeout)
    if err and not data:
        return ProbeResult(False, note=err)
    text = data.decode("utf-8", "ignore")
    if "#EXTM3U" not in text[:8192] and "#EXTINF" not in text:
        return ProbeResult(False, note="非 HLS")

    # master playlist：从高码率变体往低试，谁先拉通算谁
    targets = [(url, text)]
    if "#EXT-X-STREAM-INF" in text:
        variants = pick_variants(text, url)[:3]
        if variants:
            targets = [(vurl, None) for _bw, vurl in variants]

    last = ProbeResult(False, note="无分片")
    for base, playlist in targets:
        if playlist is None:
            vdata, vttfb, _vt, verr, _vct = fetch_prefix(sess, base, 262144, timeout)
            if verr and not vdata:
                last = ProbeResult(False, note="变体失败")
                continue
            playlist = vdata.decode("utf-8", "ignore")
            ttfb = vttfb or ttfb

        if exclude_vod and is_vod(playlist):
            return ProbeResult(False, note="点播非直播")

        seg, dur = first_segment(playlist, base)
        if not seg:
            last = ProbeResult(False, note="无分片")
            continue

        sdata, sttfb, sbody, serr, _sct = fetch_prefix(sess, seg, nbytes, timeout)
        if serr and not sdata:
            last = ProbeResult(False, note="分片超时")
            continue
        if not sdata:
            last = ProbeResult(False, note="分片为空")
            continue
        if sdata.lstrip()[:1] == b"<":
            last = ProbeResult(False, note="分片返回网页")
            continue

        return ProbeResult(
            True,
            kbps=kbps_of(len(sdata), sbody),
            ttfb_ms=int((sttfb or ttfb or 0) * 1000),
            duration=dur,
            body_time=sbody,
            nbytes=len(sdata),
        )
    return last


def _probe_once(ch: Channel, pc: dict) -> ProbeResult:
    sess = get_session(bool(pc.get("direct_connection", True)))
    timeout = float(pc.get("timeout", 10))
    nbytes = int(pc.get("sample_bytes", 262144))

    head, ttfb, body, err, ctype = fetch_prefix(sess, ch.url, 65536, timeout)
    if err and not head:
        return ProbeResult(False, note=err)
    if not head:
        return ProbeResult(False, note="无响应")

    sniff = head[:1024].lstrip()
    is_hls = (
        sniff[:7].upper() == b"#EXTM3U"
        or b"#EXTINF" in head[:2048]
        or "mpegurl" in ctype
        or ch.url.split("?")[0].lower().endswith(".m3u8")
    )
    if is_hls:
        return probe_hls(sess, ch.url, nbytes, timeout, bool(pc.get("exclude_vod", True)))

    if sniff[:1] == b"<" or "text/html" in ctype:
        return ProbeResult(False, note="网页/非流")
    if "text/plain" in ctype and sniff[:1] not in (b"\x47", b"F", b"\x00"):
        return ProbeResult(False, note="文本非流")

    return ProbeResult(
        True,
        kbps=kbps_of(len(head), body),
        ttfb_ms=int(ttfb * 1000),
        body_time=body,
        nbytes=len(head),
    )


RETRY_NOTES = {"读取超时", "连接超时", "连接失败", "无响应", "分片超时"}


def probe_one(ch: Channel, pc: dict) -> ProbeResult:
    """瞬时超时 / 连接失败重试一次，能捞回不少本来可用的源"""
    r = _probe_once(ch, pc)
    retries = int(pc.get("retries", 1))
    tries = 0
    while not r.ok and r.note in RETRY_NOTES and tries < retries:
        tries += 1
        time.sleep(0.3 * tries)
        r = _probe_once(ch, pc)
    return r


def threshold_for(res: str, pc: dict) -> float:
    by = pc.get("min_kbps_by_res") or {}
    return float(by.get(res) or pc.get("min_kbps", 300))


def decide_ok(r: ProbeResult, res: str, pc: dict) -> bool:
    """判定"能不能流畅看"

    两条路径满足其一即可：
      1) 绝对速度够（min_kbps_by_res）
      2) 分片能在播放完之前下完（真正的"不卡"判据，低码率源也能过）
    """
    if not r.ok:
        return False
    if r.kbps >= threshold_for(res, pc):
        return True
    floor = float(pc.get("min_kbps_floor", 120))
    ratio = float(pc.get("stream_ratio", 0.85))
    return (
        r.kbps >= floor
        and r.duration >= 1.0
        and r.nbytes >= 65536
        and r.body_time <= r.duration * ratio
    )


def probe_all(chs: list, pc: dict) -> None:
    workers = max(1, int(pc.get("workers", 64)))
    total = len(chs)
    done = 0
    t0 = time.time()
    lock = threading.Lock()

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(probe_one, c, pc): c for c in chs}
        for fut in as_completed(futures):
            ch = futures[fut]
            try:
                r = fut.result()
            except Exception as e:  # noqa: BLE001
                r = ProbeResult(False, note=short_err(e))

            ch.ok = decide_ok(r, ch.resolution, pc)
            ch.kbps = r.kbps
            ch.ttfb_ms = r.ttfb_ms
            ch.note = r.note if not ch.ok else ""
            if not ch.ok and r.ok:
                ch.note = "速度不足"

            with lock:
                done += 1
                if done % 100 == 0 or done == total:
                    alive = sum(1 for c in chs[:done] if c.ok)
                    log(f"  测速进度 {done}/{total}  已通过 {alive}")

    log(f"  测速完成，耗时 {time.time() - t0:.1f}s")
    fails = Counter(c.note for c in chs if not c.ok)
    if fails:
        detail = "，".join(f"{k} {v}" for k, v in fails.most_common(5))
        log(f"  失败原因：{detail}")


# =====================================================================
# 输出
# =====================================================================

def canonical_display(items: list) -> str:
    """同一频道多条源，统一出一个规范名字（CCTV 系列尤其需要）"""
    names = [c.name for c in items if c.name]
    if not names:
        return "未命名"

    m = re.fullmatch(r"cctv(\d{1,2}\+?)", items[0].key or "")
    if m:
        num = m.group(1)
        suffix = ""
        for n in names:
            hit = re.search(
                r"cctv[\s\-_]*" + re.escape(num)
                + r"[\s\-_·:：]*([\u4e00-\u9fff][^\[\]()（）]*)$",
                n, re.I,
            )
            if hit:
                s = hit.group(1).strip()
                if s and (not suffix or len(s) < len(suffix)):
                    suffix = s
        return f"CCTV-{num} {suffix}".strip() if suffix else f"CCTV-{num}"

    def score(n: str):
        has_cjk = bool(re.search(r"[\u4e00-\u9fff]", n))
        return (1 if has_cjk else 0, -len(n))

    return max(names, key=score)


def build_groups(alive: list, cfg: dict):
    """按分类 → 频道 → 源 组织，返回 [(分类名, [(频道名, [源...])])]"""
    order = [c.get("name") for c in cfg["categories"]]
    fallback = cfg.get("fallback_category", "其他")
    if fallback not in order:
        order.append(fallback)

    max_src = int(cfg["output"].get("max_sources_per_channel", 2))
    low_domains = [
        str(d).lower() for d in (cfg["filter"].get("low_priority_domains") or []) if d
    ]

    def tier(c: Channel) -> int:
        """直播间聚合源（虎牙/斗鱼等）排在正规频道之后"""
        u = c.url.lower()
        return 1 if any(d in u for d in low_domains) else 0

    def rank(cat: str) -> int:
        try:
            return order.index(cat)
        except ValueError:
            return len(order)

    # 同一个频道可能因为上游分组名不同被判到不同分类，投票取主分类，避免跨分类重复出现
    votes = defaultdict(lambda: defaultdict(int))
    for c in alive:
        votes[c.key][c.category or fallback] += 1
    cat_of = {
        k: max(v.items(), key=lambda kv: (kv[1], -rank(kv[0])))[0]
        for k, v in votes.items()
    }

    by_cat = defaultdict(list)
    for c in alive:
        by_cat[cat_of.get(c.key, c.category or fallback)].append(c)

    result = []
    for cat in order:
        items = by_cat.get(cat) or []
        if not items:
            continue
        by_key = defaultdict(list)
        for c in items:
            by_key[c.key].append(c)

        chans = []
        for _key, lst in by_key.items():
            lst.sort(key=lambda c: (
                tier(c), -RES_RANK.get(c.resolution, 2), -c.kbps, c.seq
            ))
            chans.append((canonical_display(lst), lst[:max_src], min(c.seq for c in lst)))
        chans.sort(key=lambda x: x[2])
        result.append((cat, [(n, s) for n, s, _ in chans]))
    return result


def write_txt(path: Path, groups, encoding: str) -> int:
    lines = []
    count = 0
    for cat, chans in groups:
        if not chans:
            continue
        lines.append(f"{cat},#genre#")
        for name, srcs in chans:
            for s in srcs:
                lines.append(f"{name},{s.url}")
                count += 1
        lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines).rstrip() + "\n", encoding=encoding)
    return count


def make_tvg_id(name: str) -> str:
    """标准 m3u 的 tvg-id：只留字母数字（CCTV-1 → CCTV1）；纯中文名返回空，不写这个属性"""
    return re.sub(r"[^0-9A-Za-z]", "", name)


def write_m3u(path: Path, groups, encoding: str) -> int:
    """标准 M3U/M3U8 播放列表（UTF-8，带 #EXTM3U 头），DIYP / TVBox / PotPlayer / VLC 通用"""
    lines = ["#EXTM3U"]
    count = 0
    for cat, chans in groups:
        for name, srcs in chans:
            tid = make_tvg_id(name)
            tid_attr = f' tvg-id="{tid}"' if tid else ""
            for i, s in enumerate(srcs):
                disp = name if i == 0 else f"{name} 备用{i + 1}"
                logo = f' tvg-logo="{s.logo}"' if s.logo else ""
                lines.append(
                    f'#EXTINF:-1{tid_attr} tvg-name="{disp}"{logo} group-title="{cat}",{disp}'
                )
                lines.append(s.url)
                count += 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding=encoding)
    return count


def write_split(dir_path: Path, groups, encoding: str) -> int:
    if not str(dir_path):
        return 0
    dir_path.mkdir(parents=True, exist_ok=True)
    n = 0
    for cat, chans in groups:
        if not chans:
            continue
        lines = []
        for name, srcs in chans:
            for s in srcs:
                lines.append(f"{name},{s.url}")
        safe = re.sub(r'[\\/:*?"<>|]', "_", cat)
        (dir_path / f"{safe}.txt").write_text("\n".join(lines) + "\n", encoding=encoding)
        n += 1
    return n


def write_report(path: Path, groups, stats: dict, encoding: str) -> None:
    bj = datetime.now(timezone(timedelta(hours=8)))
    total_ch = sum(len(ch) for _, ch in groups)
    total_src = sum(len(s) for _, ch in groups for _, s in ch)

    lines = [
        "# 直播源更新报告",
        "",
        f"- 更新时间：{bj.strftime('%Y-%m-%d %H:%M:%S')}（北京时间）",
        f"- 采集源数：{stats['source_ok']}/{stats['source_total']}",
        f"- 原始条目：{stats['raw']}",
        f"- 清洗去重后：{stats['after_clean']}",
        f"- 测速候选：{stats['probed']}",
        f"- 存活可用：{stats['alive']}",
        f"- 最终输出：{total_ch} 个频道 / {total_src} 条线路",
        "",
        "## 分类统计",
        "",
        "| 分类 | 频道数 | 线路数 |",
        "| --- | ---: | ---: |",
    ]
    for cat, chans in groups:
        lines.append(f"| {cat} | {len(chans)} | {sum(len(s) for _, s in chans)} |")

    fastest = sorted(
        [s for _, ch in groups for _, srcs in ch for s in srcs],
        key=lambda c: -c.kbps,
    )[:15]
    if fastest:
        lines += ["", "## 速度最快的 15 条线路", "", "| 频道 | 分辨率 | 速度 |", "| --- | --- | ---: |"]
        for c in fastest:
            lines.append(f"| {c.name} | {c.resolution or '未标注'} | {speed_text(c.kbps)} |")

    path.write_text("\n".join(lines) + "\n", encoding=encoding)


def git_push(cwd: Path) -> None:
    def run(args):
        return subprocess.run(
            args, cwd=str(cwd), capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )

    log("执行 git 提交 …")
    run(["git", "add", "-A"])
    msg = f"chore: 更新直播源 {datetime.now().strftime('%Y-%m-%d %H:%M')}"
    r = run(["git", "commit", "-m", msg])
    if r.returncode != 0:
        if "nothing to commit" in (r.stdout + r.stderr).lower():
            log("  内容无变化，跳过提交")
            return
        log(f"  commit 失败：{(r.stderr or r.stdout).strip()[:200]}")
        return
    p = run(["git", "push"])
    if p.returncode == 0:
        log("  已推送到远端仓库")
    else:
        log(f"  push 失败：{(p.stderr or p.stdout).strip()[:300]}")


# =====================================================================
# 主流程
# =====================================================================

def build_mirrors(url: str) -> list:
    """为 GitHub raw 链接生成镜像地址：raw 挂了自动换 jsDelivr / 加速站"""
    urls = [url]
    m = re.match(
        r"https?://raw\.githubusercontent\.com/([^/]+)/([^/]+)/([^/]+)/(.+)", url
    )
    if m:
        user, repo, branch, path = m.groups()
        urls.append(f"https://cdn.jsdelivr.net/gh/{user}/{repo}@{branch}/{path}")
        urls.append(f"https://gh-proxy.com/{url}")
        urls.append(f"https://ghfast.top/{url}")
    return urls


def fetch_source_text(url: str):
    """依次尝试原址与镜像，返回 (文本, 错误)"""
    last = "未知错误"
    for u in build_mirrors(url):
        try:
            r = requests.get(
                u,
                timeout=(6, 20),
                headers={
                    "User-Agent": random.choice(UA_POOL),
                    "Cache-Control": "no-cache",
                    "Accept": "text/plain,*/*",
                },
            )
            if r.status_code == 200 and len(r.content) > 32:
                return r.text, ""
            last = f"HTTP {r.status_code}"
        except Exception as e:  # noqa: BLE001
            last = short_err(e)
    return None, last


def fetch_sources(cfg: dict):
    sources = [s for s in (cfg.get("sources") or []) if s.get("enabled", True) and s.get("url")]
    if not sources:
        die("config.yaml 里没有任何可用的 sources")

    log(f"开始拉取 {len(sources)} 个源 …")
    texts = {}
    ok = 0

    def get_one(src):
        text, err = fetch_source_text(src["url"])
        return src, text, err

    with ThreadPoolExecutor(max_workers=min(8, len(sources))) as ex:
        for fut in as_completed([ex.submit(get_one, s) for s in sources]):
            src, text, err = fut.result()
            if text:
                texts[src["url"]] = text
                ok += 1
                log(f"  ✓ {src.get('name', src['url'])}  {len(text) // 1024}KB")
            else:
                log(f"  ✗ {src.get('name', src['url'])}  {err}")

    raw = []
    for src in sources:
        text = texts.get(src["url"])
        if not text:
            continue
        chs, fmt = parse_source(text, src.get("name", ""))
        log(f"  解析 {src.get('name', '')} → {len(chs)} 条（{fmt}）")
        raw.extend(chs)
    return raw, ok, len(sources)


def main() -> None:
    setup_stdout()
    ap = argparse.ArgumentParser(description="IPTV 直播源自动采集器")
    ap.add_argument("-c", "--config", default="config.yaml")
    ap.add_argument("--no-probe", action="store_true", help="跳过测速")
    ap.add_argument("--workers", type=int)
    ap.add_argument("--timeout", type=float)
    ap.add_argument("--min-kbps", type=float)
    ap.add_argument("--mode", choices=["strict", "prefer", "off"])
    ap.add_argument("--push", action="store_true", help="输出后 git commit & push")
    ap.add_argument("--version", action="version", version=f"collector {VERSION}")
    args = ap.parse_args()

    cfg_path = Path(args.config).resolve()
    if not cfg_path.exists():
        die(f"找不到配置文件 {cfg_path}")
    if yaml is None:
        die("缺少 PyYAML，请执行：pip install -r requirements.txt")

    with cfg_path.open("r", encoding="utf-8") as f:
        user_cfg = yaml.safe_load(f) or {}
    cfg = deep_merge(DEFAULT_CONFIG, user_cfg)

    pc = cfg["probe"]
    if args.workers:
        pc["workers"] = args.workers
    if args.timeout:
        pc["timeout"] = args.timeout
    if args.min_kbps:
        pc["min_kbps"] = args.min_kbps
    if args.mode:
        cfg["filter"]["resolution_mode"] = args.mode
    if args.no_probe:
        pc["enabled"] = False

    cwd = Path.cwd()
    log(f"IPTV 采集器 v{VERSION}  工作目录 {cwd}")

    # 1. 拉取
    raw, src_ok, src_total = fetch_sources(cfg)
    if not raw:
        die("所有源都拉取失败，检查网络或 config.yaml 的 sources")

    # 2. 清洗
    channels, dropped = normalize(raw, cfg)
    log(f"原始 {len(raw)} 条 → 清洗去重后 {len(channels)} 条")
    if dropped:
        detail = "，".join(f"{k} {v}" for k, v in sorted(dropped.items(), key=lambda x: -x[1]))
        log(f"  剔除：{detail}")
    if not channels:
        die("清洗后没有可用的频道，检查 filter 配置（是不是用了 strict 模式？）")

    # 3. 测速
    alive = channels
    if pc.get("enabled", True):
        cands = pick_candidates(channels, pc)
        log(f"准备测速 {len(cands)} 个候选源（并发 {pc['workers']}，超时 {pc['timeout']}s）")
        probe_all(cands, pc)
        alive = [c for c in cands if c.ok]
        log(f"存活 {len(alive)} 条")
        if not alive:
            die("没有任何源通过测速。可能原因：\n"
                "  1) 当前网络无法访问这些源（换个网络/挂代理试试）\n"
                "  2) 阈值太高，改小 config.yaml 的 probe.min_kbps\n"
                "  3) 先在本地跑，GitHub Actions 在国外，国内源大量被地域限制")
    else:
        log("已跳过测速（--no-probe）")

    # 4. 输出
    groups = build_groups(alive, cfg)
    out_cfg = cfg["output"]
    enc = out_cfg.get("encoding", "utf-8")

    txt_path = cwd / out_cfg["live_txt"]
    fmt = str(out_cfg.get("live_txt_format", "m3u")).lower()
    if fmt in ("m3u", "m3u8"):
        n_txt = write_m3u(txt_path, groups, enc)
    else:
        n_txt = write_txt(txt_path, groups, enc)

    m3u_path = cwd / out_cfg.get("m3u", "live.m3u")
    write_m3u(m3u_path, groups, enc)

    split_dir = out_cfg.get("split_dir") or ""
    n_split = write_split(cwd / split_dir, groups, enc) if split_dir else 0

    stats = {
        "source_total": src_total,
        "source_ok": src_ok,
        "raw": len(raw),
        "after_clean": len(channels),
        "probed": len(channels) if not pc.get("enabled", True) else len(cands),
        "alive": len(alive),
        "updated_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
    }
    write_report(cwd / "report.md", groups, stats, enc)
    (cwd / "stats.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2), encoding=enc
    )

    # 5. 汇总
    print()
    log("=" * 52)
    log(f"输出 {txt_path.name}：{n_txt} 条线路")
    log(f"输出 {m3u_path.name}")
    if n_split:
        log(f"输出分类文件 {n_split} 个 → {split_dir}/")
    log(f"输出 report.md / stats.json")
    print()
    for cat, chans in groups:
        srcs = sum(len(s) for _, s in chans)
        log(f"  {cat:<8} {len(chans):>3} 个频道  {srcs:>4} 条线路")
    log("=" * 52)

    if args.push:
        git_push(cwd)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已中断")
        sys.exit(130)
