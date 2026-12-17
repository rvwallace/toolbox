# 1Password CLI shell module (`op`)

Toolbox stem: `op` (`shell/modules/op.sh` for Bash/Zsh, `shell/modules/op.nu` for Nushell).

Provides terminal-only 1Password CLI sign-in (`op.signin`) and sign-out (`op.signout`) so tools that call `op` — such as `saml2aws-op`, `netbird-up`, and `op-clip` — can authenticate in the terminal without triggering a Touch ID / desktop app popup on the host screen.

## When to use it

- **Remote sessions running locally on your Mac** (for example a Rex session connected from an iPad): `SSH_CONNECTION`/`SSH_TTY` are not set, so `op` normally talks to the 1Password desktop app and pops up Touch ID on the MacBook screen. Running `op.signin` switches that shell to passphrase-in-terminal auth instead.
- **Normal local sessions at the MacBook:** do nothing — desktop app / Touch ID integration stays enabled everywhere else unless you run `op.signin` in a shell.

## First-time setup (per machine)

Register your 1Password account once for standalone CLI use. This stores account metadata in `~/.config/op/config` (never your master password) and leaves desktop app / Touch ID integration untouched in normal shells:

```bash
OP_BIOMETRIC_UNLOCK_ENABLED=false op account add
```

You will be prompted for:

1. **Sign-in address** (for example `my.1password.com` or `<team>.1password.com`)
2. **Email address**
3. **Secret Key** (from your 1Password Emergency Kit or another signed-in device)
4. **Account password**

Verify the standalone account was registered without triggering the desktop app:

```bash
OP_BIOMETRIC_UNLOCK_ENABLED=false op account list
```

If you have multiple 1Password accounts, pass `--shorthand <name>` to `op account add` (or select later with `op.signin --account <shorthand>`).

## Daily usage

```bash
# Authenticate in the current terminal (prompts for your 1Password password)
op.signin

# Or target a specific account shorthand
op.signin --account work

# Subsequent op-backed tools reuse the 30-minute session with no desktop popups
saml2aws-op
netbird-up

# Clear the CLI session and restore desktop app / Touch ID auth in this shell
op.signout
```

## Commands

| Command | Purpose |
|---------|---------|
| `op.signin [flags...]` | Run `OP_BIOMETRIC_UNLOCK_ENABLED=false op signin`, export `OP_SESSION_<account>` and `OP_BIOMETRIC_UNLOCK_ENABLED=false` into the current shell. |
| `op.signout [flags...]` | Run `op signout` (if a session is active or flags were passed), unset all `OP_SESSION_*` variables, and unset `OP_BIOMETRIC_UNLOCK_ENABLED`. |

## Behavior and environment

- **Session lifetime:** 1Password CLI manual session tokens (`OP_SESSION_<shorthand>`) expire after **30 minutes of inactivity**. Run `op.signin` again once expired.
- **Scope:** `OP_BIOMETRIC_UNLOCK_ENABLED=false` and `OP_SESSION_*` only affect the current shell and its child processes. Other tabs/panes keep using normal desktop app integration.
- **Failure safety:** If `op signin` fails or is aborted, `op.signin` does not leave `OP_BIOMETRIC_UNLOCK_ENABLED=false` exported in the shell and prints the `op account add` setup hint.
- **`--raw`:** Rejected by `op.signin` because `op.signin` evaluates shell export output; run `OP_BIOMETRIC_UNLOCK_ENABLED=false op signin --raw` directly if you want a raw token.
- **Disabling the module:** Use `toolboxctl disable op -r` (or add `op` under `disabled_modules` in `~/.config/silentcastle/toolbox/shell.yaml`).

## Troubleshooting

- **`No accounts configured for use with 1Password CLI`:** Run the one-time setup `OP_BIOMETRIC_UNLOCK_ENABLED=false op account add`. Standalone CLI accounts are stored separately from the 1Password desktop app's accounts.
- **`op.signin` not found:** Reload toolbox (`toolbox_reload` in Bash/Zsh, or re-import `shell/init.nu` in Nushell) and verify `op` is on `PATH` (`toolboxctl list`).
- **Session expired mid-workflow:** Re-run `op.signin`; if you are back at the MacBook and want Touch ID again in the same shell, run `op.signout`.
