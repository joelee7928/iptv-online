#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
common.py — iptv-hunter 共享工具库

被 scripts/ 下各模块共同引用：配置加载、日志、HTTP 会话、JSON 读写、
M3U 解析、频道名/URL 归一化。

设计原则：
  - 任何单点失败以「记录日志 + 返回安全值」处理，不抛出中断整体流程；
  - 工具函数均为纯函数，便于各模块独立测试。
"""
from __future__ import annotations

import configparser
import hashlib
import ipaddress
import json
import logging
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

try:
    import requests
except ImportError:  # 允许无 requests 环境导入（仅丢失网络能力，离线单测不受影响）
    requests = None

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_FILE = BASE_DIR / "config.ini"
SOURCES_DIR = BASE_DIR / "sources"
SEEDS_FILE = SOURCES_DIR / "seeds.json"
REGISTRY_FILE = SOURCES_DIR / "registry.json"
GRAVEYARD_FILE = SOURCES_DIR / "graveyard.json"
LOCAL_M3U_DIR = SOURCES_DIR / "local"
OUTPUT_DIR = BASE_DIR / "output"
TMP_DIR = OUTPUT_DIR / "tmp"
LOG_DIR = OUTPUT_DIR / "log"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

print_warning = lambda *a: print("[common][WARN]", *a, file=sys.stderr)


# ----------------------------------------------------------------------------
# 配置
# ----------------------------------------------------------------------------
class Config:
    """config.ini 读取器：带类型转换，缺项时回退默认值。"""

    def __init__(self, path: Path = CONFIG_FILE):
        self.path = Path(path)
        self._cp = configparser.ConfigParser()
        self.loaded = bool(self._cp.read(self.path, encoding="utf-8"))
        if not self.loaded:
            print_warning(f"未找到配置文件 {self.path}，全部使用默认值")

    def _raw(self, section: str, key: str):
        try:
            return self._cp.get(section, key)
        except (configparser.NoSectionError, configparser.NoOptionError):
            return None

    def get(self, section, key, fallback=None):
        v = self._raw(section, key)
        return fallback if v is None else v

    def getint(self, section, key, fallback=0):
        try:
            return int(self._raw(section, key) or fallback)
        except (TypeError, ValueError):
            return fallback

    def getfloat(self, section, key, fallback=0.0):
        try:
            return float(self._raw(section, key) or fallback)
        except (TypeError, ValueError):
            return fallback

    def getboolean(self, section, key, fallback=False):
        v = (self._raw(section, key) or "").strip().lower()
        if v in ("1", "true", "yes", "on"):
            return True
        if v in ("0", "false", "no", "off"):
            return False
        return fallback

    @property
    def user_agent(self) -> str:
        return self.get("general", "user_agent", DEFAULT_USER_AGENT)

    @property
    def groups(self):
        g = self.get("output", "groups", "央视,卫视,地方台,港澳台,体育,纪录,少儿,国际,其他")
        return [x.strip() for x in g.split(",") if x.strip()]

    def group_keywords(self, group):
        raw = self.get("group_keywords", group, "") or ""
        return [x.strip() for x in raw.split(",") if x.strip()]

    def group_file(self, group):
        return (self.get("group_files", group, "") or "").strip() or f"{group_slug(group)}.m3u"

    @property
    def max_channels_per_group(self):
        # 0 = 不限制每组频道数
        return self.getint("output", "max_channels_per_group", 0)

    @property
    def fixed_sources(self):
        raw = self.get("fetch", "fixed_sources", "") or ""
        return [x.strip() for x in raw.split(",") if x.strip()]


# 分组英文 slug（文件名/缓存键/产物名，避免中文路径）
GROUP_SLUGS = {
    "央视": "cctv", "卫视": "satellite", "地方台": "local", "港澳台": "hmt",
    "体育": "sports", "纪录": "documentary", "少儿": "kids",
    "国际": "international", "其他": "other",
}


# 自动新分组 slug 词表（省市/常见内容分组 -> 英文文件名，避免中文路径）
_EXTRA_GROUP_SLUGS = {
    "北京": "beijing", "天津": "tianjin", "河北": "hebei", "山西": "shanxi",
    "内蒙古": "neimenggu", "辽宁": "liaoning", "吉林": "jilin",
    "黑龙江": "heilongjiang", "上海": "shanghai", "江苏": "jiangsu",
    "浙江": "zhejiang", "安徽": "anhui", "福建": "fujian", "江西": "jiangxi",
    "山东": "shandong", "河南": "henan", "湖北": "hubei", "湖南": "hunan",
    "广东": "guangdong", "广西": "guangxi", "海南": "hainan",
    "重庆": "chongqing", "四川": "sichuan", "贵州": "guizhou",
    "云南": "yunnan", "西藏": "xizang", "陕西": "shaanxi", "甘肃": "gansu",
    "青海": "qinghai", "宁夏": "ningxia", "新疆": "xinjiang",
    "深圳": "shenzhen", "广州": "guangzhou", "成都": "chengdu",
    "杭州": "hangzhou", "南京": "nanjing", "武汉": "wuhan", "西安": "xian",
    "长沙": "changsha", "电视剧": "tv-drama", "电影": "movie",
    "电影点播": "movie", "英语": "english", "音乐": "music",
    "新闻": "news", "财经": "finance", "军事": "military",
    "戏曲": "opera", "综艺": "variety", "动漫": "anime",
    "游戏": "game", "旅游": "travel", "美食": "food",
    "健康": "health", "教育": "education", "汽车": "auto",
    "时尚": "fashion", "购物": "shopping", "农业": "agriculture",
}


def group_slug(group):
    """分组 slug：已知分组用固定 slug，自动新分组查词表（去「台/频道」后缀），
    英文名直接 slug 化，未知中文名用稳定 hash，避免中文文件名。"""
    group = (group or "").strip()
    if group in GROUP_SLUGS:
        return GROUP_SLUGS[group]
    base = re.sub(r"(频道|台)$", "", group)
    if base in _EXTRA_GROUP_SLUGS:
        return _EXTRA_GROUP_SLUGS[base]
    if group in _EXTRA_GROUP_SLUGS:
        return _EXTRA_GROUP_SLUGS[group]
    ascii_slug = re.sub(r"[^a-z0-9]+", "-", group.lower()).strip("-")
    if ascii_slug and not re.search(r"[\u4e00-\u9fff]", group):
        return ascii_slug
    return "group-" + hashlib.sha1(group.encode("utf-8")).hexdigest()[:8]


def group_files_map(cfg, groups):
    """分组 -> 输出文件名；slug 冲突时按顺序加 -2/-3 后缀，保证稳定不覆盖。"""
    out, used = {}, {}
    for group in groups:
        name = cfg.group_file(group)
        stem = name[:-4] if name.lower().endswith(".m3u") else name
        candidate, n = f"{stem}.m3u", 2
        while candidate in used and used[candidate] != group:
            candidate = f"{stem}-{n}.m3u"
            n += 1
        used[candidate] = group
        out[group] = candidate
    return out


def ordered_groups(cfg, present=None):
    """分组输出顺序：配置分组顺序，自动新分组插入地方台之后、其余分组之前。"""
    base = list(cfg.groups)
    extra = sorted(g for g in (present or []) if g and g not in base)
    if not extra:
        return base
    idx = base.index("地方台") + 1 if "地方台" in base else len(base)
    return base[:idx] + extra + base[idx:]


# 非频道分组的标签（更新时间/源质量标记等），不自动建组；
# gslb/三网为线路标记类分组名，频道按频道名分类，不单独建组
_IGNORED_SOURCE_GROUPS = ("更新时间", "专享源", "优质个源", "优质源", "定制台", "未知", "默认", "全部",
                          "gslb", "三网")


def normalize_source_group(raw):
    """固定源 group-title 归一：同义分组归入现有组，其余返回清理后的新分组名。

    例：央视台->央视、卫视台/专享卫视->卫视、湖南频道->湖南台；
    更新时间/专享源/4K 等非分组标签返回 None。
    """
    s = to_simplified(str(raw or "")).strip()
    s = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", s)
    if not s or len(s) > 20:
        return None
    low = s.lower()
    if any(k in low for k in _IGNORED_SOURCE_GROUPS) or re.match(r"(?i)4k", s):
        return None
    for keys, group in (
        (("央视", "中央"), "央视"),
        (("港澳台", "台湾台", "香港台", "澳门台"), "港澳台"),
        (("卫视",), "卫视"),
        (("体育", "咪咕", "sports"), "体育"),
        (("儿童", "少儿", "卡通"), "少儿"),
        (("纪录", "纪实"), "纪录"),
        (("国际",), "国际"),
        (("地方台", "地方频道"), "地方台"),
    ):
        if any(k in low for k in keys):
            return group
    if s in ("其他", "其他台", "其它", "其它台"):
        return "其他"
    if s.endswith("频道"):
        s = s[:-2] + "台"
    return s


def group_from_slug(cfg, slug):
    for g in cfg.groups:
        if group_slug(g) == slug:
            return g
    return None


def tmp_path(name, group=None):
    """中间产物路径；按组运行时加 -<slug> 后缀避免并行/本地互相覆盖。"""
    if not group:
        return TMP_DIR / name
    stem, dot, ext = name.partition(".")
    stem = stem.replace("_streams", "")  # validated_streams -> validated-<slug>
    return TMP_DIR / f"{stem}-{group_slug(group)}{dot}{ext}"


def limit_group_channels(entries, max_channels):
    """每组频道数截取：按频道最佳响应时间、源数量排序保留前 max_channels 个频道，
    返回条目仍按频道自然序聚合相邻（同频道多源保留）。"""
    if not max_channels or max_channels <= 0:
        return list(entries or [])
    by_channel = {}
    for e in entries or []:
        by_channel.setdefault(e.get("canonical") or e.get("display") or "", []).append(e)
    if len(by_channel) <= max_channels:
        return list(entries or [])
    ranked = sorted(
        by_channel.items(),
        key=lambda kv: (min(x.get("response_ms") or 9999.0 for x in kv[1]),
                        -len(kv[1]), natural_key(kv[0])))
    keep = {canon for canon, _ in ranked[:max_channels]}
    return [e for e in entries if (e.get("canonical") or e.get("display") or "") in keep]


class PlaylistCache:
    """播放列表下载缓存：ETag/Last-Modified 条件请求 + 内容 hash。

    索引 index.json: url -> {etag,last_modified,sha256,file}
    正文按 url 的 sha256 命名存文件。304 或内容未变时复用缓存正文，
    不重新下载/解析新内容。线程安全：workers 只读索引快照、写各自正文文件，
    索引由主线程统一落盘。
    """

    def __init__(self, cfg):
        raw = cfg.get("fetch", "cache_dir", ".cache/playlists") or ".cache/playlists"
        self.dir = Path(raw)
        if not self.dir.is_absolute():
            self.dir = BASE_DIR / self.dir
        self.index_path = self.dir / "index.json"
        idx = read_json(self.index_path, {})
        self.index = idx if isinstance(idx, dict) else {}
        self.updates = {}

    def _body_path(self, url):
        return self.dir / (hashlib.sha256(url.encode("utf-8")).hexdigest() + ".body")

    def conditional_headers(self, url):
        ent = self.index.get(url) or {}
        headers = {}
        if ent.get("etag"):
            headers["If-None-Match"] = ent["etag"]
        if ent.get("last_modified"):
            headers["If-Modified-Since"] = ent["last_modified"]
        return headers if headers and self._body_path(url).exists() else {}

    def cached_body(self, url):
        path = self._body_path(url)
        try:
            return path.read_bytes() if path.exists() else None
        except OSError:
            return None

    def store(self, url, body, etag="", last_modified=""):
        """存正文并记录索引更新；返回内容是否与缓存相同（hash 未变）。"""
        sha = hashlib.sha256(body or b"").hexdigest()
        old = self.index.get(url) or {}
        unchanged = bool(old.get("sha256") == sha and self._body_path(url).exists())
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            if not unchanged:
                tmp = self._body_path(url).with_suffix(".tmp")
                tmp.write_bytes(body or b"")
                tmp.replace(self._body_path(url))
        except OSError as e:
            print_warning(f"写下载缓存失败 {url}: {e}")
        self.updates[url] = {
            "etag": etag or old.get("etag", ""),
            "last_modified": last_modified or old.get("last_modified", ""),
            "sha256": sha,
        }
        return unchanged

    def save(self):
        if not self.updates:
            return
        self.index.update(self.updates)
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            write_json(self.index_path, self.index)
        except OSError as e:
            print_warning(f"写下载缓存索引失败: {e}")


def load_config() -> Config:
    return Config()


def tzinfo(cfg: Config):
    """按配置返回时区对象；失败回退 UTC+8（Asia/Shanghai 等效）。"""
    name = cfg.get("general", "timezone", "Asia/Shanghai") or "Asia/Shanghai"
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:
        return timezone(timedelta(hours=8), "Asia/Shanghai")


# ----------------------------------------------------------------------------
# 时间 / 日志
# ----------------------------------------------------------------------------
def now_dt(cfg: Config) -> datetime:
    return datetime.now(tzinfo(cfg))


def now_iso(cfg: Config) -> str:
    return now_dt(cfg).isoformat(timespec="seconds")


def today_str(cfg: Config) -> str:
    return now_dt(cfg).strftime("%Y%m%d")


def setup_logger(name: str, logfile=None, level=logging.INFO) -> logging.Logger:
    logger = logging.getLogger(name)
    logger.setLevel(level)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    if logfile:
        try:
            logfile = Path(logfile)
            logfile.parent.mkdir(parents=True, exist_ok=True)
            fh = logging.FileHandler(logfile, encoding="utf-8")
            fh.setFormatter(fmt)
            logger.addHandler(fh)
        except OSError as e:
            logger.warning("无法写入日志文件 %s: %s", logfile, e)
    return logger


def append_update_log(cfg: Config, message: str) -> None:
    """向 output/log/update_YYYYMMDD.log 追加一行（各阶段共用流水账）。"""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        path = LOG_DIR / f"update_{today_str(cfg)}.log"
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{now_iso(cfg)} {message}\n")
    except OSError as e:
        print_warning(f"写入流水账失败: {e}")


# ----------------------------------------------------------------------------
# JSON 读写（原子写入，防止进程中断产生半文件）
# ----------------------------------------------------------------------------
def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (OSError, json.JSONDecodeError) as e:
        print_warning(f"读取 JSON 失败 {path}: {e}")
        return default


def write_json(path, data) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


# ----------------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------------
def _make_retry(total: int):
    try:
        from urllib3.util.retry import Retry

        kwargs = dict(total=total, backoff_factor=1.0,
                      status_forcelist=(429, 500, 502, 503, 504))
        try:
            return Retry(allowed_methods=frozenset(["GET", "HEAD"]), **kwargs)
        except TypeError:  # urllib3 < 1.26
            return Retry(method_whitelist=frozenset(["GET", "HEAD"]), **kwargs)
    except Exception:
        return None


def build_session(cfg: Config):
    """构造带浏览器 UA 与重试策略的 requests.Session。"""
    if requests is None:
        raise RuntimeError("requests 未安装，请先 pip install -r requirements.txt")
    s = requests.Session()
    s.headers.update({
        "User-Agent": cfg.user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    })
    try:
        from requests.adapters import HTTPAdapter

        retry = _make_retry(cfg.getint("general", "http_retries", 0))
        adapter = HTTPAdapter(max_retries=retry) if retry is not None else HTTPAdapter()
        s.mount("https://", adapter)
        s.mount("http://", adapter)
    except Exception as e:  # pragma: no cover - 防御
        print_warning(f"构造 HTTPAdapter 失败，退化为无重试会话: {e}")
    return s


def http_get(cfg: Config, session, url: str, timeout=None, headers=None):
    """带超时的 GET（默认不重试，失败一次返回 None）。"""
    if session is None:
        return None
    if timeout is None:
        timeout = cfg.getfloat("discovery", "http_timeout", 15)
    retries = cfg.getint("general", "http_retries", 0)
    last_err = None
    for attempt in range(retries + 1):
        try:
            return session.get(url, timeout=timeout, headers=headers or {}, allow_redirects=True)
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(min(2 ** attempt, 8))
    print_warning(f"GET 失败（重试 {retries} 次）: {url} -> {last_err}")
    return None


# ----------------------------------------------------------------------------
# M3U 解析
# ----------------------------------------------------------------------------
_ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)="([^"]*)"')


def parse_m3u(text: str):
    """解析 M3U 文本 -> [{name, url, attributes, group}]；跳过注释与未知指令。"""
    items = []
    cur = None
    txt_group = ""  # DIYP/TVBox txt 格式的当前分组（分组名,#genre#）
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.endswith(",#genre#"):
            txt_group = line[: -len(",#genre#")].strip()
            continue
        if line.startswith("#EXTINF"):
            attrs = dict(_ATTR_RE.findall(line))
            name = line.rsplit(",", 1)[-1].strip() if "," in line else ""
            cur = {
                "name": name,
                "url": "",
                "attributes": attrs,
                "group": attrs.get("group-title", ""),
            }
        elif line.startswith("#"):
            continue
        elif cur is not None:
            cur["url"] = line
            items.append(cur)
            cur = None
        else:
            # DIYP/TVBox txt 格式：频道名,流地址（地址本身可能含逗号，只切第一个逗号）
            name, sep, url = line.partition(",")
            url = url.strip()
            if sep and url.startswith(("http://", "https://", "rtmp://", "rtsp://", "udp://", "rtp://")):
                items.append({"name": name.strip(), "url": url, "attributes": {},
                              "group": txt_group})
            # 无 #EXTINF 的裸 URL（txt 列表或省略头部文件）
            elif line.startswith(("http://", "https://", "rtmp://", "rtsp://", "udp://", "rtp://")):
                items.append({"name": "", "url": line, "attributes": {}, "group": txt_group})
    return items


def decode_bytes(b: bytes) -> str:
    """按 m3u 常见编码依次尝试解码。"""
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            continue
    return b.decode("utf-8", "replace")


# ----------------------------------------------------------------------------
# 频道名 / URL 归一化
# ----------------------------------------------------------------------------
# 常见频道名繁→简映射（覆盖省级卫视/港澳台常见用字）
TRAD2SIMP = {
    "頻": "频", "視": "视", "體": "体", "鳳": "凤", "臺": "台", "灣": "湾",
    "亞": "亚", "國": "国", "際": "际", "電": "电", "聞": "闻", "財": "财",
    "經": "经", "華": "华", "紀": "纪", "錄": "录", "兒": "儿", "動": "动",
    "畫": "画", "綜": "综", "藝": "艺", "樂": "乐", "戲": "戏", "劇": "剧",
    "衛": "卫", "澳": "澳", "門": "门", "粵": "粤", "語": "语", "線": "线",
    "無": "无", "雙": "双", "單": "单", "鳳凰": "凤凰", "鳳凰衛視": "凤凰卫视",
}

# 归一化时视为画质/噪声、直接丢弃的独立词元
_DROP_TOKENS = {"hd", "sd", "fhd", "uhd", "高清", "超清", "蓝光", "标清", "频道"}

# CCTV 各频道号 -> 官方呼号（用于生成规范 tvg-name / 展示名）
CCTV_NAMES = {
    1: "综合", 2: "财经", 3: "综艺", 4: "中文国际", 5: "体育", 6: "电影",
    7: "国防军事", 8: "电视剧", 9: "纪录", 10: "科教", 11: "戏曲",
    12: "社会与法", 13: "新闻", 14: "少儿", 15: "音乐", 16: "奥林匹克",
    17: "农业农村",
}

_SPLIT_RE = re.compile(r"[^0-9a-z\u4e00-\u9fffplus]+")


def to_simplified(s: str) -> str:
    return "".join(TRAD2SIMP.get(ch, ch) for ch in s)


def norm_name(name: str) -> str:
    """频道名归一化：NFKC 全半角 -> 小写 -> 繁简 -> '+' 转 plus -> 去噪声词元 -> 去符号。

    保留 plus 词元使 CCTV-5 与 CCTV-5+ 不会被误判为同一频道。
    """
    if not name:
        return ""
    s = unicodedata.normalize("NFKC", name)
    s = s.lower()
    s = to_simplified(s)
    s = s.replace("+", "plus")
    tokens = []
    for t in _SPLIT_RE.split(s):
        if not t:
            continue
        # 剥离紧贴词尾的画质后缀（如 湖南卫视HD -> 湖南卫视）
        t = re.sub(r"(hd|sd|fhd|uhd)$", "", t)
        if t and t not in _DROP_TOKENS:
            tokens.append(t)
    return "".join(tokens)


def _gen_aliases():
    """由 CCTV 频道表生成常见别名 -> 规范名映射（精确到频道级别）。"""
    aliases = {}
    for num, cname in CCTV_NAMES.items():
        canon = f"CCTV-{num} {cname}".strip()
        variants = [
            f"cctv{num}", f"cctv-{num}", f"cctv {num}",
            f"cctv{num}{cname}", f"cctv-{num}{cname}",
            f"cctv{num}频道", f"cctv-{num}频道",
            f"cctv{num}{cname}频道", f"cctv-{num}{cname}频道",
            f"中央{num}", f"中央电视台{num}", f"中央电视台{num}频道",
            f"央视{num}", f"央视{num}频道",
        ]
        if cname == "综合":
            variants += [f"cctv{num}综合频道", f"cctv-{num}综合频道", "央视综合", "cctv1", "cctvone"]
        for v in variants:
            key = norm_name(v)
            if key:
                aliases.setdefault(key, canon)
    # CCTV-5+ 及其变体（含体育赛事写法）
    for v in ("cctv5plus", "cctv-5plus", "cctv5+", "cctv-5+",
              "cctv5赛事", "cctv5体育赛事", "cctv-5赛事", "cctv-5体育赛事",
              "央视体育赛事", "cctv5plus赛事"):
        aliases[norm_name(v)] = "CCTV-5+"
    # 4K / 8K 超高清频道
    aliases[norm_name("cctv4k")] = "CCTV-4K"
    aliases[norm_name("cctv4k超高清")] = "CCTV-4K"
    aliases[norm_name("cctv8k")] = "CCTV-8K"
    return aliases


ALIASES = _gen_aliases()


def canonical_channel(name: str) -> str:
    """频道名 -> 规范频道键。未命中别名时回退归一化结果。"""
    n = norm_name(name)
    if not n:
        return ""
    if n in ALIASES:
        return ALIASES[n]
    # CCTV-N(+)（可选"体育赛事/赛事"尾巴）
    m = re.match(r"^cctv(\d{1,2})(plus)?(?:体育赛事|赛事|体育)?$", n)
    if m:
        num = int(m.group(1))
        tail = m.group(0).replace("cctv", "").replace(str(num), "", 1)
        if m.group(2) or (num == 5 and (tail.startswith("体育赛事") or tail.startswith("赛事"))):
            return f"CCTV-{num}+"
        cname = CCTV_NAMES.get(num, "")
        return f"CCTV-{num} {cname}".strip()
    m = re.match(r"^(.{1,4}?)卫视$", n)
    if m:
        return f"{m.group(1)}卫视"
    return n


# 港澳台频道名特征（凤凰/无线/澳广视/台湾各台等；须在泛"卫视"规则之前判定，
# 否则凤凰卫视、莲花卫视等会被误归卫视）
_HKMO_TW_PAT = re.compile(
    r"凤凰|澳亚|tvb|翡翠|明珠|viutv|viu|now新闻|now财经|now体育|香港|港台|rthk|"
    r"澳门|澳广视|澳视|莲花|tdm|台湾|台视|中视|华视|民视|东森|三立|中天|"
    r"年代新闻|年代综合|非凡|壹电视|nexttv|公视|客家电视|原住民族|大爱电视|"
    r"寰宇|纬来|八大|tvbs|镜电视|中华电视|民间全民|卫视中文|卫视电影|"
    r"有线新闻|开电视|奇妙电视|无线电视|phoenix|formosa|ettv|cti|daai",
    re.IGNORECASE,
)

# 地方台：省级/市级地名 + 地方频道类型后缀，或地方台品牌/通用地方命名。
# 央视、港澳台、卫视已在之前判定，此处不会误伤（湖南卫视归卫视、湖南经视归地方台）。
_LOCAL_PLACES = (
    "北京|天津|上海|重庆|河北|山西|辽宁|吉林|黑龙江|江苏|浙江|安徽|福建|江西|"
    "山东|河南|湖北|湖南|广东|海南|四川|贵州|云南|陕西|甘肃|青海|内蒙古|广西|"
    "西藏|宁夏|新疆|深圳|广州|成都|杭州|南京|武汉|西安|长沙|郑州|青岛|大连|"
    "宁波|厦门|苏州|无锡|佛山|东莞|合肥|福州|济南|沈阳|哈尔滨|长春|石家庄|"
    "太原|昆明|贵阳|南宁|兰州|海口|呼和浩特|乌鲁木齐|银川|西宁|拉萨|南昌|"
    "珠海|中山|惠州|汕头|湛江|江门|茂名|肇庆|梅州|汕尾|河源|阳江|清远|潮州|"
    "揭阳|云浮|韶关|洛阳|开封|新乡|焦作|许昌|南阳|商丘|信阳|周口|驻马店|"
    "唐山|秦皇岛|邯郸|邢台|保定|张家口|承德|沧州|廊坊|衡水|大同|阳泉|长治|"
    "晋城|朔州|晋中|运城|忻州|临汾|吕梁|包头|鄂尔多斯|呼伦贝尔|赤峰|通辽|"
    "鞍山|抚顺|本溪|丹东|锦州|营口|阜新|辽阳|盘锦|铁岭|朝阳|葫芦岛|四平|"
    "辽源|通化|白山|松原|白城|延边|齐齐哈尔|鸡西|鹤岗|双鸭山|大庆|伊春|"
    "佳木斯|七台河|牡丹江|黑河|绥化|徐州|常州|南通|连云港|淮安|盐城|扬州|"
    "镇江|泰州|宿迁|温州|嘉兴|湖州|绍兴|金华|衢州|舟山|台州|丽水|芜湖|"
    "蚌埠|淮南|马鞍山|淮北|铜陵|安庆|黄山|滁州|阜阳|宿州|六安|亳州|池州|"
    "宣城|莆田|三明|泉州|漳州|南平|龙岩|宁德|景德镇|萍乡|九江|新余|鹰潭|"
    "赣州|吉安|宜春|抚州|上饶|淄博|枣庄|东营|烟台|潍坊|济宁|泰安|威海|"
    "日照|临沂|德州|聊城|滨州|菏泽|黄石|十堰|宜昌|襄阳|鄂州|荆门|孝感|"
    "荆州|黄冈|咸宁|随州|恩施|株洲|湘潭|衡阳|邵阳|岳阳|常德|张家界|益阳|"
    "郴州|永州|怀化|娄底|湘西|三亚|三沙|儋州|绵阳|自贡|攀枝花|泸州|德阳|"
    "广元|遂宁|内江|乐山|南充|眉山|宜宾|广安|达州|雅安|巴中|资阳|阿坝|"
    "甘孜|凉山|遵义|六盘水|安顺|毕节|铜仁|黔西南|黔东南|黔南|曲靖|玉溪|"
    "保山|昭通|丽江|普洱|临沧|楚雄|红河|文山|西双版纳|大理|德宏|怒江|迪庆|"
    "宝鸡|咸阳|渭南|延安|汉中|榆林|安康|商洛|铜川|天水|武威|张掖|平凉|"
    "酒泉|庆阳|定西|陇南|临夏|甘南|嘉峪关|金昌|白银|海东|海北|黄南|海南州|"
    "果洛|玉树|海西|柳州|桂林|梧州|北海|防城港|钦州|贵港|玉林|百色|贺州|"
    "河池|来宾|崇左|昌都|山南|日喀则|那曲|阿里|林芝|石嘴山|吴忠|固原|"
    "中卫|克拉玛依|吐鲁番|哈密|昌吉|博尔塔拉|巴音郭楞|阿克苏|克孜勒苏|"
    "喀什|和田|伊犁|塔城|阿勒泰"
)
_LOCAL_SUFFIX = (
    "新闻综合|综合|新闻|都市|公共|影视|电视剧|生活|经济|经视|科教|教育|"
    "少儿|体育|文艺|娱乐|民生|法治|农业|旅游|购物|图文|城市|资讯|娱乐|"
    "文化|观察|乡村|农民|农科|导视|移动|睛彩|台|频道"
)
_LOCAL_PAT = re.compile(
    rf"(?:{_LOCAL_PLACES})(?:{_LOCAL_SUFFIX})|"
    r"地方台|地方频道|齐鲁|燕赵|珠江频道|岭南|金鹰卡通|哈哈炫动|卡酷少儿|"
    r"优漫卡通|炫动卡通|新闻综合频道|都市频道|公共频道|影视频道|民生频道|"
    r"生活频道|经济生活频道|综合频道|经视频道|城市频道"
)


def classify_group(canonical: str, attrs=None) -> str:
    """按频道名/源分组属性归入 央视/卫视/地方台/港澳台/体育/纪录/少儿/国际/其他。

    判定顺序：频道名强特征（央视→港澳台→卫视→地方台）优先于源 group-title，
    避免源分组把凤凰卫视归卫视、把地方台归国际；源分组无强特征时再看源分组，
    最后体育/纪录/少儿/国际。
    """
    attrs = attrs or {}
    src_group = to_simplified(attrs.get("group-title", "") or "")
    # 线路标记类分组名（如含 gslb/三网）不参与分类，频道按频道名归类
    if any(k in src_group.lower() for k in ("gslb", "三网")):
        src_group = ""
    name = to_simplified((canonical or "").lower())
    if re.search(r"cctv|央视|中央电视|中央\d|cgtn|中国教育电视|教育电视台", name):
        return "央视"
    if _HKMO_TW_PAT.search(name):
        return "港澳台"
    if "卫视" in name:
        return "卫视"
    if _LOCAL_PAT.search(name) or re.search(r".{2,}电视台$", name):
        return "地方台"
    # 源分组（group-title / txt #genre# 分组名）
    for keys, group in (
        (("央视", "中央"), "央视"),
        (("港澳台", "港澳", "香港", "澳门", "台湾"), "港澳台"),
        (("地方台", "地方频道", "地方", "省级频道", "市级频道"), "地方台"),
        (("卫视",), "卫视"),
        (("体育",), "体育"),
        (("纪录", "纪实"), "纪录"),
        (("少儿", "卡通", "动画"), "少儿"),
        (("国际",), "国际"),
    ):
        if any(k in src_group for k in keys):
            return group
    if re.search(r"体育|足球|篮球|赛事|高尔夫|网球|赛车|排球|搏击|sport|espn", name):
        return "体育"
    if re.search(r"纪录|探索|发现|discovery|national ?geographic|nat ?geo|历史|人文|自然", name):
        return "纪录"
    if re.search(r"少儿|卡通|动画|动漫|宝宝贝贝|children|kids|cartoon", name):
        return "少儿"
    if re.search(r"cnn|bbc|nhk|world|asia|国际|环球|世界|euronews|france ?24|"
                 r"al ?jazeera|dw|rt|bloomberg|cnbc|fox ?news|sky ?news", name):
        return "国际"
    return "其他"


# 示例/内网字面域名后缀（只按字面判断，不做 DNS 解析，避免拖慢/误杀）
_NON_PUBLIC_DOMAIN_SUFFIXES = (
    ".example", ".localhost", ".local", ".lan", ".home", ".internal",
    ".intranet", ".corp",
)
_NON_PUBLIC_DOMAINS = {
    "example.com", "example.org", "example.net", "example.edu",
    "localhost", "localdomain",
}


def _parse_ip_literal(host: str):
    """解析 IP 字面量（含整数/十六进制/八进制等绕过写法），非 IP 返回 None。"""
    h = host.strip().strip("[]").split("%", 1)[0]
    try:
        return ipaddress.ip_address(h)
    except ValueError:
        pass
    # 单整数形式：2130706433 / 0x7f000001
    try:
        if re.fullmatch(r"0[xX][0-9a-fA-F]+", h):
            return ipaddress.IPv4Address(int(h, 16))
        if re.fullmatch(r"\d+", h) and int(h) > 255:
            return ipaddress.IPv4Address(int(h))
    except (ValueError, ipaddress.AddressValueError):
        return None
    # 点分各段八进制/十六进制：0177.0.0.1 / 0x7f.0.0.1
    parts = h.split(".")
    if len(parts) == 4 and all(re.fullmatch(r"0[xX][0-9a-fA-F]+|\d+", p) for p in parts):
        try:
            nums = [int(p, 16) if p.lower().startswith("0x")
                    else int(p, 8) if len(p) > 1 and p.startswith("0")
                    else int(p) for p in parts]
            if all(0 <= n <= 255 for n in nums):
                return ipaddress.IPv4Address(".".join(str(n) for n in nums))
        except ValueError:
            return None
    return None


def is_multicast_url(url: str) -> bool:
    """组播地址判定：rtp/udp 协议，或 IP 字面量为组播地址（224.0.0.0/4 等）。
    组播源一律丢弃不保留。"""
    u = (url or "").strip()
    try:
        parsed = urlparse(u)
    except ValueError:
        return False
    if parsed.scheme.lower() in ("rtp", "udp"):
        return True
    host = parsed.hostname
    if not host:
        return False
    ip = _parse_ip_literal(unquote(host).strip().rstrip(".").lower())
    if ip is not None:
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            ip = mapped
        return bool(ip.is_multicast)
    return False


def is_public_url(url: str) -> bool:
    """URL 是否为公网地址。非公网（示例域名/localhost/内网域名后缀、
    私有/回环/链路本地/保留/未指定 IP 字面量）与组播地址返回 False
    直接丢弃；域名只按字面判断不做 DNS 解析。"""
    if is_multicast_url(url):
        return False
    u = (url or "").strip()
    if not u:
        return False
    try:
        host = urlparse(u).hostname
    except ValueError:
        return False
    if not host:
        return False
    host = unquote(host).strip().rstrip(".").lower()
    if host in _NON_PUBLIC_DOMAINS or host.endswith(_NON_PUBLIC_DOMAIN_SUFFIXES):
        return False
    if host.startswith("example.") or ".example." in host:
        return False
    ip = _parse_ip_literal(host)
    if ip is not None:
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            ip = mapped
        return bool(ip.is_global) and not (
            ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_reserved or ip.is_unspecified)
    return True


def natural_key(s: str):
    """自然排序键：数字段按数值比较（CCTV-2 排在 CCTV-10 前）。"""
    parts = re.split(r"(\d+)", (s or "").lower())
    return tuple((0, int(p)) if p.isdigit() else (1, p) for p in parts if p != "")


def aggregate_entries(entries, keep_per_channel: int = 0, seen_url_keys=None):
    """输出聚合去重：同 URL 只留一条，同频道多源相邻排列。

    - 按归一化 URL（url_key）去重，重复时保留响应最快的一条；
      seen_url_keys 可跨分组共享，保证全文件同一 URL 只出现一次；
    - 按规范频道名（canonical，HD/繁简/CCTV 别名已在去重层归一）聚合，
      频道间自然排序，频道内按响应时间升序；
    - keep_per_channel > 0 时每频道最多保留该条数（多源容灾上限）。
    """
    seen = seen_url_keys if seen_url_keys is not None else set()
    by_channel = {}
    for e in sorted(entries or [], key=lambda x: x.get("response_ms") or 9999.0):
        url = (e.get("url") or "").strip()
        if not url or not is_public_url(url):
            continue
        key = url_key(url)
        if key in seen:
            continue
        seen.add(key)
        by_channel.setdefault(e.get("canonical") or e.get("display") or "", []).append(e)
    out = []
    for canon in sorted(by_channel, key=natural_key):
        lst = sorted(by_channel[canon], key=lambda x: x.get("response_ms") or 9999.0)
        if keep_per_channel > 0:
            lst = lst[:keep_per_channel]
        out.extend(lst)
    return out


def tvg_id_for(canonical: str) -> str:
    """由规范频道名生成 tvg-id：取小写字母数字，如 CCTV-1 综合 -> cctv1。"""
    if not canonical:
        return ""
    cid = re.sub(r"[^a-z0-9]", "", canonical.lower())
    return cid or re.sub(r"[^a-z0-9]", "", norm_name(canonical).lower())


# ----------------------------------------------------------------------------
# URL 归一化
# ----------------------------------------------------------------------------
# 去重时视为时间戳/签名类、可安全剥离的 query 参数
_URL_DROP_PARAMS = re.compile(
    r"^(t|ts|time|timestamp|expires|expiry|expired|expiresat|token|sign|sig|"
    r"signature|auth|authtoken|checktoken|keytime|_)$",
    re.IGNORECASE,
)


def url_key(url: str) -> str:
    """URL 归一化去重键：去协议、统一小写、剥默认端口、去时间戳类参数、去末尾斜杠。"""
    u = (url or "").strip()
    u = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", u)
    u = u.split("#", 1)[0].lower()
    host, slash, rest = u.partition("/")
    host = re.sub(r":(80|443)$", "", host)
    path = ("/" if slash else "") + rest
    if "?" in path:
        path, _, query = path.partition("?")
        params = [kv for kv in query.split("&") if kv and not _URL_DROP_PARAMS.match(kv.split("=", 1)[0])]
        if params:
            path = path + "?" + "&".join(sorted(params))
    path = re.sub(r"/+$", "", path)
    return host + (path or "/")
