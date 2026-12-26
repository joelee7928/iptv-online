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
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common
import generate_m3u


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
    for group in cfg.groups:
        generate_m3u._write(common.OUTPUT_DIR / cfg.group_file(group),
                            generate_m3u.build_m3u(cfg, validated, only_group=group), log)
        entries = aggregated.get(group) or []
        log.info("输出[%s] %s：%d 条 / %d 个频道", group, cfg.group_file(group),
                 len(entries), len({e.get("canonical") for e in entries}))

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

    log.info("固定源保留 %d 条",
             sum(1 for v in aggregated.values() for e in v if e.get("fixed")))
    total = sum(len(v) for v in aggregated.values())
    channels = len({e.get("canonical") for v in aggregated.values() for e in v})
    log.info("==== 汇总完成：总表 %d 条 / %d 个频道 ====", total, channels)
    common.append_update_log(cfg, f"[merge] entries={total} channels={channels}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
