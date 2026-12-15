#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "typer>=0.9",
#     "rich>=13.0",
# ]
# bin-name = "netbird-status"
# ///

"""CLI helper that summarizes NetBird connection status.

We call `netbird status --json` so the parsing stays stable across releases and
avoid guessing at the human-readable format. Rich handles rendering.
"""

from __future__ import annotations

import json
import platform
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import typer
from rich.console import Console
from rich.panel import Panel
from rich.style import Style
from rich.table import Table
from rich.text import Text

console = Console()
err_console = Console(stderr=True)
app = typer.Typer(add_completion=False)

STATUS_COMMAND = ["netbird", "status", "--json"]
STATUS_TIMEOUT_SECONDS = 30.0

_DETAIL_EXCLUDED_KEYS = frozenset(
    {
        "peers",
        "routes",
        "interface",
        "status",
        "version",
        "os",
        "management_url",
        "dashboard_url",
        "management",
        "signal",
        "relays",
        "daemonVersion",
        "cliVersion",
        "organizationName",
        "fqdn",
        "dnsServers",
        "events",
        "netbirdIp",
        "quantumResistance",
        "quantumResistancePermissive",
        "networks",
        "forwardingRules",
        "usesKernelInterface",
        "rawStatusOutput",
        "statusHeadline",
        "suggestions",
        "_fallback",
    }
)


