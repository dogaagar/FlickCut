#!/usr/bin/env bash
# Sign Flickcut.app with a Developer ID certificate, rebuild the .dmg, notarize it with Apple and staple the ticket.
# Without this, macOS refuses to open the downloaded app ("cannot be opened because the developer cannot be verified").
# Needs (GitHub secrets): APPLE_ID, APPLE_TEAM_ID, APPLE_APP_PASSWORD (app-specific password),
#                         MACOS_CERT_P12 (base64 of the Developer ID Application .p12), MACOS_CERT_PASSWORD
set -euo pipefail
cd "$(dirname "$0")/../.."

APP="dist/Flickcut.app"
VERSION="${FLICKCUT_VERSION:-0.1.0}"
ARCH="$( [ "$(uname -m)" = "arm64" ] && echo arm64 || echo x64 )"
DMG="dist/Flickcut-${VERSION}-macos-${ARCH}.dmg"
ENT="packaging/macos/entitlements.plist"

# 1. temporary keychain with the certificate
KC="$RUNNER_TEMP/flickcut.keychain-db"
security create-keychain -p "" "$KC"
security set-keychain-settings -lut 21600 "$KC"
security unlock-keychain -p "" "$KC"
echo "$MACOS_CERT_P12" | base64 --decode > "$RUNNER_TEMP/cert.p12"
security import "$RUNNER_TEMP/cert.p12" -k "$KC" -P "$MACOS_CERT_PASSWORD" -T /usr/bin/codesign
security set-key-partition-list -S apple-tool:,apple: -s -k "" "$KC"
EXISTING_KC=()
while IFS= read -r kline; do
  kline="${kline#"${kline%%[![:space:]]*}"}"
  kline="${kline%\"}"
  kline="${kline#\"}"
  [ -n "$kline" ] && EXISTING_KC+=("$kline")
done < <(security list-keychains -d user)
security list-keychains -d user -s "$KC" "${EXISTING_KC[@]}"
IDENTITY="$(security find-identity -v -p codesigning "$KC" | grep 'Developer ID Application' | head -1 | sed -E 's/.*"(.*)"/\1/')"

# 2. sign every Mach-O binary inside the bundle, then the bundle (hardened runtime is required for notarization)
while IFS= read -r -d '' f; do
  if file -b "$f" | grep -q 'Mach-O'; then
    codesign --force --timestamp --options runtime --entitlements "$ENT" --sign "$IDENTITY" "$f"
  fi
done < <(find "$APP/Contents" -type f \( -perm -u+x -o -name "*.dylib" -o -name "*.so" \) -print0)
codesign --force --timestamp --options runtime --entitlements "$ENT" --sign "$IDENTITY" "$APP"
codesign --verify --deep --strict --verbose=2 "$APP"

# 3. rebuild the dmg from the signed app, notarize, staple
rm -f "$DMG"
STAGE="$RUNNER_TEMP/dmg"; rm -rf "$STAGE"; mkdir -p "$STAGE"
cp -R "$APP" "$STAGE/"; ln -s /Applications "$STAGE/Applications"
hdiutil create -volname Flickcut -srcfolder "$STAGE" -ov -format UDZO "$DMG"
codesign --timestamp --sign "$IDENTITY" "$DMG"
xcrun notarytool submit "$DMG" --apple-id "$APPLE_ID" --team-id "$APPLE_TEAM_ID" \
  --password "$APPLE_APP_PASSWORD" --wait
xcrun stapler staple "$DMG"
echo "signed + notarized: $DMG"
