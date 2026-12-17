# 1Password CLI shell helpers for Nushell (standalone terminal sign-in)

# Sign in to 1Password CLI directly in the terminal, bypassing desktop app prompts
export def --env --wrapped "op.signin" [...args: string] {
    if ("-h" in $args) or ("--help" in $args) {
        print "Usage: op.signin [op signin flags...]"
        print ""
        print "Sign in to 1Password CLI directly in the terminal, bypassing the 1Password"
        print "desktop app / Touch ID prompt for the current shell session."
        print ""
        print "One-time setup (keeps desktop app integration working in normal local shells):"
        print "  OP_BIOMETRIC_UNLOCK_ENABLED=false op account add"
        print ""
        print "Run `op.signout` to clear the CLI session and restore desktop app auth."
        return
    }

    if (which op | is-empty) {
        print -e "op.signin: op command not found"
        return 1
    }

    if ("--raw" in $args) {
        print -e "op.signin: --raw is not supported (use `OP_BIOMETRIC_UNLOCK_ENABLED=false op signin --raw` directly)"
        return 1
    }

    let result = (
        try {
            let out = (with-env { OP_BIOMETRIC_UNLOCK_ENABLED: "false" } { ^op signin ...$args })
            { ok: true, out: $out }
        } catch {
            { ok: false, out: "" }
        }
    )

    if not $result.ok {
        print -e "Hint: if no standalone CLI account is configured yet, run once:"
        print -e "  OP_BIOMETRIC_UNLOCK_ENABLED=false op account add"
        return 1
    }

    let session_vars = (
        $result.out
        | lines
        | where { |line| $line | str starts-with "export OP_SESSION_" }
        | parse "export {key}={val}"
        | update val { str trim -c '"' }
        | transpose -r -d
    )

    if not ($session_vars | is-empty) {
        load-env $session_vars
    }
    $env.OP_BIOMETRIC_UNLOCK_ENABLED = "false"
    print "1Password CLI session active for this shell (run op.signout to restore desktop auth)."
}

# Sign out of standalone 1Password CLI session and restore desktop app auth
export def --env --wrapped "op.signout" [...args: string] {
    if ("-h" in $args) or ("--help" in $args) {
        print "Usage: op.signout [op signout flags...]"
        print ""
        print "Sign out of the standalone 1Password CLI session, clear OP_SESSION_* variables,"
        print "and unset OP_BIOMETRIC_UNLOCK_ENABLED to restore desktop app auth in this shell."
        return
    }

    let session_vars = (
        $env
        | columns
        | where { |k| $k | str starts-with "OP_SESSION_" }
    )

    if ((not ($session_vars | is-empty)) or (not ($args | is-empty))) and (not (which op | is-empty)) {
        try {
            with-env { OP_BIOMETRIC_UNLOCK_ENABLED: "false" } { ^op signout ...$args }
        } catch {
            # Continue clearing shell environment even if session already expired
        }
    }

    hide-env -i OP_BIOMETRIC_UNLOCK_ENABLED ...$session_vars
    print "1Password CLI session cleared; desktop app auth restored for this shell."
}
