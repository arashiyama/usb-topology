#!/bin/sh
# Builds a universal "USB Topology.app" into ./build. Pass --install to also copy it to ~/Applications.
set -e
cd "$(dirname "$0")"
APP="build/USB Topology.app"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
# Universal binary: Apple Silicon and Intel.
for ARCH in arm64 x86_64; do
  swiftc -swift-version 5 -O -target "$ARCH-apple-macos13.0" main.swift -o "build/USBTopology-$ARCH" -framework Cocoa -framework WebKit
done
lipo -create build/USBTopology-arm64 build/USBTopology-x86_64 -output "$APP/Contents/MacOS/USBTopology"
rm build/USBTopology-arm64 build/USBTopology-x86_64
cp Info.plist "$APP/Contents/Info.plist"
cp index.html "$APP/Contents/Resources/index.html"
cp AppIcon.icns "$APP/Contents/Resources/AppIcon.icns"
# Set SIGN_ID to a "Developer ID Application: ..." identity to sign for distribution; otherwise sign ad hoc.
if [ -n "$SIGN_ID" ]; then
  codesign --force --options runtime --timestamp --sign "$SIGN_ID" "$APP"
else
  codesign --force --sign - "$APP" >/dev/null 2>&1 || true
fi
echo "Built $APP"
if [ "$1" = "--install" ]; then
  DEST="$HOME/Applications/USB Topology.app"
  rm -rf "$DEST"
  mkdir -p "$HOME/Applications"
  ditto "$APP" "$DEST"
  echo "Installed $DEST"
fi
