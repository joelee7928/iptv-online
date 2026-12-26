#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
discover_sources.py — 模块 A：发现层（本项目的灵魂）

四条发现渠道，全部在运行时通过网络请求动态获得源地址：
  渠道 1 GitHub Search API（主渠道，仓库级准入门槛三项齐备才准入）
  渠道 2 递归发现（解析已准入仓库 README 的互链与 m3u 直链，深度 <= 2）
  渠道 3 Awesome 元列表挖掘（sources/seeds.json 中的 meta 仓库，深挖一层）
  渠道 4 搜索引擎兜底（DuckDuckGo HTML，任何失败静默跳过）

设计红线（违反即视为失败）：
  - 代码/配置中不硬编码任何具体 IPTV 源地址；具体源全部由本脚本动态发现；
  - seeds.json 只允许 awesome-iptv 类元列表仓库。

用法：
  python scripts/discover_sources.py            # 正常执行，合并写入 registry.json
  python scripts/discover_sources.py --dry-run  # 只观察发现结果，不修改 registry.json
"""
from __future__ import annotations

import argparse
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, unquote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common
from common import http_get, read_json, write_json

GITHUB_API = "https://api.github.com"

# 中文优先关键词：仓库名/描述/topics/播放列表路径含这些词的优先准入
PRIORITY_KEYWORDS = ("央视", "卫视", "地方台", "港澳台", "体育", "咪咕")

# 中文关键词查询（主渠道优先执行，组内按日轮换顺序；每查询最多 2 页，
# 控制 Search API 配额：认证 30 次/分钟）
CHINESE_SEARCH_QUERIES = [
    "央视+卫视+直播源+in:name,description,readme&sort=updated&order=desc&per_page=100",
    "地方台+港澳台+直播源+in:name,description,readme&sort=updated&order=desc&per_page=100",
    "咪咕+体育+直播源+in:name,description,readme&sort=updated&order=desc&per_page=100",
    "直播源+in:name,description&sort=updated&order=desc&per_page=100",
]

# 英文/通用查询（中文查询之后执行，{pushed30} 运行时替换为 30 天前日期）
SEARCH_QUERIES = [
    "iptv+in:name,description&sort=updated&order=desc&per_page=100",
    "iptv+m3u+stars:>50+pushed:>{pushed30}&sort=stars&per_page=100",
    "iptv+playlist+language:python&sort=updated&per_page=100",
]


def keyword_score(meta: dict, keywords=None):
    """按关键词给仓库打分，返回 (score, hits)。

    仓库名命中权重 3、描述/topics 权重 2（每关键词每字段只计一次）；
    含中文但无关键词命中记 1 分，纯英文/国际仓库 0 分靠后。
    keywords 缺省用中文优先关键词；按组运行时传该组中英文关键词。
    """
    keywords = tuple(keywords) if keywords else PRIORITY_KEYWORDS
    meta = meta or {}
    fields = (
        (f"{meta.get('full_name', '')} {meta.get('name', '')}", 3),
        (meta.get("description") or "", 2),
        (" ".join(meta.get("topics") or []), 2),
    )
    score, hits = 0, []
    for kw in keywords:
        hit = False
        for text, weight in fields:
            if kw.lower() in text.lower():
                score += weight
                hit = True
        if hit:
            hits.append(kw)
    if not hits and re.search(r"[\u4e00-\u9fff]", fields[0][0] + fields[1][0]):
        score = 1
    return score, hits


def sort_repos_by_priority(repos, keywords=None):
    """候选仓库按关键词分降序、同分按 stars 降序（稳定排序保留搜索的更新时间序）。"""
    return sorted(
        repos,
        key=lambda r: (-keyword_score(r, keywords)[0], -(r.get("stargazers_count") or 0)),
    )


def group_search_queries(cfg, group):
    """按组中英文关键词拼搜索查询：中文组、 英文组各一条，每条最多 1 页。

    9 组并行时每组 2 次 Search 请求、配合 workflow max-parallel 控制，
    总量在 Search API 配额（认证 30 次/分钟）内。
    """
    keywords = cfg.group_keywords(group)
    zh = [k for k in keywords if re.search(r"[\u4e00-\u9fff]", k)]
    en = [k for k in keywords if not re.search(r"[\u4e00-\u9fff]", k)]
    queries = []
    # 查询只用每组最强中/英文词（多词 AND 会把结果收得过窄），
    # 其余关键词用于候选打分排序
    if zh:
        queries.append(zh[0] + "+直播源+in:name,description,readme"
                       "&sort=updated&order=desc&per_page=100")
    if en:
        queries.append(en[0].replace(" ", "+")
                       + "+iptv+in:name,description,readme"
                       "&sort=updated&order=desc&per_page=100")
    return queries or ["iptv+in:name,description&sort=updated&order=desc&per_page=100"]

# README 中的 m3u 直链（与规范一致）
M3U_URL_RE = re.compile(r"https?://[^\s\"'<>\)\]]+\.m3u8?", re.IGNORECASE)
# README 中的 GitHub 仓库链接
GITHUB_REPO_RE = re.compile(
    r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?(?:[/?#)\s]|$)"
)
# DuckDuckGo 结果跳转中的目标链接
DDG_REDIR_RE = re.compile(r"uddg=([^&\"']+)")
RAW_URL_RE = re.compile(r"https?://raw\.githubusercontent\.com/[^\s\"'<>\)\]]+", re.IGNORECASE)


class Discoverer:
    def __init__(self, cfg, log, dry_run: bool, group=None):
        self.group = group
        self.keywords = cfg.group_keywords(group) if group else None
        self.cfg = cfg
        self.log = log
        self.dry_run = dry_run
        self.tz = common.tzinfo(cfg)
        self.session = common.build_session(cfg)
        self.token = os.environ.get("GITHUB_TOKEN", "").strip()
        self.registry = read_json(common.REGISTRY_FILE, [])
        if not isinstance(self.registry, list):
            self.registry = []
        self.registry_urls = {e.get("playlist_url", "") for e in self.registry}
        self.registry_repos = {e.get("source_repo", "") for e in self.registry if e.get("source_repo")}
        self.visited_repos = set()
        self.admitted_meta = {}   # 已准入仓库 meta 缓存（递归展开 README 时复用）
        self.expanded_repos = set()  # README 已展开过的仓库（防重复/循环）
        self.new_entries = []
        self.new_repo_count = 0
        self.dropped_nonpublic = 0
        self.rate_limited = False

    # ---------------------------------------------------------------- 基础
    @property
    def max_new_repos(self) -> int:
        if self.group:
            return self.cfg.getint("discovery", "max_new_repos_per_group", 8)
        return self.cfg.getint("discovery", "max_new_repos_per_day", 50)

    def _capped(self) -> bool:
        return self.new_repo_count >= self.max_new_repos

    def _gh_headers(self):
        h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def gh_get(self, path: str, params: dict | None = None, headers: dict | None = None):
        """GitHub API GET，返回 response 或 None。"""
        url = path if path.startswith("http") else GITHUB_API + path
        if params:
            from urllib.parse import urlencode

            url = f"{url}?{urlencode(params)}"
        merged = self._gh_headers()
        if headers:
            merged.update(headers)
        return http_get(self.cfg, self.session, url, headers=merged)

    def _handle_rate_limit(self, resp) -> None:
        """配额耗尽（Remaining=0）才等待/停止。

        注意 Search API 配额独立且很小（认证 30 次/分钟、匿名 10 次/分钟），
        不能用核心 API 的 <100 阈值判断，否则每次搜索都会误触发休眠/停止。
        """
        try:
            remaining = int(resp.headers.get("X-RateLimit-Remaining", "1"))
        except (TypeError, ValueError):
            return
        if remaining > 0:
            return
        try:
            reset = int(resp.headers.get("X-RateLimit-Reset", "0") or 0)
        except (TypeError, ValueError):
            reset = 0
        wait = max(0, reset - int(time.time()))
        if self.token and wait <= 120:
            self.log.warning("GitHub API 配额耗尽（已认证），休眠 %ds 等待重置", wait)
            time.sleep(wait)
        else:
            self.rate_limited = True
            self.log.warning(
                "GitHub API 配额耗尽，停止 GitHub 搜索渠道（%ds 后重置）；"
                "配置 GITHUB_TOKEN 可提高配额", wait)

    # ---------------------------------------------------------------- 准入
    @staticmethod
    def _days_since(iso_ts: str):
        if not iso_ts:
            return None
        try:
            dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return (datetime.now(timezone.utc) - dt).days
        except ValueError:
            return None

    def repo_playlist_links(self, owner: str, repo: str, meta: dict):
        """仓库级准入三项门槛，全部满足则返回播放列表 raw 直链列表，否则 None。

        ① stars >= min_stars（新仓库放宽：pushed 在 new_repo_days 天内允许 >= min_stars_new_repo）
        ② 最近 push 在 max_push_age_days 天内
        ③ 文件树（recursive）中存在 .m3u/.m3u8/.txt 播放列表
        """
        full = f"{owner}/{repo}"
        stars = meta.get("stargazers_count", 0) or 0
        days_since_push = self._days_since(meta.get("pushed_at", ""))
        min_stars = self.cfg.getint("discovery", "min_stars", 20)
        if stars < min_stars:
            relaxed = (
                days_since_push is not None
                and days_since_push <= self.cfg.getint("discovery", "new_repo_days", 7)
                and stars >= self.cfg.getint("discovery", "min_stars_new_repo", 5)
            )
            if not relaxed:
                self.log.debug("准入拒绝 %s：stars=%d 不达标", full, stars)
                return None
        max_age = self.cfg.getint("discovery", "max_push_age_days", 90)
        if days_since_push is None or days_since_push > max_age:
            self.log.debug("准入拒绝 %s：push 时间 %s 超过 %d 天", full, meta.get("pushed_at"), max_age)
            return None
        branch = meta.get("default_branch") or "master"
        tree = self.gh_get(f"/repos/{owner}/{repo}/git/trees/{branch}", params={"recursive": "1"})
        if tree is None or tree.status_code != 200:
            self.log.debug("准入拒绝 %s：无法获取文件树", full)
            return None
        paths = []
        for node in tree.json().get("tree", []):
            if node.get("type") != "blob":
                continue
            p = (node.get("path") or "").lower()
            if not p.endswith((".m3u", ".m3u8", ".txt")):
                continue
            # 排除明显不是播放列表的文件：测试数据、CI 目录、EPG/失败清单等
            if (p.startswith(("tests/", "test/", ".github/", "docs/"))
                    or "/tests/" in p or "/test/" in p
                    or any(k in p.rsplit("/", 1)[-1]
                           for k in ("epg", "failed", "readme", "license", "changelog"))):
                continue
            paths.append(node.get("path"))
        if not paths:
            self.log.debug("准入拒绝 %s：文件树中无播放列表", full)
            return None
        # 优先聚合/根目录列表，单仓库限量：大仓库有数百个分片列表，
        # 全部准入会让抓取/验证阶段数小时跑不完（实测 3 仓库准入 654 个）
        def _rank(path: str):
            p = path.lower()
            base = p.rsplit("/", 1)[-1]
            # 路径/文件名含中文优先关键词（央视/卫视/地方台/港澳台/体育/咪咕）的列表优先保留
            keyword = 0 if any(k.lower() in path.lower() for k in (self.keywords or PRIORITY_KEYWORDS)) else 1
            aggregate = 0 if any(k in base for k in
                                 ("index", "all", "iptv", "live", "playlist", "tv")) else 1
            ext_rank = 0 if p.endswith((".m3u", ".m3u8")) else 1
            return (keyword, aggregate, p.count("/"), ext_rank, p)

        paths.sort(key=_rank)
        cap = self.cfg.getint("discovery", "max_playlists_per_repo", 10)
        if cap > 0 and len(paths) > cap:
            self.log.info("仓库 %s 播放列表 %d 个，按优先级截取前 %d 个", full, len(paths), cap)
            paths = paths[:cap]
        return [f"https://raw.githubusercontent.com/{owner}/{repo}/{quote(branch)}/{quote(p, safe='/')}"
                for p in paths]

    def repo_meta(self, owner: str, repo: str):
        resp = self.gh_get(f"/repos/{owner}/{repo}")
        if resp is None or resp.status_code != 200:
            return None
        return resp.json()

    def fetch_readme(self, owner: str, repo: str) -> str:
        """通过 API 以 raw 形式取 README（免猜文件名）。

        必须带 raw Accept 头，否则 API 返回 JSON（正文 base64 编码），
        从中提取不到任何互链/直链，递归与元列表渠道等于失效。
        """
        resp = self.gh_get(f"/repos/{owner}/{repo}/readme",
                           headers={"Accept": "application/vnd.github.raw+json"})
        if resp is None or resp.status_code != 200:
            return ""
        return resp.text or ""

    # ---------------------------------------------------------------- 入库
    def add_entry(self, playlist_url: str, via: str, repo: str = "",
                  stars=None, last_push=None) -> bool:
        playlist_url = (playlist_url or "").strip()
        if not playlist_url or playlist_url in self.registry_urls:
            return False
        if not common.is_public_url(playlist_url):
            self.dropped_nonpublic += 1
            return False
        if any(e.get("playlist_url") == playlist_url for e in self.new_entries):
            return False
        self.new_entries.append({
            "source_repo": repo or "",
            "playlist_url": playlist_url,
            "discovered_via": via,
            "discovered_at": common.now_iso(self.cfg),
            "stars": stars,
            "last_push": last_push,
            "last_verified": None,
            "consecutive_failures": 0,
            "status": "discovered",
        })
        return True

    def admit_repo(self, full_name: str, via: str):
        """仓库级准入 + 播放列表入库。返回 (links, meta) 或 None。"""
        if full_name in self.visited_repos or self._capped():
            return None
        self.visited_repos.add(full_name)
        if "/" not in full_name:
            return None
        owner, repo = full_name.split("/", 1)
        meta = self.repo_meta(owner, repo)
        if not meta:
            return None
        links = self.repo_playlist_links(owner, repo, meta)
        if not links:
            return None
        pushed = (meta.get("pushed_at") or "")[:10]
        added = False
        for link in links:
            if self.add_entry(link, via, repo=full_name,
                              stars=meta.get("stargazers_count"), last_push=pushed):
                added = True
        if added:
            self.new_repo_count += 1
            score, hits = keyword_score(meta, self.keywords)
            self.log.info("准入新仓库 [%s] %s（stars=%s，%d 个播放列表，中文关键词分=%d 命中=%s）",
                          via, full_name, meta.get("stargazers_count"), len(links),
                          score, ",".join(hits) or "无")
        self.admitted_meta[full_name] = meta
        return links, meta

    # ---------------------------------------------------------------- 渠道 1
    def github_search(self, query: str, max_pages: int):
        repos = []
        # 查询串形如 "iptv+in:name&sort=updated&per_page=100"：& 后是独立
        # API 参数，必须拆出来拼到 URL 上；整体编码进 q 会让 sort/per_page
        # 失效（实测每页只回默认 30 条且排序不生效）
        q_part, _, param_part = query.partition("&")
        extra = f"&{param_part}" if param_part else ""
        for page in range(1, max_pages + 1):
            # 查询词中的 '+' 是空格分隔符，先还原为空格再整体编码，保证 GitHub 语义正确
            q = quote(q_part.replace("+", " "), safe="")
            url = f"{GITHUB_API}/search/repositories?q={q}{extra}&page={page}"
            resp = http_get(self.cfg, self.session, url, headers=self._gh_headers())
            if resp is None or resp.status_code != 200:
                self.log.warning("GitHub Search 失败 (HTTP %s)，查询词提前结束", getattr(resp, "status_code", "N/A"))
                break
            data = resp.json() or {}
            items = data.get("items", [])
            repos.extend(items)
            self._handle_rate_limit(resp)
            if len(items) < 100:
                break
            time.sleep(random.uniform(1.0, 2.5))
            if self.rate_limited or self._capped():
                break
        return repos

    def channel_github_search(self) -> None:
        if self.rate_limited:
            return
        if self.group:
            # 按组：只跑该组中英文关键词查询（各 1 页），按组关键词打分准入
            candidates, seen = [], set()
            for query in group_search_queries(self.cfg, self.group):
                if self.rate_limited:
                    break
                self.log.info("渠道1[%s]查询: %s", self.group, query[:60])
                for repo in self.github_search(query, 1):
                    full = (repo.get("full_name") or "").strip()
                    if (not full or full in seen or full in self.visited_repos
                            or full in self.registry_repos):
                        continue
                    seen.add(full)
                    candidates.append(repo)
                time.sleep(random.uniform(1.0, 2.0))
            candidates = sort_repos_by_priority(candidates, self.keywords)
            hit_count = sum(1 for r in candidates if keyword_score(r, self.keywords)[1])
            self.log.info("渠道1[%s]候选 %d 个（关键词命中 %d 个），按关键词分排序准入",
                          self.group, len(candidates), hit_count)
            for repo in candidates:
                if self.rate_limited or self._capped():
                    break
                full = (repo.get("full_name") or "").strip()
                try:
                    self.admit_repo(full, "github_search")
                except Exception as e:
                    self.log.warning("渠道1处理仓库 %s 异常: %s", full, e)
                time.sleep(random.uniform(0.3, 1.0))
            return
        # 中文关键词查询优先执行，英文/通用查询靠后；组内按日轮换顺序避免结果趋同。
        # 中文查询每查询最多 2 页（4 查询共 ≤8 次 Search 请求），英文 ≤ max_pages 页，
        # 总量控制在 Search API 配额内（认证 30 次/分钟，配额处理见 _handle_rate_limit）。
        yday = datetime.now(self.tz).timetuple().tm_yday
        zh_off = yday % len(CHINESE_SEARCH_QUERIES)
        en_off = yday % len(SEARCH_QUERIES)
        groups = (
            ("中文关键词", CHINESE_SEARCH_QUERIES[zh_off:] + CHINESE_SEARCH_QUERIES[:zh_off], 2),
            ("英文通用", SEARCH_QUERIES[en_off:] + SEARCH_QUERIES[:en_off],
             self.cfg.getint("discovery", "max_pages_per_query", 5)),
        )
        pushed30 = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")
        for label, queries, page_cap in groups:
            if self.rate_limited or self._capped():
                break
            # 先收集本组全部候选再统一按中文关键词分排序准入，
            # 含央视/卫视/地方台/港澳台/体育/咪咕的仓库先占每日 50 个名额
            candidates, seen = [], set()
            for query in queries:
                if self.rate_limited:
                    break
                q = query.replace("{pushed30}", pushed30)
                self.log.info("渠道1%s查询: %s", label, q[:60])
                for repo in self.github_search(q, page_cap):
                    full = (repo.get("full_name") or "").strip()
                    if (not full or full in seen or full in self.visited_repos
                            or full in self.registry_repos):
                        continue
                    seen.add(full)
                    candidates.append(repo)
                time.sleep(random.uniform(1.0, 2.0))
            candidates = sort_repos_by_priority(candidates)
            hit_count = sum(1 for r in candidates if keyword_score(r)[1])
            self.log.info("渠道1%s候选 %d 个（中文关键词命中 %d 个），按关键词分排序准入",
                          label, len(candidates), hit_count)
            for repo in candidates:
                if self.rate_limited or self._capped():
                    break
                full = (repo.get("full_name") or "").strip()
                try:
                    self.admit_repo(full, "github_search")
                except Exception as e:
                    self.log.warning("渠道1处理仓库 %s 异常: %s", full, e)
                time.sleep(random.uniform(0.3, 1.0))

    # ---------------------------------------------------------------- 渠道 2
    @staticmethod
    def extract_links(text: str):
        """从 README 文本提取 (GitHub 仓库全名列表, m3u 直链列表)，保序去重。"""
        text = text or ""
        m3us = []
        for m in M3U_URL_RE.finditer(text):
            u = m.group(0).rstrip(".,);'\"")
            if u not in m3us:
                m3us.append(u)
        repos = []
        for m in GITHUB_REPO_RE.finditer(text):
            o, r = m.group(1), m.group(2).rstrip(".")
            if o.lower() in ("topics", "sponsors", "features", "about", "orgs"):
                continue
            full = f"{o}/{r}"
            if full not in repos:
                repos.append(full)
        return repos, m3us

    def recursive_discover(self, seeds, via: str, depth: int = 2) -> None:
        """裂变式扩展：解析已准入仓库 README，提取互链继续下钻，深度限制 depth。

        种子通常已在渠道1准入（visited），仍须展开其 README 找互链——
        旧逻辑对 visited 直接跳过，导致渠道2 永远空转。
        """
        frontier = [(s, 0) for s in seeds]
        while frontier:
            full, level = frontier.pop(0)
            if full in self.registry_repos or full in self.expanded_repos:
                continue
            # 不在此因 _capped 中断：展开种子 README 找直链不新增仓库；
            # 新仓库准入仍由 admit_repo 内的 _capped 把关
            meta = self.admitted_meta.get(full)
            if meta is None:
                if full in self.visited_repos:
                    continue  # 已访问但未准入，不展开
                try:
                    result = self.admit_repo(full, via)
                except Exception as e:
                    self.log.warning("递归发现处理 %s 异常: %s", full, e)
                    continue
                if not result:
                    continue
                _links, meta = result
            if level >= depth:
                continue
            self.expanded_repos.add(full)
            owner, repo = full.split("/", 1)
            text = self.fetch_readme(owner, repo)
            if not text:
                continue
            repos, m3us = self.extract_links(text)
            pushed = (meta.get("pushed_at") or "")[:10]
            for u in m3us:
                if self.add_entry(u, via, repo=full,
                                  stars=meta.get("stargazers_count"), last_push=pushed):
                    self.log.debug("递归发现 m3u 直链 [%s] %s", via, u)
            for r in repos:
                if r != full and r not in self.expanded_repos and r not in self.registry_repos:
                    frontier.append((r, level + 1))

    def channel_recursive(self) -> None:
        # 以「今日新准入的仓库」为裂变种子
        seeds = [e["source_repo"] for e in self.new_entries if e.get("source_repo")]
        seeds = list(dict.fromkeys(seeds))
        self.log.info("渠道2 递归发现：种子仓库 %d 个，深度 2", len(seeds))
        self.recursive_discover(seeds, via="recursive", depth=2)

    # ---------------------------------------------------------------- 渠道 3
    def channel_awesome(self) -> None:
        seeds_doc = read_json(common.SEEDS_FILE, {})
        meta_repos = []
        if isinstance(seeds_doc, dict):
            meta_repos = [s.get("repo") for s in seeds_doc.get("meta_lists", [])
                          if (s.get("type") or "meta_list") == "meta_list" and s.get("repo")]
        self.log.info("渠道3 Awesome 元列表挖掘：%d 个 meta 仓库", len(meta_repos))
        depth1 = []
        for full in meta_repos:
            # 配额满也继续：元列表直链不新增仓库，新仓库准入由 admit_repo 把关
            if "/" not in full or full in self.visited_repos:
                continue
            self.visited_repos.add(full)
            owner, repo = full.split("/", 1)
            meta = self.repo_meta(owner, repo)
            if not meta:
                continue
            text = self.fetch_readme(owner, repo)
            if not text:
                continue
            repos, m3us = self.extract_links(text)
            pushed = (meta.get("pushed_at") or "")[:10]
            for u in m3us:
                if self.add_entry(u, "awesome", repo=full,
                                  stars=meta.get("stargazers_count"), last_push=pushed):
                    self.log.debug("元列表 m3u 直链 %s", u)
            depth1.extend(repos)
        # 按渠道 2 的递归逻辑深挖一层（同样过准入门槛）
        self.recursive_discover(depth1, via="awesome", depth=1)

    # ---------------------------------------------------------------- 渠道 4
    def channel_search_engine(self) -> None:
        if not self.cfg.getboolean("discovery", "search_engine_enabled", True):
            self.log.info("渠道4 搜索引擎兜底：已在配置中关闭")
            return
        queries = ["\"iptv m3u github 自动更新\"", "\"直播源 每日更新 site:github.com\""]
        for q in queries:
            if self._capped():
                break
            try:
                url = "https://html.duckduckgo.com/html/?q=" + quote(q)
                resp = http_get(self.cfg, self.session, url,
                                timeout=self.cfg.getfloat("discovery", "http_timeout", 15))
                if resp is None or resp.status_code != 200:
                    self.log.info("渠道4 DuckDuckGo 不可用（HTTP %s），静默跳过",
                                  getattr(resp, "status_code", "N/A"))
                    continue
                repos = []
                for m in DDG_REDIR_RE.finditer(resp.text):
                    target = unquote(m.group(1))
                    gm = re.search(r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", target)
                    if gm:
                        full = f"{gm.group(1)}/{gm.group(2)}"
                        if full not in repos:
                            repos.append(full)
                self.log.info("渠道4 搜索命中 GitHub 仓库 %d 个", len(repos))
                for full in repos:
                    if self._capped():
                        break
                    try:
                        self.admit_repo(full, "search_engine")
                    except Exception as e:
                        self.log.warning("渠道4处理 %s 异常: %s", full, e)
            except Exception as e:
                self.log.warning("渠道4 异常（已按规范静默跳过）: %s", e)

    # ---------------------------------------------------------------- 主流程
    def run(self) -> None:
        if self.group:
            # 按组运行：只做该组关键词搜索（控 Search 配额与时长），
            # 新准入源写 registry 片段供抓取层/合并层使用，不直接改 registry.json
            try:
                self.channel_github_search()
            except Exception as e:
                self.log.exception("渠道1[%s] 执行异常: %s", self.group, e)
            self.log.info("==== 发现层[%s]完成：新增待验证源 %d 条（新准入仓库 %d 个），"
                          "非公网地址丢弃 %d 条 ====",
                          self.group, len(self.new_entries), self.new_repo_count,
                          self.dropped_nonpublic)
            if not self.dry_run:
                write_json(common.tmp_path("registry.json", self.group), self.new_entries)
            return
        for name, fn in (
            ("渠道1 GitHub Search", self.channel_github_search),
            ("渠道2 递归发现", self.channel_recursive),
            ("渠道3 Awesome 元列表", self.channel_awesome),
            ("渠道4 搜索引擎兜底", self.channel_search_engine),
        ):
            try:
                fn()
            except Exception as e:
                self.log.exception("%s 执行异常（不影响其他渠道）: %s", name, e)

        via_count = {}
        for e in self.new_entries:
            via_count[e["discovered_via"]] = via_count.get(e["discovered_via"], 0) + 1
        self.log.info("==== 发现层完成：新增待验证源 %d 条（新准入仓库 %d 个），渠道分布 %s，"
                      "非公网地址丢弃 %d 条 ====",
                      len(self.new_entries), self.new_repo_count, via_count,
                      self.dropped_nonpublic)
        common.append_update_log(self.cfg, f"[discover] new={len(self.new_entries)} repos={self.new_repo_count} via={via_count} dropped_nonpublic={self.dropped_nonpublic}")

        if self.dry_run:
            out = common.TMP_DIR / "discover_preview.json"
            write_json(out, {"dry_run": True, "generated_at": common.now_iso(self.cfg),
                             "new_entries": self.new_entries})
            self.log.info("dry-run：发现结果预览写入 %s（registry.json 未被修改）", out)
        else:
            merged = self.registry + self.new_entries
            write_json(common.REGISTRY_FILE, merged)
            self.log.info("registry.json 已更新，总源数 %d", len(merged))


def main() -> int:
    ap = argparse.ArgumentParser(description="IPTV 源发现层（模块 A）")
    ap.add_argument("--dry-run", action="store_true", help="只观察发现结果，不写入 registry.json")
    ap.add_argument("--group", default=None, help="按组运行（分组名或 slug，如 央视/cctv）")
    args = ap.parse_args()

    cfg = common.load_config()
    group = None
    if args.group:
        group = args.group if args.group in cfg.groups else common.group_from_slug(cfg, args.group)
        if not group:
            print(f"未知分组: {args.group}（可选 {cfg.groups}）")
            return 2
    log = common.setup_logger("discover", common.LOG_DIR / f"discover_{common.today_str(cfg)}.log")
    log.info("==== 发现层启动 (dry_run=%s, group=%s, token=%s) ====",
             args.dry_run, group or "-", "有" if os.environ.get("GITHUB_TOKEN") else "无")
    try:
        Discoverer(cfg, log, args.dry_run, group=group).run()
        return 0
    except Exception as e:
        log.exception("发现层主流程异常: %s", e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
