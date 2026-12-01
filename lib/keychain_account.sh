# Keychain account resolution for bash wrappers (the shell twin of lib/keychain_account.py).
#
# Source it, then: account="$(mineru_keychain_account <consumer> [PRIMARY_ENV_VAR])"
#
# Order: $PRIMARY_ENV_VAR (e.g. SLACK_KEYCHAIN_ACCOUNT), then
# $MINERU_KEYCHAIN_ACCOUNT, then "mineru". The last step warns on stderr when
# MINERU_HOME names a root other than ~/.mineru, because "mineru" is the
# default install's account, not this one's.

mineru_keychain_account() {
  local consumer="$1"
  local primary_var="${2:-}"
  local value=""
  if [ -n "$primary_var" ]; then
    value="${!primary_var:-}"
  fi
  if [ -z "$value" ]; then
    value="${MINERU_KEYCHAIN_ACCOUNT:-}"
  fi
  if [ -z "$value" ]; then
    value="mineru"
    if [ -n "${MINERU_HOME:-}" ] && [ "${MINERU_HOME%/}" != "$HOME/.mineru" ]; then
      echo "warning: $consumer: MINERU_KEYCHAIN_ACCOUNT is unset while MINERU_HOME=$MINERU_HOME is not the default install; falling back to Keychain account 'mineru' (the default install's)." >&2
    fi
  fi
  printf '%s' "$value"
}
