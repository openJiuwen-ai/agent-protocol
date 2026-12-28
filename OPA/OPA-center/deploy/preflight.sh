#!/usr/bin/env bash
# Read-only checks on the OPA server.
set -euo pipefail
uname -sm
. /etc/os-release
echo "$PRETTY_NAME"
df -h /opt /var /tmp
command -v openssl curl python3 systemctl nginx
python3 -c 'import yaml'
systemctl list-unit-files --no-legend 'opa-center.service' 'nginx.service'
ss -ltnp '( sport = :9000 or sport = :9001 or sport = :18443 or sport = :18444 )'
if [[ -f /etc/opa-center/center.yaml ]]; then
    grep -Fx 'publicUrl: https://opa-ioa.com:9000/opa/v1/center' /etc/opa-center/center.yaml
    grep -E '^listen:|^database:' /etc/opa-center/center.yaml
    systemctl is-active opa-center nginx
    nginx -t
    bash "$(dirname "$0")/check-tls.sh"
fi
