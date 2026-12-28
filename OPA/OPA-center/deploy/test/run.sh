#!/bin/sh
# Launch only the load generator and its disposable services as opa-build.
set -eu
if [ "$#" -ne 3 ] && { [ "$#" -ne 4 ] || [ "$1" != capacity ]; }; then
    echo "Usage: sh run.sh quick|baseline|capacity /path/to/opa-center /path/to/new.json [case]" >&2
    exit 2
fi
center=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd -P)
binary=$(realpath -e -- "$2")
output=$(realpath -m -- "$3")
if [ -e "$output" ]; then
    echo "Output already exists" >&2
    exit 2
fi
case "$1" in
    quick|baseline)
        timeout=1800
        set -- deploy/test/perf.py "$binary" --profile "$1" --output "$output"
        ;;
    capacity)
        timeout=4200
        if [ "$#" -eq 4 ]; then
            set -- deploy/test/capacity_suite.py "$binary" --output "$output" --case "$4"
        else
            set -- deploy/test/capacity_suite.py "$binary" --output "$output"
        fi
        ;;
    *) echo "Invalid profile" >&2; exit 2 ;;
esac
exec systemd-run --wait --pipe --collect --uid=opa-build \
    --property=PrivateNetwork=yes --property=LimitNOFILE=65536 \
    --property=MemoryMax=14G --property=TasksMax=512 --property=CPUQuota=1200% \
    --property=Nice=5 --property=RuntimeMaxSec="$timeout" --property=UMask=0077 \
    --working-directory="$center" --setenv=PYTHONPATH="${OPA_TEST_DEPS:-}" \
    /usr/bin/python3 -B -u "$@"
