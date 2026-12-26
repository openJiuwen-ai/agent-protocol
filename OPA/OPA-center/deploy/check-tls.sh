#!/usr/bin/env bash
# Read-only. The preview CA has no signing key on this server.
set -euo pipefail
cd /etc/opa-center/tls
host=opa-ioa.com
for port in 18443 9000 9001; do
    ca=preview-9000/ca.crt
    if [[ $port == 18443 ]]; then ca=loopback.pem; fi
    echo "Checking $host:$port"
    openssl s_client -connect "127.0.0.1:$port" -servername "$host" -verify_hostname "$host" \
        -verify_return_error -CAfile "$ca" </dev/null |
        openssl x509 -noout -subject -issuer -dates -checkend 2592000
done
