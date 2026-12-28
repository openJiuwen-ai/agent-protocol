#!/bin/sh
# Test the shipped site with a private Nginx master, temporary certificate and loopback port.
set -eu
site_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
nginx_bin=${NGINX_BIN:-nginx}
module=${NCHAN_MODULE:-/usr/lib/nginx/modules/ngx_nchan_module.so}
python=${PYTHON:-python3}
if [ ! -r "$module" ]; then
    echo "Set NCHAN_MODULE to the Nchan shared module installed for this Nginx." >&2
    exit 1
fi
work=$(mktemp -d)
pid=
cleanup() {
    if [ -n "$pid" ]; then
        kill -TERM "$pid" 2>/dev/null || true
        wait "$pid" 2>/dev/null || true
    fi
    rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
port=${OPA_TEST_PORT:-$("$python" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')}
# Allow a root-started Nginx worker to traverse the prefix to its body temp directory.
chmod 711 "$work"
worker_user=
if [ "$(id -u)" -eq 0 ]; then
    worker_user="user nobody $(id -gn nobody);"
fi
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=localhost \
    -addext 'subjectAltName=IP:127.0.0.1' \
    -keyout "$work/key.pem" -out "$work/cert.pem" >/dev/null 2>&1
sed -e "s/listen 9001 ssl;/listen 127.0.0.1:$port ssl;/" \
    -e 's|/etc/opa-center/tls/preview-9000/server.crt|cert.pem|' \
    -e 's|/etc/opa-center/tls/preview-9000/server.key|key.pem|' \
    "$site_dir/opa-relay.conf" > "$work/site.conf"
cat > "$work/nginx.conf" <<EOF
load_module "$module";
$worker_user
worker_processes 2;
pid nginx.pid;
error_log stderr warn;
events { worker_connections 2048; }
http {
    access_log off;
    keepalive_timeout 60s;
    keepalive_requests 1100;
    client_body_temp_path client_body;
    proxy_temp_path proxy_temp;
    fastcgi_temp_path fastcgi_temp;
    scgi_temp_path scgi_temp;
    uwsgi_temp_path uwsgi_temp;
    include site.conf;
}
EOF
"$nginx_bin" -p "$work/" -c nginx.conf -e stderr -t
"$nginx_bin" -p "$work/" -c nginx.conf -e stderr -g 'daemon off;' &
pid=$!
# Wait for this master to finish binding the port before opening the two Gateway connections.
for attempt in $(seq 1 100); do
    kill -0 "$pid" || exit 1
    if [ -s "$work/nginx.pid" ]; then break; fi
    sleep 0.05
done
[ -s "$work/nginx.pid" ] || exit 1
if [ "${OPA_RELAY_LOAD:-0}" = 1 ]; then
    for clients in 128 256 512; do
        "$python" -B "$site_dir/tests/relay_load.py" --port "$port" --ca "$work/cert.pem" --clients "$clients" --rounds 60
    done
    exit 0
fi
"$python" "$site_dir/tests/check_relay.py" "wss://127.0.0.1:$port/opa/v1/relay" --ca "$work/cert.pem"
