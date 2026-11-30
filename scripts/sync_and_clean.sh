#!/usr/bin/env bash
# 同步主线并安全清理已通过 Merge Commit 合并的 work/* worktree 与本地分支。
#
# 六重安全锁（全部满足才会清理，否则自动跳过）：
#   1. 仅处理 work/* 分支（绝不触碰主线或其他分支）
#   2. 该分支尖端 SHA 必须确已作为某个合并提交的第 2 父提交（^2）进入
#      origin/main 的一阶历史（杜绝误删刚从主线切出的新分支！）
#   3. 对应 worktree 必须完全干净（强制 --untracked-files=all，且无 assume-unchanged/skip-worktree 隐藏标记）且未被 lock
#   4. 对应 worktree 不得包含除白名单可重建缓存外的被忽略本地数据（如 var/、data/raw/、.env、config/sources.local.yaml）
#   5. 绝不删除当前命令运行所在的 worktree，且绝不自动执行仓库级 git worktree prune
#   6. 同步主工作区时采用 merge --ff-only --no-overwrite-ignore，避免远端同名文件静默覆盖本地被忽略文件
#
# 注意：本脚本按 Create a merge commit 合并策略判定“已合并”。
# 若某分支曾被手动 Squash / Rebase 合并，本脚本会保守跳过，需人工确认后 git branch -D。
#
# 用法：
#   bash scripts/sync_and_clean.sh            # 执行同步与安全清理
#   bash scripts/sync_and_clean.sh --dry-run  # 仅预演并打印将要执行的动作

set -euo pipefail

REMOTE="origin"
MAIN_BRANCH="main"
MAIN_REF="refs/remotes/${REMOTE}/${MAIN_BRANCH}"
DRY_RUN=false

if [ "${1:-}" = "--dry-run" ]; then
  DRY_RUN=true
elif [ "${1:-}" != "" ]; then
  echo "用法: $0 [--dry-run]" >&2
  exit 2
fi

CURRENT_TOPLEVEL="$(git rev-parse --show-toplevel)"
CURRENT_REALPATH="$(cd "$CURRENT_TOPLEVEL" && pwd -P)"

echo "==> 1/4 拉取远程最新状态并清理已删远程引用 (${REMOTE})..."
if $DRY_RUN; then
  echo "  [dry-run] 将拉取远程最新状态: git fetch --prune ${REMOTE}（预演模式只读，基于当前本地远端跟踪引用评估）"
else
  git fetch --prune "$REMOTE"
fi

MAIN_SHA="$(git rev-parse --verify --quiet "${MAIN_REF}^{commit}" || true)"
if [ -z "$MAIN_SHA" ]; then
  echo "❌ 找不到远端主线提交 ${MAIN_REF}，已中止。" >&2
  exit 1
fi

# 收集远端主线一阶历史中所有合并提交的第 2+ 父提交 SHA（即真正被 merge commit 合入的分支尖端）
MERGED_TIPS="$(git log --merges --first-parent --format='%P' "$MAIN_SHA" | awk '{for (i=2; i<=NF; i++) print $i}')"

is_merged_via_merge_commit() {
  local branch="$1"
  local tip
  tip="$(git rev-parse --verify --quiet "refs/heads/${branch}" || true)"
  [ -n "$tip" ] && grep -Fxq "$tip" <<< "$MERGED_TIPS"
}

# 仅放行明确可由工具自动重建的本地缓存路径；任何本地数据库、原始数据、私有配置或未知忽略文件一律阻止删除
is_ephemeral_cache_path() {
  local rel="$1"
  case "$rel" in
    .venv/|.pytest_cache/|.ruff_cache/|.mypy_cache/|__pycache__/|*/__pycache__/|*.egg-info/|*/*.egg-info/|*.pyc|*.pyo|*.pyd|.DS_Store|*/.DS_Store)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

