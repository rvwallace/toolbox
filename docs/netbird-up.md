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
- **Single-call 1Password credentials (`OnePasswordProvider`):**
  - Reads `username` and `password` together via `op item get JumpCloud --fields label=username,label=password --reveal --format json` (with a 60-second timeout on `op` calls), then fetches `--otp` right before MFA submission.
- **Automated MFA timing, retry, and submission hardening (`OnePasswordProvider`):**
  - Avoids fetching a TOTP code with fewer than **10 seconds** remaining in the current 30-second window, and waits past a **2-second** rollover buffer after each boundary so slight clock skew or in-flight latency does not expire the code.
  - Records fetch time *after* `op --otp` completes; if a slow `op` call leaves fewer than **4 seconds** in the window, waits for the next window and re-fetches instead of submitting an expiring code.
  - If JumpCloud rejects the first code (for example due to single-use/replay protection after a recent JumpCloud login), reliably clears and refocuses the TOTP inputs (with `Backspace` and sequential-typing fallbacks for controlled React inputs), waits for the next 30-second window, and polls until `op` returns a distinct 6-digit code before retrying once.
  - Observes JumpCloud MFA HTTP requests/responses via Playwright: if no submission request fires within 1.5 seconds of filling the 6th digit, triggers an explicit submit fallback (clicking a visible Verify/Submit/Continue button or pressing `Enter`); fails promptly on a fresh HTTP 4xx response while still tolerating a stale `"Verification code was invalid"` banner for up to 15 seconds during slow redirects.
  - Logs concise non-secret diagnostics on window waits, retries, and failures (never logging credentials or OTP values).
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

# Remote local-host session (e.g. Rex from an iPad): avoid MacBook Touch ID popup (see docs/op.md for first-time setup)
op.signin && netbird-up

# Force interactive credential and MFA prompts
NETBIRD_PROVIDER=manual netbird-up

# Watch the Chromium login flow with debug logging
NETBIRD_SHOW_BROWSER=1 NETBIRD_DEBUG=1 netbird-up
```
