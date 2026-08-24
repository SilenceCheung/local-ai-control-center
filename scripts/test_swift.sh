#!/usr/bin/env bash
# Run LocalAI Swift tests with either full Xcode or Command Line Tools only.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP_DIR="$ROOT/apps/LocalAIApp"
TESTING_FRAMEWORK="/Library/Developer/CommandLineTools/Library/Developer/Frameworks/Testing.framework"
TESTING_INTEROP="/Library/Developer/CommandLineTools/Library/Developer/usr/lib/lib_TestingInterop.dylib"
TESTING_MACROS="/Library/Developer/CommandLineTools/usr/lib/swift/host/plugins/testing/libTestingMacros.dylib"

ARGS=(test --package-path "$APP_DIR")
if [[ -d "$TESTING_FRAMEWORK" && -f "$TESTING_INTEROP" && -f "$TESTING_MACROS" ]]; then
  BIN_DIR="$(swift build --package-path "$APP_DIR" --show-bin-path)"
  mkdir -p "$BIN_DIR/PackageFrameworks"
  ln -sfn "$TESTING_FRAMEWORK" "$BIN_DIR/PackageFrameworks/Testing.framework"
  ln -sfn "$TESTING_INTEROP" "$BIN_DIR/PackageFrameworks/lib_TestingInterop.dylib"
  ARGS+=(
    -Xswiftc -load-plugin-library
    -Xswiftc "$TESTING_MACROS"
  )
fi

swift "${ARGS[@]}"