# 检查 worktree 内 var/ 是否仅包含 0 业务行的空壳自检数据库（由裸跑 tkb init-db 残留）：
# - 若 var/ 为软链接、含子目录、含其他文件（索引/报告/备忘等）、含非空 WAL 或任意业务表 >= 1 行，
#   或数据库无法以只读模式正常解析，一律保守返回 1（视为受保护本地数据，拒绝删除）。
is_empty_ephemeral_var_dir() {
  local wt="$1"
  local var_dir="${wt}/var"
  if ! command -v python3 >/dev/null 2>&1; then
    return 1
  fi
  python3 - "$var_dir" <<'PY'
import os
import sqlite3
import sys
from pathlib import Path
from urllib.parse import quote

var_dir = Path(sys.argv[1])
if var_dir.is_symlink() or not var_dir.is_dir():
    sys.exit(1)

allowed = {"tensile_kb.db", "tensile_kb.db-wal", "tensile_kb.db-shm"}
entries = []
for entry in var_dir.iterdir():
    if entry.is_symlink() or not entry.is_file():
        sys.exit(1)
    if entry.name == ".DS_Store":
        continue
    if entry.name not in allowed:
        sys.exit(1)
    entries.append(entry)

if not entries:
    sys.exit(0)

db_path = var_dir / "tensile_kb.db"
if not db_path.is_file():
    sys.exit(1)

wal_path = var_dir / "tensile_kb.db-wal"
if wal_path.exists() and wal_path.stat().st_size > 0:
    sys.exit(1)

try:
    uri = f"file:{quote(os.path.abspath(db_path), safe='/:')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'"
            ).fetchall()
        ]
        if "schema_migrations" not in tables:
            sys.exit(1)
        business_tables = [t for t in tables if t != "schema_migrations"]
        if not business_tables:
            sys.exit(1)
        for tbl in business_tables:
            quoted = '"' + tbl.replace('"', '""') + '"'
            if conn.execute(f"SELECT 1 FROM {quoted} LIMIT 1").fetchone() is not None:
                sys.exit(1)
    finally:
        conn.close()
except Exception:
    sys.exit(1)

sys.exit(0)
PY
}

PROTECTED_IGNORED=()
check_protected_ignored() {
  local wt="$1"
  PROTECTED_IGNORED=()
  local tmp_list
  tmp_list="$(mktemp)"
  if ! git -C "$wt" ls-files --others --ignored --exclude-standard --directory -z > "$tmp_list"; then
    rm -f "$tmp_list"
    return 2
  fi
  local raw_entry=""
  while IFS= read -r -d '' raw_entry; do
    [ -z "$raw_entry" ] && continue
    if is_ephemeral_cache_path "$raw_entry"; then
      continue
    fi
    if [ "$raw_entry" = "var/" ] && is_empty_ephemeral_var_dir "$wt"; then
      continue
    fi
    PROTECTED_IGNORED+=("$raw_entry")
  done < "$tmp_list"
  rm -f "$tmp_list"
  if [ "${#PROTECTED_IGNORED[@]}" -gt 0 ]; then
    return 1
  fi
  return 0
}

# 检测设置了 assume-unchanged（git ls-files -v 小写前缀）或 skip-worktree（S 前缀）的索引项
HIDDEN_INDEX_ENTRIES=()
check_hidden_index_flags() {
  local wt="$1"
  HIDDEN_INDEX_ENTRIES=()
  local tmp_idx
  tmp_idx="$(mktemp)"
  if ! git -C "$wt" ls-files -v -z > "$tmp_idx"; then
    rm -f "$tmp_idx"
    return 2
  fi
  local entry=""
  while IFS= read -r -d '' entry; do
    [ -z "$entry" ] && continue
    case "$entry" in
      [abcdefghijklmnopqrstuvwxyz]\ *|S\ *)
        HIDDEN_INDEX_ENTRIES+=("${entry#??}")
        ;;
    esac
  done < "$tmp_idx"
  rm -f "$tmp_idx"
  if [ "${#HIDDEN_INDEX_ENTRIES[@]}" -gt 0 ]; then
    return 1
  fi
  return 0
}

MAIN_WT=""
WORK_WT_PATHS=()
WORK_WT_BRANCHES=()
WORK_WT_LOCKED=()

