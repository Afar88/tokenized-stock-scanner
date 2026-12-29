#!/usr/bin/env bash
# Install / update the HIP-4 paper daemon on an Ubuntu server (tested for Ubuntu 24.04, python3 only).
#
#   sudo -u ubuntu git -C /opt/hip4 pull && sudo bash /opt/hip4/hip4/deploy/install.sh [--force-restore]
#   sudo bash hip4/deploy/install.sh --refresh-secrets    only restart, so new/rotated SSM secrets are fetched
#
# 1. creates the venv /opt/hip4/.venv if needed (stdlib only; installs hip4/requirements-daemon.txt if present)
# 2. creates /etc/hip4.env (mode 600) from a template if it does not exist; never overwrites it
# 3. restores the latest ledger + reports from the public hip4-data branch into /var/lib/hip4, so state carries
#    over from the GitHub Actions runs. Skipped when /var/lib/hip4 already has a ledger (use --force-restore)
# 4. installs the AWS CLI if missing (snap aws-cli, else apt awscli) for fetch_secrets.sh
# 5. installs hip4/deploy/hip4-daemon.service and enables + (re)starts it
# Paper only. No keys are needed; GITHUB_TOKEN only enables saving back to hip4-data, GEMINI_API_KEY the headline
# tripwire. Both normally come from AWS SSM (/hip4/github_token, /hip4/gemini_api_key); see hip4/README.md.
set -euo pipefail
[[ "$(id -u)" = 0 ]] || exec sudo bash "$0" "$@"

REPO_DIR="${REPO_DIR:-/opt/hip4}"
RUN_USER="${RUN_USER:-ubuntu}"
ENV_FILE=/etc/hip4.env
UNIT=/etc/systemd/system/hip4-daemon.service
FORCE_RESTORE=0
case "${1:-}" in
  "") ;;
  --force-restore) FORCE_RESTORE=1 ;;
  --refresh-secrets)
    cd "$REPO_DIR" && install -D -o root -g root -m 755 hip4/deploy/fetch_secrets.sh /usr/local/lib/hip4/fetch_secrets.sh
    # ExecStartPre re-reads SSM on every start; values are never printed
    systemctl restart hip4-daemon
    sleep 3
    journalctl -u hip4-daemon -n 30 --no-pager -o cat | grep -E "fetch_secrets:|hip4 daemon starting" || true
    exit 0 ;;
  *) echo "usage: install.sh [--force-restore | --refresh-secrets]"; exit 2 ;;
esac

cd "$REPO_DIR"
[[ -f hip4/daemon.py ]] || { echo "no hip4/daemon.py in $REPO_DIR (git pull first)"; exit 1; }

echo "== packages"
need=()
command -v git >/dev/null || need+=(git)
python3 -c "import venv, ensurepip" 2>/dev/null || need+=(python3-venv)
if [[ ${#need[@]} -gt 0 ]]; then
  apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${need[@]}"
fi

echo "== aws cli (fetch_secrets.sh reads /hip4/* from SSM Parameter Store)"
if command -v aws >/dev/null || [[ -x /snap/bin/aws ]]; then
  echo "aws cli present"
elif command -v snap >/dev/null && snap install aws-cli --classic; then
  echo "installed aws-cli (snap)"
elif apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq awscli; then
  echo "installed awscli (apt)"
else
  echo "WARNING: could not install the AWS CLI; the daemon starts without SSM secrets (push/headline off)"
  echo "         install it by hand: https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html"
fi
# root runs it before every start, so install a root-owned copy outside the ubuntu-owned repo
install -D -o root -g root -m 755 hip4/deploy/fetch_secrets.sh /usr/local/lib/hip4/fetch_secrets.sh

echo "== ownership: $REPO_DIR -> $RUN_USER (the daemon runs git here to save hip4-data)"
chown -R "$RUN_USER:$RUN_USER" "$REPO_DIR"

echo "== venv"
if [[ ! -x "$REPO_DIR/.venv/bin/python" ]]; then
  sudo -u "$RUN_USER" python3 -m venv "$REPO_DIR/.venv"
fi
if [[ -s hip4/requirements-daemon.txt ]]; then
  sudo -u "$RUN_USER" "$REPO_DIR/.venv/bin/pip" install -q -r hip4/requirements-daemon.txt
fi

echo "== $ENV_FILE"
if [[ ! -f "$ENV_FILE" ]]; then
  cat > "$ENV_FILE" <<'EOF'
# HIP-4 paper daemon settings (read by systemd; keep mode 600)
HIP4_DATA_DIR=/var/lib/hip4
# Optional JSON config overriding mm_core.DEFAULT_CONFIG / daemon.DAEMON_DEFAULTS keys:
#HIP4_CONFIG=/etc/hip4.json
# Secrets normally come from AWS SSM Parameter Store (/hip4/github_token, /hip4/gemini_api_key) via
# /run/hip4/secrets.env, which overrides the lines below. Leave these empty unless you cannot use SSM.
# Optional: fine-grained GitHub token with Contents read/write on Afar88/tokenized-stock-scanner only.
# Empty = the ledger and reports stay on this server (push skipped, logged every 10 min).
GITHUB_TOKEN=
# Optional: headline tripwire (Gemini). Empty = tripwire off.
GEMINI_API_KEY=
EOF
  chmod 600 "$ENV_FILE"
  echo "created $ENV_FILE (secrets go in SSM: /hip4/github_token, /hip4/gemini_api_key; see hip4/README.md)"
else
  chmod 600 "$ENV_FILE"; echo "kept existing $ENV_FILE"
fi
DATA_DIR="$(sed -n 's/^HIP4_DATA_DIR=//p' "$ENV_FILE" | tail -1)"; DATA_DIR="${DATA_DIR:-/var/lib/hip4}"

echo "== data dir $DATA_DIR"
mkdir -p "$DATA_DIR/reports" "$DATA_DIR/.state"
chown -R "$RUN_USER:$RUN_USER" "$DATA_DIR"; chmod 750 "$DATA_DIR"
if [[ -f "$DATA_DIR/hip4_paper.sqlite" ]] && [[ "$FORCE_RESTORE" != 1 ]]; then
  echo "ledger already present; not restoring (use --force-restore to replace it with hip4-data)"
else
  systemctl stop hip4-daemon 2>/dev/null || true
  tmp="$(sudo -u "$RUN_USER" mktemp -d)"
  sudo -u "$RUN_USER" env RUNNER_TEMP="$DATA_DIR/.state" bash hip4/data_branch.sh restore "$tmp/data"
  if [[ -n "$(ls -A "$tmp/data" 2>/dev/null)" ]]; then
    sudo -u "$RUN_USER" cp -a "$tmp/data/." "$DATA_DIR/"
    echo "restored hip4-data into $DATA_DIR"
  fi
  rm -rf "$tmp"
fi

echo "== systemd"
install -m 644 hip4/deploy/hip4-daemon.service "$UNIT"
systemctl daemon-reload
systemctl enable hip4-daemon >/dev/null
systemctl restart hip4-daemon
sleep 3
systemctl --no-pager --lines=0 status hip4-daemon || true
journalctl -u hip4-daemon -n 30 --no-pager -o cat | grep -E "fetch_secrets:|hip4 daemon starting" || true
echo
echo "Done. Follow it with: journalctl -u hip4-daemon -f"
echo "Before trusting the daemon's ledger, set the repo variable HIP4_BATCH_DISABLED=true so the"
echo "GitHub Actions batch run stops writing hip4-data (see hip4/README.md, 'Run on a server')."
