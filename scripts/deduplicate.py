#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
deduplicate.py — 模块 C：去重引擎

1. URL 归一化：小写、统一 http/https、剥默认端口、去时间戳/签名类 query 参数、去末尾斜杠；
2. 频道名归一化：NFKC 全半角、小写、繁简转换、去除空格与特殊符号、
   画质词元剥离、别名映射（CCTV 系列精确到频道级别，CCTV-5 与 CCTV-5+ 不合并）；
3. 双重去重：先按归一化 URL 去重，再按规范频道名去重；
4. 候选收集：同一频道多条 URL 时按来源打散采集，进入验证层由响应时间决定保留前 N 条。

用法：
  python scripts/deduplicate.py [--dry-run]
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common


def round_robin_by_source(candidates, limit: int):
    """按来源轮询打散，避免同频道候选全部来自同一个源（同源批量失效容灾）。"""
    by_source = {}
    for c in candidates:
        by_source.setdefault(c.get("source_repo", "") or "?", []).append(c)
    picked = []
    sources = list(by_source.items())
    idx = 0
    while len(picked) < limit and any(v for _, v in sources):
        src, items = sources[idx % len(sources)]
        if items:
            picked.append(items.pop(0))
        idx += 1
        if idx > 100000:  # 防御死循环
            break
    return picked


def main() -> int:
    ap = argparse.ArgumentParser(description="IPTV 去重引擎（模块 C）")
    ap.add_argument("--dry-run", action="store_true", help="只输出去重统计，不写中间产物")
    ap.add_argument("--group", default=None, help="按组运行，只保留该组频道")
    args = ap.parse_args()

    cfg = common.load_config()
    group = None
    if args.group:
        group = args.group if args.group in cfg.groups else common.group_from_slug(cfg, args.group)
        if not group:
            print(f"未知分组: {args.group}（可选 {cfg.groups}）")
            return 2
    log = common.setup_logger("dedup", common.LOG_DIR / f"dedup_{common.today_str(cfg)}.log")
    log.info("==== 去重引擎启动 ====")

    raw = common.read_json(common.tmp_path("raw_streams.json", group), [])
    if not raw:
        log.warning("原始流为空（抓取层无产物），输出空去重结果")

    # ---- 第一重：按归一化 URL 去重（同名 URL 取第一条非空频道名） ----
    by_url = {}
    dropped_nonpublic = 0
    dropped_multicast = 0
    for item in raw:
        url = (item.get("url") or "").strip()
        if not url:
            continue
        if common.is_multicast_url(url):
            dropped_multicast += 1
            continue
        if not common.is_public_url(url):
            dropped_nonpublic += 1
            continue
        key = common.url_key(url)
        rec = by_url.setdefault(key, {"url": url, "names": [], "attrs": [],
                                      "source_repo": item.get("source_repo", ""),
                                      "source_playlist": item.get("source_playlist", ""),
                                      "fixed": bool(item.get("fixed"))})
        if item.get("fixed"):
            rec["fixed"] = True
        if item.get("name"):
            rec["names"].append(item["name"])
        if item.get("attributes"):
            rec["attrs"].append(item["attributes"])
    url_unique = len(by_url)
    log.info("URL 归一化去重：%d -> %d（非公网地址丢弃 %d 条，组播丢弃 %d 条，固定源候选 %d 条）",
             len(raw), url_unique, dropped_nonpublic, dropped_multicast,
             sum(1 for r in by_url.values() if r.get("fixed")))

    # ---- 第二重：按规范频道名聚合（CCTV 等别名精确到频道级别） ----
    channels = {}
    for rec in by_url.values():
        name = rec["names"][0] if rec["names"] else ""
        canon = common.canonical_channel(name) or common.canonical_channel("") or ""
        if not canon:
            # 无频道名的裸 URL：以 URL 指纹兜底，避免整批丢失
            canon = "url-" + common.url_key(rec["url"])[:32]
        attrs = rec["attrs"][0] if rec["attrs"] else {}
        ch = channels.setdefault(canon, {
            "canonical": canon,
            "names": Counter(),
            "group": "",
            "tvg_id": common.tvg_id_for(canon),
            "candidates": [],
        })
        ch["names"][name or canon] += 1
        if not ch["group"]:
            ch["group"] = common.classify_group(canon, attrs) or common.classify_group(canon)
        ch["candidates"].append(rec)

    if group:
        channels = {k: v for k, v in channels.items() if v.get("group") == group}
        log.info("按组过滤[%s]：保留 %d 个频道", group, len(channels))

    # ---- 候选规模控制（来源打散） ----
    max_cand = cfg.getint("dedup", "max_candidates_per_channel", 8)
    total_candidates = 0
    for canon, ch in channels.items():
        ch["candidates"] = round_robin_by_source(ch["candidates"], max_cand)
        total_candidates += len(ch["candidates"])
        ch["names"] = [n for n, _ in ch["names"].most_common()]  # Counter -> list

    result = {
        "generated_at": common.now_iso(cfg),
        "stats": {"raw": len(raw), "after_url_dedup": url_unique,
                  "channels": len(channels), "candidates": total_candidates,
                  "max_candidates_per_channel": max_cand},
        "channels": channels,
    }
    log.info("频道名归一化聚合：%d 个频道，候选流 %d 条（单频道上限 %d）",
             len(channels), total_candidates, max_cand)
    groups = Counter(ch["group"] for ch in channels.values())
    log.info("分组分布: %s", dict(groups))

    if args.dry_run:
        log.info("dry-run：不写中间产物；如需查看明细可去掉 --dry-run 后查看 %s",
                 common.TMP_DIR / "dedup_streams.json")
    else:
        common.write_json(common.tmp_path("dedup_streams.json", group), result)
        log.info("去重结果已写入 %s", common.tmp_path("dedup_streams.json", group))
    common.append_update_log(cfg, f"[dedup] raw={len(raw)} channels={len(channels)} candidates={total_candidates}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