def _decode_output(value: str | bytes | None) -> str:
    """Convert subprocess output into a stripped string."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode(errors="replace").strip()
    return value.strip()


def _is_int(value: Any) -> bool:
    """Return True for integers while rejecting booleans."""
    return isinstance(value, int) and not isinstance(value, bool)


def _stringify_list(value: Any) -> list[str]:
    """Coerce a JSON list (or single string) into clean non-empty strings."""
    if value is None:
        return []
    if isinstance(value, str):
        cleaned = value.strip()
        return [cleaned] if cleaned else []
    if not isinstance(value, list):
        return [str(value)]

    items: list[str] = []
    for entry in value:
        if entry is None:
            continue
        if isinstance(entry, str):
            cleaned = entry.strip()
            if cleaned:
                items.append(cleaned)
        elif isinstance(entry, dict):
            candidate = (
                entry.get("network")
                or entry.get("cidr")
                or entry.get("address")
                or entry.get("ip")
                or entry.get("domain")
                or entry.get("name")
            )
            text = str(candidate).strip() if candidate is not None else json.dumps(entry, sort_keys=True)
            if text:
                items.append(text)
        else:
            items.append(str(entry))
    return items


def ensure_binary_available() -> None:
    """Exit with an error if the NetBird CLI is missing."""
    if shutil.which(STATUS_COMMAND[0]) is None:
        err_console.print(
            Text(
                "The `netbird` CLI is not on PATH. Install NetBird or update PATH.",
                style="red",
            )
        )
        raise typer.Exit(code=1)


def run_status_command(timeout: float = STATUS_TIMEOUT_SECONDS) -> dict[str, Any]:
    """Invoke `netbird status --json` and return parsed status data."""
    try:
        result = subprocess.run(
            STATUS_COMMAND,
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as error:
        err_console.print(
            Text(f"Failed to locate `{STATUS_COMMAND[0]}`: {error}", style="red")
        )
        raise typer.Exit(code=1) from error
    except subprocess.TimeoutExpired as error:
        err_console.print(
            Text(
                f"`netbird status --json` timed out after {timeout:.0f}s.",
                style="red",
            )
        )
        for partial in (_decode_output(error.stderr), _decode_output(error.stdout)):
            if partial:
                err_console.print(Text(partial, style="red"))
        raise typer.Exit(code=124) from error
    except subprocess.CalledProcessError as error:
        err_console.print(Text("`netbird status --json` failed to execute.", style="red"))
        for output in (_decode_output(error.stderr), _decode_output(error.stdout)):
            if output:
                err_console.print(Text(output, style="red"))
        raise typer.Exit(code=error.returncode or 1) from error

    payload = result.stdout.strip()
    if not payload:
        err_console.print(Text("NetBird returned an empty JSON payload.", style="red"))
        raise typer.Exit(code=1)

    try:
        data = json.loads(payload)
    except json.JSONDecodeError as error:
        fallback = parse_text_status_output(payload)
        if fallback is not None:
            return fallback
        err_console.print(
            Text(
                f"Unable to decode JSON from NetBird (offset {error.pos}): {error.msg}",
                style="red",
            )
        )
        raise typer.Exit(code=1) from error
    if not isinstance(data, dict):
        err_console.print(
            Text("NetBird returned JSON that is not an object.", style="red")
        )
        raise typer.Exit(code=1)
    return data


def parse_text_status_output(payload: str) -> dict[str, Any] | None:
    """Interpret plain-text status output returned when NetBird is not connected."""
    text = (payload or "").strip()
    if not text:
        return None

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None

    status: str | None = None
    for line in lines:
        lowered = line.lower()
        if lowered.startswith("daemon status"):
            _, _, value = line.partition(":")
            status_candidate = value.strip()
            if status_candidate:
                status = status_candidate
            break
        if lowered.startswith("status"):
            _, _, value = line.partition(":")
            status_candidate = value.strip()
            if status_candidate:
                status = status_candidate
            break

    text_lower = text.lower()
    if status is None:
        if "needslogin" in text_lower or "needs login" in text_lower:
            status = "NeedsLogin"
        elif "loggedout" in text_lower or "logged out" in text_lower:
            status = "LoggedOut"
        elif "needsregister" in text_lower or "needs register" in text_lower:
            status = "NeedsRegister"
        elif "disconnected" in text_lower:
            status = "Disconnected"

    suggestions: list[str] = []
    if "netbird up" in text_lower:
        suggestions.append("Run `netbird up` to log in.")

    fallback: dict[str, Any] = {
        "status": status or "unknown",
        "statusHeadline": lines[0],
        "rawStatusOutput": text,
        "_fallback": "non_json",
    }
    if suggestions:
        fallback["suggestions"] = suggestions
    return fallback


def parse_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 string or positive Unix timestamp into a UTC-aware datetime."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            parsed = datetime.fromisoformat(cleaned)
        except ValueError:
            return None
        if parsed.year <= 1:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    if isinstance(value, (int, float)):
        if value <= 0:
            return None
        try:
            parsed = datetime.fromtimestamp(value, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
        if parsed.year <= 1:
            return None
        return parsed
    return None


def _is_zero_iso_timestamp(value: str) -> bool:
    """Return True for Go zero-time ISO strings such as `0001-01-01T00:00:00Z`."""
    try:
        return datetime.fromisoformat(value.strip()).year <= 1
    except ValueError:
        return False


def format_relative(value: Any, *, now: datetime | None = None) -> str:
    """Format a timestamp as a concise relative duration (or `-` when unset/zero)."""
    if value is None or isinstance(value, bool):
        return "-"
    if isinstance(value, (int, float)) and value <= 0:
        return "-"
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned or _is_zero_iso_timestamp(cleaned):
            return "-"

    parsed = parse_timestamp(value)
    if parsed is None:
        return str(value).strip() if value else "-"

    reference = datetime.now(UTC) if now is None else (
        now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
    )
    seconds = int((reference - parsed).total_seconds())
    if seconds < 1:
        return "now"
    minutes, sec = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes and len(parts) < 2:
        parts.append(f"{minutes}m")
    if len(parts) < 2 and sec:
        parts.append(f"{sec}s")
    return " ".join(parts) + " ago"


def format_latency(peer: Mapping[str, Any]) -> str:
    """Format peer latency from Go nanosecond `latency` or millisecond `latency_ms`."""
    raw_ns = peer.get("latency")
    if raw_ns is not None and not isinstance(raw_ns, bool):
        if isinstance(raw_ns, (int, float)):
            if raw_ns <= 0:
                return "-"
            ms = raw_ns / 1_000_000
            return "<0.1 ms" if ms < 0.1 else f"{ms:.1f} ms"
        cleaned = str(raw_ns).strip()
        return cleaned or "-"

    raw_ms = peer.get("latency_ms")
    if raw_ms is not None and not isinstance(raw_ms, bool):
        if isinstance(raw_ms, (int, float)):
            if raw_ms <= 0:
                return "-"
            return "<0.1 ms" if raw_ms < 0.1 else f"{raw_ms:.1f} ms"
        cleaned = str(raw_ms).strip()
        return cleaned or "-"

    return "-"


def format_bytes(value: Any) -> str:
    """Render byte counters using decimal units."""
    if isinstance(value, bool):
        return "-"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number < 0:
        return "-"
    units = ["B", "KB", "MB", "GB", "TB"]
    index = 0
    while number >= 1000 and index < len(units) - 1:
        number /= 1000
        index += 1
    return f"{number:.1f} {units[index]}"


def summarize_interface(data: dict[str, Any]) -> Table:
    table = Table(title="Interface", show_edge=False, show_header=False)
    for key in ("name", "address", "addresses", "mtu"):
        if key in data:
            table.add_row(key.replace("_", " ").title(), Text(str(data[key])))
    return table


def extract_items(container: Any) -> list[dict[str, Any]]:
    if isinstance(container, list):
        return [item for item in container if isinstance(item, dict)]
    if isinstance(container, dict):
        for key in ("details", "items", "entries", "list"):
            value = container.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


def summarize_routes(routes: Sequence[dict[str, Any]]) -> Table:
    table = Table(title="Routes")
    table.add_column("Network", style="cyan")
    table.add_column("Type", style="magenta")
    table.add_column("Via", style="green")
    table.add_column("Metric", justify="right")

    for route in routes:
        network = str(
            route.get("network") or route.get("cidr") or route.get("range") or "unknown"
        )
        route_type = str(route.get("type") or route.get("description") or "-")
        via = str(route.get("via") or route.get("gateway") or "-")
        metric = route.get("metric")
        table.add_row(
            Text(network),
            Text(route_type),
            Text(via),
            Text("" if metric is None else str(metric)),
        )
    if not table.row_count:
        table.add_row(Text("No routes"), Text("-"), Text("-"), Text("-"))
    return table


def summarize_endpoint(title: str, payload: dict[str, Any]) -> Table:
    table = Table(title=title, show_header=False, show_edge=False)
    for key in ("url", "connected", "error"):
        if key in payload:
            value = payload[key]
            text = str(value).strip() if isinstance(value, str) else str(value)
            table.add_row(key.replace("_", " ").title(), Text(text))
    return table


def summarize_relays(relays: dict[str, Any]) -> list[Table]:
    tables: list[Table] = []
    summary = Table(title="Relays", show_header=False, show_edge=False)
    for key in ("total", "available", "error"):
        if key in relays:
            summary.add_row(key.title(), Text(str(relays[key])))
    if summary.row_count:
        tables.append(summary)

    details = extract_items(relays)
    if details:
        detail_table = Table(title="Relay Endpoints")
        detail_table.add_column("URI", style="cyan")
        detail_table.add_column("Available", style="green")
        detail_table.add_column("Error", style="red")
        for entry in details:
            detail_table.add_row(
                Text(str(entry.get("uri", "-"))),
                Text(str(entry.get("available", "-"))),
                Text(str(entry.get("error") or "").strip()),
            )
        tables.append(detail_table)
    return tables


def summarize_nameservers(entries: Sequence[dict[str, Any]]) -> Table:
    table = Table(title="Nameservers")
    table.add_column("Domains", style="cyan", overflow="fold")
    table.add_column("Servers", style="green", overflow="fold")
    table.add_column("Status", style="magenta")
    table.add_column("Error", style="red", overflow="fold")

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        domains = ", ".join(_stringify_list(entry.get("domains"))) or "-"
        servers = ", ".join(_stringify_list(entry.get("servers"))) or "-"
        enabled = entry.get("enabled")
        error_text = str(entry.get("error") or "").strip()
        status = "Available" if enabled and not error_text else "Unavailable"
        table.add_row(
            Text(domains),
            Text(servers),
            Text(status),
            Text(error_text),
        )
    if not table.row_count:
        table.add_row(Text("-"), Text("-"), Text("-"), Text("-"))
    return table


def summarize_events(events: Sequence[dict[str, Any]], limit: int = 20) -> Table:
    table = Table(title="Events (latest)")
    table.add_column("Severity", style="magenta")
    table.add_column("Category", style="cyan")
    table.add_column("Message", overflow="fold")
    table.add_column("When", justify="right")

    for event in events[:limit]:
        if not isinstance(event, dict):
            continue
        severity = event.get("severity", "-")
        category = event.get("category", "-")
        message = event.get("message") or event.get("userMessage") or "-"
        when = format_relative(event.get("timestamp"))
        table.add_row(
            Text(str(severity)),
            Text(str(category)),
            Text(str(message)),
            Text(when),
        )
    if not table.row_count:
        table.add_row(Text("-"), Text("-"), Text("No events"), Text("-"))
    return table


def summarize_peers(peers: Sequence[dict[str, Any]]) -> Table:
    table = Table(title="Peers")
    table.add_column("Name", style="cyan", overflow="fold")
    table.add_column("Status", style="green")
    table.add_column("Conn Type", style="magenta")
    table.add_column("Relay", style="yellow", overflow="fold")
    table.add_column("Latency", justify="right")
    table.add_column("Rx", justify="right")
    table.add_column("Tx", justify="right")
    table.add_column("Last Update", justify="right")
    table.add_column("Handshake", justify="right")

    for peer in peers:
        name = (
            peer.get("name")
            or peer.get("hostname")
            or peer.get("fqdn")
            or peer.get("id")
            or "-"
        )
        status = peer.get("status") or peer.get("state") or "-"
        connection_type = (
            peer.get("connectionType") or peer.get("connection_type") or "-"
        )
        relay = peer.get("relayAddress") or peer.get("relay") or "-"
        latency_display = format_latency(peer)
        rx_source = (
            peer.get("transferReceived")
            or peer.get("receive_bytes")
            or peer.get("rx_bytes")
            or 0
        )
        tx_source = (
            peer.get("transferSent")
            or peer.get("transmit_bytes")
            or peer.get("tx_bytes")
            or 0
        )
        rx = format_bytes(rx_source)
        tx = format_bytes(tx_source)
        status_update = format_relative(peer.get("lastStatusUpdate"))
        handshake = format_relative(
            peer.get("lastWireguardHandshake") or peer.get("last_handshake")
        )
        table.add_row(
            Text(str(name)),
            Text(str(status)),
            Text(str(connection_type or "-")),
            Text(str(relay or "-")),
            Text(latency_display),
            Text(rx),
            Text(tx),
            Text(status_update),
            Text(handshake),
        )
    if not table.row_count:
        table.add_row(
            Text("No peers"),
            Text("-"),
            Text("-"),
            Text("-"),
            Text("-"),
            Text("-"),
            Text("-"),
            Text("-"),
            Text("-"),
        )
    return table


def format_endpoint_text(payload: Any) -> Text:
    """Render an endpoint's connection status, clickable HTTP(S) URL, and error."""
    if not isinstance(payload, dict):
        return Text("-")
    connected = payload.get("connected")
    state = "Connected" if connected else "Disconnected"
    text = Text(state, style="green" if connected else "red")
    url = payload.get("url")
    if url:
        url_str = str(url).strip()
        if url_str:
            text.append(" ")
            if url_str.startswith(("http://", "https://")) and not any(
                ch.isspace() for ch in url_str
            ):
                text.append(url_str, style=Style(link=url_str))
            else:
                text.append(url_str)
    error = payload.get("error")
    if error:
        error_str = str(error).strip()
        if error_str:
            text.append(f" ({error_str})", style="red")
    return text


