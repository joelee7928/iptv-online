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


def build_m3u(cfg, validated) -> str:
    epg_url = cfg.get("output", "epg_url", "")
    logo_base = cfg.get("output", "logo_base_url", "").strip()
    groups_cfg = cfg.groups
    gen_at = validated.get("generated_at", "")
    stats = validated.get("stats", {})
    groups = validated.get("groups", {})

    lines = []
    header = '#EXTM3U x-tvg-url="%s" url-tvg="%s"' % (epg_url, epg_url) if epg_url else "#EXTM3U"
    lines.append(header)
    lines.append(f"# 更新时间：{gen_at}")
    lines.append(f"# 频道条目：{stats.get('kept_channels', 0)} 条（每频道保留最快前 {stats.get('keep_per_channel', 3)} 条）")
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
    groups_cfg = cfg.groups
    groups = validated.get("groups", {})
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


def main() -> int:
    ap = argparse.ArgumentParser(description="IPTV M3U 生成器（模块 F）")
    ap.add_argument("--dry-run", action="store_true", help="只打印统计，不写 output 文件")
    args = ap.parse_args()

    cfg = common.load_config()
    log = common.setup_logger("generate", common.LOG_DIR / f"generate_{common.today_str(cfg)}.log")
    log.info("==== M3U 生成启动 ====")

    validated = common.read_json(common.TMP_DIR / "validated_streams.json", {})
    groups = validated.get("groups", {})
    total = sum(len(v) for v in groups.values())
    group_dist = {g: len(v) for g, v in groups.items()}
    log.info("输入：%d 个频道条目，分组分布 %s", total, group_dist)

    m3u = build_m3u(cfg, validated)
    txt = build_txt(cfg, validated)

    if args.dry_run:
        log.info("dry-run：不写 output 文件")
    else:
        m3u_path = common.OUTPUT_DIR / cfg.get("output", "m3u_filename", "iptv.m3u")
        txt_path = common.OUTPUT_DIR / cfg.get("output", "txt_filename", "iptv.txt")
        # UTF-8 无 BOM
        for path, content in ((m3u_path, m3u), (txt_path, txt)):
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                f.write(content)
            tmp.replace(path)
            log.info("已生成 %s（%d 字节）", path, path.stat().st_size)
    common.append_update_log(cfg, f"[generate] entries={total} groups={group_dist}")

    if total == 0:
        log.warning("本批次无任何有效源，m3u 头部已标注")
    return 0


if __name__ == "__main__":
    sys.exit(main())
