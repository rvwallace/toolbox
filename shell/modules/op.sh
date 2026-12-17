#!/usr/bin/env bash
# shellcheck shell=bash
# 1Password CLI shell helpers for standalone terminal sign-in (bypassing desktop app prompts).

toolbox_require_commands op op || return 0

op.signin() {
    local _arg
    for _arg in "$@"; do
        case "$_arg" in
            -h|--help)
                cat <<'EOF'
Usage: op.signin [op signin flags...]

Sign in to 1Password CLI directly in the terminal, bypassing the 1Password
desktop app / Touch ID prompt for the current shell session.

Exports OP_BIOMETRIC_UNLOCK_ENABLED=false and OP_SESSION_<account> into the
current shell (valid for 30 minutes of inactivity) so subsequent commands
(saml2aws-op, netbird-up, op-clip, op) reuse the session without desktop popups.

One-time setup (keeps desktop app integration working in normal local shells):
  OP_BIOMETRIC_UNLOCK_ENABLED=false op account add

Run `op.signout` to clear the CLI session and restore desktop app auth.
EOF
                return 0
                ;;
            --raw)
                echo "op.signin: --raw is not supported (use 'OP_BIOMETRIC_UNLOCK_ENABLED=false op signin --raw' directly)" >&2
                return 1
                ;;
        esac
    done

    local _out _status
    _out="$(OP_BIOMETRIC_UNLOCK_ENABLED=false command op signin "$@")"
    _status=$?
    if (( _status != 0 )); then
        echo "Hint: if no standalone CLI account is configured yet, run once:" >&2
        echo "  OP_BIOMETRIC_UNLOCK_ENABLED=false op account add" >&2
        return "$_status"
    fi

    if [[ -n "$_out" ]]; then
        eval "$_out" || return $?
    fi
    export OP_BIOMETRIC_UNLOCK_ENABLED=false
    echo "1Password CLI session active for this shell (run op.signout to restore desktop auth)."
}

op.signout() {
    local _arg
    for _arg in "$@"; do
        case "$_arg" in
            -h|--help)
                cat <<'EOF'
Usage: op.signout [op signout flags...]

Sign out of the standalone 1Password CLI session, clear OP_SESSION_* variables,
and unset OP_BIOMETRIC_UNLOCK_ENABLED to restore desktop app auth in this shell.
EOF
                return 0
                ;;
        esac
    done

    local _var
    local -a _session_vars=()
    while IFS='=' read -r _var _; do
        case "$_var" in
            OP_SESSION_*)
                if [[ "$_var" =~ ^OP_SESSION_[A-Za-z0-9_]+$ ]]; then
                    _session_vars+=("$_var")
                fi
                ;;
        esac
    done < <(env)

    if (( ${#_session_vars[@]} > 0 || $# > 0 )); then
        OP_BIOMETRIC_UNLOCK_ENABLED=false command op signout "$@" || true
    fi

    for _var in "${_session_vars[@]}"; do
        unset "$_var"
    done
    unset OP_BIOMETRIC_UNLOCK_ENABLED
    echo "1Password CLI session cleared; desktop app auth restored for this shell."
}
