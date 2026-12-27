#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""merge_groups.py — 汇总各组产物，生成总表与每组文件。

输入：各组产物目录（--input-dir，递归查找）中的
  validated-<slug>.json / registry-<slug>.json /
  fetch_status-<slug>.json / source_health-<slug>.json
输出：
  output/iptv.m3u、output/iptv.txt 总表（按分组顺序、频道聚合去重，
  每组频道数不设上限）
  output/<group>.m3u 每组文件
  sources/registry.json 合并各组新准入源
  output/tmp/fetch_status.json、source_health.json 合并供淘汰层使用

某组产物缺失或为空时，用仓库现有该组 m3u 文件兜底，不拖垮总输出。
用法：python scripts/merge_groups.py [--input-dir artifacts]
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common
import fetch_sources
import generate_m3u
import validate_streams

# 自动新分组验证候选上限（防固定源大分组拖垮 merge；输出频道数不设上限）
EXTRA_GROUP_CANDIDATE_CAP = 150
EXTRA_TOTAL_CANDIDATE_CAP = 1000
# 新分组频道若已在这些优先组中，保留优先组位置，不迁移
_PRIORITY_GROUPS = ("央视", "卫视", "港澳台", "体育", "纪录", "少儿")


def _fixed_extra_groups(cfg, log, groups_out):
    """固定源新分组处理：同义分组已由各组 matrix 处理，这里只处理
    output 现有分组没有的 group-title，自动建组并入总表。

    固定源走缓存条件请求/不重试/非公网与组播过滤，正常三层验证。
    新分组频道若已在地方台/国际/其他中，迁移到新分组避免总表重复频道；
    已在优先组中的保留原位置。
    返回 {新分组: [条目]}，并就地迁移 groups_out。
    """
    fixed_urls = [u for u in cfg.fixed_sources if common.is_public_url(u)]
    if not fixed_urls:
        return {}
    cache = common.PlaylistCache(cfg)
    # (group, canonical) -> [候选条目]
    by_channel = defaultdict(list)
    seen_url_keys = set()
    fetched_counts = {}
    for url in fixed_urls:
        items, state = fetch_sources.fetch_one_playlist(
            cfg, common.build_session(cfg), log, url, cache=cache)
        fetched_counts[url] = len(items or [])
        log.info("固定源新分组检查 %s：%s，%d 条", url, state, len(items or []))
        for it in items or []:
            stream_url = (it.get("url") or "").strip()
            if not stream_url or not common.is_public_url(stream_url):
                continue
            attrs = it.get("attributes") or {}
            raw_group = attrs.get("group-title") or it.get("group") or ""
            group = common.normalize_source_group(raw_group)
            if not group or group in cfg.groups:
                continue
            key = common.url_key(stream_url)
            if key in seen_url_keys:
                continue
            seen_url_keys.add(key)
            canon = common.canonical_channel(it.get("name", ""))
            if not canon:
                continue
            by_channel[(group, canon)].append({
                "canonical": canon,
                "display": it.get("name") or canon,
                "url": stream_url,
                "tvg_id": attrs.get("tvg-id", "") or common.tvg_id_for(canon),
                "group": group,
                "source_repo": "fixed",
                "source_playlist": url,
                "fixed": True,
            })
    cache.save()
    if not by_channel:
        log.info("固定源无新分组")
        return {}

    # 候选截取：每组按频道候选数排序逐轮取，总量封顶
    per_group = defaultdict(list)
    for (group, canon), cands in by_channel.items():
        per_group[group].append((canon, cands))
    per_group_picked = {}
    for group in sorted(per_group):
        members = sorted(per_group[group],
                           key=lambda kv: (-len(kv[1]), common.natural_key(kv[0])))
        picked, depth = [], 0
        # 每频道最多验 3 条（与保留上限对齐），避免单频道独占名额
        while depth < 3 and len(picked) < EXTRA_GROUP_CANDIDATE_CAP:
            progressed = False
            for canon, cands in members:
                if depth < len(cands) and len(picked) < EXTRA_GROUP_CANDIDATE_CAP:
                    picked.append(cands[depth])
                    progressed = True
            if not progressed:
                break
            depth += 1
        per_group_picked[group] = picked
        log.info("新分组[%s]候选 %d 个频道，取 %d 条验证",
                 group, len(members), len(picked))
    # 总量封顶时各组轮询公平分配，避免排序靠后的组被整组截掉
    tasks, idx = [], 0
    while len(tasks) < EXTRA_TOTAL_CANDIDATE_CAP:
        progressed = False
        for group in sorted(per_group_picked):
            picked = per_group_picked[group]
            if idx < len(picked) and len(tasks) < EXTRA_TOTAL_CANDIDATE_CAP:
                tasks.append(picked[idx])
                progressed = True
        if not progressed:
            break
        idx += 1

    results = {}
    workers = max(1, cfg.getint("validate", "workers", 20))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(validate_streams.validate_one, cfg, t["url"]): t
                   for t in tasks}
        for fut in as_completed(futures):
            task = futures[fut]
            try:
                res = fut.result()
            except Exception as e:
                res = {"url": task["url"], "ok": False, "reason": str(e),
                       "response_ms": 9999.0}
            results[task["url"]] = res

    keep = cfg.getint("dedup", "keep_per_channel", 3)
    passed = defaultdict(list)
    for task in tasks:
        res = results.get(task["url"]) or {}
        if res.get("ok"):
            passed[task["group"]].append(
                {**task, "response_ms": res.get("response_ms"),
                 "codec": res.get("codec"), "width": res.get("width"),
                 "height": res.get("height"), "geo_blocked": res.get("geo_blocked")})

    existing_url_keys = {common.url_key(e.get("url", ""))
                         for entries in groups_out.values() for e in entries}
    existing_channel_group = {}
    for gname, entries in groups_out.items():
        for e in entries:
            existing_channel_group.setdefault(e.get("canonical"), gname)

    extra_out = {}
    for group in sorted(passed):
        entries = [e for e in passed[group]
                   if common.url_key(e["url"]) not in existing_url_keys]
        entries = common.aggregate_entries(entries, keep)
        # 按频道决定迁移/保留优先组
        final, moved = [], set()
        for e in entries:
            canon = e.get("canonical")
            cur = existing_channel_group.get(canon)
            if cur and cur in _PRIORITY_GROUPS:
                continue
            final.append(e)
            if cur:
                moved.add(canon)
        for canon in moved:
            for gname in list(groups_out):
                groups_out[gname] = [e for e in groups_out[gname]
                                      if e.get("canonical") != canon]
                if not groups_out[gname]:
                    del groups_out[gname]
        if final:
            extra_out[group] = final
            log.info("新分组[%s]验证保留 %d 条 / %d 个频道（迁移 %d 个频道）",
                     group, len(final),
                     len({e.get("canonical") for e in final}), len(moved))
    return extra_out


