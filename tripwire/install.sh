#!/bin/bash
# Install hermes-tripwire (root-owned; the user that runs Hermes cannot change, stop or silence it).
#   sudo ./install.sh [--user NAME] [--hermes-home DIR]    install or reinstall
#   sudo ./install.sh --uninstall                          remove everything
# Before a first install: in Telegram, open @BotFather, send /newbot, copy the token, then open the new bot and
# press Start (a bot can only message you after that). See README.md.
# Trust note: run this from a copy that the Hermes user cannot edit, or right after checking it, because these
# files are only protected once they have been copied into root-owned locations.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run it with sudo."; exit 1; }
SRC=$(cd "$(dirname "$0")" && pwd)
CONF=/etc/hermes-tripwire/alert.env
UNITS="hermes-tripwire.service hermes-tripwire.timer hermes-tripwire-failed.service"
USER_NAME=${SUDO_USER:-}; HH=""; UNINSTALL=0
while [ $# -gt 0 ]; do
  case "$1" in
    --user) USER_NAME=${2:?}; shift 2 ;;
    --hermes-home) HH=${2:?}; shift 2 ;;
    --uninstall) UNINSTALL=1; shift ;;
    *) echo "Unknown option: $1"; exit 1 ;;
  esac
done

if [ "$UNINSTALL" = 1 ]; then
  systemctl disable --now hermes-tripwire.timer 2>/dev/null || true
  systemctl stop hermes-tripwire.service hermes-tripwire-failed.service 2>/dev/null || true
  for u in $UNITS; do rm -f "/etc/systemd/system/$u"; done
  rm -f /usr/local/sbin/hermes-tripwire
  rm -rf /etc/hermes-tripwire /var/lib/hermes-tripwire
  systemctl daemon-reload
  echo "Tripwire removed."
  exit 0
fi

[ -n "$USER_NAME" ] && [ "$USER_NAME" != root ] || { echo "Say which user runs Hermes: --user NAME"; exit 1; }
HOME_DIR=$(getent passwd "$USER_NAME" | cut -d: -f6)
[ -n "$HOME_DIR" ] && [ -d "$HOME_DIR" ] || { echo "No home folder found for user $USER_NAME."; exit 1; }
HH=${HH:-$HOME_DIR/.hermes}
[ -d "$HH" ] || { echo "No Hermes home at $HH (use --hermes-home DIR)."; exit 1; }
for v in "$USER_NAME" "$HOME_DIR" "$HH"; do
  [[ "$v" =~ ^[A-Za-z0-9._/-]+$ ]] || { echo "Unsupported characters in '$v' (letters, digits, . _ / - only)."; exit 1; }
done
[ -x /usr/bin/python3 ] || { echo "/usr/bin/python3 is required."; exit 1; }

REINSTALL=0; [ -f /var/lib/hermes-tripwire/state.json ] && REINSTALL=1
systemctl stop hermes-tripwire.timer 2>/dev/null || true
# Copy first, so what runs as root is a root-owned copy that the Hermes user cannot edit afterwards.
install -o root -g root -m 0755 "$SRC/hermes-tripwire.py" /usr/local/sbin/hermes-tripwire
TMP=$(mktemp)
sed -e "s#@HOME@#$HOME_DIR#g" -e "s#@HERMES_HOME@#$HH#g" -e "s#@USER@#$USER_NAME#g" "$SRC/hermes-tripwire.service.in" > "$TMP"
install -o root -g root -m 0644 "$TMP" /etc/systemd/system/hermes-tripwire.service
rm -f "$TMP"
install -o root -g root -m 0644 "$SRC/hermes-tripwire.timer" "$SRC/hermes-tripwire-failed.service" /etc/systemd/system/
install -d -o root -g root -m 0700 /etc/hermes-tripwire

umask 077
if [ "$REINSTALL" = 1 ] && [ -s "$CONF" ]; then
  echo "Keeping the existing alert bot settings."
else
  echo "Paste the token of the NEW tripwire bot and press Enter (it is not shown)."
  echo "Or press Enter alone to reuse Hermes' own Telegram bot (weaker: Hermes could delete the alerts)."
  read -rs TOKEN; echo
  if [ -z "$TOKEN" ]; then
    TOKEN=$(grep -E '^TELEGRAM_BOT_TOKEN=' "$HH/.env" 2>/dev/null | tail -n 1 | cut -d= -f2- | tr -d "\"'" || true)
    echo "Reusing Hermes' bot."
  fi
  SUGGEST=$(grep -E '^TELEGRAM_ALLOWED_USERS=' "$HH/.env" 2>/dev/null | tail -n 1 | cut -d= -f2- | tr -d "\"' " | cut -d, -f1 || true)
  echo "Your numeric Telegram user id (where alerts go)."
  [ -n "$SUGGEST" ] && echo "Press Enter to use the first id in Hermes' TELEGRAM_ALLOWED_USERS."
  read -r TO; TO=${TO:-$SUGGEST}
  [[ "$TO" =~ ^-?[0-9]+$ ]] || { echo "That is not a numeric Telegram id; nothing started."; exit 1; }
  [ -n "$TOKEN" ] || { echo "No bot token; nothing started."; exit 1; }
  printf 'BOT_TOKEN=%s\nALERT_TO=%s\n' "$TOKEN" "$TO" > "$CONF"   # printf is a builtin: the token never shows in a process list
  unset TOKEN
  chmod 600 "$CONF"
fi

systemctl daemon-reload
systemctl enable hermes-tripwire.timer >/dev/null 2>&1
if [ "$REINSTALL" = 1 ]; then
  /usr/bin/python3 -I /usr/local/sbin/hermes-tripwire --test-message && echo "OK: check Telegram for the test message." \
    || echo "The test message could not be sent (see: journalctl -u hermes-tripwire -n 5)."
fi
echo "Running the first check (takes the baseline on a first install; can take up to a minute)..."
if systemctl start hermes-tripwire.service; then
  [ "$REINSTALL" = 1 ] || echo "OK: check Telegram for '... tripwire is on'. If nothing arrives within a minute, stop and check the log."
else
  echo "The first run failed. Did you press Start in the new bot? Then run: sudo systemctl start hermes-tripwire.service"
  journalctl -u hermes-tripwire -n 3 --no-pager -o cat || true
fi
systemctl start hermes-tripwire.timer
echo "Installed script sha256: $(sha256sum /usr/local/sbin/hermes-tripwire | cut -c1-64)"
systemctl list-timers hermes-tripwire.timer --no-pager | sed -n 2p