wt_path=""
wt_branch=""
wt_locked="0"
flush_worktree() {
  if [ -n "$wt_path" ] && [ -n "$wt_branch" ]; then
    if [ "$wt_branch" = "$MAIN_BRANCH" ]; then
      MAIN_WT="$wt_path"
    elif [[ "$wt_branch" == work/* ]]; then
      WORK_WT_PATHS+=("$wt_path")
      WORK_WT_BRANCHES+=("$wt_branch")
      WORK_WT_LOCKED+=("$wt_locked")
    fi
  fi
  wt_path=""
  wt_branch=""
  wt_locked="0"
}

while IFS= read -r line || [ -n "$line" ]; do
  case "$line" in
    "worktree "*)
      wt_path="${line#worktree }"
      ;;
    "branch refs/heads/"*)
      wt_branch="${line#branch refs/heads/}"
      ;;
    "locked"*)
      wt_locked="1"
      ;;
    "")
      flush_worktree
      ;;
  esac
done < <(git worktree list --porcelain; echo "")

echo "==> 2/4 同步主工作区 (${MAIN_BRANCH})..."
if [ -n "$MAIN_WT" ] && [ -d "$MAIN_WT" ]; then
  if ! main_status="$(git -C "$MAIN_WT" status --porcelain --untracked-files=all)"; then
    echo "  ⚠️ 无法读取主工作区状态，保守跳过同步: $MAIN_WT"
  elif [ -n "$main_status" ]; then
    echo "  ⚠️ 跳过主工作区同步（存在未提交改动或未跟踪文件）: $MAIN_WT"
  else
    main_hidden_rc=0
    check_hidden_index_flags "$MAIN_WT" || main_hidden_rc=$?
    if [ "$main_hidden_rc" -eq 1 ]; then
      echo "  ⚠️ 跳过主工作区同步（存在 assume-unchanged/skip-worktree 隐藏标记: ${HIDDEN_INDEX_ENTRIES[*]}）: $MAIN_WT"
    elif [ "$main_hidden_rc" -ne 0 ]; then
      echo "  ⚠️ 无法检测主工作区索引标记，保守跳过同步: $MAIN_WT"
    elif $DRY_RUN; then
      echo "  [dry-run] 将同步主工作区: git -C \"$MAIN_WT\" merge --ff-only --no-overwrite-ignore ${MAIN_SHA}"
    else
      if ! git -C "$MAIN_WT" merge --ff-only --no-overwrite-ignore "$MAIN_SHA"; then
        echo "  ⚠️ 跳过主工作区同步（fast-forward 受阻，已保留本地文件）: $MAIN_WT"
      fi
    fi
  fi
else
  echo "  ℹ️ 未检测到检出 ${MAIN_BRANCH} 的工作区，跳过同步。"
fi

echo "==> 3/4 扫描并安全清理已合并的 work/* worktree..."
removed_wt_count=0
skipped_wt_count=0
PLANNED_REMOVED_BRANCHES=""

if [ "${#WORK_WT_PATHS[@]}" -gt 0 ]; then
  for i in "${!WORK_WT_PATHS[@]}"; do
    p="${WORK_WT_PATHS[$i]}"
    b="${WORK_WT_BRANCHES[$i]}"
    locked="${WORK_WT_LOCKED[$i]}"

    if [ ! -d "$p" ]; then
      echo "  ⚠️ 跳过路径失联的 worktree（不会自动 prune；请人工确认是否移动目录并按需执行 git worktree repair 或 git worktree prune）: $p ($b)"
      skipped_wt_count=$((skipped_wt_count + 1))
      continue
    fi

    if [ "$locked" = "1" ]; then
      echo "  ⏭️ 跳过已锁定的 worktree (locked): $b ($p)"
      skipped_wt_count=$((skipped_wt_count + 1))
      continue
    fi

    p_real="$(cd "$p" && pwd -P)"
    if [ "$p_real" = "$CURRENT_REALPATH" ]; then
      echo "  ⏭️ 跳过当前所在工作区: $p ($b)"
      skipped_wt_count=$((skipped_wt_count + 1))
      continue
    fi

    if ! is_merged_via_merge_commit "$b"; then
      echo "  ⏭️ 跳过未通过 merge commit 合入主线的分支（含刚切出的新分支）: $b ($p)"
      skipped_wt_count=$((skipped_wt_count + 1))
      continue
    fi

    if ! status_out="$(git -C "$p" status --porcelain --untracked-files=all)"; then
      echo "  ⚠️ 无法读取工作区状态，保守跳过: $b ($p)"
      skipped_wt_count=$((skipped_wt_count + 1))
      continue
    fi

    if [ -n "$status_out" ]; then
      echo "  ⏭️ 跳过含未提交改动或未跟踪文件的工作区: $b ($p)"
      skipped_wt_count=$((skipped_wt_count + 1))
      continue
    fi

    hidden_rc=0
    check_hidden_index_flags "$p" || hidden_rc=$?
    if [ "$hidden_rc" -eq 1 ]; then
      echo "  ⏭️ 跳过含 assume-unchanged/skip-worktree 隐藏标记的工作区 (${HIDDEN_INDEX_ENTRIES[*]}): $b ($p)"
      skipped_wt_count=$((skipped_wt_count + 1))
      continue
    elif [ "$hidden_rc" -ne 0 ]; then
      echo "  ⚠️ 无法检测索引隐藏标记，保守跳过: $b ($p)"
      skipped_wt_count=$((skipped_wt_count + 1))
      continue
    fi

    ignored_rc=0
    check_protected_ignored "$p" || ignored_rc=$?
    if [ "$ignored_rc" -eq 1 ]; then
      echo "  ⏭️ 跳过含被忽略本地数据的工作区 (${PROTECTED_IGNORED[*]}): $b ($p)"
      skipped_wt_count=$((skipped_wt_count + 1))
      continue
    elif [ "$ignored_rc" -ne 0 ]; then
      echo "  ⚠️ 无法检测被忽略文件，保守跳过: $b ($p)"
      skipped_wt_count=$((skipped_wt_count + 1))
      continue
    fi

    if $DRY_RUN; then
      echo "  [dry-run] 将删除已合并且干净的 worktree: $p ($b)"
      PLANNED_REMOVED_BRANCHES+="${b}"$'\n'
    else
      if git -c status.showUntrackedFiles=all worktree remove "$p"; then
        echo "  🧹 已删除 worktree: $p ($b)"
      else
        echo "  ⚠️ 删除 worktree 失败，已跳过: $p ($b)"
        skipped_wt_count=$((skipped_wt_count + 1))
        continue
      fi
    fi
    removed_wt_count=$((removed_wt_count + 1))
  done
fi

echo "==> 4/4 扫描并安全清理已合并且未检出的本地 work/* 分支..."
removed_br_count=0
skipped_br_count=0

ACTIVE_BRANCHES=""
while IFS= read -r line; do
  case "$line" in
    "branch refs/heads/"*)
      br="${line#branch refs/heads/}"
      if $DRY_RUN && grep -Fxq "$br" <<< "$PLANNED_REMOVED_BRANCHES"; then
        continue
      fi
      ACTIVE_BRANCHES+="${br}"$'\n'
      ;;
  esac
done < <(git worktree list --porcelain)

while IFS= read -r b; do
  [ -z "$b" ] && continue

  if grep -Fxq "$b" <<< "$ACTIVE_BRANCHES"; then
    echo "  ⏭️ 跳过仍被 worktree 占用的分支: $b"
    skipped_br_count=$((skipped_br_count + 1))
    continue
  fi

  if ! is_merged_via_merge_commit "$b"; then
    echo "  ⏭️ 跳过未通过 merge commit 合入主线的分支: $b"
    skipped_br_count=$((skipped_br_count + 1))
    continue
  fi

  if $DRY_RUN; then
    echo "  [dry-run] 将删除已合并本地分支: $b"
  else
    # 前置已严格校验该分支尖端 SHA 确已作为 merge commit 父提交进入远端主线，
    # 使用 -D 避免在本地 HEAD 落后于远端主线时误报 not fully merged。
    git branch -D "$b"
    echo "  🧹 已删除本地分支: $b"
  fi
  removed_br_count=$((removed_br_count + 1))
done < <(git for-each-ref --format='%(refname:short)' 'refs/heads/work/*')

echo ""
echo "✅ 完成：清理 worktree ${removed_wt_count} 个（跳过 ${skipped_wt_count}），清理本地分支 ${removed_br_count} 个（跳过 ${skipped_br_count}）。"
