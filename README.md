# iptv-online · IPTV 直播源自主发现与更新引擎

> 每天凌晨 2:00（北京时间）自动执行：**全网动态发现 → 抓取 → 去重 → 三层真实验证 → 淘汰回访 → 生成 M3U → 自动提交回 Gitee 仓库**。全程无人工干预，无预置固定源清单。

## 最终订阅地址（raw 直链，播放器可直接订阅）

仓库每次更新后，播放器拉取同一 URL 即自动获得最新内容。Gitee（主）+ GitHub（镜像）双地址，任选其一：

```text
Gitee  主仓库 M3U : https://gitee.com/joelee7928/iptv-online/raw/master/output/iptv.m3u
Gitee  主仓库 TXT : https://gitee.com/joelee7928/iptv-online/raw/master/output/iptv.txt
GitHub 镜像   M3U : https://raw.githubusercontent.com/joelee7928/iptv-online/main/output/iptv.m3u
GitHub 镜像   TXT : https://raw.githubusercontent.com/joelee7928/iptv-online/main/output/iptv.txt
```

> GitHub 仓库由 GitHub Actions 流水线（每日北京 02:00，`.github/workflows/daily-update.yml`）自动更新；Gitee 侧另有 Gitee Go 流水线。默认分支：Gitee `master` / GitHub `main`。

播放器直接添加上述地址为订阅源即可。**延迟越低排名越靠前**——输出按频道聚合多源并去重（同一 URL 只留一条，频道名 HD/繁简/CCTV 别名归一后合并），同频道多源相邻排列、频道内按延迟升序，每频道保留验证通过且响应最快的前 3 条互为容灾备份。

频道按 **央视 → 卫视 → 地方台 → 港澳台 → 体育 → 纪录 → 少儿 → 国际 → 其他** 分组排序；每批 3000 条验证候选按分组配额截取（央视 500 / 卫视 500 / 地方台 900 / 港澳台 500 / 体育 150 / 纪录 100 / 少儿 100 / 国际 250），央视、卫视、地方台、港澳台优先多留，国际组设上限避免占满名额（配额见 `config.ini` 的 `group_candidate_quotas`，某组用不完的名额按优先级再分配）。

## 工作原理

```text
发现层(discover_sources.py)   渠道1 GitHub Search API（主渠道，中文关键词查询优先：
                              央视/卫视/地方台/港澳台/体育/咪咕，候选按关键词命中打分排序准入）
       │                     渠道2 递归裂变（README 互链/m3u 直链，深度≤2）
       │                     渠道3 Awesome 元列表挖掘（seeds.json，深挖一层）
       │                     渠道4 DuckDuckGo 搜索引擎兜底（失败静默跳过）
       ▼
抓取层(fetch_sources.py)      并发下载 registry 中所有未淘汰源的 m3u + sources/local/ 本地补充
       ▼
去重引擎(deduplicate.py)      URL 归一化 + 频道名归一化（别名映射）双重去重
       ▼
验证层(validate_streams.py)   L1 curl 状态码 → L2 ffprobe 码流探测 → L3 ffmpeg 真实播放
       ▼
淘汰层(retire_sources.py)     按本轮验证健康度更新 last_verified/consecutive_failures，墓地回访复活
       ▼
生成器(generate_m3u.py)       output/iptv.m3u + output/iptv.txt（UTF-8 无 BOM）
       ▼
推送(push_to_gitee.sh)        空变更跳过，有变更自动提交推送到 Gitee
```

**设计红线**：代码与 `seeds.json` 中不硬编码任何具体 IPTV 源地址；`seeds.json` 只允许 awesome-iptv 类元列表仓库（引路用）。所有具体源均由发现层在运行时动态获得、准入、验证。

## registry.json 字段说明

