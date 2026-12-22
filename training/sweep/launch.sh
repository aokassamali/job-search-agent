#!/bin/bash
# Run from the private worker directory. No training labels or account credentials.
set -euo pipefail
umask 077
exec 9>.sweep/launch.lock
flock -n 9 || exit 2
echo "Starting $(date -u +%FT%TZ)"
python3 -m training.sweep.download runtime
if (( $# == 0 )); then set -- nemotron granite gemma; fi
failed=0
for model in "$@"; do
    echo "Loading $model $(date -u +%FT%TZ)"
    if ! python3 -m training.sweep.download "$model"; then
        failed=1
        continue
    fi
    for mode in scores hidden; do
        if [[ $model = nemotron && $mode = hidden ]]; then continue; fi
        if ! python3 -u -m training.sweep.extract "$model" --mode "$mode" --layers 99; then
            echo "FAILED $model $mode"
            failed=1
            break
        fi
        sha256sum ".sweep/$model/$mode.json"
    done
done
echo "Finished $(date -u +%FT%TZ) status=$failed"
exit "$failed"
