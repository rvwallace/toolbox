#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "playwright",
#     "rich",
# ]
# bin-name = "netbird-up"
# ///

"""
Automate the NetBird SSO login flow with JumpCloud.

Usage:
  netbird-up
  uv run --script scripts/net/netbird-up.py

The script:
  - Launches `netbird up --no-browser` and captures the JumpCloud redirect URL.
  - Automates the JumpCloud login (username, password, TOTP) via Playwright.
  - Optionally pulls credentials (in a single JSON call) and a fresh OTP from
    the 1Password CLI (`op`). We intentionally use the CLI, not an SDK, so each
    secret fetch still requires an authenticated desktop session rather than
    stored tokens in code.
  - Guards automated TOTP submissions against 30-second window rollovers and
    clock skew, waits for a fresh distinct code on retry, hardens retry input
    clearing/submission with Playwright HTTP observation, and logs concise
    non-secret retry diagnostics.
  - Cleans up the NetBird process on success or failure.

When running locally with the 1Password desktop app, the CLI path removes prompts.
During SSH sessions, or if `op` is unavailable, the script falls back to
interactive prompts for username, password, and MFA.

Prerequisites:
  - Run `uv run playwright install chromium` once to download the browser binary
    that Playwright launches during the JumpCloud automation.
  - Set `NETBIRD_PROVIDER=1password` or `NETBIRD_PROVIDER=manual` to override
    provider auto-detection.
  - Set `NETBIRD_SHOW_BROWSER=1` before running to see the Chromium window
    locally. The flag is ignored when the script detects an SSH session.
  - Set `NETBIRD_DEBUG=1` to print verbose details such as NetBird logs, MFA
    retry/window waits, and the JumpCloud callback URL.
  - If you rely on 1Password, ensure the item is named `JumpCloud` and exposes
    `username`, `password`, and TOTP fields. The CLI pulls secrets by those labels.
"""

from __future__ import annotations

import getpass
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import Self
from urllib.parse import urlparse

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Playwright, sync_playwright
from rich.console import Console
from rich.markup import escape as escape_markup
from rich.status import Status

DEBUG_ENABLED = os.environ.get("NETBIRD_DEBUG", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}

console = Console()


def debug_log(message: str) -> None:
    if DEBUG_ENABLED:
        console.log(message)


NETBIRD_TIMEOUT = 300  # seconds - maximum time to wait for netbird process after URL capture
OP_COMMAND_TIMEOUT_SECONDS = 60.0
TOTP_PERIOD_SECONDS = 30.0
TOTP_MIN_REMAINING_SECONDS = 10.0
TOTP_POST_FETCH_MIN_REMAINING_SECONDS = 4.0
TOTP_ROLLOVER_BUFFER_SECONDS = 2.0
TOTP_REFRESH_TIMEOUT_SECONDS = 40.0
TOTP_POLL_INTERVAL_SECONDS = 1.0
MFA_SUBMIT_TIMEOUT_SECONDS = 120.0
MFA_STALE_ERROR_GRACE_SECONDS = 15.0
MFA_AUTOSUBMIT_FALLBACK_SECONDS = 1.5


