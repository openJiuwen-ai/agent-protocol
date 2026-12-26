#!/usr/bin/env sh
# Run only on the designated build server when updating locked dependencies.
set -eu
project=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
cd "$project"
export CARGO_RESOLVER_INCOMPATIBLE_RUST_VERSIONS=fallback
if [ ! -f Cargo.lock ]; then cargo generate-lockfile; fi
cd "$scratch"
cargo vendor --respect-source-config --locked --manifest-path "$project/Cargo.toml" vendor >/dev/null
tar -cf vendor.tar vendor
xz -T4 -2 vendor.tar
cp vendor.tar.xz "$project/deploy/cargo-vendor.tar.xz.tmp"
mv -f "$project/deploy/cargo-vendor.tar.xz.tmp" "$project/deploy/cargo-vendor.tar.xz"
sha256sum "$project/deploy/cargo-vendor.tar.xz"
