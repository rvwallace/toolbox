"""Tests for NetBird JumpCloud MFA timing, retry, HTTP tracking, and 1Password JSON handling."""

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

MODULE_PATH = Path(__file__).parents[1] / "scripts/net/netbird-up.py"
SPEC = importlib.util.spec_from_file_location("netbird_up", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
netbird_up = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = netbird_up
SPEC.loader.exec_module(netbird_up)


class FakeClock:
    """Deterministic monotonic wall clock whose sleep advances time."""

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
    """Records Rich Status updates and stop/start lifecycle calls."""

    updates: list[str] = field(default_factory=list)
    events: list[str] = field(default_factory=list)

    def update(self, message: str) -> None:
        self.updates.append(message)

    def stop(self) -> None:
        self.events.append("stop")

    def start(self) -> None:
        self.events.append("start")


@dataclass
class FakeRequest:
    method: str
    url: str


@dataclass
class FakeResponse:
    status: int
    request: FakeRequest


class FakeButton:
    def __init__(self, page: FakeJumpCloudPage, *, visible: bool = False) -> None:
        self._page = page
        self._visible = visible
        self.first = self

    def is_visible(self) -> bool:
        return self._visible

    def click(self) -> None:
        self._page.on_explicit_submit("button")


class FakeInput:
    def __init__(self, page: FakeJumpCloudPage, index: int) -> None:
        self._page = page
        self._index = index

    def focus(self) -> None:
        self._page.focused_index = self._index

    def click(self) -> None:
        self._page.focused_index = self._index

    def input_value(self) -> str:
        return self._page.digits[self._index]

    def fill(self, value: str) -> None:
        self._page.on_fill(self._index, value)

    def press(self, key: str) -> None:
        self._page.on_press(self._index, key)

    def press_sequentially(self, text: str) -> None:
        self._page.on_press_sequentially(self._index, text)

    def wait_for(self, state: str = "visible", timeout: int = 10000) -> None:
        return None


class FakeInputList:
    def __init__(self, page: FakeJumpCloudPage, count: int = 6) -> None:
        self._page = page
        self._count = count
        self.first = FakeInput(page, 0)

    def count(self) -> int:
        return self._count

    def nth(self, index: int) -> FakeInput:
        return FakeInput(self._page, index)


class FakeErrorLocator:
    def __init__(self, page: FakeJumpCloudPage) -> None:
        self._page = page
        self.first = self

    def filter(self, has_text: str | None = None) -> FakeErrorLocator:
        return self

    def is_visible(self) -> bool:
        return self._page.error_visible


class FakeJumpCloudPage:
    """Simulates JumpCloud's 6-digit TOTP page with optional Playwright event listeners."""

    def __init__(
        self,
        clock: FakeClock,
        *,
        on_submit,
        num_inputs: int = 6,
        hide_error_on_clear: bool = False,
        hide_error_on_submit: bool = False,
        ignore_fill_on_clear: bool = False,
        ignore_fill_digits: bool = False,
        autosubmit_on_attempt: set[int] | None = None,
        has_verify_button: bool = False,
        emit_network_events: bool = True,
    ) -> None:
        self.clock = clock
        self.on_submit = on_submit
        self.num_inputs = num_inputs
        self.hide_error_on_clear = hide_error_on_clear
        self.hide_error_on_submit = hide_error_on_submit
        self.ignore_fill_on_clear = ignore_fill_on_clear
        self.ignore_fill_digits = ignore_fill_digits
        self.autosubmit_on_attempt = autosubmit_on_attempt
        self.has_verify_button = has_verify_button
        self.emit_network_events = emit_network_events
        self.url = "https://oauth.id.jumpcloud.com/login"
        self.error_visible = False
        self.digits = [""] * num_inputs
        self.focused_index: int | None = None
        self.submitted_codes: list[str] = []
        self.explicit_submits: list[str] = []
        self.cleared_count = 0
        self.fill_attempt_count = 0
        self._pending_action = None
        self._listeners: dict[str, list] = {"request": [], "response": []}
        self._error_locator = FakeErrorLocator(self)
        self._inputs = FakeInputList(self, count=num_inputs)

    def on(self, event: str, handler) -> None:
        self._listeners.setdefault(event, []).append(handler)

    def remove_listener(self, event: str, handler) -> None:
        handlers = self._listeners.get(event, [])
        if handler in handlers:
            handlers.remove(handler)

    def emit_request(
        self,
        *,
        method: str = "POST",
        url: str = "https://oauth.id.jumpcloud.com/auth/totp",
    ) -> FakeRequest:
        req = FakeRequest(method=method, url=url)
        for handler in list(self._listeners.get("request", [])):
            handler(req)
        return req

    def emit_response(
        self,
        status: int,
        *,
        method: str = "POST",
        url: str = "https://oauth.id.jumpcloud.com/auth/totp",
    ) -> None:
        req = FakeRequest(method=method, url=url)
        resp = FakeResponse(status=status, request=req)
        for handler in list(self._listeners.get("response", [])):
            handler(resp)

    def locator(self, selector: str):
        if selector == ".TotpInput__loginInput":
            return self._inputs
        return self._error_locator

    def get_by_role(self, role: str, name=None):
        if role == "button":
            return FakeButton(self, visible=self.has_verify_button)
        return FakeButton(self, visible=False)

    def _finish_submit(self) -> None:
        code = "".join(self.digits)
        self.submitted_codes.append(code)
        if self.hide_error_on_submit:
            self.error_visible = False
        if self.emit_network_events:
            self.emit_request()
        self._pending_action = self.on_submit(
            len(self.submitted_codes), code, self.clock.now
        )

    def _mark_cleared(self) -> None:
        if all(d == "" for d in self.digits):
            self.cleared_count += 1
            self._pending_action = None
            if self.hide_error_on_clear:
                self.error_visible = False

    def on_fill(self, index: int, value: str) -> None:
        if value == "":
            if not self.ignore_fill_on_clear:
                self.digits[index] = ""
                self._mark_cleared()
            return

        if self.ignore_fill_digits:
            return

        self.digits[index] = value
        if index == self.num_inputs - 1 and all(len(d) == 1 for d in self.digits):
            self.fill_attempt_count += 1
            if (
                self.autosubmit_on_attempt is None
                or self.fill_attempt_count in self.autosubmit_on_attempt
            ):
                self._finish_submit()

    def on_press(self, index: int, key: str) -> None:
        if key == "Backspace":
            was_non_empty = any(self.digits)
            self.digits[index] = ""
            if was_non_empty:
                self._mark_cleared()
        elif key == "Enter":
            self.on_explicit_submit("enter")

    def on_press_sequentially(self, index: int, text: str) -> None:
        self.digits[index] = text
        if index == self.num_inputs - 1 and all(len(d) == 1 for d in self.digits):
            self.fill_attempt_count += 1
            if (
                self.autosubmit_on_attempt is None
                or self.fill_attempt_count in self.autosubmit_on_attempt
            ):
                self._finish_submit()

    def on_explicit_submit(self, via: str) -> None:
        self.explicit_submits.append(via)
        if all(len(d) == 1 for d in self.digits):
            self._finish_submit()

    def wait_for_timeout(self, ms: int) -> None:
        self.clock.now += ms / 1000.0
        if self._pending_action is not None:
            self._pending_action(self, self.clock.now)


class TestOnePasswordJsonParsing(unittest.TestCase):
    def test_parse_op_credentials_json_list_and_whitespace_preservation(self) -> None:
        payload = json.dumps(
            [
                {"label": "username", "value": " alice@example.com "},
                {"label": "password", "value": " s3cr3t pass "},
            ]
        )
        creds = netbird_up.parse_op_credentials_json(payload)
        self.assertEqual(creds, netbird_up.Credentials("alice@example.com", " s3cr3t pass "))

    def test_parse_op_credentials_json_purpose_fallback(self) -> None:
        payload = json.dumps(
            [
                {"label": "Email", "purpose": "USERNAME", "value": "bob@example.com"},
                {"label": "Secret", "purpose": "PASSWORD", "value": "hunter2"},
            ]
        )
        creds = netbird_up.parse_op_credentials_json(payload)
        self.assertEqual(creds, netbird_up.Credentials("bob@example.com", "hunter2"))

    def test_parse_op_credentials_json_single_dict_missing_password(self) -> None:
        payload = json.dumps({"label": "username", "value": "alice@example.com"})
        with self.assertRaisesRegex(RuntimeError, "password"):
            netbird_up.parse_op_credentials_json(payload)

    def test_parse_op_credentials_json_invalid_and_unexpected(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "parse 1Password CLI JSON"):
            netbird_up.parse_op_credentials_json("{broken")
        with self.assertRaisesRegex(RuntimeError, "Unexpected JSON structure"):
            netbird_up.parse_op_credentials_json('"not-an-object"')

    def test_onepassword_provider_uses_single_json_call_and_handles_timeout(self) -> None:
        payload = json.dumps(
            [
                {"label": "username", "value": "alice@example.com"},
                {"label": "password", "value": "topsecret"},
            ]
        )
        provider = netbird_up.OnePasswordProvider()
        with (
            patch.object(netbird_up, "ensure_op_cli_available"),
            patch.object(netbird_up, "_run_op_command", return_value=payload) as mock_op,
        ):
            creds = provider.get_credentials()
        self.assertEqual(creds, netbird_up.Credentials("alice@example.com", "topsecret"))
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

        with (
            patch.object(
                netbird_up.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(cmd=["op"], timeout=15),
            ),
            self.assertRaisesRegex(RuntimeError, "Timed out after 15s"),
        ):
            netbird_up._run_op_command(["op", "item", "get", "JumpCloud"], timeout=15)


class TestTotpTimingHelpers(unittest.TestCase):
    def test_totp_window_math(self) -> None:
        self.assertEqual(netbird_up.totp_window_index(120.0), 4)
        self.assertAlmostEqual(netbird_up.totp_window_remaining(120.0), 30.0)
        self.assertEqual(netbird_up.totp_window_index(146.5), 4)
        self.assertAlmostEqual(netbird_up.totp_window_remaining(146.5), 3.5)
        self.assertEqual(netbird_up.totp_window_index(150.0), 5)
        self.assertAlmostEqual(netbird_up.totp_window_remaining(150.0), 30.0)

    def test_fetch_automated_otp_immediately_when_in_safe_window(self) -> None:
        clock = FakeClock(100.0)  # +10s into window 3, 20s left
        calls = 0

        def supplier() -> str:
            nonlocal calls
            calls += 1
            return "123456"

        with patch.object(netbird_up, "console", Console(quiet=True)):
            code, fetched_at = netbird_up.fetch_automated_otp(
                supplier, clock=clock, sleep=clock.sleep
            )

        self.assertEqual(code, "123456")
        self.assertEqual(fetched_at, 100.0)
        self.assertEqual(calls, 1)
        self.assertEqual(clock.sleeps, [])

    def test_fetch_automated_otp_waits_when_under_10s_remaining(self) -> None:
        # Mirrors the user's 09:21:52-53 scenario (7.5s remaining, < 10s threshold)
        clock = FakeClock(112.5)
        status = FakeStatus()
        calls_at: list[float] = []

        def supplier() -> str:
            calls_at.append(clock.now)
            return f"{netbird_up.totp_window_index(clock.now):06d}"

        with patch.object(netbird_up, "console", Console(quiet=True)):
            code, fetched_at = netbird_up.fetch_automated_otp(
                supplier, status=status, clock=clock, sleep=clock.sleep
            )

        self.assertEqual(len(calls_at), 1)
        self.assertAlmostEqual(calls_at[0], 122.0)  # 120.0 + 2.0s rollover buffer
        self.assertAlmostEqual(fetched_at, 122.0)
        self.assertEqual(code, "000004")
        self.assertAlmostEqual(sum(clock.sleeps), 9.5)
        self.assertTrue(any("Waiting" in msg for msg in status.updates))

    def test_fetch_automated_otp_waits_for_rollover_buffer_just_after_boundary(self) -> None:
        clock = FakeClock(120.5)  # 0.5s after boundary (< 2.0s buffer)
        calls_at: list[float] = []

        def supplier() -> str:
            calls_at.append(clock.now)
            return "444444"

        with patch.object(netbird_up, "console", Console(quiet=True)):
            code, fetched_at = netbird_up.fetch_automated_otp(
                supplier, clock=clock, sleep=clock.sleep
            )

        self.assertEqual(code, "444444")
        self.assertEqual([round(t, 1) for t in calls_at], [122.0])
        self.assertAlmostEqual(fetched_at, 122.0)

    def test_fetch_automated_otp_refetches_if_slow_op_leaves_under_4s(self) -> None:
        # Starts with 11s left (passes pre-check), but slow `op` (e.g. Touch ID) takes 8s -> 3s left.
        # Should discard expiring code, wait for next window (+2s buffer), and re-fetch.
        clock = FakeClock(109.0)
        calls = 0

        def slow_then_fast_supplier() -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                clock.now += 8.0  # finishes at 117.0 (3.0s left < 4.0s)
                return "111111"
            clock.now += 0.5  # finishes at 122.5
            return "222222"

        with patch.object(netbird_up, "console", Console(quiet=True)):
            code, fetched_at = netbird_up.fetch_automated_otp(
                slow_then_fast_supplier, clock=clock, sleep=clock.sleep
            )

        self.assertEqual(calls, 2)
        self.assertEqual(code, "222222")
        self.assertAlmostEqual(fetched_at, 122.5)  # recorded AFTER op returned

    def test_fetch_automated_otp_retry_same_window_waits_for_next_window(self) -> None:
        clock = FakeClock(102.0)  # 18s left in window 3
        status = FakeStatus()
        calls_at: list[float] = []

        def supplier() -> str:
            calls_at.append(clock.now)
            return "111111" if netbird_up.totp_window_index(clock.now) == 3 else "222222"

        with patch.object(netbird_up, "console", Console(quiet=True)):
            code, fetched_at = netbird_up.fetch_automated_otp(
                supplier,
                previous_codes={"111111"},
                previous_fetch_time=100.0,
                status=status,
                clock=clock,
                sleep=clock.sleep,
            )

        self.assertEqual(code, "222222")
        self.assertEqual([round(t, 1) for t in calls_at], [122.0])
        self.assertAlmostEqual(fetched_at, 122.0)
        self.assertAlmostEqual(sum(clock.sleeps), 20.0)
        self.assertTrue(any("MFA code rejected; waiting" in msg for msg in status.updates))

    def test_fetch_automated_otp_retry_already_in_next_window_fetches_immediately(self) -> None:
        clock = FakeClock(122.5)  # already past 2.0s buffer in window 4
        calls = 0

        def supplier() -> str:
            nonlocal calls
            calls += 1
            return "222222"

        with patch.object(netbird_up, "console", Console(quiet=True)):
            code, fetched_at = netbird_up.fetch_automated_otp(
                supplier,
                previous_codes={"111111"},
                previous_fetch_time=109.0,
                clock=clock,
                sleep=clock.sleep,
            )

        self.assertEqual(code, "222222")
        self.assertEqual(fetched_at, 122.5)
        self.assertEqual(calls, 1)
        self.assertEqual(clock.sleeps, [])

    def test_fetch_automated_otp_polls_if_provider_lags_past_boundary(self) -> None:
        clock = FakeClock(105.0)
        calls_at: list[float] = []

        def supplier() -> str:
            calls_at.append(clock.now)
            return "111111" if clock.now < 123.5 else "222222"

        with patch.object(netbird_up, "console", Console(quiet=True)):
            code, fetched_at = netbird_up.fetch_automated_otp(
                supplier,
                previous_codes={"111111"},
                previous_fetch_time=104.0,
                clock=clock,
                sleep=clock.sleep,
            )

        self.assertEqual(code, "222222")
        self.assertEqual([round(t, 1) for t in calls_at], [122.0, 123.0, 124.0])
        self.assertAlmostEqual(fetched_at, 124.0)

    def test_fetch_automated_otp_times_out_if_code_never_changes(self) -> None:
        clock = FakeClock(100.0)
        calls = 0

        def static_supplier() -> str:
            nonlocal calls
            calls += 1
            return "111111"

        with (
            patch.object(netbird_up, "console", Console(quiet=True)),
            self.assertRaises(TimeoutError),
        ):
            netbird_up.fetch_automated_otp(
                static_supplier,
                previous_codes={"111111"},
                previous_fetch_time=100.0,
                refresh_timeout=35.0,
                clock=clock,
                sleep=clock.sleep,
            )
        self.assertAlmostEqual(clock.now, 135.0)
        self.assertLessEqual(calls, 5)

    def test_fetch_automated_otp_backs_off_to_next_window_if_previous_fetch_straddled_boundary(
        self,
    ) -> None:
        clock = FakeClock(122.0)
        calls_at: list[float] = []

        def supplier() -> str:
            calls_at.append(clock.now)
            return "222222" if netbird_up.totp_window_index(clock.now) == 4 else "333333"

        with patch.object(netbird_up, "console", Console(quiet=True)):
            code, fetched_at = netbird_up.fetch_automated_otp(
                supplier,
                previous_codes={"222222"},
                previous_fetch_time=119.8,
                refresh_timeout=40.0,
                clock=clock,
                sleep=clock.sleep,
            )

        self.assertEqual(code, "333333")
        self.assertAlmostEqual(fetched_at, 152.0)
        self.assertEqual(
            [round(t, 1) for t in calls_at], [122.0, 123.0, 124.0, 125.0, 152.0]
        )

    def test_fetch_automated_otp_rejects_malformed_code(self) -> None:
        clock = FakeClock(100.0)
        with (
            patch.object(netbird_up, "console", Console(quiet=True)),
            self.assertRaises(ValueError),
        ):
            netbird_up.fetch_automated_otp(lambda: "abc", clock=clock, sleep=clock.sleep)


class TestSubmitMfaWithRetries(unittest.TestCase):
    def test_automated_replay_retry_waits_for_fresh_code_and_handles_stale_banner(self) -> None:
        clock = FakeClock(100.0)
        status = FakeStatus()

        def otp_supplier() -> str:
            return "111111" if netbird_up.totp_window_index(clock.now) == 3 else "222222"

        def on_submit(attempt_num: int, code: str, submitted_at: float):
            if attempt_num == 1:
                def fail_attempt(page: FakeJumpCloudPage, now: float) -> None:
                    if now >= submitted_at + 0.5:
                        page.error_visible = True
                return fail_attempt

            def succeed_slowly(page: FakeJumpCloudPage, now: float) -> None:
                if now >= submitted_at + 3.0:
                    page.url = "http://localhost:53000/?code=ok"
            return succeed_slowly

        page = FakeJumpCloudPage(
            clock,
            on_submit=on_submit,
            hide_error_on_clear=False,
            hide_error_on_submit=False,
        )

        with patch.object(netbird_up, "console", Console(quiet=True)):
            redirect = netbird_up.submit_mfa_with_retries(
                page,
                otp_supplier,
                is_interactive=False,
                status=status,
                clock=clock,
                sleep=clock.sleep,
            )

        self.assertEqual(redirect, "http://localhost:53000/?code=ok")
        self.assertEqual(page.submitted_codes, ["111111", "222222"])
        self.assertEqual(page.cleared_count, 1)
        self.assertEqual(page.focused_index, 0)
        self.assertEqual(page._listeners["request"], [])
        self.assertEqual(page._listeners["response"], [])
        self.assertGreaterEqual(clock.now, 125.0)

    def test_attempt2_fallback_submit_triggers_when_autosubmit_does_not_fire(self) -> None:
        # Attempt 1 auto-submits and fails; Attempt 2 does NOT auto-submit on fill(),
        # so after 1.5s fallback clicks the visible Verify button and succeeds!
        clock = FakeClock(100.0)

        def otp_supplier() -> str:
            return "111111" if netbird_up.totp_window_index(clock.now) == 3 else "222222"

        def on_submit(attempt_num: int, code: str, submitted_at: float):
            if attempt_num == 1:
                def fail_attempt(page: FakeJumpCloudPage, now: float) -> None:
                    if now >= submitted_at + 0.5:
                        page.error_visible = True
                return fail_attempt

            def succeed_after_button(page: FakeJumpCloudPage, now: float) -> None:
                if now >= submitted_at + 0.5:
                    page.url = "http://localhost:53000/?code=fallback-ok"
            return succeed_after_button

        page = FakeJumpCloudPage(
            clock,
            on_submit=on_submit,
            autosubmit_on_attempt={1},  # Attempt 2 does NOT auto-submit
            has_verify_button=True,
        )

        with patch.object(netbird_up, "console", Console(quiet=True)):
            redirect = netbird_up.submit_mfa_with_retries(
                page,
                otp_supplier,
                is_interactive=False,
                clock=clock,
                sleep=clock.sleep,
            )

        self.assertEqual(redirect, "http://localhost:53000/?code=fallback-ok")
        self.assertEqual(page.explicit_submits, ["button"])
        self.assertEqual(page.submitted_codes, ["111111", "222222"])

    def test_attempt2_fallback_presses_enter_when_no_verify_button(self) -> None:
        clock = FakeClock(100.0)

        def otp_supplier() -> str:
            return "111111" if netbird_up.totp_window_index(clock.now) == 3 else "222222"

        def on_submit(attempt_num: int, code: str, submitted_at: float):
            if attempt_num == 1:
                def fail_attempt(page: FakeJumpCloudPage, now: float) -> None:
                    if now >= submitted_at + 0.5:
                        page.error_visible = True
                return fail_attempt

            def succeed_after_enter(page: FakeJumpCloudPage, now: float) -> None:
                if now >= submitted_at + 0.5:
                    page.url = "http://localhost:53000/?code=enter-ok"
            return succeed_after_enter

        page = FakeJumpCloudPage(
            clock,
            on_submit=on_submit,
            autosubmit_on_attempt={1},
            has_verify_button=False,
        )

        with patch.object(netbird_up, "console", Console(quiet=True)):
            redirect = netbird_up.submit_mfa_with_retries(
                page,
                otp_supplier,
                is_interactive=False,
                clock=clock,
                sleep=clock.sleep,
            )

        self.assertEqual(redirect, "http://localhost:53000/?code=enter-ok")
        self.assertEqual(page.explicit_submits, ["enter"])

    def test_controlled_react_inputs_fallback_to_backspace_and_sequential_typing(self) -> None:
        clock = FakeClock(100.0)

        def otp_supplier() -> str:
            return "111111" if netbird_up.totp_window_index(clock.now) == 3 else "222222"

        def on_submit(attempt_num: int, code: str, submitted_at: float):
            if attempt_num == 1:
                def fail_first(page: FakeJumpCloudPage, now: float) -> None:
                    if now >= submitted_at + 0.5:
                        page.error_visible = True
                return fail_first

            def succeed_second(page: FakeJumpCloudPage, now: float) -> None:
                if now >= submitted_at + 0.5:
                    page.url = "http://localhost:53000/?code=typed-ok"
            return succeed_second

        page = FakeJumpCloudPage(
            clock,
            on_submit=on_submit,
            ignore_fill_on_clear=True,
            ignore_fill_digits=True,
        )

        with patch.object(netbird_up, "console", Console(quiet=True)):
            redirect = netbird_up.submit_mfa_with_retries(
                page,
                otp_supplier,
                is_interactive=False,
                clock=clock,
                sleep=clock.sleep,
            )

        self.assertEqual(redirect, "http://localhost:53000/?code=typed-ok")
        self.assertEqual(page.submitted_codes, ["111111", "222222"])
        self.assertEqual(page.cleared_count, 1)

    def test_fresh_http_401_on_attempt2_fails_promptly_and_never_logs_otp(self) -> None:
        # Stale error banner never hides, but JumpCloud returns HTTP 401 at +0.5s:
        # should fail immediately with HTTP 401 diagnostic instead of waiting 15s!
        clock = FakeClock(100.0)
        recorder = Console(file=io.StringIO(), record=True, width=160)

        def otp_supplier() -> str:
            return "111111" if netbird_up.totp_window_index(clock.now) == 3 else "222222"

        def on_submit(attempt_num: int, code: str, submitted_at: float):
            def reject_with_401(page: FakeJumpCloudPage, now: float) -> None:
                if now >= submitted_at + 0.5:
                    page.error_visible = True
                    page.emit_response(401)
            return reject_with_401

        page = FakeJumpCloudPage(
            clock,
            on_submit=on_submit,
            hide_error_on_clear=False,
            hide_error_on_submit=False,
        )

        with (
            patch.object(netbird_up, "console", recorder),
            self.assertRaisesRegex(RuntimeError, r"HTTP 401"),
        ):
            netbird_up.submit_mfa_with_retries(
                page,
                otp_supplier,
                is_interactive=False,
                stale_error_grace_seconds=15.0,
                clock=clock,
                sleep=clock.sleep,
            )

        # Attempt 2 ran at 122.0 and failed promptly at 122.5 (not 137.0!)
        self.assertAlmostEqual(clock.now, 122.5)
        self.assertEqual(page._listeners["request"], [])
        self.assertEqual(page._listeners["response"], [])
        logs = recorder.export_text()
        self.assertNotIn("111111", logs)
        self.assertNotIn("222222", logs)
        self.assertIn("clearing inputs and retrying", logs)

    def test_stale_error_banner_with_zero_mfa_requests_reports_diagnostic(self) -> None:
        clock = FakeClock(100.0)

        def otp_supplier() -> str:
            return "111111" if netbird_up.totp_window_index(clock.now) == 3 else "222222"

        def on_submit(attempt_num: int, code: str, submitted_at: float):
            def keep_error(page: FakeJumpCloudPage, now: float) -> None:
                if now >= submitted_at + 0.5:
                    page.error_visible = True
            return keep_error

        page = FakeJumpCloudPage(
            clock,
            on_submit=on_submit,
            hide_error_on_clear=False,
            hide_error_on_submit=False,
            emit_network_events=False,
        )

        with (
            patch.object(netbird_up, "console", Console(quiet=True)),
            self.assertRaisesRegex(RuntimeError, r"mfa_requests=0"),
        ):
            netbird_up.submit_mfa_with_retries(
                page,
                otp_supplier,
                is_interactive=False,
                stale_error_grace_seconds=5.0,
                clock=clock,
                sleep=clock.sleep,
            )

        self.assertAlmostEqual(clock.now, 127.0)  # 122.0 + 5.0s grace

    def test_fresh_error_after_banner_clears_fails_promptly(self) -> None:
        clock = FakeClock(100.0)

        def otp_supplier() -> str:
            return "111111" if netbird_up.totp_window_index(clock.now) == 3 else "222222"

        def on_submit(attempt_num: int, code: str, submitted_at: float):
            def fail_fast(page: FakeJumpCloudPage, now: float) -> None:
                if now >= submitted_at + 0.5:
                    page.error_visible = True
            return fail_fast

        page = FakeJumpCloudPage(
            clock,
            on_submit=on_submit,
            hide_error_on_clear=True,
        )

        with (
            patch.object(netbird_up, "console", Console(quiet=True)),
            self.assertRaisesRegex(RuntimeError, "verification code was invalid"),
        ):
            netbird_up.submit_mfa_with_retries(
                page,
                otp_supplier,
                is_interactive=False,
                stale_error_grace_seconds=15.0,
                clock=clock,
                sleep=clock.sleep,
            )

        self.assertAlmostEqual(clock.now, 122.5)  # 122.0 + 0.5s

    def test_fresh_error_after_banner_clears_on_submit_fails_promptly(self) -> None:
        clock = FakeClock(100.0)

        def otp_supplier() -> str:
            return "111111" if netbird_up.totp_window_index(clock.now) == 3 else "222222"

        def on_submit(attempt_num: int, code: str, submitted_at: float):
            def fail_fast(page: FakeJumpCloudPage, now: float) -> None:
                if now >= submitted_at + 0.5:
                    page.error_visible = True
            return fail_fast

        page = FakeJumpCloudPage(
            clock,
            on_submit=on_submit,
            hide_error_on_clear=False,
            hide_error_on_submit=True,
        )

        with (
            patch.object(netbird_up, "console", Console(quiet=True)),
            self.assertRaisesRegex(RuntimeError, "verification code was invalid"),
        ):
            netbird_up.submit_mfa_with_retries(
                page,
                otp_supplier,
                is_interactive=False,
                stale_error_grace_seconds=15.0,
                clock=clock,
                sleep=clock.sleep,
            )

        self.assertAlmostEqual(clock.now, 122.5)

    def test_timeout_without_error_banner_raises_timeout_error(self) -> None:
        clock = FakeClock(100.0)
        page = FakeJumpCloudPage(clock, on_submit=lambda *_: None)

        with (
            patch.object(netbird_up, "console", Console(quiet=True)),
            self.assertRaises(TimeoutError),
        ):
            netbird_up.submit_mfa_with_retries(
                page,
                lambda: "123456",
                is_interactive=False,
                submit_timeout_seconds=2.0,
                clock=clock,
                sleep=clock.sleep,
            )

    def test_interactive_manual_provider_does_not_sleep_or_poll_and_pauses_spinner(self) -> None:
        clock = FakeClock(118.5)  # 1.5s before rollover: ManualProvider must NOT sleep
        status = FakeStatus()
        prompts = iter(["111111", "111111"])
        supplier_calls = 0

        def manual_supplier() -> str:
            nonlocal supplier_calls
            supplier_calls += 1
            return next(prompts)

        def on_submit(attempt_num: int, code: str, submitted_at: float):
            if attempt_num == 1:
                def fail_first(page: FakeJumpCloudPage, now: float) -> None:
                    if now >= submitted_at + 0.5:
                        page.error_visible = True
                return fail_first

            def succeed_second(page: FakeJumpCloudPage, now: float) -> None:
                if now >= submitted_at + 2.0:
                    page.url = "http://localhost:53000/?code=manual-ok"
            return succeed_second

        page = FakeJumpCloudPage(clock, on_submit=on_submit)

        with (
            patch.object(netbird_up.console, "print") as mock_print,
            patch.object(netbird_up.console, "log"),
        ):
            redirect = netbird_up.submit_mfa_with_retries(
                page,
                manual_supplier,
                is_interactive=True,
                status=status,
                clock=clock,
                sleep=clock.sleep,
            )

        self.assertEqual(redirect, "http://localhost:53000/?code=manual-ok")
        self.assertEqual(supplier_calls, 2)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(status.events, ["stop", "start", "stop", "start"])
        self.assertEqual(mock_print.call_count, 1)

    def test_interactive_spinner_restarts_if_supplier_raises(self) -> None:
        clock = FakeClock(100.0)
        status = FakeStatus()
        page = FakeJumpCloudPage(clock, on_submit=lambda *_: None)

        def failing_input() -> str:
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            netbird_up.submit_mfa_with_retries(
                page,
                failing_input,
                is_interactive=True,
                status=status,
                clock=clock,
                sleep=clock.sleep,
            )

        self.assertEqual(status.events, ["stop", "start"])

    def test_unexpected_input_count_raises_runtime_error(self) -> None:
        clock = FakeClock(100.0)
        page = FakeJumpCloudPage(clock, on_submit=lambda *_: None, num_inputs=4)

        with (
            patch.object(netbird_up, "console", Console(quiet=True)),
            self.assertRaisesRegex(RuntimeError, "Unexpected number of MFA input fields"),
        ):
            netbird_up.submit_mfa_with_retries(
                page,
                lambda: "123456",
                is_interactive=False,
                clock=clock,
                sleep=clock.sleep,
            )


class TestRunJumpCloudLoginWiring(unittest.TestCase):
    def test_run_jumpcloud_login_forwards_is_interactive_and_closes_browser(self) -> None:
        closed: list[str] = []

        class DummyLocator:
            def __init__(self, visible: bool = False) -> None:
                self._visible = visible
                self.first = self

            def filter(self, has_text: str | None = None) -> DummyLocator:
                return self

            def get_by_role(self, *args, **kwargs) -> DummyLocator:
                return self

            def fill(self, value: str) -> None:
                return None

            def click(self) -> None:
                return None

            def is_visible(self) -> bool:
                return self._visible

        class DummyPage:
            def goto(self, url: str) -> None:
                self.url = url

            def get_by_role(self, role: str, name: str = "") -> DummyLocator:
                return DummyLocator(visible=(name == "User Password"))

            def locator(self, selector: str) -> DummyLocator:
                if "UserWrapper" in selector:
                    return DummyLocator(visible=False)
                return DummyLocator(visible=("totp" in selector))

            def wait_for_timeout(self, ms: int) -> None:
                return None

        class DummyContext:
            def new_page(self) -> DummyPage:
                return DummyPage()

            def close(self) -> None:
                closed.append("context")

        class DummyBrowser:
            def new_context(self) -> DummyContext:
                return DummyContext()

            def close(self) -> None:
                closed.append("browser")

        class DummyChromium:
            def launch(self, headless: bool = True) -> DummyBrowser:
                return DummyBrowser()

        class DummyPlaywright:
            chromium = DummyChromium()

        captured: dict[str, object] = {}

        def fake_submit_mfa(page, otp_supplier, **kwargs) -> str:
            captured.update(kwargs)
            return "http://localhost:53000/?code=wired"

        with patch.object(netbird_up, "submit_mfa_with_retries", side_effect=fake_submit_mfa):
            result = netbird_up.run_jumpcloud_login(
                DummyPlaywright(),
                "https://oauth.id.jumpcloud.com/oauth2/auth?x=1",
                "user@example.com",
                "secret",
                lambda: "123456",
                is_interactive=True,
            )

        self.assertEqual(result, "http://localhost:53000/?code=wired")
        self.assertIs(captured["is_interactive"], True)
        self.assertEqual(closed, ["context", "browser"])


if __name__ == "__main__":
    unittest.main()