def _decode_output(value: str | bytes | None) -> str:
    """Convert subprocess output into a stripped string."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode(errors="replace").strip()
    return value.strip()


def watch_netbird_for_url(
    timeout: int = 120, status: Status | None = None
) -> tuple[str | None, subprocess.Popen]:
    """Run `netbird up --no-browser` and wait for the localhost redirect URL or connection confirmation."""
    proc = subprocess.Popen(
        ["netbird", "up", "--no-browser"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    url: str | None = None
    start = time.time()
    pattern = re.compile(r"https?://[^\s]+")
    connected_messages = {"connected", "already connected"}

    while True:
        if time.time() - start > timeout:
            proc.kill()
            raise TimeoutError(
                "Timed out waiting for localhost redirect URL from NetBird"
            )
        assert proc.stdout is not None
        line = proc.stdout.readline()
        if not line:
            if proc.poll() is not None:
                break
            continue
        message = line.rstrip()
        if status is not None:
            status.update(f"[bold cyan]netbird:[/bold cyan] {escape_markup(message)}")
        elif DEBUG_ENABLED:
            debug_log(f"[dim]{escape_markup(message)}[/dim]")
        m = pattern.search(line)
        if m:
            url = m.group(0)
            break
        if line.strip().lower() in connected_messages:
            break

    return url, proc


def running_over_ssh() -> bool:
    """Detect whether the current shell session is using SSH."""
    return any(
        os.environ.get(var) for var in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")
    )


def _run_op_command(
    args: list[str], *, timeout: float = OP_COMMAND_TIMEOUT_SECONDS
) -> str:
    """Execute a 1Password CLI command with a timeout and return stripped stdout."""
    try:
        result = subprocess.run(
            args,
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as err:
        raise RuntimeError(
            f"Timed out after {timeout:.0f}s waiting for 1Password CLI (op)"
        ) from err
    except subprocess.CalledProcessError as err:
        stderr = _decode_output(err.stderr)
        stdout = _decode_output(err.stdout)
        details = stderr or stdout or "Unknown 1Password CLI error"
        raise RuntimeError(details) from err
    return result.stdout.strip()


def ensure_op_cli_available() -> None:
    """Ensure 1Password CLI is installed."""
    if shutil.which("op") is None:
        raise FileNotFoundError("1Password CLI (op) not found in PATH")


def terminate_process(proc: subprocess.Popen, wait_timeout: float = 5) -> None:
    """Terminate a subprocess and swallow timeout errors."""
    if proc.poll() is None:
        proc.kill()
        try:
            proc.wait(timeout=wait_timeout)
        except subprocess.TimeoutExpired:
            pass


def determine_headless_mode(ssh_session: bool) -> bool:
    """Return whether Playwright should run headless."""
    env_value = os.environ.get("NETBIRD_SHOW_BROWSER", "").strip()
    show_browser = env_value.lower() in {"1", "true", "yes", "on"}
    if ssh_session and show_browser:
        console.log("[yellow]Ignoring NETBIRD_SHOW_BROWSER in SSH session.[/yellow]")
    return not show_browser or ssh_session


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


def fetch_automated_otp(
    otp_supplier: Callable[[], str],
    *,
    previous_codes: set[str] | None = None,
    previous_fetch_time: float | None = None,
    status: Status | None = None,
    period: float = TOTP_PERIOD_SECONDS,
    min_remaining: float = TOTP_MIN_REMAINING_SECONDS,
    post_fetch_min_remaining: float = TOTP_POST_FETCH_MIN_REMAINING_SECONDS,
    rollover_buffer: float = TOTP_ROLLOVER_BUFFER_SECONDS,
    refresh_timeout: float = TOTP_REFRESH_TIMEOUT_SECONDS,
    poll_interval: float = TOTP_POLL_INTERVAL_SECONDS,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[str, float]:
    """Fetch a 6-digit TOTP code from an automated provider without risking rollover or reuse.

    - Avoids fetching a code with fewer than `min_remaining` seconds left in the current window
      or within `rollover_buffer` seconds after a window boundary (protecting against clock skew).
    - Records `fetched_at` *after* `otp_supplier()` completes; if a slow `op` call leaves fewer
      than `post_fetch_min_remaining` seconds before rollover, waits for the next window and
      re-fetches instead of submitting an expiring code.
    - When retrying after rejected code(s), waits for the next TOTP window and polls until
      the provider yields a distinct 6-digit code (or `refresh_timeout` expires).
    """
    rejected = set(previous_codes or ())
    start_time = clock()
    deadline = start_time + refresh_timeout
    effective_post_min = min(post_fetch_min_remaining, min_remaining)

    if rejected and previous_fetch_time is not None:
        now = clock()
        if totp_window_index(now, period) == totp_window_index(
            previous_fetch_time, period
        ):
            wait_seconds = totp_window_remaining(now, period) + rollover_buffer
            remaining_budget = deadline - now
            if remaining_budget <= 0:
                raise TimeoutError("Timed out waiting for a new MFA verification code")
            clamped_wait = min(wait_seconds, remaining_budget)
            console.log(
                f"[yellow]Waiting {clamped_wait:.1f}s for next 30s MFA code window.[/yellow]"
            )
            _wait_with_status(
                clamped_wait,
                lambda secs: f"MFA code rejected; waiting {secs}s for next code window",
                status=status,
                sleep=sleep,
            )

    same_code_polls = 0
    while True:
        now = clock()
        remaining = totp_window_remaining(now, period)
        elapsed_in_window = now % period

        if remaining < min_remaining:
            wait_seconds = remaining + rollover_buffer
            if rejected:
                remaining_budget = deadline - now
                if remaining_budget <= 0:
                    raise TimeoutError(
                        "Timed out waiting for a new MFA verification code"
                    )
                wait_seconds = min(wait_seconds, remaining_budget)
            console.log(
                f"[yellow]Only {remaining:.1f}s left in current MFA window; "
                f"waiting {wait_seconds:.1f}s for next window.[/yellow]"
            )
            _wait_with_status(
                wait_seconds,
                lambda secs: f"Waiting {secs}s for next MFA code window",
                status=status,
                sleep=sleep,
            )
            same_code_polls = 0
        elif rollover_buffer > 0 and elapsed_in_window < rollover_buffer:
            wait_seconds = rollover_buffer - elapsed_in_window
            if rejected:
                remaining_budget = deadline - now
                if remaining_budget <= 0:
                    raise TimeoutError(
                        "Timed out waiting for a new MFA verification code"
                    )
                wait_seconds = min(wait_seconds, remaining_budget)
            debug_log(
                f"[yellow]Inside {rollover_buffer:.1f}s rollover buffer; "
                f"waiting {wait_seconds:.1f}s before fetching MFA code.[/yellow]"
            )
            _wait_with_status(
                wait_seconds,
                lambda secs: f"Waiting {secs}s for MFA window buffer",
                status=status,
                sleep=sleep,
            )

        code = otp_supplier().strip()
        fetched_at = clock()
        if not re.fullmatch(r"\d{6}", code):
            raise ValueError("MFA code must be exactly 6 digits")

        post_remaining = totp_window_remaining(fetched_at, period)
        if code not in rejected:
            if effective_post_min > 0 and post_remaining < effective_post_min:
                if fetched_at >= deadline:
                    raise TimeoutError(
                        "Timed out waiting for a fresh MFA verification code"
                    )
                console.log(
                    f"[yellow]OTP fetch finished with only {post_remaining:.1f}s left "
                    "in current window; waiting for next window.[/yellow]"
                )
                continue
            return code, fetched_at

        now = fetched_at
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

            def _status_msg(secs: int) -> str:
                return f"MFA code unchanged; waiting {secs}s for next code window"
        else:
            wait_seconds = min(poll_interval, remaining_budget)

            def _status_msg(secs: int) -> str:
                return f"Waiting for a fresh MFA code ({secs}s)"

        if wait_seconds <= 0:
            raise TimeoutError("Timed out waiting for a new MFA verification code")
        debug_log(
            f"[yellow]Automated OTP provider returned a previously rejected code; "
            f"retrying in {wait_seconds:.1f}s.[/yellow]"
        )
        _wait_with_status(
            wait_seconds,
            _status_msg,
            status=status,
            sleep=sleep,
        )


class _MfaNetworkTracker:
    """Observe JumpCloud MFA POST/XHR requests and HTTP status codes on a Playwright page."""

    def __init__(self, page) -> None:
        self._page = page
        self._page_host = (urlparse(str(getattr(page, "url", ""))).hostname or "").lower()
        self.supported = callable(getattr(page, "on", None))
        self.request_count = 0
        self.response_statuses: list[int] = []
        self.error_status: int | None = None

    def _is_relevant_request(self, request) -> bool:
        if request is None:
            return False
        method = str(getattr(request, "method", "")).upper()
        if method not in {"POST", "PUT", "PATCH"}:
            return False
        url = str(getattr(request, "url", ""))
        host = (urlparse(url).hostname or "").lower()
        if not host or host in {"localhost", "127.0.0.1"}:
            return False
        return "jumpcloud" in host or (bool(self._page_host) and host == self._page_host)

    def _on_request(self, request) -> None:
        if self._is_relevant_request(request):
            self.request_count += 1

    def _on_response(self, response) -> None:
        request = getattr(response, "request", None)
        if not self._is_relevant_request(request):
            return
        try:
            status_code = int(getattr(response, "status", 0))
        except (TypeError, ValueError):
            return
        if status_code:
            self.response_statuses.append(status_code)
            if 400 <= status_code < 500:
                self.error_status = status_code

    def reset(self) -> None:
        self.request_count = 0
        self.response_statuses.clear()
        self.error_status = None

    def __enter__(self) -> Self:
        if self.supported:
            self._page.on("request", self._on_request)
            self._page.on("response", self._on_response)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        remove_listener = getattr(self._page, "remove_listener", None)
        if self.supported and callable(remove_listener):
            remove_listener("request", self._on_request)
            remove_listener("response", self._on_response)


def _clear_mfa_inputs(inputs, num_inputs: int, page) -> None:
    """Clear all TOTP input boxes reliably and return focus to box 0."""
    for i in range(num_inputs):
        box = inputs.nth(i)
        box.fill("")
        input_value = getattr(box, "input_value", None)
        if callable(input_value):
            try:
                remaining = input_value()
            except (PlaywrightError, RuntimeError, AttributeError) as err:
                debug_log(f"[dim]Ignoring input_value read error while clearing MFA box: {err}[/dim]")
                remaining = ""
            if remaining:
                click = getattr(box, "click", None)
                press = getattr(box, "press", None)
                if callable(click):
                    click()
                if callable(press):
                    press("ControlOrMeta+a")
                    press("Backspace")
                    for _ in range(len(remaining)):
                        press("Backspace")

    if num_inputs > 0:
        first_box = inputs.nth(0)
        focus = getattr(first_box, "focus", None)
        click = getattr(first_box, "click", None)
        if callable(focus):
            focus()
        elif callable(click):
            click()
    page.wait_for_timeout(250)


def _enter_mfa_code(
    inputs,
    num_inputs: int,
    mfa_code: str,
    *,
    tracker: _MfaNetworkTracker | None = None,
    page=None,
) -> None:
    """Focus box 0, fill the 6 TOTP digits, and fall back to sequential typing if React ignores fill."""
    if len(mfa_code) > num_inputs:
        raise RuntimeError(
            "Unexpected number of MFA input fields on JumpCloud login page"
        )

    if num_inputs > 0:
        first_box = inputs.nth(0)
        focus = getattr(first_box, "focus", None)
        if callable(focus):
            focus()

    last_index = len(mfa_code) - 1
    for i, digit in enumerate(mfa_code):
        box = inputs.nth(i)
        box.fill(digit)

        # If entering the final digit already triggered submission or redirect,
        # avoid reading/re-typing into a clearing or navigating form.
        if i == last_index:
            if tracker is not None and tracker.request_count > 0:
                continue
            if page is not None and str(getattr(page, "url", "")).startswith(
                "http://localhost"
            ):
                continue

        input_value = getattr(box, "input_value", None)
        if not callable(input_value):
            continue
        try:
            current = input_value()
        except (PlaywrightError, RuntimeError, AttributeError) as err:
            debug_log(f"[dim]Ignoring input_value read error while verifying MFA digit: {err}[/dim]")
            continue
        if current == digit:
            continue

        click = getattr(box, "click", None)
        press = getattr(box, "press", None)
        press_seq = getattr(box, "press_sequentially", None)
        if callable(click):
            click()
        if callable(press):
            press("ControlOrMeta+a")
            press("Backspace")
        if callable(press_seq):
            press_seq(digit)
        elif callable(press):
            press(digit)
        else:
            box.fill(digit)


def _trigger_fallback_submit(page, last_input) -> bool:
    """Click a visible Verify/Submit/Continue button if present, else press Enter on the last box."""
    get_by_role = getattr(page, "get_by_role", None)
    if callable(get_by_role):
        try:
            button = get_by_role(
                "button",
                name=re.compile(r"^(verify|submit|continue|login)$", re.IGNORECASE),
            ).first
            if button.is_visible():
                button.click()
                return True
        except (PlaywrightError, RuntimeError, AttributeError) as err:
            debug_log(f"[dim]Fallback submit button lookup skipped: {err}[/dim]")

    press = getattr(last_input, "press", None)
    if callable(press):
        try:
            press("Enter")
            return True
        except (PlaywrightError, RuntimeError, AttributeError) as err:
            debug_log(f"[dim]Fallback Enter key press skipped: {err}[/dim]")
    return False


def submit_mfa_with_retries(
    page,
    otp_supplier: Callable[[], str],
    *,
    is_interactive: bool = False,
    status: Status | None = None,
    max_attempts: int = 2,
    stale_error_grace_seconds: float = MFA_STALE_ERROR_GRACE_SECONDS,
    submit_timeout_seconds: float = MFA_SUBMIT_TIMEOUT_SECONDS,
    autosubmit_fallback_seconds: float = MFA_AUTOSUBMIT_FALLBACK_SECONDS,
    totp_period: float = TOTP_PERIOD_SECONDS,
    totp_min_remaining: float = TOTP_MIN_REMAINING_SECONDS,
    totp_post_fetch_min_remaining: float = TOTP_POST_FETCH_MIN_REMAINING_SECONDS,
    totp_rollover_buffer: float = TOTP_ROLLOVER_BUFFER_SECONDS,
    totp_refresh_timeout: float = TOTP_REFRESH_TIMEOUT_SECONDS,
    totp_poll_interval: float = TOTP_POLL_INTERVAL_SECONDS,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Submit TOTP codes on JumpCloud's MFA page and wait for the localhost OAuth callback."""
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")

    error_locator = (
        page.locator('[data-test-id="UserWrapper"] div')
        .filter(has_text="Verification code was invalid")
        .first
    )
    inputs = page.locator(".TotpInput__loginInput")
    inputs.first.wait_for(state="visible", timeout=10000)
    num_inputs = inputs.count()
    redirect_url: str | None = None
    rejected_codes: set[str] = set()
    last_otp_fetch_time: float | None = None
    last_failure_reason = ""

    with _MfaNetworkTracker(page) as tracker:
        for attempt in range(max_attempts):
            if is_interactive:
                if status is not None:
                    status.stop()
                try:
                    if attempt > 0:
                        console.print(
                            "[yellow]JumpCloud reported the MFA verification code was invalid. "
                            "Please enter a new code.[/yellow]"
                        )
                    mfa_code = otp_supplier().strip()
                finally:
                    if status is not None:
                        status.start()
                if not re.fullmatch(r"\d{6}", mfa_code):
                    raise ValueError("MFA code must be exactly 6 digits")
            else:
                mfa_code, last_otp_fetch_time = fetch_automated_otp(
                    otp_supplier,
                    previous_codes=rejected_codes,
                    previous_fetch_time=last_otp_fetch_time,
                    status=status,
                    period=totp_period,
                    min_remaining=totp_min_remaining,
                    post_fetch_min_remaining=totp_post_fetch_min_remaining,
                    rollover_buffer=totp_rollover_buffer,
                    refresh_timeout=totp_refresh_timeout,
                    poll_interval=totp_poll_interval,
                    clock=clock,
                    sleep=sleep,
                )

            if status is not None:
                status.update(f"Submitting MFA code attempt {attempt + 1}")

            tracker.reset()
            error_visible_before_fill = error_locator.is_visible()
            _enter_mfa_code(
                inputs, num_inputs, mfa_code, tracker=tracker, page=page
            )

            # If a stale error banner was still visible from the previous attempt, avoid
            # immediately mistaking it for a fresh failure while JumpCloud verifies & redirects.
            saw_error_hidden = (not error_visible_before_fill) or (
                not error_locator.is_visible()
            )
            submission_time = clock()
            deadline = submission_time + submit_timeout_seconds
            mfa_error_detected = False
            fallback_submit_attempted = False
            failure_reason = ""

            while clock() < deadline:
                if page.url.startswith("http://localhost"):
                    redirect_url = page.url
                    break

                elapsed = clock() - submission_time
                if (
                    tracker.supported
                    and tracker.request_count == 0
                    and not fallback_submit_attempted
                    and elapsed >= autosubmit_fallback_seconds
                ):
                    fallback_submit_attempted = True
                    console.log(
                        f"[yellow]No JumpCloud MFA request observed after "
                        f"{autosubmit_fallback_seconds:.1f}s on attempt {attempt + 1}/{max_attempts}; "
                        "triggering explicit submit.[/yellow]"
                    )
                    _trigger_fallback_submit(page, inputs.nth(len(mfa_code) - 1))

                error_visible = error_locator.is_visible()
                if not error_visible:
                    saw_error_hidden = True
                elif saw_error_hidden:
                    mfa_error_detected = True
                    status_info = (
                        f"; http_statuses={tracker.response_statuses}"
                        if tracker.response_statuses
                        else ""
                    )
                    failure_reason = (
                        f"attempt {attempt + 1}/{max_attempts}: error banner appeared"
                        f"{status_info}"
                    )
                    break
                elif tracker.error_status is not None:
                    mfa_error_detected = True
                    failure_reason = (
                        f"attempt {attempt + 1}/{max_attempts}: JumpCloud returned HTTP "
                        f"{tracker.error_status}"
                    )
                    break
                elif elapsed >= stale_error_grace_seconds:
                    mfa_error_detected = True
                    net_info = (
                        f"mfa_requests={tracker.request_count}, "
                        f"http_statuses={tracker.response_statuses or 'none'}"
                        if tracker.supported
                        else "network_tracking=unavailable"
                    )
                    failure_reason = (
                        f"attempt {attempt + 1}/{max_attempts}: stale error banner persisted "
                        f"for {stale_error_grace_seconds:.0f}s ({net_info})"
                    )
                    break
                page.wait_for_timeout(250)

            if redirect_url is None and page.url.startswith("http://localhost"):
                redirect_url = page.url

            if redirect_url is not None:
                break

            if not mfa_error_detected:
                raise TimeoutError(
                    "Timed out waiting for JumpCloud to redirect after MFA submission"
                )

            last_failure_reason = failure_reason
            rejected_codes.add(mfa_code)
            if attempt < max_attempts - 1:
                console.log(
                    f"[yellow]MFA {failure_reason}; clearing inputs and retrying.[/yellow]"
                )
                _clear_mfa_inputs(inputs, num_inputs, page)
            else:
                raise RuntimeError(
                    f"JumpCloud reported the MFA verification code was invalid ({failure_reason})"
                )

    if redirect_url is None:
        detail = f" ({last_failure_reason})" if last_failure_reason else ""
        raise RuntimeError(
            f"JumpCloud reported the MFA verification code was invalid{detail}"
        )

    return redirect_url


