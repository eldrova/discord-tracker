#!/bin/bash
# Builds build/release/DiscordTracker-macos-arm64.zip (Apple Silicon).
# Needs: a Python 3.9 venv in .venv whose Tk is 8.6 (not Apple's /usr/bin/python3), and the DPI binaries in dpi/
# (dt-ciadpi, dt-sing-box: take them from a release zip, see README "Building from source").
set -euo pipefail
cd "$(dirname "$0")/.."
PY=.venv/bin/python

[ -x "$PY" ] || { echo "Missing .venv (python3.9 -m venv .venv)"; exit 1; }
for f in dpi/dt-ciadpi dpi/dt-sing-box dpi/sing-box.json dpi/strategies.txt; do
    [ -f "$f" ] || { echo "Missing $f"; exit 1; }
done

mkdir -p build
"$PY" -m pip install -q -r requirements-build.txt
"$PY" -c "import sys; sys.path.insert(0, 'src'); import tray_icons; tray_icons.app_icon_image(1024).save('build/DiscordTracker.icns', sizes=[(16, 16), (32, 32), (64, 64), (128, 128), (256, 256), (512, 512), (1024, 1024)])"

"$PY" -m PyInstaller --noconfirm --clean --onedir --windowed \
    --name "Discord Tracker" --icon "$PWD/build/DiscordTracker.icns" \
    --osx-bundle-identifier io.github.eldrova.discordtracker \
    --distpath build/dist --workpath build/work --specpath build \
    --paths src --hidden-import pystray._darwin --hidden-import keyring.backends.macOS \
    --copy-metadata keyring --collect-data tzdata \
    src/tray.py

APP="build/dist/Discord Tracker.app"
PLIST="$APP/Contents/Info.plist"
# Menu bar app: no Dock icon. Editing Info.plist breaks the ad-hoc signature and Apple Silicon refuses to run a
# badly signed app, so sign again afterwards.
/usr/libexec/PlistBuddy -c "Add :LSUIElement bool true" "$PLIST" 2>/dev/null \
    || /usr/libexec/PlistBuddy -c "Set :LSUIElement true" "$PLIST"
# The name Finder, Activity Monitor and the Keychain prompt show
/usr/libexec/PlistBuddy -c "Set :CFBundleDisplayName 'Discord Tracker'" "$PLIST" 2>/dev/null \
    || /usr/libexec/PlistBuddy -c "Add :CFBundleDisplayName string 'Discord Tracker'" "$PLIST"
/usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString 1.0.0" "$PLIST" 2>/dev/null \
    || /usr/libexec/PlistBuddy -c "Add :CFBundleShortVersionString string 1.0.0" "$PLIST"
codesign --force --deep -s - "$APP"
codesign --verify --deep "$APP"

OUT="build/release/Discord Tracker"
rm -rf build/release
mkdir -p "$OUT/dpi"
cp -R "$APP" "$OUT/"
cp dpi/dt-ciadpi dpi/dt-sing-box dpi/sing-box.json dpi/strategies.txt "$OUT/dpi/"
chmod +x "$OUT/dpi/dt-ciadpi" "$OUT/dpi/dt-sing-box"
cp LICENSE THIRD_PARTY_NOTICES.md "$OUT/"
# ditto keeps the bundle's symlinks, permissions and signature intact (a plain zip tool may not);
# extended attributes are dropped so the zip has no __MACOSX/._* entries
xattr -cr "$OUT"
codesign --verify --deep "$OUT/Discord Tracker.app"
(cd build/release && ditto -c -k --norsrc --keepParent "Discord Tracker" DiscordTracker-macos-arm64.zip)

echo
echo "Ready: build/release/DiscordTracker-macos-arm64.zip"
