#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "rich",
# ]
# bin-name = "saml2aws-op"
# ///

"""
Sign in to AWS through JumpCloud with saml2aws and secrets from 1Password.

Usage:
  saml2aws-op
  uv run --script scripts/aws/saml2aws-op.py

The script:
  - Pulls JumpCloud username, password, and one-time password (OTP) from the
    1Password CLI (`op`) when available outside of SSH.
  - Falls back to interactive prompts when running over SSH or if `op` is
    unavailable or fails.
  - Passes credentials and OTP to `saml2aws` via environment variables
    (`SAML2AWS_USERNAME`, `SAML2AWS_PASSWORD`, `SAML2AWS_MFA_TOKEN`) rather
    than command-line flags.
  - Guards automated TOTP fetches against 30-second window rollovers and, on
    likely MFA failures, waits for a fresh distinct OTP before retrying once.
  - Defaults to the `techops` alias and forwards extra flags to `saml2aws login`.

You must unlock 1Password in advance so the CLI can read the JumpCloud item.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence

from rich.console import Console
from rich.markup import escape as escape_markup
from rich.panel import Panel
from rich.prompt import Prompt
from rich.status import Status
from rich.text import Text

DEFAULT_OP_ITEM = "JumpCloud"
DEFAULT_ALIAS = "techops"

OP_COMMAND_TIMEOUT_SECONDS = 60.0
SAML2AWS_TIMEOUT_SECONDS = 120.0
TOTP_PERIOD_SECONDS = 30.0
TOTP_MIN_REMAINING_SECONDS = 6.0
TOTP_ROLLOVER_BUFFER_SECONDS = 0.5
TOTP_REFRESH_TIMEOUT_SECONDS = 40.0
TOTP_POLL_INTERVAL_SECONDS = 1.0

_NON_MFA_ERROR_PATTERNS = (
    # CLI usage / flag parsing errors (kingpin)
    "unknown long flag",
    "unknown short flag",
    "usage: saml2aws",
    "expected argument for flag",
    # Missing/invalid saml2aws config or IDP account
    "unable to load idp account",
    "unable to find idp account",
    "cannot find idp account",
    "no idp account",
    "error loading config",
    "failed to load config",
    "account not found",
    "no such file or directory",
    # Explicit credential/account-lockout failures (avoid double-submitting bad password)
    "invalid username or password",
    "incorrect username or password",
    "invalid password",
    "account locked",
    "user is locked",
    "password expired",
    # Post-IdP AWS STS / IAM role failures
    "sts:assumerolewithsaml",
    "assumerolewithsaml",
    "accessdenied",
    "invalididentitytoken",
    "expiredtokenexception",
    "invalidclienttokenid",
    "error assuming role",
    "failed to assume role",
    "no roles to assume",
    "error logging into aws role",
    # Network / DNS / TLS transport failures
    "no such host",
    "connection refused",
    "network is unreachable",
    "i/o timeout",
    "tls: failed to verify certificate",
    "x509:",
)

console = Console()


def running_over_ssh() -> bool:
    """Return True when the current shell rides over SSH."""
    return any(
        os.environ.get(var) for var in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")
    )


def command_available(command: str) -> bool:
    """Return whether an executable is present in PATH."""
    return shutil.which(command) is not None


def totp_window_index(now: float, period: float = TOTP_PERIOD_SECONDS) -> int:
    """Return the RFC 6238 TOTP time-step counter for the given Unix timestamp."""
    return int(now // period)


def totp_window_remaining(now: float, period: float = TOTP_PERIOD_SECONDS) -> float:
    """Return seconds remaining until the next TOTP window boundary."""
    return period - (now % period)


def _wait_with_status(
    seconds: float,
    message_builder: Callable[[int], str],
    *,
    status: Status | None,
    sleep: Callable[[float], None],
) -> None:
    """Sleep for `seconds` in <=1s increments, updating Rich status countdown text."""
    remaining = seconds
    while remaining > 1e-9:
        if status is not None:
            status.update(message_builder(max(1, math.ceil(remaining))))
        step = min(1.0, remaining)
        sleep(step)
        remaining -= step


def _decode_output(value: str | bytes | None) -> str:
    """Convert subprocess output (str, bytes, or None) into a stripped string."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode(errors="replace").strip()
    return value.strip()


