#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Run from the source checkout. The evidence branch must already exist.
set -euo pipefail

document=${1:?missing SPDX document}
digest=${2:?missing digest}
source_sha=${3:?missing source revision}
[[ -s "$document" && ! -L "$document" && "$digest" =~ ^[0-9a-f]{64}$ ]]
actual=$(sha256sum -- "$document" | cut -d' ' -f1)
if [[ "$actual" != "$digest" ]]; then
  echo "SBOM digest mismatch" >&2
  exit 1
fi

# Read the actual tip, even from a shallow checkout. A missing or inaccessible
# branch must never fall back to an orphan or replace existing evidence.
ref=refs/heads/attestations
git fetch --no-tags --depth=1 origin "$ref"
parent=$(git rev-parse --verify 'FETCH_HEAD^{commit}')
head=$(git ls-remote --exit-code origin refs/heads/main)
if [[ "${head%%[[:space:]]*}" != "$source_sha" || "$(git rev-parse HEAD)" != "$source_sha" ]]; then
  echo "Refusing to publish an inventory for a superseded main revision" >&2
  exit 1
fi

# A private index preserves every unrelated entry and leaves source untouched.
work=$(mktemp -d)
export GIT_INDEX_FILE="$work/index"
git read-tree "$parent"
blob=$(git hash-object -w --no-filters -- "$document")
git update-index --add --cacheinfo "100644,$blob,SBOM.spdx.json"
tree=$(git write-tree)
old_tree=$(git rev-parse "$parent^{tree}")
if [[ "$tree" == "$old_tree" ]]; then
  echo "Identical SBOM already present at $parent"
  exit 0
fi
commit=$(git -c user.name=Yachay -c user.email=yachay@szlholdings.dev \
  commit-tree "$tree" -p "$parent" -m "chore(sbom): inventory for $source_sha")
# A concurrent writer or a rejected push is a publication failure.
git push origin "$commit:$ref"
published=$(git ls-remote --exit-code origin "$ref")
[[ "${published%%[[:space:]]*}" == "$commit" ]]
echo "Published $commit for $source_sha"