| 字段 | 含义 |
| --- | --- |
| `source_repo` | 来源仓库 `owner/repo`；本地补充为 `local`；裸直链为空 |
| `playlist_url` | 播放列表 raw 直链（去重主键） |
| `discovered_via` | 发现渠道：`github_search` / `recursive` / `awesome` / `search_engine` / `graveyard_revisit` |
| `discovered_at` | 发现时间（ISO 8601，Asia/Shanghai） |
| `stars` / `last_push` | 准入时的 star 数与最近 push 日期 |
| `last_verified` | 最近一次验证出有效流的时间；无则为 `null` |
| `consecutive_failures` | 连续多少天无有效流 |
| `status` | `discovered`（待验证）/ `verified`（健康）/ `revisit`（墓地回访中） |

**淘汰进 `graveyard.json` 时**追加 `retired_at`、`reason`、`last_revisit`、`next_revisit` 字段。

## 淘汰与回访规则

1. 连续 **7 天**（`config.ini: max_consecutive_failures`）无有效流 → 移入墓地；
2. 仓库超过 **90 天**无 push 且无有效流 → 立即淘汰；
3. 墓地源每 **30 天**（`graveyard_revisit_days`）自动回访复检：复活进 registry 参与下一轮抓取验证；
4. 复活源复检仍失败 → 立即返回墓地并顺延 30 天（防抖动）；
5. 准入门槛（发现层）：`stars ≥ 20`（新仓库 7 天内放宽至 ≥ 5）+ push 在 90 天内 + 文件树中存在 `.m3u/.m3u8/.txt`。

## 手动添加

- **本地补充源**：把 `.m3u` 文件丢进 `sources/local/`，下次流水线自动并入（`source_repo=local`）。
- **添加种子（元列表）**：编辑 `sources/seeds.json`，只加 `type=meta_list` 的 awesome 类仓库。**不要**在这里放具体源地址——具体源全部交给运行时发现。

## 部署指引（Gitee Go 流水线）

> 注：GitHub 仓库已启用 Actions 每日流水线（`.github/workflows/daily-update.yml`，每日北京 02:00 自动运行并提交回 `main`，无需额外密钥）；下面的 Gitee Go 为 Gitee 侧的部署方式。

1. **确认代码已推送**到 `gitee.com/joelee7928/iptv-online` 的 `master` 分支（本目录全部文件）。
2. **添加密钥变量**：Gitee 仓库 → 管理 → **流水线 → 设置 → 环境变量/密钥**，新增：
   - `GITEE_PUSH_TOKEN`：私人令牌，**勾选 `projects` 权限**（推送代码必需）；
   - `GITHUB_TOKEN`（可选但强烈推荐）：GitHub 个人令牌，用于 GitHub Search API（认证后 5000 次/小时 vs 匿名 60 次/小时，且避免过早触发限流策略）。
3. **手动触发验证**：仓库 → 流水线 → `daily-iptv-hunt` → **立即执行**，观察日志中七个阶段的输出。
4. 之后每天 **18:00 UTC（北京 02:00）** 自动运行；push 到 master 也会即时触发一次。
5. 推送地址由脚本自动组装：`GITEE_REPO_URL = https://oauth2:<GITEE_PUSH_TOKEN>@gitee.com/joelee7928/iptv-online.git`（无需单独配置）。

## 三条自查命令（阶段 4 验收）

```bash
# ① 发现层每天是否真的搜到新仓库（--dry-run 不触碰验证与推送）
python scripts/discover_sources.py --dry-run

# ② registry 规模与状态分布是否随时间稳步增长
python -c "import json,collections;r=json.load(open('sources/registry.json'));print('总数',len(r));print(collections.Counter(e['status'] for e in r));g=json.load(open('sources/graveyard.json'));print('墓地',len(g))"

# ③ 墓地源是否在 30 天后被回访复检复活
python -c "import json;g=json.load(open('sources/graveyard.json'));[print(e['playlist_url'][:80],'| 下次回访:',e.get('next_revisit')) for e in g[:10]]"
```

预期：① 每天 `new=...` > 0；② `verified` 随日期单调增长、`discovered` 有进有出；③ 每次运行后在仓库提交里能看到 `retired_today=0 revived=N` 的流水记录（`output/log/update_YYYYMMDD.log`）。

