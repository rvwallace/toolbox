# netbird-up

Automate **`netbird up`** SSO authentication with JumpCloud via Playwright, pulling credentials and TOTP codes from **1Password** (`op`) when available or falling back to interactive terminal prompts.

**Source:** `scripts/net/netbird-up.py`  
**After install:** `netbird-up`

## Requirements

- **`netbird`** on `PATH`
- **Playwright Chromium** installed (`uv run playwright install chromium`)
- Optional: **`op`** (1Password CLI) on `PATH` with an unlocked desktop session and a 1Password item named **`JumpCloud`** exposing `username`, `password`, and TOTP fields

## Behavior

- Launches `netbird up --no-browser` and watches for the JumpCloud OAuth login URL. If NetBird reports an already-connected session, JumpCloud login is skipped.
- **Credential provider selection:**
  1. `NETBIRD_PROVIDER=1password` or `NETBIRD_PROVIDER=manual` overrides auto-detection.
  2. Over SSH (`SSH_CONNECTION`, `SSH_CLIENT`, or `SSH_TTY` set), defaults to interactive prompts (`ManualProvider`).
  3. Otherwise uses `OnePasswordProvider` if `op` is on `PATH`, falling back to `ManualProvider`.
- **Automated MFA timing and retry (`OnePasswordProvider`):**
  - If fewer than 6 seconds remain in the current 30-second TOTP window, waits for the next window before fetching the code so it does not expire mid-submission.
  - If JumpCloud rejects the first code (for example due to single-use/replay protection after a recent JumpCloud login or clock skew), clears the inputs, waits for the next 30-second window, and polls until `op` returns a distinct 6-digit code before retrying once.
  - Tracks whether the previous `"Verification code was invalid"` banner clears on retry and waits through a 15-second grace window when a stale banner stays visible during OAuth redirect.
- **Interactive MFA (`ManualProvider`):**
  - Prompts immediately without TOTP window sleeps or polling, pausing the Rich status spinner while reading input.
  - On a rejected first code, clears the inputs, prints a retry notice, and prompts for a new 6-digit code.
- Terminates the background `netbird up` process if JumpCloud login fails or NetBird does not exit within 300 seconds.

## Environment variables

| Variable | Effect |
|----------|--------|
| `NETBIRD_PROVIDER` | Force `1password` or `manual` credential provider |
| `NETBIRD_SHOW_BROWSER=1` | Launch a visible Chromium window locally (ignored over SSH) |
| `NETBIRD_DEBUG=1` | Print verbose NetBird output, TOTP wait/retry logs, and callback URL |

## Examples

```bash
# Default: use 1Password locally, manual prompts over SSH
netbird-up

# Force interactive credential and MFA prompts
NETBIRD_PROVIDER=manual netbird-up

# Watch the Chromium login flow with debug logging
NETBIRD_SHOW_BROWSER=1 NETBIRD_DEBUG=1 netbird-up
```
