#!/bin/sh
# Install the distribution's ABI-matched Nginx and Nchan on Ubuntu or Debian.
set -eu

if [ "$#" -ne 0 ]; then
    echo "Usage: sudo sh install-deps.sh" >&2
    exit 2
fi
if ! command -v apt-get >/dev/null || ! command -v dpkg-query >/dev/null; then
    echo "This installer requires Ubuntu or Debian with APT." >&2
    exit 1
fi
if [ "$(id -u)" -ne 0 ]; then
    echo "Run this script as root." >&2
    exit 1
fi

for package in nginx libnginx-mod-nchan; do
    status=$(dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null) || status=missing
    if [ "$status" != installed ]; then
        set -- "$@" "$package"
    fi
done
if [ "$#" -gt 0 ]; then
    apt-get update
    apt-get install -y --no-install-recommends --no-remove "$@"
fi

# -T validates the entire configuration before dumping included files. Consume
# the dump locally: other sites on this host may contain sensitive settings.
nchan_loaded() {
    nginx -T | awk '/^[[:space:]]*load_module[[:space:]]+.*ngx_nchan_module\.so["\047]?[[:space:]]*;/ { found=1 } END { exit !found }'
}
if ! nchan_loaded; then
    loader=/usr/share/nginx/modules-available/mod-nchan.conf
    enabled=/etc/nginx/modules-enabled/50-mod-nchan.conf
    if [ ! -f "$loader" ] || [ -e "$enabled" ] || [ -L "$enabled" ]; then
        echo "Check nginx -t and the Nchan load_module directive in /etc/nginx/modules-enabled/." >&2
        exit 1
    fi
    ln -s "$loader" "$enabled"
    if ! nchan_loaded; then
        rm -f -- "$enabled"
        echo "The active nginx.conf must include /etc/nginx/modules-enabled/*.conf at the main level." >&2
        exit 1
    fi
fi
echo "Nginx configuration validated with Nchan enabled."
