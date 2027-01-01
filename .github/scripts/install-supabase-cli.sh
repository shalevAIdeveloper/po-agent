#!/usr/bin/env bash
# Installs the pinned Supabase CLI release binary, checked against a sha256 committed here
# (M2 PR 1, sec M2). Used by the CI `db` and `e2e-auth` jobs and by migrate.yml, so the
# binary that handles the hosted `postgres` URL is exactly the one the contract test ran.
# No npm or bun install (supabase/setup-cli v3 installs the npm package, whose dependencies
# are resolved at install time).
# To upgrade: take the new version's line for supabase_<v>_linux_amd64.tar.gz from the
# release's checksums.txt, download the tarball yourself, check `sha256sum` matches, then
# change VERSION and SHA256 below (tests/test_migrate_workflow.py pins the format).
set -euo pipefail

VERSION="3.8.0"
SHA256="2400039a779e802bd6b347e153162b6bc22e9961d160e3fabe14d032a9dffc96"

asset="supabase_${VERSION}_linux_amd64.tar.gz"
dir="${RUNNER_TEMP:-/tmp}/supabase-cli-${VERSION}"
mkdir -p "$dir"
curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 --retry 3 \
  --output "$dir/$asset" "https://github.com/supabase/cli/releases/download/v${VERSION}/${asset}"
echo "${SHA256}  $dir/$asset" | sha256sum --check --strict
tar -xzf "$dir/$asset" -C "$dir" supabase
chmod 0755 "$dir/supabase"
[ "$("$dir/supabase" --version)" = "$VERSION" ] || { echo "::error::unexpected CLI version" >&2; exit 1; }
if [ -n "${GITHUB_PATH:-}" ]; then echo "$dir" >> "$GITHUB_PATH"; fi
echo "Supabase CLI $VERSION installed ($dir)"
