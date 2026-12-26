#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
validate_streams.py — 模块 D：流级有效性验证（严格三层）

  L1 快速过滤：curl -I 检查 HTTP 状态码为 200/302，超时 5s；
  L2 码流探测：ffprobe 必须返回 codec_name 等信息（排除 HTML 错误页伪流）；
  L3 真实播放：ffmpeg -t 5 -f null - 无报错退出。

并发 workers 可调（--workers，默认读 config.ini [validate] workers=20）。
输出每条流的响应时间、分辨率、编解码格式、是否地理封锁。
验证后按响应时间升序，每频道保留最快的前 keep_per_channel 条。

用法：
  python scripts/validate_streams.py [--workers 20] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common

GEO_PAT = re.compile(
    r"403|forbidden|geo[\s_-]?(block|blocked|restrict\w*)|restricted|"
    r"not available in your (region|country|location)|地区|区域限制|版权",
    re.IGNORECASE,
)


def _run(cmd, timeout):
    """执行子进程，返回 (returncode, 合并输出)。超时返回 (124, 'TIMEOUT')。"""
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=timeout, stdin=subprocess.DEVNULL)
        return p.returncode, p.stdout.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return 124, "TIMEOUT"
    except FileNotFoundError:
        return 127, f"executable not found: {cmd[0]}"
    except OSError as e:
        return 126, f"OSError: {e}"


def _curl_status(curl, url, timeout, head=True, user_agent=""):
    ua = ["-A", user_agent] if user_agent else []
    if head:
        cmd = [curl, "-sS", "-I", "-o", "/dev/null", "-w", "%{http_code} %{time_total}",
               "--max-time", str(int(timeout)), "-L", *ua, url]
    else:
        # HEAD 被拒时的兜底：Range GET 少量字节
        cmd = [curl, "-sS", "-o", "/dev/null", "-r", "0-1023",
               "-w", "%{http_code} %{time_total}",
               "--max-time", str(int(timeout)), "-L", *ua, url]
    code, out = _run(cmd, timeout + 5)
    parts = (out or "").strip().split()
    if code == 0 and len(parts) >= 2:
        return parts[0], float(parts[1])
    if code == 0 and parts:
        return parts[0], 9999.0
    return "000", 9999.0


def layer1_http(cfg, url):
    """第一层：HTTP 状态码必须为 200/302。"""
    curl = cfg.get("validate", "curl_path", "curl")
    t = cfg.getfloat("validate", "http_timeout", 5)
    status, elapsed = _curl_status(curl, url, t, head=True, user_agent=cfg.user_agent)
    if status not in ("200", "302"):
        # 很多流服务器拒绝 HEAD（403/405）但 GET 正常，兜底再判
        status2, elapsed2 = _curl_status(curl, url, t, head=False, user_agent=cfg.user_agent)
        if status2 in ("200", "206", "302"):
            status, elapsed = ("200" if status2 == "206" else status2), elapsed2
    if status in ("200", "302"):
        return True, elapsed, status, ""
    return False, elapsed, status, f"L1 未通过: HTTP {status}"


def layer2_probe(cfg, url):
    """第二层：ffprobe 必须返回 codec_name。"""
    ffprobe = cfg.get("validate", "ffprobe_path", "ffprobe")
    timeout = int(cfg.getfloat("validate", "http_timeout", 5)
                  + cfg.getfloat("validate", "probe_seconds", 5) + 15)
    cmd = [ffprobe, "-v", "error", "-user_agent", cfg.user_agent,
           "-show_entries", "stream=codec_name,width,height", "-of", "json", url]
    code, out = _run(cmd, timeout)
    if code != 0:
        return False, None, None, None, f"L2 未通过: ffprobe rc={code} {out[:200]}"
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return False, None, None, None, "L2 未通过: ffprobe 输出非 JSON（疑为 HTML 伪流）"
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_name")), None)
    if not video:
        return False, None, None, None, "L2 未通过: 无 codec 信息"
    return True, video.get("codec_name"), video.get("width"), video.get("height"), ""


def layer3_play(cfg, url):
    """第三层：ffmpeg 实际拉流无报错退出。"""
    ffmpeg = cfg.get("validate", "ffmpeg_path", "ffmpeg")
    secs = int(cfg.getfloat("validate", "probe_seconds", 5))
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
           "-user_agent", cfg.user_agent, "-i", url,
           "-t", str(secs), "-f", "null", "-"]
    code, out = _run(cmd, secs + 20)
    if code != 0:
        return False, f"L3 未通过: ffmpeg rc={code} {(out or '')[:200]}"
    return True, ""


