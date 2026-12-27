#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
generate_m3u.py — 模块 F：M3U / TXT 生成器

输入 output/tmp/validated_streams.json（已验证 + 已按响应时间保留前 N 条），
输出：
  output/iptv.m3u  标准 #EXTM3U（含 EPG 地址、台标、分组、生成时间戳，UTF-8 无 BOM）
  output/iptv.txt   DIYP/TVBox 风格 genre 分组文本格式

用法：
  python scripts/generate_m3u.py [--dry-run]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common


def _aggregated_groups(cfg, validated):
    """按配置分组顺序聚合去重：同 URL 全文件只留一条，同频道多源相邻、
    频道内按延迟升序，每频道上限 keep_per_channel。"""
    stats = validated.get("stats", {})
    keep = stats.get("keep_per_channel", 3)
    groups = validated.get("groups", {})
    seen = set()
    out = {}
    for group in common.ordered_groups(cfg, groups.keys()):
        entries = common.aggregate_entries(groups.get(group) or [], keep, seen)
        entries = common.limit_group_channels(entries, cfg.max_channels_per_group)
        if entries:
            out[group] = entries
    return out


def build_m3u(cfg, validated, only_group=None) -> str:
    epg_url = cfg.get("output", "epg_url", "")
    logo_base = cfg.get("output", "logo_base_url", "").strip()
    groups_cfg = [only_group] if only_group else common.ordered_groups(cfg, (validated.get("groups") or {}).keys())
    gen_at = validated.get("generated_at", "")
    stats = validated.get("stats", {})
    groups = _aggregated_groups(cfg, validated)
    total = sum(len(v) for v in groups.values())
    channel_count = len({e.get("canonical") for v in groups.values() for e in v})

    lines = []
    header = '#EXTM3U x-tvg-url="%s" url-tvg="%s"' % (epg_url, epg_url) if epg_url else "#EXTM3U"
    lines.append(header)
    lines.append(f"# 更新时间：{gen_at}")
    lines.append(f"# 频道条目：{total} 条（{channel_count} 个频道，每频道保留最快前 {stats.get('keep_per_channel', 3)} 条）")
    if not groups:
        lines.append("# 本批次无有效源")
        lines.append("")
        return "\n".join(lines)

    for group in groups_cfg:
        entries = groups.get(group)
        if not entries:
            continue
        lines.append("")
        lines.append(f"# ---- {group}（{len(entries)} 条）----")
        for e in entries:
            tvg_id = e.get("tvg_id", "")
            tvg_name = e.get("canonical", "")
            attrs = []
            if tvg_id:
                attrs.append(f'tvg-id="{tvg_id}"')
            attrs.append(f'tvg-name="{tvg_name}"')
            attrs.append(f'group-title="{group}"')
            if logo_base and tvg_id:
                attrs.append(f'tvg-logo="{logo_base.rstrip("/")}/{tvg_id}.png"')
            name = e.get("display") or tvg_name
            lines.append(f"#EXTINF:-1 {' '.join(attrs)},{name}")
            lines.append(e.get("url", ""))
    lines.append("")
    return "\n".join(lines)


def build_txt(cfg, validated) -> str:
    groups_cfg = common.ordered_groups(cfg, (validated.get("groups") or {}).keys())
    groups = _aggregated_groups(cfg, validated)
    lines = []
    for group in groups_cfg:
        entries = groups.get(group)
        if not entries:
            continue
        lines.append(f"{group},#genre#")
        for e in entries:
            name = e.get("display") or e.get("canonical", "")
            lines.append(f"{name},{e.get('url', '')}")
        lines.append("")
    return "\n".join(lines)


def _write(path, content, log):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    tmp.replace(path)
    log.info("已生成 %s（%d 字节）", path, path.stat().st_size)


def main() -> int:
    ap = argparse.ArgumentParser(description="IPTV M3U 生成器（模块 F）")
    ap.add_argument("--dry-run", action="store_true", help="只打印统计，不写 output 文件")
    ap.add_argument("--group", default=None, help="按组运行，只生成该组 m3u 文件")
    args = ap.parse_args()

    cfg = common.load_config()
    group = None
    if args.group:
        group = args.group if args.group in cfg.groups else common.group_from_slug(cfg, args.group)
        if not group:
            print(f"未知分组: {args.group}（可选 {cfg.groups}）")
            return 2
    log = common.setup_logger("generate", common.LOG_DIR / f"generate_{common.today_str(cfg)}.log")
    log.info("==== M3U 生成启动 (group=%s) ====", group or "-")

    validated = common.read_json(common.tmp_path("validated_streams.json", group), {})
    groups = _aggregated_groups(cfg, validated)
    total = sum(len(v) for v in groups.values())
    channel_count = len({e.get("canonical") for v in groups.values() for e in v})
    group_dist = {g: len(v) for g, v in groups.items()}
    log.info("输出：%d 条 / %d 个频道（平均 %.2f 源/频道），分组分布 %s",
             total, channel_count,
             total / channel_count if channel_count else 0, group_dist)

    if group and not groups.get(group):
        log.error("分组[%s]无有效条目，不生成空文件", group)
        return 1
    if args.dry_run:
        log.info("dry-run：不写 output 文件")
    elif group:
        _write(common.OUTPUT_DIR / cfg.group_file(group),
               build_m3u(cfg, validated, only_group=group), log)
    else:
        # 总表 + 每组一个 m3u 文件（每组频道数不设上限）
        _write(common.OUTPUT_DIR / cfg.get("output", "m3u_filename", "iptv.m3u"),
               build_m3u(cfg, validated), log)
        _write(common.OUTPUT_DIR / cfg.get("output", "txt_filename", "iptv.txt"),
               build_txt(cfg, validated), log)
        files = common.group_files_map(cfg, groups.keys())
        for g, fname in files.items():
            _write(common.OUTPUT_DIR / fname,
                   build_m3u(cfg, validated, only_group=g), log)
    common.append_update_log(cfg, f"[generate] entries={total} groups={group_dist}")

    if total == 0:
        log.warning("本批次无任何有效源，m3u 头部已标注")
    return 0


if __name__ == "__main__":
    sys.exit(main())
