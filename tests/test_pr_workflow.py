"""PR 工作流脚本与模板校验回归测试。"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SYNC_SCRIPT = REPO_ROOT / "scripts" / "sync_and_clean.sh"
TEMPLATE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "pr-template-check.yml"


def _run(
    cmd: list[str],
    cwd: Path,
    *,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    merged_env.setdefault("GIT_AUTHOR_NAME", "Test User")
    merged_env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    merged_env.setdefault("GIT_COMMITTER_NAME", "Test User")
    merged_env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    if env:
        merged_env.update(env)
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=merged_env,
        text=True,
        capture_output=True,
        check=check,
    )


def _setup_temp_repo(tmp_path: Path) -> tuple[Path, Path]:
    """创建本地 bare origin 与 main 主工作区，并放入 sync_and_clean.sh。"""
    origin_dir = tmp_path / "origin.git"
    main_dir = tmp_path / "main-repo"
    _run(["git", "init", "--bare", str(origin_dir)], cwd=tmp_path)
    _run(["git", "init", "-b", "main", str(main_dir)], cwd=tmp_path)
    _run(["git", "remote", "add", "origin", str(origin_dir)], cwd=main_dir)

    (main_dir / ".gitignore").write_text(
        ".venv/\n.pytest_cache/\n__pycache__/\n*.pyc\n"
        "var/\ndata/raw/\nconfig/sources.local.yaml\n.env\n",
        encoding="utf-8",
    )
    scripts_dir = main_dir / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(SYNC_SCRIPT, scripts_dir / "sync_and_clean.sh")
    (main_dir / "README.md").write_text("init\n", encoding="utf-8")

    _run(["git", "add", "."], cwd=main_dir)
    _run(["git", "commit", "-m", "chore: init"], cwd=main_dir)
    _run(["git", "push", "-u", "origin", "main"], cwd=main_dir)
    return origin_dir, main_dir


def _merge_branch_via_merge_commit(origin_dir: Path, tmp_path: Path, branch: str) -> None:
    """在独立临时克隆中模拟远端 Create a merge commit 合并并推送到 origin/main。"""
    merger_dir = tmp_path / f"merger-{branch.replace('/', '-')}"
    _run(["git", "clone", str(origin_dir), str(merger_dir)], cwd=tmp_path)
    _run(["git", "checkout", "main"], cwd=merger_dir)
    _run(["git", "merge", "--no-ff", f"origin/{branch}", "-m", f"Merge {branch}"], cwd=merger_dir)
    _run(["git", "push", "origin", "main"], cwd=merger_dir)


def test_sync_and_clean_removes_clean_merged_worktree_with_ephemeral_caches(tmp_path: Path) -> None:
    origin_dir, main_dir = _setup_temp_repo(tmp_path)
    wt_dir = tmp_path / "wt-clean"
    _run(
        ["git", "worktree", "add", "--no-track", str(wt_dir), "-b", "work/clean-demo", "origin/main"],
        cwd=main_dir,
    )
    (wt_dir / "feature.txt").write_text("ok\n", encoding="utf-8")
    _run(["git", "add", "feature.txt"], cwd=wt_dir)
    _run(["git", "commit", "-m", "feat: add feature"], cwd=wt_dir)
    _run(["git", "push", "-u", "origin", "work/clean-demo"], cwd=wt_dir)
    _merge_branch_via_merge_commit(origin_dir, tmp_path, "work/clean-demo")

    # 放入明确允许重建的缓存目录（.venv / .pytest_cache / __pycache__）
    (wt_dir / ".venv" / "bin").mkdir(parents=True)
    (wt_dir / ".venv" / "bin" / "python").write_text("", encoding="utf-8")
    (wt_dir / ".pytest_cache").mkdir()
    (wt_dir / ".pytest_cache" / "README.md").write_text("cache", encoding="utf-8")
    (wt_dir / "__pycache__").mkdir()
    (wt_dir / "__pycache__" / "mod.pyc").write_bytes(b"pyc")

    res = _run(["bash", "scripts/sync_and_clean.sh"], cwd=main_dir)
    assert res.returncode == 0
    assert not wt_dir.exists()
    branches = _run(["git", "branch", "--list", "work/clean-demo"], cwd=main_dir).stdout.strip()
    assert branches == ""


def test_sync_and_clean_skips_merged_worktree_with_gitignored_local_data(tmp_path: Path) -> None:
    origin_dir, main_dir = _setup_temp_repo(tmp_path)
    wt_dir = tmp_path / "wt-with-db"
    _run(
        ["git", "worktree", "add", "--no-track", str(wt_dir), "-b", "work/db-demo", "origin/main"],
        cwd=main_dir,
    )
    (wt_dir / "doc.txt").write_text("ok\n", encoding="utf-8")
    _run(["git", "add", "doc.txt"], cwd=wt_dir)
    _run(["git", "commit", "-m", "docs: add doc"], cwd=wt_dir)
    _run(["git", "push", "-u", "origin", "work/db-demo"], cwd=wt_dir)
    _merge_branch_via_merge_commit(origin_dir, tmp_path, "work/db-demo")

    # 模拟在该 worktree 中运行 tkb init-db 生成的被忽略本地数据库
    db_file = wt_dir / "var" / "tensile_kb.db"
    db_file.parent.mkdir(parents=True)
    db_file.write_bytes(b"sqlite-data")

    res = _run(["bash", "scripts/sync_and_clean.sh"], cwd=main_dir)
    assert res.returncode == 0
    assert "跳过含被忽略本地数据的工作区" in res.stdout
    assert "var/" in res.stdout
    assert db_file.exists()
    assert db_file.read_bytes() == b"sqlite-data"
    branches = _run(["git", "branch", "--list", "work/db-demo"], cwd=main_dir).stdout.strip()
    assert "work/db-demo" in branches


def test_sync_and_clean_skips_untracked_file_when_show_untracked_is_no(tmp_path: Path) -> None:
    origin_dir, main_dir = _setup_temp_repo(tmp_path)
    _run(["git", "config", "status.showUntrackedFiles", "no"], cwd=main_dir)

    wt_dir = tmp_path / "wt-untracked"
    _run(
        ["git", "worktree", "add", "--no-track", str(wt_dir), "-b", "work/untracked", "origin/main"],
        cwd=main_dir,
    )
    (wt_dir / "change.txt").write_text("ok\n", encoding="utf-8")
    _run(["git", "add", "change.txt"], cwd=wt_dir)
    _run(["git", "commit", "-m", "feat: change"], cwd=wt_dir)
    _run(["git", "push", "-u", "origin", "work/untracked"], cwd=wt_dir)
    _merge_branch_via_merge_commit(origin_dir, tmp_path, "work/untracked")

    # 留下未跟踪且未被忽略的本地结果文件
    results_file = wt_dir / "results.txt"
    results_file.write_text("important-results\n", encoding="utf-8")

    res = _run(["bash", "scripts/sync_and_clean.sh"], cwd=main_dir)
    assert res.returncode == 0
    assert "跳过含未提交改动或未跟踪文件的工作区" in res.stdout
    assert results_file.exists()
    assert results_file.read_text(encoding="utf-8") == "important-results\n"


def test_sync_and_clean_skips_assume_unchanged_modified_file(tmp_path: Path) -> None:
    origin_dir, main_dir = _setup_temp_repo(tmp_path)
    wt_dir = tmp_path / "wt-assume"
    _run(
        ["git", "worktree", "add", "--no-track", str(wt_dir), "-b", "work/assume", "origin/main"],
        cwd=main_dir,
    )
    (wt_dir / "note.txt").write_text("ok\n", encoding="utf-8")
    _run(["git", "add", "note.txt"], cwd=wt_dir)
    _run(["git", "commit", "-m", "feat: note"], cwd=wt_dir)
    _run(["git", "push", "-u", "origin", "work/assume"], cwd=wt_dir)
    _merge_branch_via_merge_commit(origin_dir, tmp_path, "work/assume")

    # 对已跟踪文件设置 assume-unchanged 并修改，普通 git status 不可见
    _run(["git", "update-index", "--assume-unchanged", "README.md"], cwd=wt_dir)
    (wt_dir / "README.md").write_text("hidden-local-edit\n", encoding="utf-8")

    res = _run(["bash", "scripts/sync_and_clean.sh"], cwd=main_dir)
    assert res.returncode == 0
    assert "assume-unchanged/skip-worktree" in res.stdout
    assert (wt_dir / "README.md").read_text(encoding="utf-8") == "hidden-local-edit\n"


def test_sync_and_clean_preserves_ignored_file_on_main_ff_collision(tmp_path: Path) -> None:
    origin_dir, main_dir = _setup_temp_repo(tmp_path)
    exclude_file = main_dir / ".git" / "info" / "exclude"
    exclude_file.write_text("docs/results.md\n", encoding="utf-8")
    local_results = main_dir / "docs" / "results.md"
    local_results.parent.mkdir(parents=True)
    local_results.write_text("local-untracked-ignored-data\n", encoding="utf-8")

    # 远端 main 新增并跟踪同名文件 docs/results.md
    remote_clone = tmp_path / "remote-pusher"
    _run(["git", "clone", str(origin_dir), str(remote_clone)], cwd=tmp_path)
    _run(["git", "checkout", "main"], cwd=remote_clone)
    remote_doc = remote_clone / "docs" / "results.md"
    remote_doc.parent.mkdir(parents=True)
    remote_doc.write_text("remote-tracked-content\n", encoding="utf-8")
    _run(["git", "add", "docs/results.md"], cwd=remote_clone)
    _run(["git", "commit", "-m", "docs: add results"], cwd=remote_clone)
    _run(["git", "push", "origin", "main"], cwd=remote_clone)

    res = _run(["bash", "scripts/sync_and_clean.sh"], cwd=main_dir)
    assert res.returncode == 0
    assert "fast-forward 受阻，已保留本地文件" in res.stdout
    assert local_results.read_text(encoding="utf-8") == "local-untracked-ignored-data\n"


def test_sync_and_clean_never_prunes_moved_unrepaired_worktree(tmp_path: Path) -> None:
    _, main_dir = _setup_temp_repo(tmp_path)
    other_wt = tmp_path / "wt-moved-src"
    moved_wt = tmp_path / "wt-moved-dst"
    _run(
        [
            "git",
            "worktree",
            "add",
            "--no-track",
            str(other_wt),
            "-b",
            "feat/manual-branch",
            "origin/main",
        ],
        cwd=main_dir,
    )
    # 制造暂存区内容与工作树不同的状态，然后手动 mv 目录但暂未执行 git worktree repair
    (other_wt / "README.md").write_text("staged-version\n", encoding="utf-8")
    _run(["git", "add", "README.md"], cwd=other_wt)
    (other_wt / "README.md").write_text("unstaged-version\n", encoding="utf-8")
    shutil.move(str(other_wt), str(moved_wt))

    admin_dirs_before = sorted((main_dir / ".git" / "worktrees").iterdir())
    assert len(admin_dirs_before) == 1

    res = _run(["bash", "scripts/sync_and_clean.sh"], cwd=main_dir)
    assert res.returncode == 0

    # 关键断言：不得执行仓库级 git worktree prune，moved worktree 的管理目录与暂存区完好无损
    admin_dirs_after = sorted((main_dir / ".git" / "worktrees").iterdir())
    assert admin_dirs_after == admin_dirs_before
    _run(["git", "worktree", "repair", str(moved_wt)], cwd=main_dir)
    staged_blob = _run(["git", "show", ":README.md"], cwd=moved_wt).stdout
    assert staged_blob == "staged-version\n"


def _run_pr_template_script(pr_body: str) -> subprocess.CompletedProcess[str]:
    workflow = yaml.safe_load(TEMPLATE_WORKFLOW.read_text(encoding="utf-8"))
    run_cmd = workflow["jobs"]["pr-template-check"]["steps"][0]["run"]
    return _run(
        ["bash", "-euo", "pipefail", "-c", run_cmd],
        cwd=REPO_ROOT,
        env={"PR_BODY": pr_body},
        check=False,
    )


def test_pr_template_check_enforces_sections_labels_and_required_markers() -> None:
    valid_body = """## 一句话总结

