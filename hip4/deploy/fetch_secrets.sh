#!/usr/bin/env bash
# Fetch the HIP-4 daemon's optional secrets from AWS SSM Parameter Store into /run/hip4/secrets.env.
#
# Run by systemd as root before every start of hip4-daemon (ExecStartPre=+.../fetch_secrets.sh); the unit then reads
# the file with EnvironmentFile=-/run/hip4/secrets.env, listed after /etc/hip4.env so its values win.
#
#   /hip4/github_token   -> GITHUB_TOKEN    (push ledger + reports to hip4-data)
#   /hip4/gemini_api_key -> GEMINI_API_KEY  (headline tripwire)
#
# Both parameters are optional SecureStrings in eu-north-1, read with the instance's IAM role (ssm:GetParameter on
# parameter/hip4/* plus kms:Decrypt). A parameter that does not exist is left out. A failed AWS call (no CLI, no
# role, network, throttling) keeps that key's value from the previous secrets.env if there is one, otherwise leaves
# it out. Either way this script logs a warning and exits 0: it never blocks the daemon from starting.
# Values are never printed, logged or passed on a command line.
set -uo pipefail
umask 077

REGION="${HIP4_SSM_REGION:-eu-north-1}"
OUT_DIR="${HIP4_SECRETS_DIR:-/run/hip4}"
OUT="$OUT_DIR/secrets.env"
RUN_USER="${RUN_USER:-ubuntu}"
# systemd's default PATH has no /snap/bin, where `snap install aws-cli` puts the CLI
PATH="$PATH:/snap/bin:/usr/local/bin"
export PATH HOME="${HOME:-/root}" AWS_PAGER=""
PARAMS=("/hip4/github_token:GITHUB_TOKEN" "/hip4/gemini_api_key:GEMINI_API_KEY")

log() { echo "fetch_secrets: $*"; }

# value of KEY in the previous secrets.env (used only when the AWS call itself failed)
previous() {
  [[ -f "$OUT" ]] || return 1
  local line
  line="$(grep -m1 "^$1=" "$OUT" 2>/dev/null)" || return 1
  printf '%s' "${line#*=}"
}

mkdir -p "$OUT_DIR" || { log "WARNING: cannot create $OUT_DIR; starting without SSM secrets"; exit 0; }
tmp="$(mktemp "$OUT_DIR/.secrets.XXXXXX")" || { log "WARNING: cannot write in $OUT_DIR; starting without SSM secrets"; exit 0; }
errf="$(mktemp)" || errf="$tmp.err"
trap 'rm -f "$tmp" "$errf"' EXIT

# AWS_BIN overrides the lookup (tests; set but empty = behave as if no CLI is installed)
AWS="${AWS_BIN-$(command -v aws || true)}"
[[ -n "$AWS" ]] || log "WARNING: aws CLI not found (run hip4/deploy/install.sh); keeping previous values if any"

found=0
for pair in "${PARAMS[@]}"; do
  name="${pair%%:*}" key="${pair##*:}"
  value="" status=fail
  if [[ -n "$AWS" ]]; then
    if value="$(timeout 30 "$AWS" ssm get-parameter --with-decryption --region "$REGION" --name "$name" \
                  --query Parameter.Value --output text --cli-connect-timeout 5 --cli-read-timeout 10 2>"$errf")"; then
      status=ok
    elif grep -q "ParameterNotFound" "$errf" 2>/dev/null; then
      status=missing
    fi
  fi
  # trim surrounding whitespace / newlines
  value="${value#"${value%%[![:space:]]*}"}"; value="${value%"${value##*[![:space:]]}"}"
  case "$status" in
    ok)
      if [[ -z "$value" || "$value" = "None" ]]; then
        log "WARNING: $name is empty; $key left out"; continue
      fi
      # tokens and API keys are plain ASCII; anything systemd would parse (quotes, backslashes, spaces) is refused
      if [[ ! "$value" =~ ^[A-Za-z0-9_.:/+=@-]+$ ]]; then
        log "WARNING: $name has characters not allowed in an EnvironmentFile value; $key left out"; continue
      fi
      log "$key: set from $name"
      ;;
    missing)
      log "$name not in Parameter Store; $key left out"; continue
      ;;
    *)
      # Keep only the AWS error code, never the whole message
      code="$(grep -o 'An error occurred ([A-Za-z]*)' "$errf" 2>/dev/null | head -1)"
      if value="$(previous "$key")" && [[ -n "$value" ]]; then
        log "WARNING: reading $name failed${code:+ ($code)}; keeping $key from the previous secrets.env"
      else
        log "WARNING: reading $name failed${code:+ ($code)}; $key left out"; continue
      fi
      ;;
  esac
  printf '%s=%s\n' "$key" "$value" >> "$tmp"
  found=$((found + 1))
done

chmod 600 "$tmp"
chown "$RUN_USER:$RUN_USER" "$tmp" 2>/dev/null || log "WARNING: could not chown $OUT to $RUN_USER"
if mv -f "$tmp" "$OUT"; then
  log "wrote $OUT ($found of ${#PARAMS[@]} secrets)"
else
  log "WARNING: could not write $OUT; starting without SSM secrets"
fi
exit 0
