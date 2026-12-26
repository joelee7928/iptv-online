#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fetch_sources.py — 模块 B：抓取层

遍历 registry.json 中所有未淘汰源的 playlist_url，下载并解析 m3u 内容，
提取「频道名 + 流地址」对；合并 sources/local/ 本地静态 m3u。

容错原则：单源超时/失败仅记录日志并跳过，绝不中断整体流程。

产物：
  output/tmp/raw_streams.json   原始流清单（去重前的候选池）
  output/tmp/fetch_status.json  每个 playlist_url 的抓取成败（供淘汰层参考）
"""
from __future__ import annotations

import argparse
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common

STATUS_ACTIVE = ("discovered", "verified", "revisit")  # 未淘汰源状态


def fetch_one_playlist(cfg, session, log, url: str, timeout=None, retries=None):
    """下载并解析单个 m3u；成功返回 items 列表，失败返回 None。

    默认不重试（source_retries=0）：失败一次就跳过下一条。
    非公网地址直接丢弃，不发起下载。
    """
    if not common.is_public_url(url):
        log.warning("非公网地址丢弃（不下载）: %s", url)
        return None
    timeout = timeout if timeout is not None else cfg.getfloat("fetch", "source_timeout", 10)
    retries = retries if retries is not None else cfg.getint("fetch", "source_retries", 0)
    for attempt in range(retries + 1):
        try:
            resp = session.get(url, timeout=timeout, headers={"Accept": "*/*"}, allow_redirects=True)
            if resp.status_code == 200 and resp.content:
                return common.parse_m3u(common.decode_bytes(resp.content))
            log.warning("源下载 HTTP %s: %s", resp.status_code, url)
            return None  # 明确状态码，失败即跳过
        except Exception as e:
            log.warning("源下载异常（第 %d 次）: %s -> %s", attempt + 1, url, e)
            if attempt < retries:
                time.sleep(1 + attempt)
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description="IPTV 源抓取层（模块 B）")
    ap.add_argument("--dry-run", action="store_true",
                    help="只抓取并输出候选池统计，不写入 tmp 中间产物之外的内容（与正常模式行为一致，仅打印更详细）")
    args = ap.parse_args()

    cfg = common.load_config()
    log = common.setup_logger("fetch", common.LOG_DIR / f"fetch_{common.today_str(cfg)}.log")
    session = common.build_session(cfg)
    now = common.now_iso(cfg)

    registry = common.read_json(common.REGISTRY_FILE, [])
    if not isinstance(registry, list):
        registry = []
    all_sources = [e for e in registry if e.get("status") in STATUS_ACTIVE and e.get("playlist_url")]
    sources = [e for e in all_sources if common.is_public_url(e["playlist_url"])]
    dropped_playlists = len(all_sources) - len(sources)
    if dropped_playlists:
        log.info("非公网播放列表地址丢弃 %d 个", dropped_playlists)
    log.info("==== 抓取层启动：注册表中待抓取源 %d 个 ====", len(sources))

    streams = []
    fetch_status = {}
    ok = fail = 0
    dropped_streams = 0
    # 并发抓取（顺序抓取数百个源必然超时）；每线程独立 session 避免共享连接池竞争
    workers = max(1, cfg.getint("fetch", "workers", 10))
    fetched = {}
    if sources:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(fetch_one_playlist, cfg, common.build_session(cfg), log,
                            e["playlist_url"]): e
                for e in sources
            }
            for fut in as_completed(futures):
                entry = futures[fut]
                try:
                    fetched[entry["playlist_url"]] = fut.result()
                except Exception as e:  # 单源异常不中断整体
                    log.warning("抓取异常，跳过: %s -> %s", entry["playlist_url"], e)
                    fetched[entry["playlist_url"]] = None
    for entry in sources:
        url = entry["playlist_url"]
        items = fetched.get(url)
        if items:
            ok += 1
            fetch_status[url] = {"ok": True, "fetched_at": now, "entries": len(items)}
            for it in items:
                if not it.get("url"):
                    continue
                if not common.is_public_url(it["url"]):
                    dropped_streams += 1
                    continue
                attrs = dict(it.get("attributes", {}) or {})
                if it.get("group") and not attrs.get("group-title"):
                    attrs["group-title"] = it["group"]
                streams.append({
                    "name": it.get("name", ""),
                    "url": it["url"],
                    "attributes": attrs,
                    "group": it.get("group", ""),
                    "source_repo": entry.get("source_repo", ""),
                    "source_playlist": url,
                })
            log.info("抓取成功: %s -> %d 条", url, len(items))
        else:
            fail += 1
            fetch_status[url] = {"ok": False, "fetched_at": now, "entries": 0}
            log.warning("抓取失败，跳过: %s", url)

    # 合并本地静态补充 m3u（sources/local/*.m3u|.m3u8|.txt）
    local_files = sorted(p for p in common.LOCAL_M3U_DIR.glob("*") if p.is_file()
                         and p.suffix.lower() in (".m3u", ".m3u8", ".txt"))
    for path in local_files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
            items = common.parse_m3u(text)
            for it in items:
                if not it.get("url"):
                    continue
                if not common.is_public_url(it["url"]):
                    dropped_streams += 1
                    continue
                streams.append({
                    "name": it.get("name", ""),
                    "url": it["url"],
                    "attributes": it.get("attributes", {}),
                    "group": it.get("group", ""),
                    "source_repo": "local",
                    "source_playlist": str(path.name),
                })
            log.info("合并本地 m3u: %s -> %d 条", path.name, len(items))
        except OSError as e:
            log.warning("读取本地 m3u 失败 %s: %s", path, e)

    common.write_json(common.TMP_DIR / "raw_streams.json", streams)
    common.write_json(common.TMP_DIR / "fetch_status.json", fetch_status)
    log.info("==== 抓取层完成：源成功 %d / 失败 %d，原始流 %d 条，"
             "非公网丢弃播放列表 %d 个/频道地址 %d 条 ====",
             ok, fail, len(streams), dropped_playlists, dropped_streams)
    common.append_update_log(
        cfg, f"[fetch] sources_ok={ok} sources_fail={fail} raw_streams={len(streams)} "
             f"dropped_nonpublic_playlists={dropped_playlists} dropped_nonpublic_streams={dropped_streams}")
    if args.dry_run:
        log.info("dry-run：候选池明细见 %s", common.TMP_DIR / "raw_streams.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
