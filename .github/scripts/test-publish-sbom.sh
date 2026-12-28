#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Disposable local Git repositories only. No repository credentials required.
set -euo pipefail
publisher="$(pwd)/.github/scripts/publish-sbom.sh"
tmp=$(mktemp -d)
cd "$tmp"
git init -q --bare --initial-branch=main origin.git
git init -q --initial-branch=main seed
cd seed
git config user.name Fixture
git config user.email fixture@example.invalid
git remote add origin "$tmp/origin.git"
echo source > source.txt
git add source.txt
git commit -qm source
git push -q origin main
source_sha=$(git rev-parse HEAD)
git switch -q --orphan attestations
echo keep > keep.txt
echo old > SBOM.spdx.json
git add keep.txt SBOM.spdx.json
git commit -qm previous
parent=$(git rev-parse HEAD)
cd "$tmp"
git clone -q --depth=1 "file://$tmp/origin.git" runner
cd runner
doc="$tmp/SBOM.spdx.json"
printf '%s\n' '{"fixture":1}' > "$doc"
digest=$(sha256sum "$doc" | cut -d' ' -f1)
origin() { git --git-dir="$tmp/origin.git" "$@"; }
reject() {
  if bash "$publisher" "$doc" "$1" "$2"; then
    echo "Expected publication failure" >&2
    exit 1
  fi
}

# Missing history must not initialize a replacement branch.
reject "$digest" "$source_sha"
if origin show-ref --quiet --verify refs/heads/attestations; then exit 1; fi
git -C "$tmp/seed" push -q origin attestations
reject "$(printf '%064d' 0)" "$source_sha"
reject "$digest" "$parent"
[[ "$(origin rev-parse attestations)" == "$parent" ]]

bash "$publisher" "$doc" "$digest" "$source_sha"
tip=$(origin rev-parse attestations)
[[ "$(origin rev-parse "$tip^")" == "$parent" ]]
[[ "$(origin show attestations:keep.txt)" == keep ]]
origin show attestations:SBOM.spdx.json | cmp - "$doc"
[[ "$(git rev-parse HEAD)" == "$source_sha" && -z "$(git status --porcelain)" ]]
bash "$publisher" "$doc" "$digest" "$source_sha"
[[ "$(origin rev-parse attestations)" == "$tip" ]]

# A real server rejection must reach the caller. Never lose the good tip.
printf '#!/bin/sh\nexit 1\n' > "$tmp/origin.git/hooks/pre-receive"
chmod +x "$tmp/origin.git/hooks/pre-receive"
printf '%s\n' '{"fixture":2}' > "$doc"
digest=$(sha256sum "$doc" | cut -d' ' -f1)
reject "$digest" "$source_sha"
[[ "$(origin rev-parse attestations)" == "$tip" ]]
echo "PASS missing branch, wrong digest, stale source, history, no-op and rejected push"