def run_jumpcloud_login(
    playwright: Playwright,
    login_url: str,
    username: str,
    password: str,
    otp_supplier: Callable[[], str],
    status: Status | None = None,
    headless: bool = True,
    *,
    is_interactive: bool = False,
    max_mfa_attempts: int = 2,
    stale_error_grace_seconds: float = MFA_STALE_ERROR_GRACE_SECONDS,
    mfa_submit_timeout_seconds: float = MFA_SUBMIT_TIMEOUT_SECONDS,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Automate JumpCloud login via Playwright and wait for localhost redirect."""
    try:
        browser = playwright.chromium.launch(headless=headless)
    except PlaywrightError as exc:
        lowered = str(exc).lower()
        if "playwright install" in lowered or "executable doesn't exist" in lowered:
            raise RuntimeError(
                "Playwright browser binaries missing. Run `uv run playwright install chromium` and retry."
            ) from exc
        raise
    context = browser.new_context()
    page = context.new_page()

    try:
        if status is not None:
            status.update("Navigating to JumpCloud login page")
        page.goto(login_url)
        email_input = page.get_by_role("textbox", name="User Email Address")
        continue_button = page.get_by_role("button", name="Continue")
        password_input = page.get_by_role("textbox", name="User Password")
        login_button = page.locator('[data-test-id="UserLogin__PasswordEntry"]').get_by_role(
            "button", name="Login"
        )
        totp_button = page.locator(
            '[data-test-id="UserLogin__MfaChooser__MfaButtons__totp"]'
        )
        auth_error_locator = (
            page.locator('[data-test-id="UserWrapper"] div')
            .filter(has_text="Authentication failed.")
            .first
        )

        if status is not None:
            status.update("Submitting username to JumpCloud")
        email_input.fill(username)
        continue_button.click()

        deadline = time.time() + 20
        while time.time() < deadline:
            if auth_error_locator.is_visible():
                raise RuntimeError("JumpCloud rejected the username or password")
            if password_input.is_visible():
                break
            page.wait_for_timeout(200)
        else:
            raise TimeoutError(
                "Timed out waiting for password entry after submitting username"
            )

        if status is not None:
            status.update("Submitting password to JumpCloud")
        password_input.fill(password)
        login_button.click()

        deadline = time.time() + 30
        while time.time() < deadline:
            if auth_error_locator.is_visible():
                raise RuntimeError("JumpCloud rejected the username or password")
            if totp_button.is_visible():
                totp_button.click()
                break
            page.wait_for_timeout(250)
        else:
            raise TimeoutError(
                "Timed out waiting for MFA chooser after password submission"
            )

        redirect_url = submit_mfa_with_retries(
            page,
            otp_supplier,
            is_interactive=is_interactive,
            status=status,
            max_attempts=max_mfa_attempts,
            stale_error_grace_seconds=stale_error_grace_seconds,
            submit_timeout_seconds=mfa_submit_timeout_seconds,
            clock=clock,
            sleep=sleep,
        )

        if status is not None:
            status.update("Received JumpCloud callback")
        debug_log(f"[cyan]Callback URL from JumpCloud login:[/cyan] {redirect_url}")
        return redirect_url
    finally:
        context.close()
        browser.close()


@dataclass
class Credentials:
    username: str
    password: str


def parse_op_credentials_json(raw_json: str) -> Credentials:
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

    return Credentials(username=username, password=password)


class CredentialProvider(ABC):
    """Abstract base class for credential providers."""

    @property
    @abstractmethod
    def is_interactive(self) -> bool:
        """Whether this provider requires user interaction (stdin/stdout)."""

    @abstractmethod
    def get_credentials(self) -> Credentials:
        """Retrieve the username and password."""

    @abstractmethod
    def get_otp(self) -> str:
        """Retrieve the current OTP."""


class OnePasswordProvider(CredentialProvider):
    """Provider that fetches credentials from 1Password CLI."""

    @property
    def is_interactive(self) -> bool:
        return False

    def get_credentials(self) -> Credentials:
        ensure_op_cli_available()
        raw_json = _run_op_command(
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
        return parse_op_credentials_json(raw_json)

    def get_otp(self) -> str:
        ensure_op_cli_available()
        return _run_op_command(["op", "item", "get", "JumpCloud", "--otp"])


class ManualProvider(CredentialProvider):
    """Provider that prompts the user for credentials via stdin."""

    @property
    def is_interactive(self) -> bool:
        return True

    def get_credentials(self) -> Credentials:
        username = input("Enter your username: ").strip()
        password = getpass.getpass("Enter your password: ")
        return Credentials(username=username, password=password)

    def get_otp(self) -> str:
        return input("Enter your 6-digit MFA code: ").strip()


def get_credential_provider() -> CredentialProvider:
    """Factory to return the appropriate credential provider."""
    # 1. Allow explicit override via env var
    provider_name = os.environ.get("NETBIRD_PROVIDER", "").strip().lower()
    if provider_name == "1password":
        return OnePasswordProvider()
    if provider_name == "manual":
        return ManualProvider()

    # 2. Fallback to Manual if running over SSH
    if running_over_ssh():
        console.log("[yellow]SSH session detected; defaulting to manual input.[/yellow]")
        return ManualProvider()

    # 3. Prefer 1Password if available
    if shutil.which("op"):
        console.log("[green]1Password CLI detected; using OnePasswordProvider.[/green]")
        return OnePasswordProvider()

    # 4. Default to Manual
    console.log(
        "[yellow]No automated provider found; defaulting to manual input.[/yellow]"
    )
    return ManualProvider()


def main() -> None:
    try:
        with console.status(
            "Waiting for NetBird authentication prompt...", spinner="dots"
        ) as netbird_status:
            url_netbird, proc_netbird = watch_netbird_for_url(status=netbird_status)
    except Exception as exc:
        raise RuntimeError("Failed to start NetBird login flow") from exc

    if url_netbird is None:
        console.log(
            "[green]NetBird reported an active session; skipping JumpCloud login.[/green]"
        )
        try:
            proc_netbird.wait(timeout=10)
        except subprocess.TimeoutExpired:
            console.log(
                "[yellow]NetBird process did not exit promptly; killing it.[/yellow]"
            )
            terminate_process(proc_netbird)
        return

    console.log(f"[cyan]Captured NetBird login URL:[/cyan] {url_netbird}")

    try:
        provider = get_credential_provider()

        if not provider.is_interactive:
            with console.status("Fetching JumpCloud credentials...", spinner="dots"):
                creds = provider.get_credentials()
        else:
            creds = provider.get_credentials()

        ssh_session = running_over_ssh()
        headless = determine_headless_mode(ssh_session)
        if not headless:
            console.log(
                "[yellow]Launching Playwright with visible browser window.[/yellow]"
            )
        elif DEBUG_ENABLED:
            debug_log("Running Playwright headless")

        with sync_playwright() as playwright:
            with console.status(
                "Completing JumpCloud login...", spinner="dots"
            ) as login_status:
                url_jumpcloud = run_jumpcloud_login(
                    playwright,
                    url_netbird,
                    creds.username,
                    creds.password,
                    provider.get_otp,
                    status=login_status,
                    headless=headless,
                    is_interactive=provider.is_interactive,
                )

            # The headless Playwright browser already called the URL for us.
            console.log(
                "[green]Completed JumpCloud login; NetBird should proceed automatically.[/green]"
            )
            debug_log(f"[cyan]Final URL called by Playwright:[/cyan] {url_jumpcloud}")

            with console.status("Waiting for NetBird to finalize...", spinner="dots"):
                try:
                    proc_netbird.wait(timeout=NETBIRD_TIMEOUT)
                    console.log(
                        f"[green]NetBird up process exited with code {proc_netbird.returncode}[/green]"
                    )
                except subprocess.TimeoutExpired:
                    console.log(
                        f"[red]NetBird up process still running after {NETBIRD_TIMEOUT}s; killing it.[/red]"
                    )
                    terminate_process(proc_netbird)
    except Exception:
        console.log(
            "[red]An error occurred during the JumpCloud login process; terminating NetBird up process.[/red]"
        )
        terminate_process(proc_netbird)
        raise


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        console.print(f"[red]Error:[/red] {escape_markup(str(e))}")
        sys.exit(1)
