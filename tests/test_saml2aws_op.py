"""Tests for saml2aws-op TOTP timing, retry filtering, env secret passing, and CLI parsing."""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import patch

from rich.console import Console

MODULE_PATH = Path(__file__).parents[1] / "scripts/aws/saml2aws-op.py"
SPEC = importlib.util.spec_from_file_location("saml2aws_op", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
saml2aws_op = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = saml2aws_op
SPEC.loader.exec_module(saml2aws_op)


class FakeClock:
    """Deterministic clock whose sleep advances time."""

    def __init__(self, start: float) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@dataclass
class FakeStatus:
    updates: list[str] = field(default_factory=list)

    def update(self, message: str) -> None:
        self.updates.append(message)


class TestOpCredentialParsing(unittest.TestCase):
    def test_parse_op_credentials_json_list(self) -> None:
        payload = json.dumps(
            [
                {"id": "username", "label": "username", "value": " alice@example.com "},
                {"id": "password", "label": "password", "value": " s3cr3t pass "},
            ]
        )
        username, password = saml2aws_op.parse_op_credentials_json(payload)
        self.assertEqual(username, "alice@example.com")
        self.assertEqual(password, " s3cr3t pass ")

    def test_parse_op_credentials_json_purpose_fallback(self) -> None:
        payload = json.dumps(
            [
                {"label": "Email", "purpose": "USERNAME", "value": "bob@example.com"},
                {"label": "Passphrase", "purpose": "PASSWORD", "value": "hunter2"},
            ]
        )
        self.assertEqual(
            saml2aws_op.parse_op_credentials_json(payload),
            ("bob@example.com", "hunter2"),
        )

    def test_parse_op_credentials_json_single_dict_missing_password(self) -> None:
        payload = json.dumps({"label": "username", "value": "alice@example.com"})
        with self.assertRaisesRegex(RuntimeError, "password"):
            saml2aws_op.parse_op_credentials_json(payload)

    def test_parse_op_credentials_json_empty_fields(self) -> None:
        payload = json.dumps(
            [
                {"label": "username", "value": "   "},
                {"label": "password", "value": ""},
            ]
        )
        with self.assertRaisesRegex(RuntimeError, "username, password"):
            saml2aws_op.parse_op_credentials_json(payload)

    def test_parse_op_credentials_json_invalid_json(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "parse 1Password CLI JSON"):
            saml2aws_op.parse_op_credentials_json("{not json")

    def test_parse_op_credentials_json_unexpected_type(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "Unexpected JSON structure"):
            saml2aws_op.parse_op_credentials_json('"scalar"')

    def test_fetch_jumpcloud_credentials_uses_single_op_json_call(self) -> None:
        payload = json.dumps(
            [
                {"label": "username", "value": "alice@example.com"},
                {"label": "password", "value": "topsecret"},
            ]
        )
        with patch.object(saml2aws_op, "run_op_command", return_value=payload) as mock_op:
            creds = saml2aws_op.fetch_jumpcloud_credentials("JumpCloud")

        self.assertEqual(creds, ("alice@example.com", "topsecret"))
        mock_op.assert_called_once_with(
            [
                "op",
                "item",
                "get",
                "JumpCloud",
                "--fields",
                "label=username,label=password",
                "--reveal",
                "--format",
                "json",
            ]
        )

    def test_run_op_command_timeout_raises_runtime_error(self) -> None:
        with (
            patch.object(
                saml2aws_op.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(cmd=["op"], timeout=10),
            ),
            self.assertRaisesRegex(RuntimeError, "Timed out"),
        ):
            saml2aws_op.run_op_command(["op", "item", "get", "JumpCloud"], timeout=10)


class TestTotpTiming(unittest.TestCase):
    def test_fetch_automated_otp_immediately_when_window_has_time(self) -> None:
        clock = FakeClock(100.0)
        code, fetched_at = saml2aws_op.fetch_automated_otp(
            lambda: " 123456\n", clock=clock, sleep=clock.sleep
        )
        self.assertEqual(code, "123456")
        self.assertEqual(fetched_at, 100.0)
        self.assertEqual(clock.sleeps, [])

    def test_fetch_automated_otp_waits_across_rollover_when_near_boundary(self) -> None:
        clock = FakeClock(116.0)
        status = FakeStatus()
        calls_at: list[float] = []

        def supplier() -> str:
            calls_at.append(clock.now)
            return f"{saml2aws_op.totp_window_index(clock.now):06d}"

        code, fetched_at = saml2aws_op.fetch_automated_otp(
            supplier, status=status, clock=clock, sleep=clock.sleep
        )

        self.assertEqual(code, "000004")
        self.assertEqual(len(calls_at), 1)
        self.assertAlmostEqual(calls_at[0], 120.5)
        self.assertAlmostEqual(fetched_at, 120.5)
        self.assertAlmostEqual(sum(clock.sleeps), 4.5)
        self.assertTrue(any("Waiting" in msg for msg in status.updates))

    def test_fetch_automated_otp_retry_waits_for_next_window_and_distinct_code(self) -> None:
        clock = FakeClock(103.0)
        calls_at: list[float] = []

        def supplier() -> str:
            calls_at.append(clock.now)
            return "111111" if saml2aws_op.totp_window_index(clock.now) == 3 else "222222"

        code, fetched_at = saml2aws_op.fetch_automated_otp(
            supplier,
            previous_codes={"111111"},
            previous_fetch_time=100.0,
            clock=clock,
            sleep=clock.sleep,
        )

        self.assertEqual(code, "222222")
        self.assertEqual([round(t, 1) for t in calls_at], [120.5])
        self.assertAlmostEqual(fetched_at, 120.5)

    def test_fetch_automated_otp_retry_already_in_next_window_fetches_immediately(self) -> None:
        clock = FakeClock(121.0)
        code, fetched_at = saml2aws_op.fetch_automated_otp(
            lambda: "222222",
            previous_codes={"111111"},
            previous_fetch_time=113.0,
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertEqual(code, "222222")
        self.assertAlmostEqual(fetched_at, 121.0)
        self.assertEqual(clock.sleeps, [])

    def test_fetch_automated_otp_polls_on_lag_and_backs_off(self) -> None:
        clock = FakeClock(121.0)
        calls_at: list[float] = []

        def supplier() -> str:
            calls_at.append(clock.now)
            return "222222" if saml2aws_op.totp_window_index(clock.now) == 4 else "333333"

        code, fetched_at = saml2aws_op.fetch_automated_otp(
            supplier,
            previous_codes={"222222"},
            previous_fetch_time=119.8,
            refresh_timeout=40.0,
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertEqual(code, "333333")
        self.assertAlmostEqual(fetched_at, 150.5)
        self.assertEqual([round(t, 1) for t in calls_at], [121.0, 122.0, 123.0, 124.0, 150.5])

    def test_fetch_automated_otp_rejects_non_6_digit_code(self) -> None:
        clock = FakeClock(100.0)
        with self.assertRaises(ValueError):
            saml2aws_op.fetch_automated_otp(lambda: "12ab56", clock=clock, sleep=clock.sleep)


class TestCommandEnvAndCliParsing(unittest.TestCase):
    def test_secrets_are_passed_via_env_not_argv(self) -> None:
        command = saml2aws_op.build_saml2aws_command("techops", ["--session-duration=3600"])
        self.assertEqual(
            command,
            [
                "saml2aws",
                "--skip-prompt",
                "login",
                "--force",
                "-a",
                "techops",
                "--mfa=TOTP",
                "--session-duration=3600",
            ],
        )
        for secret in ("alice@example.com", "super-secret", "654321"):
            self.assertFalse(any(secret in arg for arg in command))

        base_env = {"PATH": "/usr/bin", "SAML2AWS_PASSWORD": "stale"}
        env = saml2aws_op.build_saml2aws_env(
            "alice@example.com", "super-secret", "654321", base_env=base_env
        )
        self.assertEqual(env["SAML2AWS_USERNAME"], "alice@example.com")
        self.assertEqual(env["SAML2AWS_PASSWORD"], "super-secret")
        self.assertEqual(env["SAML2AWS_MFA_TOKEN"], "654321")
        self.assertEqual(env["PATH"], "/usr/bin")
        # Ensure original mapping wasn't mutated
        self.assertEqual(base_env["SAML2AWS_PASSWORD"], "stale")

    def test_parse_cli_args_defaults_and_passthrough(self) -> None:
        args, extra = saml2aws_op.parse_cli_args([])
        self.assertEqual(args.alias, "techops")
        self.assertEqual(args.op_item, "JumpCloud")
        self.assertEqual(extra, [])

        args, extra = saml2aws_op.parse_cli_args(["prod", "--session-duration", "3600"])
        self.assertEqual(args.alias, "prod")
        self.assertEqual(extra, ["--session-duration", "3600"])

        args, extra = saml2aws_op.parse_cli_args(["--", "--session-duration", "3600"])
        self.assertEqual(args.alias, "techops")
        self.assertEqual(extra, ["--session-duration", "3600"])

        args, extra = saml2aws_op.parse_cli_args(
            ["--op-item", "JumpCloud Work", "--", "--session-duration", "3600"]
        )
        self.assertEqual(args.alias, "techops")
        self.assertEqual(args.op_item, "JumpCloud Work")
        self.assertEqual(extra, ["--session-duration", "3600"])

        args, extra = saml2aws_op.parse_cli_args(
            ["prod", "--", "--session-duration", "3600"]
        )
        self.assertEqual(args.alias, "prod")
        self.assertEqual(extra, ["--session-duration", "3600"])


class TestRetryClassificationAndPanelRendering(unittest.TestCase):
    def _proc(self, stdout: str = "", stderr: str = "", returncode: int = 1):
        return subprocess.CompletedProcess(
            args=["saml2aws"], returncode=returncode, stdout=stdout, stderr=stderr
        )

    def test_non_mfa_errors_skip_retry(self) -> None:
        non_mfa_cases = [
            ("", "saml2aws: error: unknown long flag '--bogus', try --help"),
            ("", "saml2aws: error: unknown long flag '--mfa-bogus', try --help"),
            ("", "Error loading config: unable to find IDP account 'nope'"),
            ("", "Error authenticating to IdP: Invalid username or password."),
            (
                "Using MFA token for JumpCloud",
                "Error logging into AWS role using SAML assertion: AccessDenied: Not authorized to perform: sts:AssumeRoleWithSAML",
            ),
            (
                "Authenticating with TOTP",
                "Post https://console.jumpcloud.com/userconsole/auth: dial tcp: lookup console.jumpcloud.com: no such host",
            ),
        ]
        for stdout, stderr in non_mfa_cases:
            with self.subTest(stdout=stdout, stderr=stderr):
                self.assertFalse(
                    saml2aws_op.should_retry_with_fresh_otp(
                        self._proc(stdout=stdout, stderr=stderr)
                    )
                )

    def test_mfa_and_ambiguous_auth_errors_allow_retry(self) -> None:
        retryable_outputs = [
            "Error authenticating to IdP: Invalid TOTP token",
            "JumpCloud reported: Verification code was invalid",
            "Error authenticating to IdP: 401 Unauthorized",
            "",
        ]
        for output in retryable_outputs:
            with self.subTest(output=output):
                self.assertTrue(saml2aws_op.should_retry_with_fresh_otp(self._proc(stderr=output)))

    def test_render_attempts_panel_preserves_rich_markup_literals(self) -> None:
        proc = self._proc(
            stdout="Using profile [default] with [bold]role[/bold]",
            stderr="[ERROR] unexpected [/closing] tag",
            returncode=0,
        )
        panel = saml2aws_op.render_attempts_panel([(1, proc)])
        recorder = Console(file=io.StringIO(), record=True, width=120)
        recorder.print(panel)
        rendered = recorder.export_text()
        self.assertIn("Attempt 1", rendered)
        self.assertIn("[default]", rendered)
        self.assertIn("[bold]role[/bold]", rendered)
        self.assertIn("[ERROR] unexpected [/closing] tag", rendered)

    def test_run_saml2aws_command_handles_timeout_with_bytes_output(self) -> None:
        timeout_err = subprocess.TimeoutExpired(
            cmd=["saml2aws"],
            timeout=15,
            output=b"partial stdout",
            stderr=b"partial stderr",
        )
        with patch.object(saml2aws_op.subprocess, "run", side_effect=timeout_err):
            result, timed_out = saml2aws_op.run_saml2aws_command(
                ["saml2aws"], env={"PATH": "/usr/bin"}, timeout=15
            )
        self.assertTrue(timed_out)
        self.assertEqual(result.returncode, 124)
        self.assertEqual(result.stdout, "partial stdout")
        self.assertIn("partial stderr", result.stderr)
        self.assertIn("Timed out after 15s", result.stderr)


class TestMainOrchestration(unittest.TestCase):
    def test_main_retries_after_mfa_failure_with_fresh_distinct_otp_in_env(self) -> None:
        clock = FakeClock(100.0)
        invocations: list[tuple[list[str], dict[str, str]]] = []

        def fake_op(args: list[str]) -> str:
            if "--format" in args:
                return json.dumps(
                    [
                        {"label": "username", "value": "alice@example.com"},
                        {"label": "password", "value": "s3cr3t"},
                    ]
                )
            if "--otp" in args:
                return "111111" if saml2aws_op.totp_window_index(clock.now) == 3 else "222222"
            raise AssertionError(f"Unexpected op args: {args}")

        def fake_run_saml2aws(command, *, env, timeout):
            invocations.append((list(command), dict(env)))
            if len(invocations) == 1:
                return (
                    subprocess.CompletedProcess(
                        args=list(command),
                        returncode=1,
                        stdout="",
                        stderr="Error authenticating to IdP: Invalid TOTP token",
                    ),
                    False,
                )
            return (
                subprocess.CompletedProcess(
                    args=list(command),
                    returncode=0,
                    stdout="Logged in as [techops]",
                    stderr="",
                ),
                False,
            )

        with (
            patch.object(saml2aws_op, "command_available", return_value=True),
            patch.object(saml2aws_op, "running_over_ssh", return_value=False),
            patch.object(saml2aws_op, "run_op_command", side_effect=fake_op) as mock_op,
            patch.object(saml2aws_op, "run_saml2aws_command", side_effect=fake_run_saml2aws),
            patch.object(saml2aws_op, "console", Console(quiet=True)),
        ):
            rc = saml2aws_op.main(["--", "--session-duration", "3600"], clock=clock, sleep=clock.sleep)

        self.assertEqual(rc, 0)
        self.assertEqual(len(invocations), 2)
        # 1 credentials JSON fetch + 2 OTP fetches = 3 total op calls across 2 attempts
        self.assertEqual(mock_op.call_count, 3)

        cmd1, env1 = invocations[0]
        cmd2, env2 = invocations[1]
        self.assertEqual(cmd2, cmd1)
        self.assertEqual(
            cmd1,
            [
                "saml2aws",
                "--skip-prompt",
                "login",
                "--force",
                "-a",
                "techops",
                "--mfa=TOTP",
                "--session-duration",
                "3600",
            ],
        )
        self.assertEqual(env1["SAML2AWS_MFA_TOKEN"], "111111")
        self.assertEqual(env2["SAML2AWS_MFA_TOKEN"], "222222")
        self.assertEqual(env1["SAML2AWS_PASSWORD"], "s3cr3t")
        self.assertNotIn("--password=s3cr3t", cmd1)
        self.assertNotIn("--mfa-token=111111", cmd1)
        self.assertAlmostEqual(clock.now, 120.5)

    def test_main_skips_retry_on_non_mfa_error(self) -> None:
        clock = FakeClock(100.0)
        calls = 0

        def fake_op(args: list[str]) -> str:
            if "--format" in args:
                return json.dumps(
                    [
                        {"label": "username", "value": "alice@example.com"},
                        {"label": "password", "value": "wrong"},
                    ]
                )
            return "111111"

        def fake_run_saml2aws(command, *, env, timeout):
            nonlocal calls
            calls += 1
            return (
                subprocess.CompletedProcess(
                    args=list(command),
                    returncode=1,
                    stdout="",
                    stderr="Error authenticating to IdP: Invalid username or password.",
                ),
                False,
            )

        with (
            patch.object(saml2aws_op, "command_available", return_value=True),
            patch.object(saml2aws_op, "running_over_ssh", return_value=False),
            patch.object(saml2aws_op, "run_op_command", side_effect=fake_op),
            patch.object(saml2aws_op, "run_saml2aws_command", side_effect=fake_run_saml2aws),
            patch.object(saml2aws_op, "console", Console(quiet=True)),
        ):
            rc = saml2aws_op.main([], clock=clock, sleep=clock.sleep)

        self.assertEqual(rc, 1)
        self.assertEqual(calls, 1)
        self.assertEqual(clock.sleeps, [])

    def test_main_falls_back_to_manual_prompts_on_op_failure(self) -> None:
        clock = FakeClock(100.0)
        seen_envs: list[dict[str, str]] = []

        def fake_run_saml2aws(command, *, env, timeout):
            seen_envs.append(dict(env))
            return (
                subprocess.CompletedProcess(args=list(command), returncode=0, stdout="ok", stderr=""),
                False,
            )

        with (
            patch.object(saml2aws_op, "command_available", return_value=True),
            patch.object(saml2aws_op, "running_over_ssh", return_value=False),
            patch.object(
                saml2aws_op,
                "run_op_command",
                side_effect=RuntimeError("[ERROR] [/broken] 1Password locked"),
            ),
            patch.object(
                saml2aws_op,
                "prompt_for_credentials",
                return_value=("manual@example.com", "manual-pass", "999888"),
            ) as mock_prompt,
            patch.object(saml2aws_op, "run_saml2aws_command", side_effect=fake_run_saml2aws),
            patch.object(
                saml2aws_op,
                "console",
                Console(file=io.StringIO(), record=True, width=120),
            ) as recorder,
        ):
            rc = saml2aws_op.main([], clock=clock, sleep=clock.sleep)

        self.assertEqual(rc, 0)
        self.assertIn("[ERROR] [/broken] 1Password locked", recorder.export_text())
        mock_prompt.assert_called_once()
        self.assertEqual(len(seen_envs), 1)
        self.assertEqual(seen_envs[0]["SAML2AWS_USERNAME"], "manual@example.com")
        self.assertEqual(seen_envs[0]["SAML2AWS_PASSWORD"], "manual-pass")
        self.assertEqual(seen_envs[0]["SAML2AWS_MFA_TOKEN"], "999888")

    def test_main_ssh_session_skips_op_and_prompts_interactively(self) -> None:
        seen_envs: list[dict[str, str]] = []

        def fake_run_saml2aws(command, *, env, timeout):
            seen_envs.append(dict(env))
            return (
                subprocess.CompletedProcess(args=list(command), returncode=0, stdout="ok", stderr=""),
                False,
            )

        with (
            patch.object(saml2aws_op, "command_available", return_value=True),
            patch.object(saml2aws_op, "running_over_ssh", return_value=True),
            patch.object(saml2aws_op, "run_op_command") as mock_op,
            patch.object(
                saml2aws_op,
                "prompt_for_credentials",
                return_value=("ssh@example.com", "ssh-pass", "123123"),
            ) as mock_prompt,
            patch.object(saml2aws_op, "run_saml2aws_command", side_effect=fake_run_saml2aws),
            patch.object(saml2aws_op, "console", Console(quiet=True)),
        ):
            rc = saml2aws_op.main([])

        self.assertEqual(rc, 0)
        mock_op.assert_not_called()
        mock_prompt.assert_called_once()
        self.assertEqual(seen_envs[0]["SAML2AWS_MFA_TOKEN"], "123123")

    def test_main_timeout_skips_retry_and_returns_124(self) -> None:
        clock = FakeClock(100.0)
        calls = 0

        def fake_op(args: list[str]) -> str:
            if "--format" in args:
                return json.dumps(
                    [
                        {"label": "username", "value": "alice@example.com"},
                        {"label": "password", "value": "s3cr3t"},
                    ]
                )
            return "111111"

        def fake_run_saml2aws(command, *, env, timeout):
            nonlocal calls
            calls += 1
            return (
                subprocess.CompletedProcess(
                    args=list(command),
                    returncode=124,
                    stdout="",
                    stderr="Timed out after 120s waiting for saml2aws login.",
                ),
                True,
            )

        with (
            patch.object(saml2aws_op, "command_available", return_value=True),
            patch.object(saml2aws_op, "running_over_ssh", return_value=False),
            patch.object(saml2aws_op, "run_op_command", side_effect=fake_op),
            patch.object(saml2aws_op, "run_saml2aws_command", side_effect=fake_run_saml2aws),
            patch.object(saml2aws_op, "console", Console(quiet=True)),
        ):
            rc = saml2aws_op.main([], clock=clock, sleep=clock.sleep)

        self.assertEqual(rc, 124)
        self.assertEqual(calls, 1)
        self.assertEqual(clock.sleeps, [])

    def test_main_returns_1_when_saml2aws_missing(self) -> None:
        with (
            patch.object(saml2aws_op, "command_available", return_value=False),
            patch.object(saml2aws_op, "console", Console(quiet=True)),
        ):
            self.assertEqual(saml2aws_op.main([]), 1)

    def test_main_returns_130_on_keyboard_interrupt(self) -> None:
        with (
            patch.object(saml2aws_op, "command_available", return_value=True),
            patch.object(saml2aws_op, "running_over_ssh", return_value=False),
            patch.object(saml2aws_op, "gather_credentials", side_effect=KeyboardInterrupt()),
            patch.object(saml2aws_op, "console", Console(quiet=True)),
        ):
            self.assertEqual(saml2aws_op.main([]), 130)


if __name__ == "__main__":
    unittest.main()
