#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

VERSION=$(python3 -c "import sys; sys.path.insert(0, '${ROOT_DIR}'); from app.config import VERSION; print(VERSION)" 2>/dev/null || echo "0.8.0")

BUILD_DIR="${SCRIPT_DIR}/build"
APP_NAME="LaneHub Autopilot"
APP_BUNDLE="${BUILD_DIR}/${APP_NAME}.app"
ZIP_NAME="${BUILD_DIR}/LaneHubAutopilot.zip"

echo "Building ${APP_NAME} ${VERSION}..."

rm -rf "${APP_BUNDLE}" "${ZIP_NAME}"
mkdir -p "${APP_BUNDLE}/Contents/MacOS"
mkdir -p "${APP_BUNDLE}/Contents/Resources"
cp "${SCRIPT_DIR}/AppIcon.icns" "${APP_BUNDLE}/Contents/Resources/AppIcon.icns"  # rendered from AppIcon.png

cp "${ROOT_DIR}/scripts/telegram_watch.py" "${APP_BUNDLE}/Contents/Resources/watcher.py"  # runs from here, never downloaded

# Copy Info.plist and stamp the hub's version into it (the menu shows it)
cp "${SCRIPT_DIR}/Info.plist" "${APP_BUNDLE}/Contents/Info.plist"
plutil -replace CFBundleShortVersionString -string "${VERSION}" "${APP_BUNDLE}/Contents/Info.plist"
plutil -replace CFBundleVersion -string "${VERSION}" "${APP_BUNDLE}/Contents/Info.plist"
plutil -lint "${APP_BUNDLE}/Contents/Info.plist" > /dev/null

echo "Compiling Swift app..."
swiftc -O -parse-as-library "${SCRIPT_DIR}/LaneHubAutopilotApp.swift" -o "${APP_BUNDLE}/Contents/MacOS/${APP_NAME}"

echo "Codesigning app bundle..."
codesign --force --deep -s - "${APP_BUNDLE}"

echo "Creating distribution zip..."
ditto -c -k --keepParent "${APP_BUNDLE}" "${ZIP_NAME}"

# Keep Launch Services from listing this build copy next to the installed app
# (two bundles with one id can make Launchpad hide the app).
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -u "${APP_BUNDLE}" >/dev/null 2>&1 || true

echo "Built successfully:"
echo "  App: ${APP_BUNDLE}"
echo "  Zip: ${ZIP_NAME}"
