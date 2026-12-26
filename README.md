# iptv-online · IPTV 直播订阅

> 每天凌晨 2:00（北京时间）自动更新订阅文件，播放器拉取同一地址即可获得最新内容。

## 订阅地址（raw 直链，播放器可直接订阅）

Gitee + GitHub 双地址，任选其一：

```text
Gitee  M3U : https://gitee.com/joelee7928/iptv-online/raw/master/output/iptv.m3u
Gitee  TXT : https://gitee.com/joelee7928/iptv-online/raw/master/output/iptv.txt
GitHub M3U : https://raw.githubusercontent.com/joelee7928/iptv-online/main/output/iptv.m3u
GitHub TXT : https://raw.githubusercontent.com/joelee7928/iptv-online/main/output/iptv.txt
```

> GitHub 仓库由 GitHub Actions 流水线（每日北京 02:00，`.github/workflows/daily-update.yml`）自动更新；Gitee 侧另有 Gitee Go 流水线。默认分支：Gitee `master` / GitHub `main`。

## 分组订阅文件

每组一个文件（每组最多 100 个频道），也可只订阅需要的分组：

```text
央视   : https://raw.githubusercontent.com/joelee7928/iptv-online/main/output/cctv.m3u
卫视   : https://raw.githubusercontent.com/joelee7928/iptv-online/main/output/satellite.m3u
地方台 : https://raw.githubusercontent.com/joelee7928/iptv-online/main/output/local.m3u
港澳台 : https://raw.githubusercontent.com/joelee7928/iptv-online/main/output/hmt.m3u
体育   : https://raw.githubusercontent.com/joelee7928/iptv-online/main/output/sports.m3u
纪录   : https://raw.githubusercontent.com/joelee7928/iptv-online/main/output/documentary.m3u
少儿   : https://raw.githubusercontent.com/joelee7928/iptv-online/main/output/kids.m3u
国际   : https://raw.githubusercontent.com/joelee7928/iptv-online/main/output/international.m3u
其他   : https://raw.githubusercontent.com/joelee7928/iptv-online/main/output/other.m3u
```

## 使用方法

播放器直接添加上述地址为订阅源即可。

频道按 **央视 → 卫视 → 地方台 → 港澳台 → 体育 → 纪录 → 少儿 → 国际 → 其他** 分组排序，央视、卫视、地方台、港澳台优先。输出按频道聚合多源并去重（同一 URL 只留一条），同频道多源相邻排列，每频道最多保留 3 条互为容灾备份。

## 推荐播放器

| 播放器 | 平台 | 订阅方式 |
| --- | --- | --- |
| **TVBox / FongMi（蜂蜜）** | Android TV / 手机 | 配置 → 首页源 → 粘贴 raw m3u 链接 |
| **APTV** | Android TV | 添加播放列表 → 粘贴 raw m3u 链接 |
| **TiviMate** | Android TV | 添加播放列表 → 粘贴 raw m3u 链接（EPG 支持最佳，已内置 `url-tvg`） |
| **DIYP / 影视** | 安卓 | 上传/粘贴 txt 或 m3u 直播源 |

## 部署说明

GitHub 仓库已启用 Actions 每日流水线（`.github/workflows/daily-update.yml`，每日北京 02:00 自动运行并提交回 `main`，无需额外密钥），也可手动触发。

Gitee 侧部署：

1. **确认代码已推送**到 `gitee.com/joelee7928/iptv-online` 的 `master` 分支（本目录全部文件）。
2. **添加密钥变量**：Gitee 仓库 → 管理 → **流水线 → 设置 → 环境变量/密钥**，新增 `GITEE_PUSH_TOKEN`：私人令牌，**勾选 `projects` 权限**（推送代码必需）。
3. **手动触发**：仓库 → 流水线 → `daily-iptv-hunt` → **立即执行**。
4. 之后每天 **18:00 UTC（北京 02:00）** 自动运行；push 到 master 也会即时触发一次。
5. 推送地址由脚本自动组装：`GITEE_REPO_URL = https://oauth2:<GITEE_PUSH_TOKEN>@gitee.com/joelee7928/iptv-online.git`（无需单独配置）。

## 故障排查

| 现象 | 处理 |
| --- | --- |
| 播放器拉取 404 | 确认订阅地址与分支无误（GitHub 为 `main`、Gitee 为 `master`），或换另一个地址 |
| 推送失败，退出码 128/403 | 重新签发令牌（勾选 projects），检查仓库地址 |
| 推送提示 non-fast-forward | 手动 `git pull --rebase` 后重跑 |
| 某频道暂时无法播放 | 频道状态随时变化，等待下一次每日更新，或切换同频道其他源 |

## 重要声明

- 频道可用性随时变化，不保证任一频道长期可播。
- 本项目不内置、不破解、不存储任何内容；请遵守所在地区法律法规使用。

## 开源协议

本项目采用 [MIT 协议](LICENSE) 开源。
