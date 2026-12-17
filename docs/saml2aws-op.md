# saml2aws-op

Wrapper around **`saml2aws login`** for JumpCloud: pulls **username**, **password**, and **TOTP** from **1Password** (`op`) when available outside of SSH, passes them to `saml2aws` via environment variables, and runs `saml2aws` with `--skip-prompt` and `--mfa=TOTP`.

**Source:** `scripts/aws/saml2aws-op.py`  
**After install:** `saml2aws-op`

## Requirements

- **`saml2aws`** on `PATH`
- Optional: **`op`** (1Password CLI) on `PATH` with an unlocked local session and a 1Password item (default name: `JumpCloud`) exposing `username`, `password`, and TOTP fields

## Behavior

- **Default saml2aws alias:** `techops` (first positional argument overrides it).
- **Default 1Password item:** `JumpCloud` (`--op-item` overrides).
- **Single-call credential lookup:** reads `username` and `password` together via `op item get <item> --fields label=username,label=password --reveal --format json`, then fetches `--otp` right before login.
- **Secret handling:** passes credentials and OTP to `saml2aws` via `SAML2AWS_USERNAME`, `SAML2AWS_PASSWORD`, and `SAML2AWS_MFA_TOKEN` environment variables rather than CLI flags so secrets are not exposed in process `argv`.
- **SSH and manual fallback:** when `SSH_CONNECTION`, `SSH_CLIENT`, or `SSH_TTY` is set — or if `op` is missing or fails — the script prompts interactively for username, password, and OTP in the terminal.
- **Timeout and output safety:** `saml2aws login` runs under a Rich spinner with a 120-second timeout; stdout/stderr are rendered verbatim without Rich markup interpretation.
- **Extra flags:** unknown arguments are forwarded to `saml2aws login`. When forwarding a space-separated flag without naming the alias first, use `--flag=value` or place `--` before the forwarded flags so the flag value is not parsed as `alias`.

## MFA timing and retry

- **Pre-submit rollover guard (1Password):** if fewer than 6 seconds remain in the current 30-second TOTP window, waits for the next window before calling `op --otp` so the code does not expire mid-login.
- **Distinct-OTP retry (1Password):** if the first login attempt fails with a likely MFA/IdP error (for example due to JumpCloud single-use/replay rejection right after another JumpCloud login), waits for the next 30-second window and polls until `op` returns a distinct 6-digit code before retrying once.
- **Non-MFA fast-fail:** skips retrying when `saml2aws` times out or reports a clear non-MFA error (bad CLI flags, missing IDP account, invalid username/password, AWS STS/IAM denial, or DNS/network failure).

## Examples

```bash
# Default alias techops, item JumpCloud
saml2aws-op

# Named profile alias
saml2aws-op production

# Another 1Password item
saml2aws-op --op-item "JumpCloud Work"

# Extra arguments after the alias are forwarded to saml2aws
saml2aws-op techops --session-duration 3600

# Forward space-separated flags with the default alias using `--` (or `--flag=value`)
saml2aws-op -- --session-duration 3600
saml2aws-op --session-duration=3600
```

Run `saml2aws-op --help` for wrapper options.

## Scenarios

- **Laptop with 1Password unlocked:** run `saml2aws-op`; credentials and OTP come from `op` with rollover protection and single-retry refresh.
- **Remote session on the Mac (for example Rex from an iPad):** run `op.signin` first (after one-time `OP_BIOMETRIC_UNLOCK_ENABLED=false op account add`) so `op` authenticates with your passphrase in the terminal instead of triggering a Touch ID popup on the MacBook, then run `saml2aws-op` (and `netbird-up`) reusing the 30-minute `OP_SESSION_*` token. Run `op.signout` afterward to restore desktop app auth in that shell.
- **Over SSH:** run `saml2aws-op`; you enter credentials and OTP when prompted (no `op` access).

If `saml2aws` is missing, the script prints an error and exits with status `1`.
