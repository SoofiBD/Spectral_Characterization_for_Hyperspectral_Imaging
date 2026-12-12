#!/usr/bin/env bash
# Builds "Spectral Characterization.app" (default: ~/Applications) that starts this checkout through
# run.sh, so the app can be opened by double-click, from Launchpad or the Dock.
# shortcut: the app stores this folder's absolute path; run this script again after moving the project.
#   tools/make_mac_app.sh [target folder]
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DEST="${1:-$HOME/Applications}"
APP="$DEST/Spectral Characterization.app"

mkdir -p "$DEST"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS"

cat > "$APP/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>Spectral Characterization</string>
  <key>CFBundleDisplayName</key><string>Spectral Characterization</string>
  <key>CFBundleIdentifier</key><string>local.hsi.spectral-characterization</string>
  <key>CFBundleExecutable</key><string>launcher</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>LSMinimumSystemVersion</key><string>11.0</string>
  <key>NSHighResolutionCapable</key><true/>
</dict></plist>
EOF

# Finder starts apps without the login shell's PATH: add the usual Python locations for run.sh.
cat > "$APP/Contents/MacOS/launcher" <<EOF
#!/bin/bash
export PATH="/opt/homebrew/bin:/usr/local/bin:/Library/Frameworks/Python.framework/Versions/Current/bin:\$PATH"
ROOT="$ROOT"
if [ ! -x "\$ROOT/run.sh" ]; then
    osascript -e 'display alert "Spectral Characterization" message "Project folder not found: $ROOT. Run tools/make_mac_app.sh again from the project."'
    exit 1
fi
mkdir -p "\$ROOT/logs"
LOG="\$ROOT/logs/app_launch.log"
# No terminal: keep the launcher's output (dependency install, Python errors) in a log.
"\$ROOT/run.sh" "\$@" >"\$LOG" 2>&1 || osascript -e "display alert \"Spectral Characterization stopped with an error\" message \"See \$LOG\""
EOF
chmod +x "$APP/Contents/MacOS/launcher"

echo "Created: $APP"
