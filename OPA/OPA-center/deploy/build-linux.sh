#!/usr/bin/env sh
# Run only on the designated Linux server with the musl Rust target and C compiler.
set -eu
project=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
cd "$scratch"
mkdir .cargo
cp "$project/Cargo.toml" "$project/Cargo.lock" .
cp -R "$project/src" "$project/tests" "$project/models" .
cp "$project/center.yaml" "$project/permission-presets.yaml" "$project/openapi.yaml" .
tar -xJf "$project/deploy/cargo-vendor.tar.xz"
cat >.cargo/config.toml <<'EOF'
[source.crates-io]
replace-with = "offline"
[source.offline]
directory = "vendor"
[net]
offline = true
EOF
export CARGO_NET_OFFLINE=true
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$scratch/target}"
host=$(rustc -Vv | sed -n 's/^host: //p')
case "$host" in
    x86_64-*-linux-musl) target="$host" ;;
    *) target=x86_64-unknown-linux-musl ;;
esac
export RUSTFLAGS="-C target-feature=+crt-static"
cargo test --target "$target" --frozen
cargo build --target "$target" --release --frozen
mkdir -p "$project/dist" release
cp "$CARGO_TARGET_DIR/$target/release/opa-center" release/
if readelf -l release/opa-center | grep -q INTERP; then echo 'Executable has a dynamic loader' >&2; exit 1; fi
cp -R models center.yaml permission-presets.yaml openapi.yaml release/
(cd release && ./opa-center --version >VERSION && echo "$target" >> VERSION && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS)
tar -C release -czf "$project/dist/opa-center-linux-x86_64.tar.gz" .
sha256sum "$project/dist/opa-center-linux-x86_64.tar.gz"