def _find(input_dir: Path, name: str):
    direct = input_dir / name
    if direct.exists():
        return direct
    hits = sorted(input_dir.rglob(name)) if input_dir.exists() else []
    return hits[0] if hits else None


def _fallback_entries(cfg, group, path=None):
    """组产物缺失/为空时，解析组 m3u 文件兜底（默认现有 output/<group>.m3u）。"""
    path = Path(path) if path else common.OUTPUT_DIR / cfg.group_file(group)
    if not path.exists():
        return []
    entries = []
    for it in common.parse_m3u(path.read_text(encoding="utf-8", errors="replace")):
        url = (it.get("url") or "").strip()
        if not url or not common.is_public_url(url):
            continue
        attrs = it.get("attributes") or {}
        canon = attrs.get("tvg-name") or common.canonical_channel(it.get("name", ""))
        if not canon:
            continue
        entries.append({
            "canonical": canon,
            "display": it.get("name") or canon,
            "url": url,
            "tvg_id": attrs.get("tvg-id", "") or common.tvg_id_for(canon),
            "group": group,
            "response_ms": 9999.0,
        })
    return entries


def main() -> int:
    ap = argparse.ArgumentParser(description="汇总各组产物")
    ap.add_argument("--input-dir", default="artifacts", help="各组产物目录")
    args = ap.parse_args()

    cfg = common.load_config()
    log = common.setup_logger("merge", common.LOG_DIR / f"merge_{common.today_str(cfg)}.log")
    input_dir = Path(args.input_dir)
    if not input_dir.is_absolute():
        input_dir = common.BASE_DIR / input_dir
    log.info("==== 汇总启动 input_dir=%s ====", input_dir)

    groups_out = {}
    registry_fragments = []
    fetch_status, source_health = {}, {}
    for group in cfg.groups:
        slug = common.group_slug(group)
        entries, origin = [], "missing"
        path = _find(input_dir, f"validated-{slug}.json")
        if path:
            validated = common.read_json(path, {})
            entries = (validated.get("groups") or {}).get(group) or []
            origin = "artifact" if entries else "empty-artifact"
        if not entries:
            art_m3u = _find(input_dir, cfg.group_file(group))
            if art_m3u:
                entries = _fallback_entries(cfg, group, art_m3u)
                origin = "fallback-artifact-m3u" if entries else origin
        if not entries:
            entries = _fallback_entries(cfg, group)
            origin = "fallback-existing" if entries else origin
        if entries:
            groups_out[group] = entries
        channels = len({e.get("canonical") for e in entries})
        log.info("分组[%s] %s：%d 条 / %d 个频道", group, origin, len(entries), channels)

        frag_path = _find(input_dir, f"registry-{slug}.json")
        if frag_path:
            frag = common.read_json(frag_path, [])
            if isinstance(frag, list):
                registry_fragments.extend(frag)
        fs_path = _find(input_dir, f"fetch_status-{slug}.json")
        if fs_path:
            data = common.read_json(fs_path, {})
            if isinstance(data, dict):
                fetch_status.update(data)
        sh_path = _find(input_dir, f"source_health-{slug}.json")
        if sh_path:
            data = common.read_json(sh_path, {})
            if isinstance(data, dict):
                for repo, h in data.items():
                    cur = source_health.setdefault(
                        repo, {"streams": 0, "valid": 0, "invalid": 0})
                    for k in ("streams", "valid", "invalid"):
                        cur[k] = cur.get(k, 0) + (h.get(k, 0) or 0)
                    if "fetch_ok" in h:
                        cur["fetch_ok"] = h["fetch_ok"]

    # 固定源新分组（output 现有分组没有的）自动建组并入
    try:
        groups_out.update(_fixed_extra_groups(cfg, log, groups_out))
    except Exception as e:  # 新分组处理失败不拖垮总输出
        log.warning("固定源新分组处理失败，跳过: %s", e)

    validated = {
        "generated_at": common.now_iso(cfg),
        "stats": {"keep_per_channel": cfg.getint("dedup", "keep_per_channel", 3)},
        "groups": groups_out,
    }
    common.write_json(common.TMP_DIR / "validated_streams.json", validated)
    common.write_json(common.TMP_DIR / "fetch_status.json", fetch_status)
    common.write_json(common.TMP_DIR / "source_health.json", source_health)

    # 生成总表 + 每组文件（聚合去重在 generate 内统一处理）
    generate_m3u._write(
        common.OUTPUT_DIR / cfg.get("output", "m3u_filename", "iptv.m3u"),
        generate_m3u.build_m3u(cfg, validated), log)
    generate_m3u._write(
        common.OUTPUT_DIR / cfg.get("output", "txt_filename", "iptv.txt"),
        generate_m3u.build_txt(cfg, validated), log)
    aggregated = generate_m3u._aggregated_groups(cfg, validated)
    files = common.group_files_map(cfg, aggregated.keys())
    for group, fname in files.items():
        generate_m3u._write(common.OUTPUT_DIR / fname,
                            generate_m3u.build_m3u(cfg, validated, only_group=group), log)
        entries = aggregated.get(group) or []
        log.info("输出[%s] %s：%d 条 / %d 个频道", group, fname,
                 len(entries), len({e.get("canonical") for e in entries}))
    # 清理已消失的自动分组旧文件（output 下非总表/非已知组文件的 m3u）
    known_files = set(files.values()) | {
        cfg.get("output", "m3u_filename", "iptv.m3u"),
        *(cfg.group_file(g) for g in cfg.groups)}
    for stale in sorted(common.OUTPUT_DIR.glob("*.m3u")):
        if stale.name not in known_files:
            stale.unlink()
            log.info("清理已消失分组文件 %s", stale.name)

    # 合并各组新准入源进 registry（按 playlist_url 去重）
    registry = common.read_json(common.REGISTRY_FILE, [])
    if not isinstance(registry, list):
        registry = []
    known = {e.get("playlist_url") for e in registry}
    added = [e for e in registry_fragments
             if e.get("playlist_url") and e["playlist_url"] not in known
             and common.is_public_url(e["playlist_url"])]
    if added:
        common.write_json(common.REGISTRY_FILE, registry + added)
    log.info("registry 合并：新增 %d 条，总源数 %d", len(added), len(registry) + len(added))

    fixed_by_source = Counter(
        e.get("source_playlist", "") for v in aggregated.values()
        for e in v if e.get("fixed"))
    log.info("固定源保留 %d 条，按源 %s",
             sum(fixed_by_source.values()), dict(fixed_by_source))
    total = sum(len(v) for v in aggregated.values())
    channels = len({e.get("canonical") for v in aggregated.values() for e in v})
    log.info("==== 汇总完成：总表 %d 条 / %d 个频道 ====", total, channels)
    common.append_update_log(cfg, f"[merge] entries={total} channels={channels}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
