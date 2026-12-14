#!/usr/bin/bash
# Install MacBook Control Center for the current user (no sudo needed for the app itself).
#   ./install.sh                 install or update the app
#   ./install.sh --with-helper   also install the root helper (asks for sudo)
set -eu
SRC=$(dirname "$(readlink -f "$0")")
DATA=${XDG_DATA_HOME:-$HOME/.local/share}
DEST=$DATA/macbook-control-center
BIN=$HOME/.local/bin

for f in app.py features.py updater.py VERSION helper packaging; do
  [ -e "$SRC/$f" ] || { echo "missing $f; run this from the project folder"; exit 1; }
done
command -v python3 >/dev/null || { echo "python3 is required"; exit 1; }
python3 -c 'import gi; gi.require_version("Gtk","4.0"); gi.require_version("Adw","1")' 2>/dev/null \
  || { echo "GTK 4 and libadwaita for Python are required: sudo dnf install python3-gobject gtk4 libadwaita"; exit 1; }

rm -rf "$DEST.new"
mkdir -p "$DEST.new" "$BIN" "$DATA/applications" "$DATA/icons/hicolor/scalable/apps"
cp -a "$SRC/app.py" "$SRC/features.py" "$SRC/updater.py" "$SRC/VERSION" "$SRC/helper" "$SRC/packaging" "$DEST.new/"
[ -f "$SRC/LICENSE" ] && cp -a "$SRC/LICENSE" "$DEST.new/"
rm -rf "$DEST.old"; [ -d "$DEST" ] && mv "$DEST" "$DEST.old"
mv "$DEST.new" "$DEST"

printf '#!/bin/sh\nexec python3 -I "%s/app.py" "$@"\n' "$DEST" > "$BIN/macbook-control-center"
chmod +x "$BIN/macbook-control-center"
cp "$DEST/packaging/org.macbookcc.ControlCenter.svg" "$DATA/icons/hicolor/scalable/apps/"
sed "s|^Exec=.*|Exec=$BIN/macbook-control-center|" "$DEST/packaging/org.macbookcc.ControlCenter.desktop" \
  > "$DATA/applications/org.macbookcc.ControlCenter.desktop"
update-desktop-database "$DATA/applications" 2>/dev/null || true
gtk-update-icon-cache -f -t "$DATA/icons/hicolor" 2>/dev/null || true

echo "Installed MacBook Control Center $(cat "$DEST/VERSION") to $DEST"
if [ "${1:-}" = "--with-helper" ]; then
  sudo bash "$DEST/helper/install.sh"
else
  echo "Fan, battery-limit and Turbo Boost controls need the root helper: ./install.sh --with-helper"
fi
