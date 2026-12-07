#!/bin/sh
# Packages "USB Topology.app" as a zip for a GitHub Release.
#
#   ./release.sh
#
# With no settings it produces an ad hoc signed zip, which other Macs will block until the
# user approves it in System Settings > Privacy & Security.
#
# For a build that opens without warnings, set both of these first:
#   SIGN_ID         a "Developer ID Application: Name (TEAMID)" identity from your keychain
#   NOTARY_PROFILE  a profile saved with: xcrun notarytool store-credentials <name>
set -e
cd "$(dirname "$0")"
APP="build/USB Topology.app"
VERSION=$(/usr/libexec/PlistBuddy -c "Print :CFBundleShortVersionString" Info.plist)
ZIP="build/USB-Topology-$VERSION.zip"

./build.sh
rm -f "$ZIP"

if [ -n "$SIGN_ID" ] && [ -n "$NOTARY_PROFILE" ]; then
  codesign --verify --strict --deep "$APP"
  # Apple needs an archive to check; the ticket is then attached to the app itself.
  ditto -c -k --keepParent "$APP" "$ZIP"
  xcrun notarytool submit "$ZIP" --keychain-profile "$NOTARY_PROFILE" --wait
  xcrun stapler staple "$APP"
  rm -f "$ZIP"
  ditto -c -k --keepParent "$APP" "$ZIP"
  spctl --assess --type execute --verbose "$APP"
  echo "Signed and notarised: $ZIP"
elif [ -n "$SIGN_ID" ]; then
  ditto -c -k --keepParent "$APP" "$ZIP"
  echo "Signed but NOT notarised (NOTARY_PROFILE is not set): $ZIP"
else
  ditto -c -k --keepParent "$APP" "$ZIP"
  echo "Ad hoc signed, NOT notarised: $ZIP"
fi
shasum -a 256 "$ZIP"
