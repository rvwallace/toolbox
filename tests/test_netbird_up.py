"""Tests for NetBird JumpCloud MFA timing, retry, and error-banner handling."""

from __future__ import annotations

from dataclasses import dataclass, field
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import patch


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


class FakeInput:
    def __init__(self, page: FakeJumpCloudPage, index: int) -> None:
        self._page = page
        self._index = index

    def fill(self, value: str) -> None:
        self._page.on_fill(self._index, value)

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
    """Simulates JumpCloud's 6-digit auto-submitting TOTP page."""

    def __init__(
        self,
        clock: FakeClock,
        *,
        on_submit,
        num_inputs: int = 6,
        hide_error_on_clear: bool = False,
        hide_error_on_submit: bool = False,
    ) -> None:
        self.clock = clock
        self.on_submit = on_submit
        self.num_inputs = num_inputs
        self.hide_error_on_clear = hide_error_on_clear
        self.hide_error_on_submit = hide_error_on_submit
        self.url = "https://oauth.id.jumpcloud.com/login"
        self.error_visible = False
        self.digits = [""] * num_inputs
        self.submitted_codes: list[str] = []
        self.cleared_count = 0
        self._pending_action = None
        self._error_locator = FakeErrorLocator(self)
        self._inputs = FakeInputList(self, count=num_inputs)

    def locator(self, selector: str):
        if selector == ".TotpInput__loginInput":
            return self._inputs
        return self._error_locator

    def on_fill(self, index: int, value: str) -> None:
        self.digits[index] = value
        if value == "":
            if all(d == "" for d in self.digits):
                self.cleared_count += 1
                self._pending_action = None
                if self.hide_error_on_clear:
                    self.error_visible = False
            return

        if index == self.num_inputs - 1 and all(len(d) == 1 for d in self.digits):
            code = "".join(self.digits)
            self.submitted_codes.append(code)
            if self.hide_error_on_submit:
                self.error_visible = False
            self._pending_action = self.on_submit(len(self.submitted_codes), code, self.clock.now)

    def wait_for_timeout(self, ms: int) -> None:
        self.clock.now += ms / 1000.0
        if self._pending_action is not None:
            self._pending_action(self, self.clock.now)