## 故障排查表

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 发现层新源为 0，日志提示"配额耗尽" | 未配置 `GITHUB_TOKEN`，Search API 匿名配额仅 10 次/分钟 | 配置 `GITHUB_TOKEN`；配额耗尽时脚本等待重置或停止本渠道 |
| 验证大量失败，`reason=L2 ffprobe rc=127` | 运行环境缺 ffmpeg | 流水线已内置 `apt-get install ffmpeg`；本机运行需先装 ffmpeg |
| 推送失败，退出码 128/403 | 令牌无 `projects` 权限或写错仓库地址 | 重新签发令牌（勾选 projects），检查 `GITEE_REPO_SLUG` |
| 推送提示 non-fast-forward | 远端有手动提交 | 脚本已自动 fetch+rebase 重试一次；仍失败则手动 `git pull --rebase` 后重跑 |
| m3u 头部显示"本批次无有效源" | 全网候选均未通过三层验证或流暂时全挂 | 正常保护机制；连续多日出现时检查验证环境（ffmpeg 版本/网络出口） |
| 播放器拉取 404 | 仓库分支不是 master 或文件未提交 | 确认 `output/iptv.m3u` 已入库、订阅地址分支与 `BRANCH` 一致 |
| 某频道全部消失 | 该频道源连续 7 天失效进墓地 | 等 30 天自动回访，或把当地可用源按格式放进 `sources/local/` |

## 推荐播放器壳子（兼容性优先）

| 壳子 | 平台 | 订阅方式 |
| --- | --- | --- |
| **TVBox / FongMi（蜂蜜）** | Android TV / 手机 | 配置 → 首页源 → 粘贴 raw m3u 链接 |
| **APTV** | Android TV | 添加播放列表 → 粘贴 raw m3u 链接 |
| **TiviMate** | Android TV | 添加播放列表 → 粘贴 raw m3u 链接（EPG 支持最佳，已内置 `url-tvg`） |
| **DIYP / 影视** | 安卓 | 上传/粘贴 txt 或 m3u 直播源 |

> 选择活跃社区维护的大壳子（TVBox 系、APTV、TiviMate），m3u/m3u8 兼容性与多源容错（同频道 3 条备份）发挥最稳。

## 目录结构

```text
├── config.ini                     # 全局配置（并发数/保留条数/淘汰阈值等）
├── requirements.txt
├── sources/
│   ├── seeds.json                 # 冷启动种子（仅 awesome-iptv 类元列表仓库）
│   ├── registry.json              # 动态源注册表（程序自动维护）
│   ├── graveyard.json             # 淘汰源墓地（30 天后自动回访复检）
│   └── local/                     # 本地静态补充 m3u（可选，手动放入）
├── scripts/
│   ├── common.py                  # 共享库（配置/日志/HTTP/M3U解析/归一化）
│   ├── discover_sources.py        # 模块 A：发现层（本项目灵魂）
│   ├── retire_sources.py          # 模块 E：淘汰与回访
│   ├── fetch_sources.py           # 模块 B：抓取层
│   ├── deduplicate.py             # 模块 C：去重引擎
│   ├── validate_streams.py        # 模块 D：三层流级验证
│   ├── generate_m3u.py            # 模块 F：M3U 生成器
│   └── push_to_gitee.sh           # 模块 G：推送脚本
├── output/
│   ├── iptv.m3u                   # 最终输出（自动生成）
│   ├── iptv.txt                   # 文本格式（自动生成）
│   ├── log/update_YYYYMMDD.log    # 每日流水账（自动生成）
│   └── tmp/                       # 阶段间中间产物（不入库）
└── .gitee/workflows/daily-update.yml
```

## 重要声明（诚实边界）

- 流的可用性以流水线运行时的验证结果为准：`curl → ffprobe → ffmpeg` 三层验证链与淘汰回访机制，运行结果以每日 `output/log/verify_YYYYMMDD.log` 为准；源站状态随时变化，不保证任一频道长期可播。
- 本项目只做公开播放列表的聚合与格式转换，不内置、不破解、不存储任何内容；请遵守所在地区法律法规使用。

## 开源协议

本项目采用 [MIT 协议](LICENSE) 开源。
