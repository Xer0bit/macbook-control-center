#!/usr/bin/bash
# One-time setup: installs the privileged helper and its polkit policy. Run with sudo.
set -eu
[ "$(id -u)" -eq 0 ] || { echo "run with sudo"; exit 1; }
D=$(dirname "$(readlink -f "$0")")
install -D -o root -g root -m 755 "$D/macbook-cc-helper" /usr/local/libexec/macbook-cc-helper
install -D -o root -g root -m 644 "$D/org.macbookcc.helper.policy" /usr/share/polkit-1/actions/org.macbookcc.helper.policy
install -D -o root -g root -m 644 "$D/macbook-cc-restore.service" /etc/systemd/system/macbook-cc-restore.service
systemctl daemon-reload
systemctl enable macbook-cc-restore.service >/dev/null 2>&1 || true
command -v restorecon >/dev/null && restorecon -F /usr/local/libexec/macbook-cc-helper /usr/share/polkit-1/actions/org.macbookcc.helper.policy || true
echo "Installed. Fan, battery-limit and Turbo Boost controls are now available in MacBook Control Center."
