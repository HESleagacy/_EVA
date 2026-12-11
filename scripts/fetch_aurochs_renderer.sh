#!/usr/bin/env bash
set -euo pipefail

# Keep the pinned workspace external to the Python package. Bun's frozen
# workspace lockfile requires all workspace manifests, not a subset.
root="${AUROCHS_ROOT:-vendor/aurochs}"
repo="https://github.com/trkbt10/aurochs.git"
revision="1340668e29642cfa94eaacdbc5c5a02806993b1f"

if [[ ! -d "$root/.git" ]]; then
  git clone --filter=blob:none --sparse "$repo" "$root"
  git -C "$root" checkout --detach "$revision"
elif [[ "$(git -C "$root" rev-parse HEAD)" != "$revision" ]]; then
  printf '%s\n' "Existing Aurochs checkout is not at required revision $revision. Use a new AUROCHS_ROOT; the existing checkout was not changed." >&2
  exit 1
fi

if [[ "$(git -C "$root" config --bool core.sparseCheckout || true)" == true ]]; then
  git -C "$root" sparse-checkout add packages
fi

if ! command -v bun >/dev/null 2>&1; then
  printf '%s\n' "Aurochs source fetched. Install Bun 1.3.x before installing dependencies." >&2
  exit 0
fi

# The Python bridge only imports Aurochs' PPTX/SVG packages; Puppeteer's browser
# is used by unrelated workspace tooling and is not required for rendering.
bun install --cwd "$root" --production --frozen-lockfile --ignore-scripts