def run_op_command(
    arguments: Sequence[str], *, timeout: float = OP_COMMAND_TIMEOUT_SECONDS
) -> str:
    """Execute the 1Password CLI and return stripped stdout."""
    try:
        result = subprocess.run(
            arguments,
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(
            f"Timed out after {timeout:.0f}s waiting for 1Password CLI (op)"
        ) from error
    except subprocess.CalledProcessError as error:
        stderr = _decode_output(error.stderr)
        stdout = _decode_output(error.stdout)
        details = stderr or stdout or "Unknown 1Password CLI error"
        raise RuntimeError(details) from error
    return result.stdout.strip()


def parse_op_credentials_json(raw_json: str) -> tuple[str, str]:
    """Parse `op item get --fields label=username,label=password --reveal --format json` output."""
    try:
        payload = json.loads(raw_json)
    except json.JSONDecodeError as error:
        raise RuntimeError(
            f"Failed to parse 1Password CLI JSON output: {error}"
        ) from error

    if isinstance(payload, dict):
        fields: list[object] = [payload]
    elif isinstance(payload, list):
        fields = payload
    else:
        raise RuntimeError(  # noqa: TRY004
            "Unexpected JSON structure from 1Password CLI"
        )

    extracted: dict[str, str] = {}
    for entry in fields:
        if not isinstance(entry, dict):
            continue
        raw_value = entry.get("value")
        if not isinstance(raw_value, str):
            continue
        label = str(entry.get("label") or "").strip().lower()
        purpose = str(entry.get("purpose") or "").strip().lower()
        if label in {"username", "password"}:
            extracted[label] = raw_value
        elif purpose in {"username", "password"} and purpose not in extracted:
            extracted[purpose] = raw_value

    username = extracted.get("username", "").strip()
    password = extracted.get("password", "")
    missing = [
        name
        for name, value in (("username", username), ("password", password))
        if not value
    ]
    if missing:
        raise RuntimeError(
            f"1Password item is missing non-empty field(s): {', '.join(missing)}"
        )

    return username, password


def fetch_jumpcloud_credentials(item_name: str) -> tuple[str, str]:
    """Return the JumpCloud username and password from 1Password in one CLI call."""
    raw_json = run_op_command(
        [
            "op",
            "item",
            "get",
            item_name,
            "--fields",
            "label=username,label=password",
            "--reveal",
            "--format",
            "json",
        ]
    )
    return parse_op_credentials_json(raw_json)


def fetch_jumpcloud_otp(item_name: str) -> str:
    """Return the current JumpCloud OTP from 1Password."""
    return run_op_command(["op", "item", "get", item_name, "--otp"])


def fetch_automated_otp(
    otp_supplier: Callable[[], str],
    *,
    previous_codes: set[str] | None = None,
    previous_fetch_time: float | None = None,
    status: Status | None = None,
    period: float = TOTP_PERIOD_SECONDS,
    min_remaining: float = TOTP_MIN_REMAINING_SECONDS,
    rollover_buffer: float = TOTP_ROLLOVER_BUFFER_SECONDS,
    refresh_timeout: float = TOTP_REFRESH_TIMEOUT_SECONDS,
    poll_interval: float = TOTP_POLL_INTERVAL_SECONDS,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[str, float]:
    """Fetch a validated 6-digit TOTP code without risking rollover or reuse.

    - Avoids fetching a code with fewer than `min_remaining` seconds left in the current window.
    - When retrying after rejected code(s), waits for the next TOTP window and polls until
      the provider yields a distinct 6-digit code (backing off to the next window after 3
      unchanged polls to avoid hammering `op`, up to `refresh_timeout`).
    """
    rejected = set(previous_codes or ())
    start_time = clock()
    deadline = start_time + refresh_timeout

    if rejected and previous_fetch_time is not None:
        now = clock()
        if totp_window_index(now, period) == totp_window_index(
            previous_fetch_time, period
        ):
            wait_seconds = totp_window_remaining(now, period) + rollover_buffer
            remaining_budget = deadline - now
            if remaining_budget <= 0:
                raise TimeoutError("Timed out waiting for a new MFA verification code")
            _wait_with_status(
                min(wait_seconds, remaining_budget),
                lambda secs: f"MFA code rejected; waiting {secs}s for next code window",
                status=status,
                sleep=sleep,
            )

    same_code_polls = 0
    while True:
        now = clock()
        remaining = totp_window_remaining(now, period)

        if remaining < min_remaining:
            wait_seconds = remaining + rollover_buffer
            if rejected:
                remaining_budget = deadline - now
                if remaining_budget <= 0:
                    raise TimeoutError(
                        "Timed out waiting for a new MFA verification code"
                    )
                wait_seconds = min(wait_seconds, remaining_budget)
            _wait_with_status(
                wait_seconds,
                lambda secs: f"Waiting {secs}s for next MFA code window",
                status=status,
                sleep=sleep,
            )
            same_code_polls = 0
            now = clock()

        fetched_at = now
        code = otp_supplier().strip()
        if not re.fullmatch(r"\d{6}", code):
            raise ValueError("MFA code must be exactly 6 digits")

        if code not in rejected:
            return code, fetched_at

        now = clock()
        if now >= deadline:
            raise TimeoutError("Timed out waiting for a new MFA verification code")

        same_code_polls += 1
        remaining_budget = max(0.0, deadline - now)
        if same_code_polls > 3 and totp_window_remaining(now, period) > poll_interval:
            wait_seconds = min(
                totp_window_remaining(now, period) + rollover_buffer,
                remaining_budget,
            )
            same_code_polls = 0
            status_builder = (
                lambda secs: f"MFA code unchanged; waiting {secs}s for next code window"
            )
        else:
            wait_seconds = min(poll_interval, remaining_budget)
            status_builder = lambda secs: f"Waiting for a fresh MFA code ({secs}s)"

        if wait_seconds <= 0:
            raise TimeoutError("Timed out waiting for a new MFA verification code")
        _wait_with_status(
            wait_seconds,
            status_builder,
            status=status,
            sleep=sleep,
        )


def prompt_for_credentials() -> tuple[str, str, str]:
    """Prompt for JumpCloud username, password, and OTP."""
    console.print("[yellow]Enter JumpCloud credentials.[/yellow]")
    username = Prompt.ask("Username").strip()
    password = Prompt.ask("Password", password=True)
    otp = Prompt.ask("OTP").strip()
    return username, password, otp


def gather_credentials(
    item_name: str,
    allow_op: bool,
    *,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[str, str, str, float | None, bool]:
    """Load credentials either from 1Password or interactive prompts.

    Returns:
        username, password, otp, otp_fetched_at, used_1password
    """
    if allow_op and command_available("op"):
        with console.status(
            "Pulling JumpCloud credentials from 1Password...", spinner="dots"
        ) as op_status:
            try:
                username, password = fetch_jumpcloud_credentials(item_name)
                otp, otp_fetched_at = fetch_automated_otp(
                    lambda: fetch_jumpcloud_otp(item_name),
                    status=op_status,
                    clock=clock,
                    sleep=sleep,
                )
                return username, password, otp, otp_fetched_at, True
            except (RuntimeError, ValueError, TimeoutError) as error:
                console.log(
                    f"[red]1Password lookup failed:[/red] {escape_markup(str(error))}"
                )
                console.print("[yellow]Falling back to interactive prompts.[/yellow]")
    elif allow_op:
        console.print(
            "[yellow]1Password CLI not found. Prompting for credentials.[/yellow]"
        )

    username, password, otp = prompt_for_credentials()
    return username, password, otp, None, False


def build_argument_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for the wrapper."""
    parser = argparse.ArgumentParser(
        description="Call saml2aws with secrets pulled from 1Password when possible.",
        epilog=(
            "Extra flags are forwarded to `saml2aws login`. When passing a "
            "space-separated flag without specifying an alias, use `--flag=value` "
            "or place `--` before the forwarded flags (for example: "
            "`saml2aws-op -- --session-duration 3600`)."
        ),
    )
    parser.add_argument(
        "alias",
        nargs="?",
        default=DEFAULT_ALIAS,
        help=f"saml2aws profile alias passed to `saml2aws login -a` (default: {DEFAULT_ALIAS}).",
    )
    parser.add_argument(
        "--op-item",
        default=DEFAULT_OP_ITEM,
        help=f"1Password item to read (default: {DEFAULT_OP_ITEM}).",
    )
    return parser


def parse_cli_args(
    argv: Sequence[str] | None = None,
) -> tuple[argparse.Namespace, list[str]]:
    """Parse wrapper arguments and collect extra flags forwarded to `saml2aws login`."""
    raw_args = list(sys.argv[1:] if argv is None else argv)
    passthrough_args: list[str] = []
    if "--" in raw_args:
        sep = raw_args.index("--")
        passthrough_args = raw_args[sep + 1 :]
        raw_args = raw_args[:sep]

    parser = build_argument_parser()
    args, unknown_args = parser.parse_known_args(raw_args)
    return args, [*unknown_args, *passthrough_args]


def build_saml2aws_command(
    alias: str, extra_args: Sequence[str]
) -> list[str]:
    """Construct the saml2aws command without putting secrets in argv."""
    return [
        "saml2aws",
        "--skip-prompt",
        "login",
        "--force",
        "-a",
        alias,
        "--mfa=TOTP",
        *extra_args,
    ]


def build_saml2aws_env(
    username: str,
    password: str,
    otp: str,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return subprocess environment with JumpCloud credentials and OTP."""
    env = dict(os.environ if base_env is None else base_env)
    env["SAML2AWS_USERNAME"] = username
    env["SAML2AWS_PASSWORD"] = password
    env["SAML2AWS_MFA_TOKEN"] = otp
    return env


def should_retry_with_fresh_otp(result: subprocess.CompletedProcess[str]) -> bool:
    """Return False when saml2aws output clearly indicates a non-MFA failure."""
    combined = "\n".join(
        part
        for part in (_decode_output(result.stdout), _decode_output(result.stderr))
        if part
    ).lower()

    return not any(pattern in combined for pattern in _NON_MFA_ERROR_PATTERNS)


def run_saml2aws_command(
    command: Sequence[str],
    *,
    env: Mapping[str, str],
    timeout: float = SAML2AWS_TIMEOUT_SECONDS,
) -> tuple[subprocess.CompletedProcess[str], bool]:
    """Execute `saml2aws login` with a timeout, returning `(result, timed_out)`."""
    try:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            env=dict(env),
            timeout=timeout,
        )
        return result, False
    except subprocess.TimeoutExpired as error:
        stdout_text = _decode_output(error.stdout)
        stderr_parts = [
            part
            for part in (
                _decode_output(error.stderr),
                f"Timed out after {timeout:.0f}s waiting for saml2aws login.",
            )
            if part
        ]
        return (
            subprocess.CompletedProcess(
                args=list(command),
                returncode=124,
                stdout=stdout_text,
                stderr="\n".join(stderr_parts),
            ),
            True,
        )


def render_attempts_panel(
    attempt_results: Sequence[tuple[int, subprocess.CompletedProcess[str]]],
) -> Panel:
    """Build a Rich Panel displaying attempt output safely without markup parsing."""
    content = Text()
    for index, (attempt, result) in enumerate(attempt_results):
        if index > 0:
            content.append("\n\n")
        content.append(f"Attempt {attempt}\n", style="bold")
        stdout_text = _decode_output(result.stdout)
        stderr_text = _decode_output(result.stderr)
        body_parts = [part for part in (stdout_text, stderr_text) if part]
        body = "\n".join(body_parts).strip() or "<no output>"
        content.append(body)

    return Panel.fit(content, title="saml2aws", border_style="cyan")


def main(
    argv: Sequence[str] | None = None,
    *,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Entrypoint for the CLI wrapper."""
    try:
        args, saml2aws_args = parse_cli_args(argv)

        console.log("Logging into AWS via JumpCloud using saml2aws")

        if not command_available("saml2aws"):
            console.print(
                "[red]Error:[/red] saml2aws not found in PATH. Install it and retry."
            )
            return 1

        ssh_session = running_over_ssh()
        allow_op = not ssh_session
        if ssh_session:
            console.log(
                "[yellow]SSH session detected. Prompting for JumpCloud credentials.[/yellow]"
            )

        username, password, otp, otp_fetched_at, used_op = gather_credentials(
            args.op_item,
            allow_op=allow_op,
            clock=clock,
            sleep=sleep,
        )

        attempt_results: list[tuple[int, subprocess.CompletedProcess[str]]] = []
        rejected_otps: set[str] = set()
        max_attempts = 2 if used_op and allow_op else 1

        for attempt in range(1, max_attempts + 1):
            command = build_saml2aws_command(args.alias, saml2aws_args)
            env = build_saml2aws_env(username, password, otp)

            # IAM actions: wraps saml2aws login which triggers STS AssumeRoleWithSAML.
            console.log(f"[cyan]Running saml2aws login (attempt {attempt})...[/cyan]")
            with console.status(
                f"Running saml2aws login (attempt {attempt})...", spinner="dots"
            ):
                result, timed_out = run_saml2aws_command(
                    command, env=env, timeout=SAML2AWS_TIMEOUT_SECONDS
                )
            attempt_results.append((attempt, result))

            if result.returncode == 0 or attempt == max_attempts:
                break

            if timed_out:
                console.log(
                    f"[red]saml2aws login timed out after {SAML2AWS_TIMEOUT_SECONDS:.0f}s; skipping retry.[/red]"
                )
                break

            if not should_retry_with_fresh_otp(result):
                console.log(
                    "[yellow]Login failed with a non-MFA error; skipping OTP retry.[/yellow]"
                )
                break

            rejected_otps.add(otp)
            console.log(
                "[yellow]Login failed. Waiting for a fresh OTP before retrying...[/yellow]"
            )
            try:
                with console.status(
                    "Waiting for a fresh MFA code...", spinner="dots"
                ) as otp_status:
                    otp, otp_fetched_at = fetch_automated_otp(
                        lambda: fetch_jumpcloud_otp(args.op_item),
                        previous_codes=rejected_otps,
                        previous_fetch_time=otp_fetched_at,
                        status=otp_status,
                        clock=clock,
                        sleep=sleep,
                    )
            except (RuntimeError, ValueError, TimeoutError) as error:
                console.log(
                    f"[red]Could not fetch a new OTP:[/red] {escape_markup(str(error))}"
                )
                break

        if attempt_results:
            console.print(render_attempts_panel(attempt_results))

        final_result = (
            attempt_results[-1][1]
            if attempt_results
            else subprocess.CompletedProcess(args=[], returncode=1)
        )

        if final_result.returncode == 0:
            console.log(
                "[green]Successfully logged into AWS via JumpCloud using saml2aws.[/green]"
            )
        else:
            console.log(
                "[red]Failed to log into AWS via JumpCloud using saml2aws.[/red]"
            )
        return final_result.returncode
    except KeyboardInterrupt:
        console.log("[yellow]Aborted by user.[/yellow]")
        return 130


if __name__ == "__main__":
    sys.exit(main())
