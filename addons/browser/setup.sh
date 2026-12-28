#!/usr/bin/env bash
# Runs on the Sprite at deploy. Gets the Chromium build this Playwright version expects.
set -euo pipefail
version=$(grep -o '@playwright/mcp@[0-9.]*' "$(dirname "$0")/addon.toml" | head -1)
playwright=$(npm view "$version" dependencies.playwright)
npx -y "playwright@$playwright" install --with-deps chromium > /tmp/browser-setup.log 2>&1 ||
  { tail -20 /tmp/browser-setup.log; exit 1; }