新增流程守卫与回归测试。

## 提交步骤清单

- [x] Step 1: `abc1234` 新增脚本与测试

## 准入检查实测结果

- `uv run --extra dev pytest`：12 passed
- `uv run tkb init-db` & `uv run tkb doctor`：通过
- 其他项目专属检查：
  - `bash -n scripts/sync_and_clean.sh` 通过

## 重点审查与风险提示

- **涉及范围**：仅工作流脚本与测试
- **需要重点核对的点**：被忽略数据保护逻辑
- **已知边界 / 待后续跟进**：
  - 项目 CI 测试按需暂置
"""
    ok = _run_pr_template_script(valid_body)
    assert ok.returncode == 0, ok.stdout + ok.stderr

    # 保留空白默认标签条目应失败
    blank_labels_body = """## 一句话总结

填了总结。

## 提交步骤清单

- [x] Step 1: `abc1234` 提交

## 准入检查实测结果

- `uv run --extra dev pytest`：
- `uv run tkb init-db` & `uv run tkb doctor`：

## 重点审查与风险提示

- **涉及范围**：脚本
- **需要重点核对的点**：无
- **已知边界 / 待后续跟进**：无
"""
    fail_blank = _run_pr_template_script(blank_labels_body)
    assert fail_blank.returncode != 0
    assert "准入检查实测结果" in fail_blank.stdout

    # 删掉 init-db / doctor 必需条目应失败
    dropped_check_item = """## 一句话总结