def render_summary(data: dict[str, Any]) -> None:
    status_value = data.get("status")
    if status_value is None:
        management = data.get("management")
        status_value = (
            "connected"
            if isinstance(management, dict) and management.get("connected")
            else "unknown"
        )
    status_text = Text(str(status_value), style="bold cyan")

    daemon_version = data.get("daemonVersion")
    cli_version = data.get("cliVersion")
    version_value = data.get("version")

    peers_container = data.get("peers")
    peers_list = extract_items(peers_container)
    peer_total = (
        peers_container.get("total")
        if isinstance(peers_container, dict) and _is_int(peers_container.get("total"))
        else len(peers_list)
    )
    peer_connected = (
        peers_container.get("connected")
        if isinstance(peers_container, dict)
        and _is_int(peers_container.get("connected"))
        else sum(
            1
            for peer in peers_list
            if str(peer.get("status", "")).lower() in {"connected", "healthy", "online"}
        )
    )

    routes_container = data.get("routes")
    routes_list = extract_items(routes_container)
    route_total = (
        routes_container.get("total")
        if isinstance(routes_container, dict) and _is_int(routes_container.get("total"))
        else len(routes_list)
    )

    relays_info = data.get("relays")
    if isinstance(relays_info, dict):
        relays_total = relays_info.get("total")
        relays_available = relays_info.get("available")
    else:
        relays_total = relays_available = None

    dns_field = data.get("dnsServers")
    dns_entries = dns_field if isinstance(dns_field, list) else []
    dns_total = len(dns_entries)
    dns_available = sum(
        1
        for entry in dns_entries
        if isinstance(entry, dict) and entry.get("enabled") and not entry.get("error")
    )

    info_table = Table(show_header=False, show_edge=False)
    info_table.add_row("Status", status_text)
    headline = data.get("statusHeadline")
    if isinstance(headline, str) and headline:
        info_table.add_row("Daemon report", Text(headline))
    suggestions = data.get("suggestions")
    if isinstance(suggestions, list):
        for suggestion in suggestions:
            if isinstance(suggestion, str) and suggestion:
                info_table.add_row("Next step", Text(suggestion, style="yellow"))
    info_table.add_row("OS", Text(f"{platform.system().lower()}/{platform.machine()}"))
    info_table.add_row("Daemon", Text(str(daemon_version or "-")))
    info_table.add_row("CLI", Text(str(cli_version or "-")))
    if version_value and version_value not in {daemon_version, cli_version}:
        info_table.add_row("Version", Text(str(version_value), style="dim"))
    info_table.add_row("Management", format_endpoint_text(data.get("management")))
    info_table.add_row("Signal", format_endpoint_text(data.get("signal")))
    if relays_total is not None and relays_available is not None:
        info_table.add_row(
            "Relays", Text(f"{relays_available}/{relays_total} available")
        )
    if dns_total:
        info_table.add_row(
            "Nameservers", Text(f"{dns_available}/{dns_total} available")
        )
    info_table.add_row("Peers", Text(f"{peer_connected}/{peer_total} connected"))
    info_table.add_row("Routes", Text(str(route_total)))
    if isinstance(data.get("organizationName"), str):
        info_table.add_row("Org", Text(data["organizationName"]))
    if isinstance(data.get("fqdn"), str):
        info_table.add_row("FQDN", Text(data["fqdn"]))
    if isinstance(data.get("netbirdIp"), str):
        info_table.add_row("NetBird IP", Text(data["netbirdIp"]))
    uses_kernel = data.get("usesKernelInterface")
    if isinstance(uses_kernel, bool):
        interface_type = "Kernel" if uses_kernel else "Userspace"
        info_table.add_row("Interface", Text(interface_type))
    quantum_resistance = data.get("quantumResistance")
    if isinstance(quantum_resistance, bool):
        info_table.add_row("Quantum resistance", Text(str(quantum_resistance)))
    networks_items = _stringify_list(data.get("networks"))
    if networks_items:
        joined = ", ".join(networks_items[:4])
        if len(networks_items) > 4:
            joined += f", +{len(networks_items) - 4} more"
        networks_text = Text(joined)
    else:
        networks_text = Text("-")
    info_table.add_row("Networks", networks_text)
    forwarding = data.get("forwardingRules")
    if _is_int(forwarding):
        info_table.add_row("Forwarding rules", Text(str(forwarding)))

    interface_data = data.get("interface")
    panels = [Panel.fit(info_table, title="NetBird")]
    if isinstance(interface_data, dict):
        panels.append(Panel(summarize_interface(interface_data)))
    console.print(*panels, sep="\n\n")


