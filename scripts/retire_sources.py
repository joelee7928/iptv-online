#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
retire_sources.py — 模块 E：淘汰与回访（维护 registry.json + graveyard.json）

规则：
  1. 每日验证后更新 registry 中各源的 last_verified / consecutive_failures；
  2. 连续 max_consecutive_failures（默认 7）天无有效流 -> 移入 graveyard.json 并记录淘汰原因；
  3. 仓库 90 天无 push 且无有效流 -> 立即淘汰（reason 含 repo_stale）；
  4. graveyard.json 中的源每 graveyard_revisit_days（默认 30）天自动回访复检一次：
     到期源重新放回 registry（status=revisit）参与下一轮抓取验证；
     若回访后仍无有效流，立即返回墓地并顺延 30 天（防频繁抖动）。

说明：本模块在流水线中于验证之后执行，读本轮验证的健康度数据
（CI 每次全新检出、output/tmp 不入库，放验证前永远读不到健康度）。
墓地复活的源本轮不参与抓取，下一轮参与；复检失败则返回墓地。

用法：
  python scripts/retire_sources.py [--dry-run]
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common


def _parse_dt(s: str, tz):
    try:
        dt = datetime.fromisoformat((s or "").replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        return dt
    except (ValueError, TypeError):
        return None


def _days_since_push(last_push: str, now: datetime, tz):
    dt = _parse_dt((last_push or "")[:10] + "T00:00:00", tz)
    if dt is None:
        return None
    return (now.astimezone(tz) - dt.astimezone(tz)).days


def main() -> int:
    ap = argparse.ArgumentParser(description="IPTV 源淘汰与回访（模块 E）")
    ap.add_argument("--dry-run", action="store_true", help="只输出变更计划，不写 registry/graveyard")
    args = ap.parse_args()

    cfg = common.load_config()
    tz = common.tzinfo(cfg)
    log = common.setup_logger("retire", common.LOG_DIR / f"retire_{common.today_str(cfg)}.log")
    log.info("==== 淘汰与回访启动 ====")
    now = common.now_dt(cfg)

    max_fail = cfg.getint("retire", "max_consecutive_failures", 7)
    revisit_days = cfg.getint("retire", "graveyard_revisit_days", 30)
    max_push_age = cfg.getint("discovery", "max_push_age_days", 90)

    registry = common.read_json(common.REGISTRY_FILE, [])
    if not isinstance(registry, list):
        registry = []
    graveyard = common.read_json(common.GRAVEYARD_FILE, [])
    if not isinstance(graveyard, list):
        graveyard = []

    source_health = common.read_json(common.TMP_DIR / "source_health.json", {})
    fetch_status = common.read_json(common.TMP_DIR / "fetch_status.json", {})

    # ---- 1) 墓地回访：到期源复活进 registry ----
    revived, still = [], []
    for g in graveyard:
        next_revisit = _parse_dt(g.get("next_revisit", ""), tz)
        if next_revisit is not None and now >= next_revisit:
            revived.append(g)
            log.info("回访到期，复活进注册表: %s", g.get("playlist_url") or g.get("source_repo", "?"))
        else:
            still.append(g)

    remaining = []
    retired_today = bounced = 0

    for entry in registry:
        url = entry.get("playlist_url", "")
        repo = entry.get("source_repo", "")
        health = source_health.get(repo, {}) if repo else {}
        fetched = fetch_status.get(url, {})

        fetched_ok = fetched.get("ok") is True
        stream_count = health.get("streams", 0) if health else 0
        valid_count = health.get("valid", 0) if health else 0

        # ---- 尚无验证证据：保持待验证（新发现 / 刚复活 / 数据缺失） ----
        if not fetched and not health:
            entry["status"] = entry.get("status") or "discovered"
            remaining.append(entry)
            continue

        # 健康判定：有的有效流即健康；下载成功但其 URL 全被去重（无健康度记录）视为中性健康
        healthy = (fetched_ok and (valid_count > 0 or (stream_count == 0 and not health))) \
            or (not fetched and health and valid_count > 0)

        if healthy:
            entry["consecutive_failures"] = 0
            entry["last_verified"] = common.now_iso(cfg)
            entry["status"] = "verified"
            remaining.append(entry)
            continue

        # ---- 不健康：判定原因 ----
        if fetched and not fetched_ok:
            reason = "源下载失败"
        elif stream_count > 0 and valid_count == 0:
            reason = f"本批 {stream_count} 条流全部验证失败"
        elif fetched_ok and stream_count == 0:
            reason = "源可下载但未解析出有效流条目"
        else:
            reason = "验证无有效流"

        is_revived = entry.get("status") == "revisit" or entry.get("discovered_via") == "graveyard_revisit"
        entry["consecutive_failures"] = entry.get("consecutive_failures", 0) + 1
        entry["last_verified"] = None
        entry["status"] = "discovered"

        push_stale = _days_since_push(entry.get("last_push", ""), now, tz)
        stale = push_stale is not None and push_stale > max_push_age

        if is_revived:
            # 回访复活源复检失败：立即返回墓地并顺延回访周期（防抖动）
            g = dict(entry)
            g.update({"retired_at": common.now_iso(cfg),
                      "reason": f"回访复检失败: {reason}",
                      "last_revisit": common.now_iso(cfg),
                      "next_revisit": (now + timedelta(days=revisit_days)).isoformat(timespec="seconds")})
            graveyard.append(g)
            bounced += 1
            log.info("回访源复检失败，返回墓地并顺延 %d 天: %s", revisit_days, url)
            continue

        if stale or entry["consecutive_failures"] >= max_fail:
            if stale:
                full_reason = f"仓库超过 {max_push_age} 天无 push 且{reason}"
            else:
                full_reason = f"连续 {entry['consecutive_failures']} 天无有效流（{reason}）"
            g = dict(entry)
            g.update({"retired_at": common.now_iso(cfg), "reason": full_reason,
                      "last_revisit": None,
                      "next_revisit": (now + timedelta(days=revisit_days)).isoformat(timespec="seconds")})
            graveyard.append(g)
            retired_today += 1
            log.info("淘汰（%s）: %s", full_reason, url)
            continue

        remaining.append(entry)  # 未达淘汰阈值，留观一天

    # ---- 3) 复活的源并入 registry ----
    for g in revived:
        remaining.append({
            "source_repo": g.get("source_repo", ""),
            "playlist_url": g.get("playlist_url", ""),
            "discovered_via": "graveyard_revisit",
            "discovered_at": common.now_iso(cfg),
            "stars": g.get("stars"),
            "last_push": g.get("last_push"),
            "last_verified": None,
            "consecutive_failures": 0,
            "status": "revisit",
        })
        graveyard.remove(g)

    status_dist = {}
    for e in remaining:
        status_dist[e.get("status", "discovered")] = status_dist.get(e.get("status", "discovered"), 0) + 1

    log.info("淘汰完成: registry=%d, graveyard=%d, 今日淘汰=%d, 复活=%d, 回访反弹=%d, 状态分布=%s",
             len(remaining), len(graveyard), retired_today, len(revived), bounced, status_dist)

    if args.dry_run:
        log.info("dry-run：不写 registry.json / graveyard.json")
    else:
        common.write_json(common.REGISTRY_FILE, remaining)
        common.write_json(common.GRAVEYARD_FILE, graveyard)
        log.info("registry.json / graveyard.json 已更新")
    common.append_update_log(
        cfg,
        f"[retire] registry={len(remaining)} graveyard={len(graveyard)} revived={len(revived)} "
        f"retired_today={retired_today} bounced={bounced} status={status_dist}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