填了总结。

## 提交步骤清单

- [x] Step 1: `abc1234` 提交

## 准入检查实测结果

- `uv run --extra dev pytest`：12 passed

## 重点审查与风险提示

- **涉及范围**：脚本
- **需要重点核对的点**：无
- **已知边界 / 待后续跟进**：无
"""
    fail_dropped = _run_pr_template_script(dropped_check_item)
    assert fail_dropped.returncode != 0
    assert "缺少必需核对条目" in fail_dropped.stdout

    # 缺少「重点审查与风险提示」应失败
    missing_risk = """## 一句话总结

填了总结。

## 提交步骤清单

- [x] Step 1: `abc1234` 提交

## 准入检查实测结果

- `uv run --extra dev pytest`：12 passed
- `uv run tkb init-db` & `uv run tkb doctor`：通过
"""
    fail_missing = _run_pr_template_script(missing_risk)
    assert fail_missing.returncode != 0
    assert "重点审查与风险提示" in fail_missing.stdout

    # 整篇正文包裹在 HTML 注释内应失败
    commented_out = f"<!--\n{valid_body}\n-->"
    fail_commented = _run_pr_template_script(commented_out)
    assert fail_commented.returncode != 0
    assert "缺少必需章节" in fail_commented.stdout


def test_sync_and_clean_ignores_ambiguous_origin_main_tag(tmp_path: Path) -> None:
    _, main_dir = _setup_temp_repo(tmp_path)
    base_sha = _run(["git", "rev-parse", "HEAD"], cwd=main_dir).stdout.strip()

    wt_dir = tmp_path / "wt-unmerged"
    _run(
        ["git", "worktree", "add", "--no-track", str(wt_dir), "-b", "work/demo", "origin/main"],
        cwd=main_dir,
    )
    (wt_dir / "demo.txt").write_text("demo\n", encoding="utf-8")
    _run(["git", "add", "demo.txt"], cwd=wt_dir)
    _run(["git", "commit", "-m", "feat: demo"], cwd=wt_dir)

    # 在本地集成分支制造未推送的合并提交 M，并打上同名轻量标签 origin/main
    local_int = tmp_path / "wt-local-int"
    _run(
        ["git", "worktree", "add", "--no-track", str(local_int), "-b", "tmp/int", "origin/main"],
        cwd=main_dir,
    )
    _run(["git", "merge", "--no-ff", "work/demo", "-m", "Local unpushed merge"], cwd=local_int)
    fake_merge_sha = _run(["git", "rev-parse", "HEAD"], cwd=local_int).stdout.strip()
    _run(["git", "tag", "origin/main", fake_merge_sha], cwd=main_dir)

    res = _run(["bash", "scripts/sync_and_clean.sh"], cwd=main_dir)
    assert res.returncode == 0
    # 主线不得被快进到未推送的本地合并提交，且 work/demo 不得被误清理
    assert _run(["git", "rev-parse", "HEAD"], cwd=main_dir).stdout.strip() == base_sha
    assert wt_dir.exists()
    assert "work/demo" in _run(["git", "branch", "--list", "work/demo"], cwd=main_dir).stdout


def test_sync_and_clean_removes_merged_worktree_with_empty_init_db(tmp_path: Path) -> None:
    from tensile_kb.db.connection import init_database

    origin_dir, main_dir = _setup_temp_repo(tmp_path)
    wt_dir = tmp_path / "wt-empty-db"
    _run(
        ["git", "worktree", "add", "--no-track", str(wt_dir), "-b", "work/empty-db", "origin/main"],
        cwd=main_dir,
    )
    (wt_dir / "note.txt").write_text("ok\n", encoding="utf-8")
    _run(["git", "add", "note.txt"], cwd=wt_dir)
    _run(["git", "commit", "-m", "chore: empty db demo"], cwd=wt_dir)
    _run(["git", "push", "-u", "origin", "work/empty-db"], cwd=wt_dir)
    _merge_branch_via_merge_commit(origin_dir, tmp_path, "work/empty-db")

    # 模拟在 worktree 内裸跑 tkb init-db 生成的 0 业务行空壳数据库
    init_database(wt_dir / "var" / "tensile_kb.db")
    res = _run(["bash", "scripts/sync_and_clean.sh"], cwd=main_dir)
    assert res.returncode == 0
    assert not wt_dir.exists()
    assert _run(["git", "branch", "--list", "work/empty-db"], cwd=main_dir).stdout.strip() == ""


def test_sync_and_clean_skips_merged_worktree_with_nonempty_db_or_extra_var_files(
    tmp_path: Path,
) -> None:
    from tensile_kb.db.connection import init_database, sqlite_session

    origin_dir, main_dir = _setup_temp_repo(tmp_path)

    # Case 1: 含真实业务数据行的 SQLite 数据库必须跳过保护
    wt_data = tmp_path / "wt-real-data"
    _run(
        ["git", "worktree", "add", "--no-track", str(wt_data), "-b", "work/real-data", "origin/main"],
        cwd=main_dir,
    )
    (wt_data / "a.txt").write_text("a\n", encoding="utf-8")
    _run(["git", "add", "a.txt"], cwd=wt_data)
    _run(["git", "commit", "-m", "chore: data"], cwd=wt_data)
    _run(["git", "push", "-u", "origin", "work/real-data"], cwd=wt_data)
    _merge_branch_via_merge_commit(origin_dir, tmp_path, "work/real-data")
    db_data = wt_data / "var" / "tensile_kb.db"
    init_database(db_data)
    with sqlite_session(db_data) as conn:
        conn.execute(
            "INSERT INTO datasets(dataset_id,name,data_modality,origin) "
            "VALUES ('d1','demo','video_only','real_experiment')"
        )

    # Case 2: 空库旁存在其他本地文件（如 var/PROJECT_STATE.md）必须跳过保护
    wt_extra = tmp_path / "wt-extra-var"
    _run(
        ["git", "worktree", "add", "--no-track", str(wt_extra), "-b", "work/extra-var", "origin/main"],
        cwd=main_dir,
    )
    (wt_extra / "b.txt").write_text("b\n", encoding="utf-8")
    _run(["git", "add", "b.txt"], cwd=wt_extra)
    _run(["git", "commit", "-m", "chore: extra"], cwd=wt_extra)
    _run(["git", "push", "-u", "origin", "work/extra-var"], cwd=wt_extra)
    _merge_branch_via_merge_commit(origin_dir, tmp_path, "work/extra-var")
    init_database(wt_extra / "var" / "tensile_kb.db")
    (wt_extra / "var" / "PROJECT_STATE.md").write_text("keep\n", encoding="utf-8")

    # Case 3: 名为 .DS_Store 的子目录（非普通文件）必须跳过保护，防止误删其中文件
    wt_ds_dir = tmp_path / "wt-ds-dir"
    _run(
        ["git", "worktree", "add", "--no-track", str(wt_ds_dir), "-b", "work/ds-dir", "origin/main"],
        cwd=main_dir,
    )
    (wt_ds_dir / "c.txt").write_text("c\n", encoding="utf-8")
    _run(["git", "add", "c.txt"], cwd=wt_ds_dir)
    _run(["git", "commit", "-m", "chore: ds dir"], cwd=wt_ds_dir)
    _run(["git", "push", "-u", "origin", "work/ds-dir"], cwd=wt_ds_dir)
    _merge_branch_via_merge_commit(origin_dir, tmp_path, "work/ds-dir")
    init_database(wt_ds_dir / "var" / "tensile_kb.db")
    ds_payload = wt_ds_dir / "var" / ".DS_Store" / "results.csv"
    ds_payload.parent.mkdir(parents=True)
    ds_payload.write_text("a,b\n1,2\n", encoding="utf-8")

    # Case 4: 名为 sqlite3_backup 的自定义非空表不得被 LIKE 通配符跳过
    wt_sqlite3_tbl = tmp_path / "wt-sqlite3-tbl"
    _run(
        [
            "git",
            "worktree",
            "add",
            "--no-track",
            str(wt_sqlite3_tbl),
            "-b",
            "work/sqlite3-tbl",
            "origin/main",
        ],
        cwd=main_dir,
    )
    (wt_sqlite3_tbl / "d.txt").write_text("d\n", encoding="utf-8")
    _run(["git", "add", "d.txt"], cwd=wt_sqlite3_tbl)
    _run(["git", "commit", "-m", "chore: sqlite3 tbl"], cwd=wt_sqlite3_tbl)
    _run(["git", "push", "-u", "origin", "work/sqlite3-tbl"], cwd=wt_sqlite3_tbl)
    _merge_branch_via_merge_commit(origin_dir, tmp_path, "work/sqlite3-tbl")
    db_sqlite3 = wt_sqlite3_tbl / "var" / "tensile_kb.db"
    init_database(db_sqlite3)
    with sqlite_session(db_sqlite3) as conn:
        conn.execute("CREATE TABLE sqlite3_backup(id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO sqlite3_backup(id) VALUES (1)")

    res = _run(["bash", "scripts/sync_and_clean.sh"], cwd=main_dir)
    assert res.returncode == 0
    assert wt_data.exists() and db_data.is_file()
    assert wt_extra.exists() and (wt_extra / "var" / "PROJECT_STATE.md").is_file()
    assert wt_ds_dir.exists() and ds_payload.is_file()
    assert wt_sqlite3_tbl.exists() and db_sqlite3.is_file()


def test_verify_worktree_script_behavior_and_cleanup(tmp_path: Path) -> None:
    script = REPO_ROOT / "scripts" / "verify_worktree.sh"
    assert script.is_file()
    assert _run(["bash", "-n", str(script)], cwd=REPO_ROOT).returncode == 0

    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    log_file = tmp_path / "calls.log"
    stub_uv = stub_bin / "uv"
    stub_uv.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s|%s\\n" "${{TKB_DB_PATH:-}}" "$*" >> "{log_file}"\n'
        'if [ -n "${TKB_DB_PATH:-}" ]; then touch "$TKB_DB_PATH"; fi\n'
        'if [ "${STUB_FAIL_ON:-}" = "$*" ]; then exit 1; fi\n',
        encoding="utf-8",
    )
    stub_uv.chmod(0o755)
    env = {"PATH": f"{stub_bin}:{os.environ['PATH']}"}

    # 1) 成功路径：三条 tkb 命令共享同一个临时 TKB_DB_PATH，且退出后临时目录已清理
    ok_res = _run(["bash", str(script)], cwd=REPO_ROOT, env=env)
    assert ok_res.returncode == 0, ok_res.stderr
    lines = [ln.split("|", 1) for ln in log_file.read_text(encoding="utf-8").splitlines()]
    tkb_paths = [p for p, cmd in lines if "tkb " in cmd]
    assert len(tkb_paths) == 3 and len(set(tkb_paths)) == 1 and tkb_paths[0]
    assert not Path(tkb_paths[0]).parent.exists()

    # 2) 失败路径：中途命令失败时 trap 同样清理临时目录
    log_file.unlink()
    fail_res = _run(
        ["bash", str(script)],
        cwd=REPO_ROOT,
        env={**env, "STUB_FAIL_ON": "run tkb doctor"},
        check=False,
    )
    assert fail_res.returncode != 0
    fail_lines = [ln.split("|", 1) for ln in log_file.read_text(encoding="utf-8").splitlines()]
    fail_paths = [p for p, cmd in fail_lines if "tkb " in cmd]
    assert fail_paths and not Path(fail_paths[0]).parent.exists()


def test_pr_template_check_accepts_verify_worktree_script() -> None:
    body = """## 一句话总结

使用零残留校验脚本并通过门禁。

## 提交步骤清单

- [x] Step 1: `abc1234` 改动

## 准入检查实测结果

- `bash scripts/verify_worktree.sh`：全部通过

## 重点审查与风险提示

- **涉及范围**：scripts/
- **需要重点核对的点**：临时库清理
- **已知边界 / 待后续跟进**：无
"""
    res = _run_pr_template_script(body)
    assert res.returncode == 0, res.stdout + res.stderr