def render_details(data: dict[str, Any]) -> None:
    raw_status_output = data.get("rawStatusOutput")
    if isinstance(raw_status_output, str) and raw_status_output:
        console.print(
            Panel(Text(raw_status_output), title="NetBird daemon output", expand=False)
        )

    peers_container = data.get("peers")
    peers_list = extract_items(peers_container)
    if peers_list:
        if raw_status_output:
            console.print()
        console.print(summarize_peers(peers_list))
    routes_container = data.get("routes")
    routes_list = extract_items(routes_container)
    if routes_list:
        console.print()
        console.print(summarize_routes(routes_list))
    management_info = data.get("management")
    if isinstance(management_info, dict):
        console.print()
        console.print(summarize_endpoint("Management", management_info))
    signal_info = data.get("signal")
    if isinstance(signal_info, dict):
        console.print()
        console.print(summarize_endpoint("Signal", signal_info))
    relays_info = data.get("relays")
    if isinstance(relays_info, dict):
        for table in summarize_relays(relays_info):
            console.print()
            console.print(table)
    dns_field = data.get("dnsServers")
    if isinstance(dns_field, list) and dns_field:
        console.print()
        console.print(summarize_nameservers(dns_field))
    events_field = data.get("events")
    if isinstance(events_field, list) and events_field:
        console.print()
        console.print(summarize_events(events_field))
    meta = {
        key: value
        for key, value in data.items()
        if key not in _DETAIL_EXCLUDED_KEYS
    }
    if meta:
        meta_table = Table(title="Additional", show_edge=False, show_header=False)
        for key, value in sorted(meta.items()):
            meta_table.add_row(key.replace("_", " ").title(), Text(str(value)))
        console.print()
        console.print(meta_table)


@app.command()
def main(
    detail: bool = typer.Option(
        False,
        "--detail",
        "-d",
        help="Display detailed status information in human-readable format.",
    ),
    no_cli_pager: bool = typer.Option(
        False,
        "--no-cli-pager",
        help="Print detail output directly instead of using the Rich pager.",
    ),
) -> None:
    """Summarize the local NetBird agent status."""
    try:
        ensure_binary_available()

        with err_console.status("[bold cyan]Collecting NetBird status..."):
            data = run_status_command()

        render_summary(data)
        if detail:
            console.print()  # spacer
            if no_cli_pager or not console.is_terminal:
                render_details(data)
            else:
                with console.pager(styles=True):
                    render_details(data)
    except KeyboardInterrupt:
        err_console.print(Text("Aborted by user.", style="yellow"))
        raise typer.Exit(code=130) from None


if __name__ == "__main__":
    app()