# 分组候选配额默认值（总和 = max_candidates 默认 3000）：
# 央视/卫视/地方台/港澳台合计 2400（80%）优先多留，国际组上限 250。
# 可在 config.ini [validate] group_candidate_quotas 覆盖，格式 "央视:500,卫视:500,..."。
DEFAULT_GROUP_QUOTAS = {
    "央视": 500, "卫视": 500, "地方台": 900, "港澳台": 500,
    "体育": 150, "纪录": 100, "少儿": 100, "国际": 250, "其他": 0,
}


def _group_quotas(cfg):
    quotas = dict(DEFAULT_GROUP_QUOTAS)
    raw = cfg.get("validate", "group_candidate_quotas", "") or ""
    for part in raw.split(","):
        name, sep, num = part.partition(":")
        if sep and name.strip():
            try:
                quotas[name.strip()] = max(0, int(num.strip()))
            except ValueError:
                pass
    return quotas


def validate_one(cfg, url):
    """三层串联验证，返回结果 dict。"""
    ok1, elapsed, status, err1 = layer1_http(cfg, url)
    if not ok1:
        geo = bool(GEO_PAT.search(err1)) or status == "403"
        return {"url": url, "ok": False, "reason": err1, "response_ms": round(elapsed * 1000, 1),
                "http_status": status, "codec": None, "width": None, "height": None,
                "geo_blocked": geo}
    ok2, codec, width, height, err2 = layer2_probe(cfg, url)
    if not ok2:
        return {"url": url, "ok": False, "reason": err2, "response_ms": round(elapsed * 1000, 1),
                "http_status": status, "codec": None, "width": None, "height": None,
                "geo_blocked": bool(GEO_PAT.search(err2))}
    ok3, err3 = layer3_play(cfg, url)
    if not ok3:
        return {"url": url, "ok": False, "reason": err3, "response_ms": round(elapsed * 1000, 1),
                "http_status": status, "codec": codec, "width": width, "height": height,
                "geo_blocked": bool(GEO_PAT.search(err3))}
    return {"url": url, "ok": True, "reason": "", "response_ms": round(elapsed * 1000, 1),
            "http_status": status, "codec": codec, "width": width, "height": height,
            "geo_blocked": False}


