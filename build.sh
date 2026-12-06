#!/bin/sh
# Builds "USB Topology.app" into ./build. Pass --install to also copy it to ~/Applications.
set -e
cd "$(dirname "$0")"
APP="build/USB Topology.app"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
swiftc -swift-version 5 -O main.swift -o "$APP/Contents/MacOS/USBTopology" -framework Cocoa -framework WebKit
cp Info.plist "$APP/Contents/Info.plist"
cp index.html "$APP/Contents/Resources/index.html"
cp AppIcon.icns "$APP/Contents/Resources/AppIcon.icns"
codesign --force --sign - "$APP" >/dev/null 2>&1 || true
echo "Built $APP"
if [ "$1" = "--install" ]; then
  DEST="$HOME/Applications/USB Topology.app"
  rm -rf "$DEST"
  mkdir -p "$HOME/Applications"
  ditto "$APP" "$DEST"
  echo "Installed $DEST"
fi
