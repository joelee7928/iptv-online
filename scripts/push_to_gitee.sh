#!/usr/bin/env bash
# ============================================================
# push_to_gitee.sh — 模块 G：推送脚本
#
# 功能：
#   1. git config 写入 bot 身份；
#   2. 暂存 output/iptv.m3u、output/iptv.txt、sources/registry.json、
#      sources/graveyard.json；
#   3. 空变更检测：无差异时输出"无变更，跳过"并正常退出（避免空提交）；
#   4. 有变更则提交并通过 GITEE_PUSH_TOKEN / GITEE_REPO_URL 推送；
#   5. 推送失败输出详细错误日志（含 git 退出码），先 rebase 重试一次。
#
# 环境变量：
#   GITEE_REPO_URL   完整推送地址（含令牌），例如
#                    https://oauth2:<TOKEN>@gitee.com/<user>/<repo>.git
#   GITEE_PUSH_TOKEN 未提供 GITEE_REPO_URL 时，用本令牌 + GITEE_REPO_SLUG 组装
#   GITEE_REPO_SLUG  形如 <user>/<repo>（默认从 origin 推断）
#   BRANCH           推送分支，默认 master
# ============================================================
set -uo pipefail

log() { echo "[push] $(date '+%Y-%m-%d %H:%M:%S') $*"; }
fail() { log "ERROR: $*"; exit 1; }

cd "$(dirname "$0")/.." || fail "无法进入仓库根目录"

BRANCH="${BRANCH:-master}"

git config user.name "iptv-bot"
git config user.email "bot@local"

# ---- 组装推送地址 ----
if [ -z "${GITEE_REPO_URL:-}" ]; then
  TOKEN="${GITEE_PUSH_TOKEN:-}"
  [ -n "$TOKEN" ] || fail "缺少环境变量：GITEE_REPO_URL 或 GITEE_PUSH_TOKEN 至少提供一个"
  SLUG="${GITEE_REPO_SLUG:-}"
  if [ -z "$SLUG" ]; then
    ORIGIN_URL="$(git remote get-url origin 2>/dev/null || true)"
    case "$ORIGIN_URL" in
      https://gitee.com/*) SLUG="${ORIGIN_URL#https://gitee.com/}"; SLUG="${SLUG%.git}" ;;
      git@gitee.com:*)    SLUG="${ORIGIN_URL#git@gitee.com:}";    SLUG="${SLUG%.git}" ;;
      *)                  fail "无法从 origin 推断仓库 slug，请显式设置 GITEE_REPO_SLUG" ;;
    esac
  fi
  GITEE_REPO_URL="https://oauth2:${TOKEN}@gitee.com/${SLUG}.git"
fi
log "目标: $(echo "$GITEE_REPO_URL" | sed 's#oauth2:[^@]*@#oauth2:***@#') ($BRANCH)"

# ---- 暂存产物 ----
for f in output/iptv.m3u output/iptv.txt sources/registry.json sources/graveyard.json; do
  if [ -e "$f" ]; then
    git add "$f" || fail "git add 失败: $f"
  else
    log "跳过不存在的文件: $f"
  fi
done

# ---- 空变更检测 ----
if git diff --cached --quiet; then
  log "无变更，跳过（未产生空提交）"
  exit 0
fi

# ---- 提交 ----
MSG="auto: update iptv sources $(date '+%Y-%m-%d %H:%M')"
git commit -m "$MSG" || fail "git commit 失败，退出码=$?"
log "已提交: $MSG"

# ---- 推送（失败时 rebase 重试一次）----
if git push "$GITEE_REPO_URL" "HEAD:$BRANCH"; then
  log "推送成功"
else
  code=$?
  log "推送失败，git 退出码=$code；尝试 fetch + rebase 后重试"
  git fetch "$GITEE_REPO_URL" "$BRANCH" || fail "fetch 远端失败，退出码=$?"
  if git rebase "FETCH_HEAD"; then
    git push "$GITEE_REPO_URL" "HEAD:$BRANCH" \
      || fail "重试推送仍失败，退出码=$?；请检查令牌 projects 权限与分支保护规则"
    log "重试推送成功"
  else
    git rebase --abort 2>/dev/null
    fail "rebase 失败（可能有冲突），请手动处理"
  fi
fi

log "完成"
