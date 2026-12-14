#!/usr/bin/bash
# Print the CHANGELOG.md section for one version (used by the release workflow).
set -eu
ver=${1:?usage: release-notes.sh X.Y.Z}
awk -v v="$ver" '
  $0 ~ "^## \\[" v "\\]" { on = 1; next }
  on && /^## \[/ { exit }
  on { print }
' "$(dirname "$0")/../CHANGELOG.md" | sed -e :a -e '/^\n*$/{$d;N;ba' -e '}'
