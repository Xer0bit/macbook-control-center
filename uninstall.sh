#!/usr/bin/bash
# Remove MacBook Control Center. Your settings in ~/.config/macbook-control-center are kept.
#   ./uninstall.sh                 remove the app
#   ./uninstall.sh --with-helper   also remove the root helper (asks for sudo)
set -eu
DATA=${XDG_DATA_HOME:-$HOME/.local/share}
rm -rf "$DATA/macbook-control-center" "$DATA/macbook-control-center.old"
rm -f "$HOME/.local/bin/macbook-control-center" \
      "$DATA/applications/org.macbookcc.ControlCenter.desktop" \
      "$DATA/icons/hicolor/scalable/apps/org.macbookcc.ControlCenter.svg"
update-desktop-database "$DATA/applications" 2>/dev/null || true
echo "Removed the app."
if [ "${1:-}" = "--with-helper" ]; then
  sudo bash -c 'systemctl disable --now macbook-cc-restore.service 2>/dev/null || true
    rm -f /usr/local/libexec/macbook-cc-helper /etc/systemd/system/macbook-cc-restore.service \
          /usr/share/polkit-1/actions/org.macbookcc.helper.policy
    systemctl daemon-reload
    echo "Removed the root helper. /etc/t2fand.conf was left as it is; the original is /etc/t2fand.conf.bak."'
fi
