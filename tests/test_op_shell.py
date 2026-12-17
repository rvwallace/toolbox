"""Tests for the 1Password CLI shell module (`shell/modules/op.sh` and `op.nu`)."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parents[1]
OP_SH = REPO_ROOT / "shell/modules/op.sh"
OP_NU = REPO_ROOT / "shell/modules/op.nu"


def _make_fake_op(bin_dir: Path, log_file: Path, *, mode: str = "ok") -> Path:
    """Create a fake `op` executable that logs invocations and simulates signin/signout."""
    script = bin_dir / "op"
    if mode == "ok":
        body = f"""#!/bin/sh
printf 'BIOMETRIC=%s ARGS=%s\\n' "${{OP_BIOMETRIC_UNLOCK_ENABLED:-UNSET}}" "$*" >> "{log_file}"
case "$1" in
  signin)
    printf 'export OP_SESSION_my="fake-token-123"\\n'
    printf '# To sign in, run:\\n'
    printf '# eval $(op signin)\\n'
    exit 0
    ;;
  signout)
    exit 0
    ;;
esac
exit 1
"""
    elif mode == "fail_signin":
        body = f"""#!/bin/sh
printf 'BIOMETRIC=%s ARGS=%s\\n' "${{OP_BIOMETRIC_UNLOCK_ENABLED:-UNSET}}" "$*" >> "{log_file}"
echo "[ERROR] No accounts configured for use with 1Password CLI." >&2
exit 1
"""
    elif mode == "fail_signout":
        body = f"""#!/bin/sh
printf 'BIOMETRIC=%s ARGS=%s\\n' "${{OP_BIOMETRIC_UNLOCK_ENABLED:-UNSET}}" "$*" >> "{log_file}"
echo "[ERROR] You are not currently signed in." >&2
exit 1
"""
    else:
        raise ValueError(f"Unknown mode: {mode}")

    script.write_text(body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _shell_env(bin_dir: Path) -> dict[str, str]:
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin:/opt/homebrew/bin",
        "HOME": str(bin_dir.parent),
    }
    return env


def _run_posix_shell(shell: str, bin_dir: Path, snippet: str) -> subprocess.CompletedProcess[str]:
    shell_path = shutil.which(shell)
    if shell_path is None:
        pytest.skip(f"{shell} not installed")
    script = f"""
toolbox_require_commands() {{ return 0; }}
source "{OP_SH}"
{snippet}
"""
    return subprocess.run(
        [shell_path, "-c", script],
        capture_output=True,
        text=True,
        env=_shell_env(bin_dir),
        check=False,
    )


@pytest.mark.parametrize("shell", ["zsh", "bash"])
def test_op_signin_and_signout_posix(shell: str, tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "op.log"
    _make_fake_op(bin_dir, log_file, mode="ok")

    res = _run_posix_shell(
        shell,
        bin_dir,
        """
op.signin --account my
printf 'AFTER_SIGNIN:%s:%s\\n' "${OP_BIOMETRIC_UNLOCK_ENABLED:-UNSET}" "${OP_SESSION_my:-UNSET}"
op.signout
printf 'AFTER_SIGNOUT:%s:%s\\n' "${OP_BIOMETRIC_UNLOCK_ENABLED:-UNSET}" "${OP_SESSION_my:-UNSET}"
""",
    )
    assert res.returncode == 0, res.stderr
    assert "AFTER_SIGNIN:false:fake-token-123" in res.stdout
    assert "AFTER_SIGNOUT:UNSET:UNSET" in res.stdout
    log_lines = log_file.read_text(encoding="utf-8").splitlines()
    assert log_lines == [
        "BIOMETRIC=false ARGS=signin --account my",
        "BIOMETRIC=false ARGS=signout",
    ]


@pytest.mark.parametrize("shell", ["zsh", "bash"])
def test_op_signin_failure_leaves_biometric_unset(shell: str, tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "op.log"
    _make_fake_op(bin_dir, log_file, mode="fail_signin")

    res = _run_posix_shell(
        shell,
        bin_dir,
        """
op.signin
rc=$?
printf 'RC=%s BIO=%s\\n' "$rc" "${OP_BIOMETRIC_UNLOCK_ENABLED:-UNSET}"
""",
    )
    assert res.returncode == 0
    assert "RC=1 BIO=UNSET" in res.stdout
    assert "op account add" in res.stderr


@pytest.mark.parametrize("shell", ["zsh", "bash"])
def test_op_signin_rejects_raw_and_supports_help(shell: str, tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "op.log"
    _make_fake_op(bin_dir, log_file, mode="ok")

    res_raw = _run_posix_shell(shell, bin_dir, "op.signin --raw")
    assert res_raw.returncode == 1
    assert "--raw is not supported" in res_raw.stderr
    assert not log_file.exists()

    res_help = _run_posix_shell(shell, bin_dir, "op.signin --help")
    assert res_help.returncode == 0
    assert "Usage: op.signin" in res_help.stdout
    assert not log_file.exists()


@pytest.mark.parametrize("shell", ["zsh", "bash"])
def test_op_signout_clears_env_even_when_expired_or_empty(shell: str, tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "op.log"
    _make_fake_op(bin_dir, log_file, mode="fail_signout")

    res = _run_posix_shell(
        shell,
        bin_dir,
        """
export OP_BIOMETRIC_UNLOCK_ENABLED=false
export OP_SESSION_work=stale-token
op.signout
printf 'AFTER:%s:%s\\n' "${OP_BIOMETRIC_UNLOCK_ENABLED:-UNSET}" "${OP_SESSION_work:-UNSET}"
""",
    )
    assert res.returncode == 0
    assert "AFTER:UNSET:UNSET" in res.stdout

    # Without any OP_SESSION_* set, op.signout should clear OP_BIOMETRIC_UNLOCK_ENABLED without calling op
    log_file.unlink()
    res_idle = _run_posix_shell(
        shell,
        bin_dir,
        """
export OP_BIOMETRIC_UNLOCK_ENABLED=false
op.signout
printf 'IDLE:%s\\n' "${OP_BIOMETRIC_UNLOCK_ENABLED:-UNSET}"
""",
    )
    assert res_idle.returncode == 0
    assert "IDLE:UNSET" in res_idle.stdout
    assert not log_file.exists()


def test_op_signin_and_signout_nushell(tmp_path: Path) -> None:
    nu_path = shutil.which("nu")
    if nu_path is None:
        pytest.skip("nu not installed")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "op.log"
    _make_fake_op(bin_dir, log_file, mode="ok")

    nu_code = f"""
use "{OP_NU}" *
op.signin --account my
print $"AFTER_SIGNIN:($env.OP_BIOMETRIC_UNLOCK_ENABLED? | default 'UNSET'):($env.OP_SESSION_my? | default 'UNSET')"
op.signout
print $"AFTER_SIGNOUT:($env.OP_BIOMETRIC_UNLOCK_ENABLED? | default 'UNSET'):($env.OP_SESSION_my? | default 'UNSET')"
"""
    res = subprocess.run(
        [nu_path, "--no-config-file", "--plugins", "[]", "-c", nu_code],
        capture_output=True,
        text=True,
        env={**os.environ, **_shell_env(bin_dir)},
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert "AFTER_SIGNIN:false:fake-token-123" in res.stdout
    assert "AFTER_SIGNOUT:UNSET:UNSET" in res.stdout
    log_lines = log_file.read_text(encoding="utf-8").splitlines()
    assert log_lines == [
        "BIOMETRIC=false ARGS=signin --account my",
        "BIOMETRIC=false ARGS=signout",
    ]
