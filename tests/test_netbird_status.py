"""Tests for netbird-status JSON/text parsing, formatting, markup safety, and CLI behavior."""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from rich.console import Console
from typer.testing import CliRunner

MODULE_PATH = Path(__file__).parents[1] / "scripts/net/netbird-status.py"
SPEC = importlib.util.spec_from_file_location("netbird_status", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
netbird_status = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = netbird_status
SPEC.loader.exec_module(netbird_status)

runner = CliRunner()


def render_to_text(renderable: object) -> str:
    recorder = Console(file=io.StringIO(), record=True, width=160)
    recorder.print(renderable)
    return recorder.export_text()


class TestTimestampsAndLatency(unittest.TestCase):
    def test_format_relative_handles_go_zero_naive_aware_and_invalid_values(self) -> None:
        now = datetime(2026, 12, 11, 12, 35, 0, tzinfo=UTC)

        self.assertEqual(
            netbird_status.format_relative("0001-01-01T00:00:00Z", now=now), "-"
        )
        self.assertEqual(
            netbird_status.format_relative("2026-12-11T12:30:00", now=now), "5m ago"
        )
        self.assertEqual(
            netbird_status.format_relative("2026-12-11T06:30:00-06:00", now=now),
            "5m ago",
        )
        self.assertEqual(
            netbird_status.format_relative("2026-12-11T12:35:00Z", now=now), "now"
        )
        self.assertEqual(netbird_status.format_relative(0, now=now), "-")
        self.assertEqual(netbird_status.format_relative(-5, now=now), "-")
        self.assertEqual(netbird_status.format_relative(True, now=now), "-")
        self.assertEqual(netbird_status.format_relative(False, now=now), "-")
        self.assertEqual(netbird_status.format_relative(None, now=now), "-")
        self.assertEqual(netbird_status.format_relative("", now=now), "-")
        self.assertEqual(netbird_status.format_relative("never", now=now), "never")

    def test_format_latency_converts_go_nanoseconds_and_handles_edge_cases(self) -> None:
        self.assertEqual(netbird_status.format_latency({"latency": 52_579_625}), "52.6 ms")
        self.assertEqual(netbird_status.format_latency({"latency": 100_994_583}), "101.0 ms")
        self.assertEqual(netbird_status.format_latency({"latency": 50_000}), "<0.1 ms")
        self.assertEqual(netbird_status.format_latency({"latency": 0}), "-")
        self.assertEqual(netbird_status.format_latency({"latency": -10}), "-")
        self.assertEqual(netbird_status.format_latency({"latency": True}), "-")
        self.assertEqual(netbird_status.format_latency({"latency_ms": 12.34}), "12.3 ms")
        self.assertEqual(netbird_status.format_latency({"latency_ms": 0}), "-")
        self.assertEqual(netbird_status.format_latency({"latency_ms": False}), "-")
        self.assertEqual(netbird_status.format_latency({"latency": "14 ms"}), "14 ms")
        self.assertEqual(netbird_status.format_latency({}), "-")

    def test_format_bytes_handles_bool_and_negative(self) -> None:
        self.assertEqual(netbird_status.format_bytes(0), "0.0 B")
        self.assertEqual(netbird_status.format_bytes(1500), "1.5 KB")
        self.assertEqual(netbird_status.format_bytes(True), "-")
        self.assertEqual(netbird_status.format_bytes(-1), "-")


class TestTablesAndMarkupSafety(unittest.TestCase):
    def test_nameservers_handles_null_lists_ipv6_and_bracketed_errors(self) -> None:
        table = netbird_status.summarize_nameservers(
            [
                {
                    "domains": None,
                    "servers": ["[fd00::1]:53", None, 53],
                    "enabled": False,
                    "error": "[core] [/broken] timeout\n\n",
                },
                {
                    "domains": ["corp.example", {"domain": "internal.example"}],
                    "servers": None,
                    "enabled": True,
                    "error": "",
                },
            ]
        )
        rendered = render_to_text(table)
        self.assertIn("[fd00::1]:53", rendered)
        self.assertIn("[core] [/broken] timeout", rendered)
        self.assertIn("corp.example, internal.example", rendered)

    def test_routes_empty_row_has_four_columns_and_escapes_ipv6(self) -> None:
        empty_table = netbird_status.summarize_routes([])
        self.assertEqual(empty_table.row_count, 1)
        self.assertEqual(len(empty_table.columns), 4)
        self.assertIn("No routes", render_to_text(empty_table))

        ipv6_table = netbird_status.summarize_routes(
            [
                {
                    "network": "[2001:db8::]/32",
                    "type": "[direct]",
                    "via": "[fe80::1]",
                    "metric": 100,
                }
            ]
        )
        rendered = render_to_text(ipv6_table)
        self.assertIn("[2001:db8::]/32", rendered)
        self.assertIn("[direct]", rendered)
        self.assertIn("[fe80::1]", rendered)

    def test_peers_relays_and_events_preserve_brackets_and_ipv6(self) -> None:
        peers_rendered = render_to_text(
            netbird_status.summarize_peers(
                [
                    {
                        "fqdn": "node-1.[prod].example",
                        "status": "Connected",
                        "connectionType": "Relayed",
                        "relayAddress": "rel://[2001:db8::1]:33080",
                        "latency": 15_400_000,
                        "transferReceived": 2048,
                        "transferSent": 4096,
                        "lastStatusUpdate": "2026-12-11T12:00:00Z",
                        "lastWireguardHandshake": "0001-01-01T00:00:00Z",
                    }
                ]
            )
        )
        self.assertIn("node-1.[prod].example", peers_rendered)
        self.assertIn("rel://[2001:db8::1]:33080", peers_rendered)
        self.assertIn("15.4 ms", peers_rendered)
        self.assertNotIn("739", peers_rendered)

        relay_tables = netbird_status.summarize_relays(
            {
                "total": 1,
                "available": 0,
                "details": [
                    {
                        "uri": "rel://[2001:db8::2]:33080",
                        "available": False,
                        "error": "[core] [/err] dial failed\n",
                    }
                ],
            }
        )
        relays_rendered = "\n".join(render_to_text(t) for t in relay_tables)
        self.assertIn("rel://[2001:db8::2]:33080", relays_rendered)
        self.assertIn("[core] [/err] dial failed", relays_rendered)

        events_rendered = render_to_text(
            netbird_status.summarize_events(
                [
                    {
                        "severity": "[WARNING]",
                        "category": "DNS",
                        "message": "Upstream [fd00::1]:53 failed [/probe]",
                        "timestamp": "0001-01-01T00:00:00Z",
                    }
                ]
            )
        )
        self.assertIn("[WARNING]", events_rendered)
        self.assertIn("Upstream [fd00::1]:53 failed [/probe]", events_rendered)

    def test_format_endpoint_text_handles_malformed_url_without_style_error(self) -> None:
        safe = netbird_status.format_endpoint_text(
            {"connected": True, "url": "https://mgmt.example.test:443"}
        )
        self.assertIn("https://mgmt.example.test:443", render_to_text(safe))

        weird = netbird_status.format_endpoint_text(
            {
                "connected": False,
                "url": "https://bad url with spaces",
                "error": "[core] [/bad]",
            }
        )
        rendered = render_to_text(weird)
        self.assertIn("https://bad url with spaces", rendered)
        self.assertIn("[core] [/bad]", rendered)


class TestSummaryDetailsAndTextFallback(unittest.TestCase):
    def test_parse_text_status_output_needs_login(self) -> None:
        parsed = netbird_status.parse_text_status_output(
            "Daemon status: NeedsLogin\nRun 'netbird up' to log in.\n"
        )
        assert parsed is not None
        self.assertEqual(parsed["status"], "NeedsLogin")
        self.assertEqual(parsed["suggestions"], ["Run `netbird up` to log in."])

    def test_render_summary_omits_absent_booleans_and_duplicate_version_and_coerces_networks(
        self,
    ) -> None:
        out = Console(file=io.StringIO(), record=True, width=160)
        data = {
            "daemonVersion": "0.57.1",
            "cliVersion": "0.57.1",
            "version": "0.57.1",
            "management": {"connected": True, "url": "https://mgmt.example.test:443"},
            "signal": {"connected": True, "url": "http://signal.example.test:80"},
            "networks": [
                "10.0.0.0/24",
                {"cidr": "10.0.1.0/24"},
                None,
                "10.0.2.0/24",
                "10.0.3.0/24",
                "10.0.4.0/24",
            ],
            "os": "darwin/arm64",
            "profileName": "default",
        }
        with patch.object(netbird_status, "console", out):
            netbird_status.render_summary(data)
            netbird_status.render_details(data)

        rendered = out.export_text()
        self.assertNotIn("Userspace", rendered)
        self.assertNotIn("Quantum resistance", rendered)
        self.assertNotIn("Version", rendered)
        self.assertIn("10.0.0.0/24, 10.0.1.0/24, 10.0.2.0/24, 10.0.3.0/24, +1 more", rendered)
        additional_section = rendered.split("Additional", maxsplit=1)[1]
        self.assertIn("Profilename", additional_section)
        self.assertNotIn("Os", additional_section)


class TestSubprocessErrorsAndCli(unittest.TestCase):
    def test_called_process_error_writes_escaped_stderr_and_stdout_to_stderr(self) -> None:
        out = Console(file=io.StringIO(), record=True, width=160)
        err = Console(file=io.StringIO(), record=True, width=160)
        proc_err = subprocess.CalledProcessError(
            returncode=2,
            cmd=["netbird", "status", "--json"],
            output="stdout [info] message",
            stderr="WARNING: [core] [Channel #1] [/broken] operation not permitted",
        )
        with (
            patch.object(netbird_status, "console", out),
            patch.object(netbird_status, "err_console", err),
            patch.object(netbird_status, "ensure_binary_available"),
            patch.object(netbird_status.subprocess, "run", side_effect=proc_err),
        ):
            result = runner.invoke(netbird_status.app, [])

        self.assertEqual(result.exit_code, 2)
        self.assertEqual(out.export_text(), "")
        err_text = err.export_text()
        self.assertIn("[core] [Channel #1] [/broken]", err_text)
        self.assertIn("stdout [info] message", err_text)

    def test_timeout_expired_exits_124_on_stderr(self) -> None:
        out = Console(file=io.StringIO(), record=True, width=160)
        err = Console(file=io.StringIO(), record=True, width=160)
        timeout_err = subprocess.TimeoutExpired(
            cmd=["netbird", "status", "--json"],
            timeout=30,
            output=b"partial [out]",
            stderr=b"partial [err]",
        )
        with (
            patch.object(netbird_status, "console", out),
            patch.object(netbird_status, "err_console", err),
            patch.object(netbird_status, "ensure_binary_available"),
            patch.object(netbird_status.subprocess, "run", side_effect=timeout_err),
        ):
            result = runner.invoke(netbird_status.app, [])

        self.assertEqual(result.exit_code, 124)
        self.assertEqual(out.export_text(), "")
        err_text = err.export_text()
        self.assertIn("timed out after 30s", err_text)
        self.assertIn("partial [err]", err_text)
        self.assertIn("partial [out]", err_text)

    def test_keyboard_interrupt_exits_130_cleanly(self) -> None:
        err = Console(file=io.StringIO(), record=True, width=160)
        with (
            patch.object(netbird_status, "err_console", err),
            patch.object(netbird_status, "ensure_binary_available"),
            patch.object(netbird_status, "run_status_command", side_effect=KeyboardInterrupt()),
        ):
            result = runner.invoke(netbird_status.app, [])

        self.assertEqual(result.exit_code, 130)
        self.assertIn("Aborted by user.", err.export_text())

    def test_detail_skips_pager_when_stdout_is_not_a_tty(self) -> None:
        payload = json.dumps(
            {
                "daemonVersion": "0.57.1",
                "cliVersion": "0.57.1",
                "management": {"connected": True, "url": "https://mgmt.example.test:443"},
                "peers": {"total": 0, "connected": 0, "details": []},
            }
        )
        out = Console(file=io.StringIO(), force_terminal=False, record=True, width=160)
        err = Console(file=io.StringIO(), force_terminal=False, record=True, width=160)
        fake_proc = subprocess.CompletedProcess(
            args=["netbird", "status", "--json"], returncode=0, stdout=payload, stderr=""
        )

        with (
            patch.object(netbird_status, "console", out),
            patch.object(netbird_status, "err_console", err),
            patch.object(out, "pager", wraps=out.pager) as mock_pager,
            patch.object(netbird_status, "ensure_binary_available"),
            patch.object(netbird_status.subprocess, "run", return_value=fake_proc),
        ):
            result = runner.invoke(netbird_status.app, ["--detail"])

        self.assertEqual(result.exit_code, 0)
        mock_pager.assert_not_called()
        self.assertIn("NetBird", out.export_text())

    def test_detail_uses_pager_on_tty_unless_no_cli_pager_is_set(self) -> None:
        payload = json.dumps(
            {
                "daemonVersion": "0.57.1",
                "cliVersion": "0.57.1",
                "management": {"connected": True, "url": "https://mgmt.example.test:443"},
            }
        )
        fake_proc = subprocess.CompletedProcess(
            args=["netbird", "status", "--json"], returncode=0, stdout=payload, stderr=""
        )
        out = Console(file=io.StringIO(), force_terminal=True, record=True, width=160)
        err = Console(file=io.StringIO(), force_terminal=False, record=True, width=160)
        pager_cm = MagicMock()
        pager_cm.__enter__.return_value = None
        pager_cm.__exit__.return_value = False

        with (
            patch.object(netbird_status, "console", out),
            patch.object(netbird_status, "err_console", err),
            patch.object(out, "pager", return_value=pager_cm) as mock_pager,
            patch.object(netbird_status, "ensure_binary_available"),
            patch.object(netbird_status.subprocess, "run", return_value=fake_proc),
        ):
            result = runner.invoke(netbird_status.app, ["--detail"])
            self.assertEqual(result.exit_code, 0)
            mock_pager.assert_called_once_with(styles=True)

            mock_pager.reset_mock()
            result = runner.invoke(netbird_status.app, ["--detail", "--no-cli-pager"])
            self.assertEqual(result.exit_code, 0)
            mock_pager.assert_not_called()


if __name__ == "__main__":
    unittest.main()