def select_candidates(channels, groups, quotas, max_candidates):
    """按分组配额截取候选，返回 (picked, dist)。

    组内逐轮取每频道第 1/2/… 条候选（频道少时自动多验备份源）；
    第一轮各组配额内取，第二轮剩余名额按分组优先级再分配
    （优先组先补备份，最后才轮到国际/其他）。
    """
    queues = {}
    for group in groups:
        # 频道按候选源数量降序（源多的多为主流频道），避免名称变体/冷门频道
        # 按字母序挤占配额；优先分组先锁定配额/3 个频道深验多源备份
        # （每频道最多验 3 条与 keep_per_channel 对齐），其余频道排在队列尾部，
        # 配额有剩余时第二轮再分配仍可覆盖。
        members = sorted(
            ((canon, ch) for canon, ch in channels.items()
             if ch.get("group", "其他") == group),
            key=lambda kv: (-len(kv[1].get("candidates", [])),
                            common.natural_key(kv[0])))
        quota = quotas.get(group, 0)
        if group in ("央视", "卫视", "地方台", "港澳台") and quota > 0:
            breadth = max(1, -(-quota // 3))
            primary, rest_members = members[:breadth], members[breadth:]
        else:
            primary, rest_members = members, []
        queue = []
        # 优先组主池先验每频道前 3 条，其余频道次之，主池第 4 条以后排最后
        # （配额再分配时才轮到，避免单频道独占名额）
        pools = ((primary, 0, 3), (rest_members, 0, None), (primary, 3, None)) \
            if rest_members else ((primary, 0, None),)
        for pool, depth_start, depth_end in pools:
            depth = depth_start
            while depth_end is None or depth < depth_end:
                progressed = False
                for canon, ch in pool:
                    cands = ch.get("candidates", [])
                    if depth < len(cands):
                        queue.append((canon, ch, cands[depth]))
                        progressed = True
                if not progressed:
                    break
                depth += 1
        queues[group] = queue
    # 未在配置分组中的频道并入"其他"队列尾部，避免整批丢失
    known = set(groups)
    for canon, ch in sorted(channels.items(), key=lambda kv: kv[0]):
        if ch.get("group", "其他") not in known:
            queues.setdefault("其他", []).extend(
                (canon, ch, c) for c in ch.get("candidates", []))
    picked, taken = [], {g: 0 for g in queues}
    for group in groups:  # 第一轮：各组配额内
        take = min(quotas.get(group, 0), len(queues.get(group, [])),
                   max_candidates - len(picked))
        if take > 0:
            picked.extend(queues[group][:take])
            taken[group] = take
    for group in groups:  # 第二轮：剩余名额按优先级再分配
        if len(picked) >= max_candidates:
            break
        rest = queues.get(group, [])[taken.get(group, 0):]
        take = min(len(rest), max_candidates - len(picked))
        if take > 0:
            picked.extend(rest[:take])
            taken[group] = taken.get(group, 0) + take
    dist = {g: taken[g] for g in groups if taken.get(g)}
    return picked, dist


def main() -> int:
    ap = argparse.ArgumentParser(description="IPTV 流级验证（模块 D）")
    ap.add_argument("--workers", type=int, default=None, help="并发线程数（默认 config.ini）")
    ap.add_argument("--dry-run", action="store_true", help="只输出验证统计，不写最终 validated 产物")
    ap.add_argument("--group", default=None, help="按组运行，只验证该组候选")
    args = ap.parse_args()

    cfg = common.load_config()
    group = None
    if args.group:
        group = args.group if args.group in cfg.groups else common.group_from_slug(cfg, args.group)
        if not group:
            print(f"未知分组: {args.group}（可选 {cfg.groups}）")
            return 2
    workers = args.workers or cfg.getint("validate", "workers", 20)
    log = common.setup_logger("validate", common.LOG_DIR / f"verify_{common.today_str(cfg)}.log")
    log.info("==== 流级验证启动（workers=%d） ====", workers)

    dedup = common.read_json(common.tmp_path("dedup_streams.json", group), {})
    channels = dedup.get("channels", {}) if isinstance(dedup, dict) else {}
    if not channels:
        log.warning("去重产物为空，无候选可验证")

    # 展平候选，附带所属频道键（非公网地址直接丢弃，不进入验证）
    tasks = []  # (canonical, channel, candidate)
    dropped_nonpublic = 0
    for canon, ch in channels.items():
        for cand in ch.get("candidates", []):
            if not common.is_public_url(cand.get("url", "")):
                dropped_nonpublic += 1
                continue
            tasks.append((canon, ch, cand))
    if dropped_nonpublic:
        log.info("非公网候选地址丢弃 %d 条", dropped_nonpublic)
    # 候选总量上限：按分组配额截取（央视/卫视/地方台/港澳台优先多留，
    # 国际组设上限避免占满名额），组内逐轮取每频道第 1/2/… 条候选，
    # 优先分组频道少时自动多验备份源；某组配额用不完时，剩余名额按
    # 分组优先级顺序再分配给其余分组（优先组先补备份，最后才轮到国际/其他）
    if group:
        # 按组：候选上限用该组配额（其他组配额为 0 时给 150）；
        # 每组频道数不设上限（max_channels_per_group=0），验证通过多少保留多少
        max_candidates = _group_quotas(cfg).get(group, 0) or 150
    else:
        max_candidates = cfg.getint("validate", "max_candidates", 3000)
    if max_candidates > 0 and len(tasks) > max_candidates:
        picked, dist = select_candidates(
            channels, cfg.groups, _group_quotas(cfg), max_candidates)
        log.info("候选超上限 %d，本批按分组配额截取 %d 条，分布 %s",
                 max_candidates, len(picked), dist)
        tasks = picked
    log.info("待验证候选 %d 条（%d 个频道）", len(tasks), len(channels))

    results = {}
    if tasks:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(validate_one, cfg, c.get("url", "")): (canon, ch, c)
                       for canon, ch, c in tasks}
            done = 0
            for fut in as_completed(futures):
                canon, ch, cand = futures[fut]
                try:
                    res = fut.result()
                except Exception as e:  # 单条验证异常不得中断整体
                    res = {"url": cand.get("url", ""), "ok": False, "reason": f"验证异常: {e}",
                           "response_ms": 9999.0, "http_status": None, "codec": None,
                           "width": None, "height": None, "geo_blocked": False}
                results[res["url"]] = res
                done += 1
                if done % 50 == 0:
                    log.info("验证进度 %d/%d", done, len(tasks))

    # ---- 按频道聚合整理：同 URL 去重（全局只留一条）、同频道多源相邻、
    # 频道内按响应时间升序、每频道保留最快前 keep 条（容灾）；
    # 频道按分组优先级 + 名称自然排序，输出顺序稳定不散落 ----
    keep = cfg.getint("dedup", "keep_per_channel", 3)
    group_rank = {g: i for i, g in enumerate(cfg.groups)}
    ordered_channels = sorted(
        channels.items(),
        key=lambda kv: (group_rank.get(kv[1].get("group", "其他"), 99),
                        common.natural_key(kv[0])))
    groups_out = {}
    passed = failed = 0
    seen_url_keys = set()
    for canon, ch in ordered_channels:
        passed_list = []
        for cand in ch.get("candidates", []):
            res = results.get(cand.get("url", ""))
            if res and res.get("ok"):
                passed_list.append({
                    "canonical": canon,
                    "display": cand.get("names", [canon])[0] if cand.get("names") else canon,
                    "url": cand["url"],
                    "tvg_id": ch.get("tvg_id", ""),
                    "group": ch.get("group", "其他"),
                    "response_ms": res.get("response_ms"),
                    "codec": res.get("codec"),
                    "width": res.get("width"),
                    "height": res.get("height"),
                    "geo_blocked": res.get("geo_blocked"),
                    "source_repo": cand.get("source_repo", ""),
                    "source_playlist": cand.get("source_playlist", ""),
                    "fixed": bool(cand.get("fixed")),
                })
        passed += len(passed_list)
        trimmed = common.aggregate_entries(passed_list, keep, seen_url_keys)
        if trimmed:
            groups_out.setdefault(trimmed[0]["group"], []).extend(trimmed)
    # 组内再聚合排序一次，确保同频道条目相邻（防御上游顺序变化）
    seen_url_keys = set()
    for gname in cfg.groups:  # 勿用 group 作循环变量，会覆盖 --group 参数
        if gname in groups_out:
            groups_out[gname] = common.aggregate_entries(
                groups_out[gname], keep, seen_url_keys)

    # 每组频道数上限（按最佳响应时间/源数量排序截取）
    for g in list(groups_out):
        before = len({e["canonical"] for e in groups_out[g]})
        groups_out[g] = common.limit_group_channels(
            groups_out[g], cfg.max_channels_per_group)
        after = len({e["canonical"] for e in groups_out[g]})
        if before != after:
            log.info("分组[%s]频道数 %d -> %d（上限 %d）", g, before, after,
                     cfg.max_channels_per_group)
    kept_entries = sum(len(v) for v in groups_out.values())
    kept_channel_count = len({e["canonical"] for v in groups_out.values() for e in v})
    failed = len(results) - passed  # 只统计本批实际验证过的（截取未验证的不算失败）
    validated = {
        "generated_at": common.now_iso(cfg),
        "stats": {"validated": passed, "failed": failed,
                  "kept_channels": kept_entries,
                  "channels": kept_channel_count,
                  "workers": workers, "keep_per_channel": keep},
        "groups": groups_out,
    }
    fixed_kept = sum(1 for v in groups_out.values() for e in v if e.get("fixed"))
    log.info("固定源保留 %d 条", fixed_kept)
    log.info("聚合去重：保留 %d 条 / %d 个频道（平均 %.2f 源/频道，每频道上限 %d）",
             kept_entries, kept_channel_count,
             kept_entries / kept_channel_count if kept_channel_count else 0, keep)

    # 源健康度（供淘汰层使用）
    source_health = {}
    fetch_status = common.read_json(common.tmp_path("fetch_status.json", group), {})
    for canon, ch in channels.items():
        for cand in ch.get("candidates", []):
            repo = cand.get("source_repo", "") or "?"
            h = source_health.setdefault(repo, {"streams": 0, "valid": 0, "invalid": 0})
            h["streams"] += 1
            res = results.get(cand.get("url", ""))
            if res and res.get("ok"):
                h["valid"] += 1
            else:
                h["invalid"] += 1
    for url, st in fetch_status.items():
        repo = f"url::{url}"
        h = source_health.setdefault(repo, {"streams": 0, "valid": 0, "invalid": 0})
        h["fetch_ok"] = st.get("ok", False)

    if args.dry_run:
        log.info("dry-run：验证完成 通过 %d / 失败 %d，保留频道条目 %d（不写 validated 产物）",
                 passed, failed, validated["stats"]["kept_channels"])
    else:
        common.write_json(common.tmp_path("validation_results.json", group), results)
        common.write_json(common.tmp_path("validated_streams.json", group), validated)
        common.write_json(common.tmp_path("source_health.json", group), source_health)
        log.info("验证完成：通过 %d / 失败 %d；保留频道条目 %d；写入 validated_streams.json",
                 passed, failed, validated["stats"]["kept_channels"])
    common.append_update_log(cfg, f"[validate] passed={passed} failed={failed} kept={validated['stats']['kept_channels']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