class TestTotpTimingHelpers(unittest.TestCase):
    def test_totp_window_math(self) -> None:
        self.assertEqual(netbird_up.totp_window_index(120.0), 4)
        self.assertAlmostEqual(netbird_up.totp_window_remaining(120.0), 30.0)
        self.assertEqual(netbird_up.totp_window_index(146.5), 4)
        self.assertAlmostEqual(netbird_up.totp_window_remaining(146.5), 3.5)
        self.assertEqual(netbird_up.totp_window_index(150.0), 5)
        self.assertAlmostEqual(netbird_up.totp_window_remaining(150.0), 30.0)

    def test_fetch_automated_otp_immediately_when_window_has_time(self) -> None:
        clock = FakeClock(100.0)  # 20s left in window 3
        calls = 0

        def supplier() -> str:
            nonlocal calls
            calls += 1
            return "123456"

        code, fetched_at = netbird_up.fetch_automated_otp(
            supplier,
            clock=clock,
            sleep=clock.sleep,
        )

        self.assertEqual(code, "123456")
        self.assertEqual(fetched_at, 100.0)
        self.assertEqual(calls, 1)
        self.assertEqual(clock.sleeps, [])

    def test_fetch_automated_otp_waits_across_rollover_when_near_boundary(self) -> None:
        # Mirrors the user's ~18:03:56-57 scenario (3.5s left before :00)
        clock = FakeClock(116.5)
        status = FakeStatus()
        calls_at: list[float] = []

        def supplier() -> str:
            calls_at.append(clock.now)
            return f"{netbird_up.totp_window_index(clock.now):06d}"

        code, fetched_at = netbird_up.fetch_automated_otp(
            supplier,
            status=status,
            clock=clock,
            sleep=clock.sleep,
        )

        self.assertEqual(len(calls_at), 1)
        self.assertAlmostEqual(calls_at[0], 120.5)
        self.assertAlmostEqual(fetched_at, 120.5)
        self.assertEqual(code, "000004")
        self.assertAlmostEqual(sum(clock.sleeps), 4.0)
        self.assertTrue(any("Waiting" in msg for msg in status.updates))

    def test_fetch_automated_otp_retry_same_window_waits_for_next_window(self) -> None:
        # Previous code rejected mid-window (e.g. JumpCloud replay protection after saml2aws-op)
        clock = FakeClock(102.0)  # 18s left in window 3
        status = FakeStatus()
        calls_at: list[float] = []

        def supplier() -> str:
            calls_at.append(clock.now)
            return "111111" if netbird_up.totp_window_index(clock.now) == 3 else "222222"

        code, fetched_at = netbird_up.fetch_automated_otp(
            supplier,
            previous_codes={"111111"},
            previous_fetch_time=100.0,
            status=status,
            clock=clock,
            sleep=clock.sleep,
        )

        self.assertEqual(code, "222222")
        self.assertEqual(len(calls_at), 1)
        self.assertAlmostEqual(calls_at[0], 120.5)
        self.assertAlmostEqual(fetched_at, 120.5)
        self.assertAlmostEqual(sum(clock.sleeps), 18.5)
        self.assertTrue(any("MFA code rejected; waiting" in msg for msg in status.updates))

    def test_fetch_automated_otp_retry_already_in_next_window_fetches_immediately(self) -> None:
        # Attempt 1 fetched in window 3; by the time JumpCloud rejects it, clock is in window 4
        clock = FakeClock(121.0)
        calls = 0

        def supplier() -> str:
            nonlocal calls
            calls += 1
            return "222222"

        code, fetched_at = netbird_up.fetch_automated_otp(
            supplier,
            previous_codes={"111111"},
            previous_fetch_time=113.0,
            clock=clock,
            sleep=clock.sleep,
        )

        self.assertEqual(code, "222222")
        self.assertEqual(fetched_at, 121.0)
        self.assertEqual(calls, 1)
        self.assertEqual(clock.sleeps, [])

    def test_fetch_automated_otp_polls_if_provider_lags_past_boundary(self) -> None:
        # Provider clock lags 2s behind local clock so it still emits old code at 120.5 and 121.5
        clock = FakeClock(105.0)
        calls_at: list[float] = []

        def supplier() -> str:
            calls_at.append(clock.now)
            return "111111" if clock.now < 122.0 else "222222"

        code, fetched_at = netbird_up.fetch_automated_otp(
            supplier,
            previous_codes={"111111"},
            previous_fetch_time=104.0,
            clock=clock,
            sleep=clock.sleep,
        )

        self.assertEqual(code, "222222")
        self.assertEqual([round(t, 1) for t in calls_at], [120.5, 121.5, 122.5])
        self.assertAlmostEqual(fetched_at, 122.5)

    def test_fetch_automated_otp_times_out_if_code_never_changes(self) -> None:
        clock = FakeClock(100.0)
        calls = 0

        def static_supplier() -> str:
            nonlocal calls
            calls += 1
            return "111111"

        with self.assertRaises(TimeoutError):
            netbird_up.fetch_automated_otp(
                static_supplier,
                previous_codes={"111111"},
                previous_fetch_time=100.0,
                refresh_timeout=35.0,
                clock=clock,
                sleep=clock.sleep,
            )
        self.assertAlmostEqual(clock.now, 135.0)
        # Should back off after initial polls instead of hammering `op` every second
        self.assertLessEqual(calls, 5)

    def test_fetch_automated_otp_backs_off_to_next_window_if_previous_fetch_straddled_boundary(self) -> None:
        # previous_fetch_time was in window 3 (119.8), but `op` had already produced window 4's
        # code ("222222"), which JumpCloud rejected at 121.0. After a few lag polls, it should
        # sleep directly to window 5 (150.5) rather than calling `op` every second.
        clock = FakeClock(121.0)
        calls_at: list[float] = []

        def supplier() -> str:
            calls_at.append(clock.now)
            return "222222" if netbird_up.totp_window_index(clock.now) == 4 else "333333"

        code, fetched_at = netbird_up.fetch_automated_otp(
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

    def test_fetch_automated_otp_rejects_malformed_code(self) -> None:
        clock = FakeClock(100.0)
        with self.assertRaises(ValueError):
            netbird_up.fetch_automated_otp(
                lambda: "abc",
                clock=clock,
                sleep=clock.sleep,
            )


class TestSubmitMfaWithRetries(unittest.TestCase):
    def test_automated_replay_retry_waits_for_fresh_code_and_handles_stale_banner(self) -> None:
        # Attempt 1 submits at t=100.0 (window 3); JumpCloud rejects at t=100.5.
        # On attempt 2, the stale error banner NEVER clears before OAuth redirect,
        # and JumpCloud takes 3.0s (> old 1s cutoff!) to redirect to localhost.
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
        self.assertGreaterEqual(clock.now, 123.5)

    def test_stale_error_banner_still_fails_after_grace_period(self) -> None:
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
        )

        with self.assertRaisesRegex(RuntimeError, "verification code was invalid"):
            netbird_up.submit_mfa_with_retries(
                page,
                otp_supplier,
                is_interactive=False,
                stale_error_grace_seconds=5.0,
                clock=clock,
                sleep=clock.sleep,
            )

        self.assertEqual(page.submitted_codes, ["111111", "222222"])
        # Attempt 2 started at 120.5 and failed once 5.0s stale-error grace elapsed
        self.assertAlmostEqual(clock.now, 125.5)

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

        with self.assertRaisesRegex(RuntimeError, "verification code was invalid"):
            netbird_up.submit_mfa_with_retries(
                page,
                otp_supplier,
                is_interactive=False,
                stale_error_grace_seconds=15.0,
                clock=clock,
                sleep=clock.sleep,
            )

        # Should fail at 120.5 + 0.5 = 121.0 instead of waiting full 15s grace
        self.assertAlmostEqual(clock.now, 121.0)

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

        with self.assertRaisesRegex(RuntimeError, "verification code was invalid"):
            netbird_up.submit_mfa_with_retries(
                page,
                otp_supplier,
                is_interactive=False,
                stale_error_grace_seconds=15.0,
                clock=clock,
                sleep=clock.sleep,
            )

        self.assertAlmostEqual(clock.now, 121.0)

    def test_timeout_without_error_banner_raises_timeout_error(self) -> None:
        clock = FakeClock(100.0)
        page = FakeJumpCloudPage(clock, on_submit=lambda *_: None)

        with self.assertRaises(TimeoutError):
            netbird_up.submit_mfa_with_retries(
                page,
                lambda: "123456",
                is_interactive=False,
                submit_timeout_seconds=2.0,
                clock=clock,
                sleep=clock.sleep,
            )

    def test_interactive_manual_provider_does_not_sleep_or_poll_and_pauses_spinner(self) -> None:
        # Even at 118.5 (1.5s before rollover!), ManualProvider must prompt immediately
        # without sleeping and pause/resume the Rich spinner around stdin input.
        clock = FakeClock(118.5)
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

        with patch.object(netbird_up.console, "print") as mock_print:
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
            raise KeyboardInterrupt()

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

        with self.assertRaisesRegex(RuntimeError, "Unexpected number of MFA input fields"):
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
