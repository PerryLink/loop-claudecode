"""loop-claudecode Hook 回归测试。

覆盖:
- G2 危险命令闸门：反斜杠续行/换行绕过、rm 参数变体
- G3 Stop 闸门：grep -c 返回 0 时的结构化检查不能被静默跳过
- install-gates.sh：重复运行幂等、保留其他 Hook、脚本可执行

这些测试直接执行真实 shell 脚本（需要 jq；缺失时跳过）。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_DIR = REPO_ROOT / "hooks"

JQ = shutil.which("jq")
pytestmark = pytest.mark.skipif(JQ is None, reason="jq is required to run hook tests")


def _env(project_dir: Path, home_dir: Path | None = None) -> dict:
    env = os.environ.copy()
    env["CLAUDE_PROJECT_DIR"] = str(project_dir)
    jq_dir = str(Path(JQ).parent)
    env["PATH"] = jq_dir + os.pathsep + env.get("PATH", "")
    if home_dir is not None:
        env["HOME"] = str(home_dir)
    return env


def _make_project(tmp_path: Path, mode: str = "auto") -> Path:
    data = tmp_path / ".claude" / "loop-claudecode"
    (data / "artifacts").mkdir(parents=True)
    state = {
        "config": {"mode": mode, "convergence_rounds": 1},
        "progress": {"phase": "part_2_6", "cycle": 1, "convergence_counter": 0},
        "issues": {"active": {"p0": [], "p1": [], "p2": []}},
        "termination": {"status": "running"},
    }
    (data / "state.json").write_text(json.dumps(state), encoding="utf-8")
    (data / "gate_state.json").write_text(
        json.dumps({"termination": {"status": "running"}, "gate_state9": {}}),
        encoding="utf-8",
    )
    return tmp_path


def _run_hook(script: str, command: str, project_dir: Path, extra_env=None):
    env = _env(project_dir)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(HOOKS_DIR / script)],
        input=json.dumps({"tool_input": {"command": command}}),
        text=True,
        capture_output=True,
        env=env,
        cwd=str(project_dir),
    )


class TestG2NewlineBypass:
    @pytest.mark.parametrize(
        "command",
        [
            "rm -rf \\\n/",
            "git push \\\n--force origin main",
            "rm -fr /",
            "rm -f -r /",
            "rm --recursive --force /",
        ],
    )
    def test_catastrophic_commands_blocked(self, tmp_path, command):
        project = _make_project(tmp_path)
        result = _run_hook("gate-dangerous-ops.sh", command, project)
        assert result.returncode == 2, (result.stdout, result.stderr)
        assert "G2_L0_CATASTROPHIC" in result.stdout

    def test_safe_command_allowed(self, tmp_path):
        project = _make_project(tmp_path)
        result = _run_hook("gate-dangerous-ops.sh", "echo hello", project)
        assert result.returncode == 0, (result.stdout, result.stderr)


class TestG3HeadingCheck:
    def test_plain_text_blocks_unsafe_stop(self, tmp_path):
        project = _make_project(tmp_path, mode="unsafe")
        verify = project / ".claude" / "loop-claudecode" / "artifacts" / "10-verification.md"
        verify.write_text("plain text only\n", encoding="utf-8")
        env = _env(project)
        result = subprocess.run(
            ["bash", str(HOOKS_DIR / "gate-completion-stop.sh")],
            input=json.dumps({"hook_event_name": "Stop"}),
            text=True,
            capture_output=True,
            env=env,
            cwd=str(project),
        )
        assert result.returncode == 2, (result.stdout, result.stderr)
        assert "G3_L3" in result.stdout
        assert "结构化不足" in result.stdout

    def test_structured_verification_allows_unsafe_stop(self, tmp_path):
        project = _make_project(tmp_path, mode="unsafe")
        verify = project / ".claude" / "loop-claudecode" / "artifacts" / "10-verification.md"
        verify.write_text("### A\n### B\n### C\n", encoding="utf-8")
        env = _env(project)
        result = subprocess.run(
            ["bash", str(HOOKS_DIR / "gate-completion-stop.sh")],
            input=json.dumps({"hook_event_name": "Stop"}),
            text=True,
            capture_output=True,
            env=env,
            cwd=str(project),
        )
        assert result.returncode == 0, (result.stdout, result.stderr)


class TestInstallGates:
    def test_idempotent_and_preserves_other_hooks(self, tmp_path):
        project = tmp_path / "project"
        (project / ".claude").mkdir(parents=True)
        settings = project / ".claude" / "settings.json"
        settings.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "matcher": "Write",
                                "hooks": [
                                    {"type": "command", "command": "/other/plugin.sh"}
                                ],
                            }
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        # 使用副本，避免在仓库内生成 .checksums.sha256
        hooks_copy = tmp_path / "hooks"
        shutil.copytree(HOOKS_DIR, hooks_copy)
        home_dir = tmp_path / "home"
        home_dir.mkdir()
        env = _env(project, home_dir)
        env["PATH"] = str(Path(JQ).parent) + os.pathsep + env.get("PATH", "")

        for _ in range(2):
            result = subprocess.run(
                ["bash", str(hooks_copy / "install-gates.sh")],
                text=True,
                capture_output=True,
                env=env,
                cwd=str(project),
            )
            assert result.returncode == 0, (result.stdout, result.stderr)

        data = json.loads(settings.read_text(encoding="utf-8"))
        pre = data["hooks"]["PreToolUse"]
        stop = data["hooks"]["Stop"]

        def commands(entries):
            return [h["command"] for e in entries for h in e["hooks"]]

        pre_cmds = commands(pre)
        assert pre_cmds.count(str(hooks_copy / "gate-state-guard.sh")) == 1
        assert pre_cmds.count(str(hooks_copy / "gate-dangerous-ops.sh")) == 1
        assert "/other/plugin.sh" in pre_cmds
        assert commands(stop).count(str(hooks_copy / "gate-completion-stop.sh")) == 1
        assert len(pre) == 3
        assert len(stop) == 1

        for script in ("gate-state-guard.sh", "gate-dangerous-ops.sh", "gate-completion-stop.sh"):
            assert os.access(hooks_copy / script, os.X_OK), f"{script} should be executable"
