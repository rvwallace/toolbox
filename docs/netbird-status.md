# netbird-status

Summarize the local **NetBird** agent status in Rich tables and panels by wrapping `netbird status --json`, with a plain-text fallback when the daemon is logged out or disconnected.

**Source:** `scripts/net/netbird-status.py`  
**After install:** `netbird-status`

## Requirements

- **`netbird`** CLI on `PATH` and the NetBird daemon reachable

## Behavior

- Runs `netbird status --json` with a **30-second timeout** under a spinner written to `stderr` (so `stdout` stays clean when piped).
- Renders a compact **NetBird** summary panel (status, daemon/CLI versions, management/signal endpoints, relays, nameservers, peer counts, routes, FQDN, NetBird IP, interface mode, quantum resistance, networks, forwarding rules).
- With `--detail` / `-d`, also renders full detail tables (peers, routes, endpoints, relay endpoints, nameservers, latest events, and extra metadata).
  - Automatically bypasses the Rich pager when `stdout` is not a TTY (e.g. piped to `grep`), or when `--no-cli-pager` is passed.
- Converts Go nanosecond peer latencies (`latency`) to milliseconds, renders Go zero timestamps (`0001-01-01T00:00:00Z`) and unset values as `-`, safely handles `null` JSON arrays and IPv6/bracketed text without Rich markup errors, and falls back to plain-text parsing for `NeedsLogin` / `LoggedOut` / `Disconnected` states.
- Writes errors to `stderr` and exits cleanly on failure (`1` or `netbird`'s exit code), timeout (`124`), or `Ctrl+C` (`130`).

## Options

| Flag | Purpose |
|------|---------|
| `-d`, `--detail` | Show detailed tables (peers, routes, relays, nameservers, events) |
| `--no-cli-pager` | Print detail output directly instead of opening the Rich pager on a TTY |

## Examples

```bash
# Compact summary panel
netbird-status

# Full detail view in pager (on a TTY)
netbird-status --detail

# Print full detail directly (or pipe to grep without pager)
netbird-status --detail --no-cli-pager
netbird-status --detail | grep -i relayed
```
