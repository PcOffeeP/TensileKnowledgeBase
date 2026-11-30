#!/usr/bin/env bash
# 在临时目录运行 PR 准入检查，避免在 work/* worktree 内残留 var/tensile_kb.db，
# 确保 PR 合并后 scripts/sync_and_clean.sh 可零干预自动清理已合并 worktree。
set -euo pipefail

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
TMP_DB="${TMP_DIR}/tensile_kb.db"

uv run --extra dev ruff check .
uv run --extra dev pytest
TKB_DB_PATH="$TMP_DB" uv run tkb init-db
TKB_DB_PATH="$TMP_DB" uv run tkb doctor
TKB_DB_PATH="$TMP_DB" uv run tkb audit --strict
git diff --check
