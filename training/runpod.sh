#!/usr/bin/env bash
# Invoke from the WSL repo root. This helper cannot create, stop or delete Pods.
set -eu -o pipefail
umask 077
usage() {
    echo "Usage: bash training/runpod.sh {upload-dev|upload-final|status|fetch-dev|fetch-final|backup} NAME HOST TCP_PORT" >&2
    exit 2
}
[[ $# == 4 ]] || usage
action=$1 name=$2 host=$3 port=$4
[[ $name =~ ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$ && $host =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]] || usage
[[ $port =~ ^[1-9][0-9]{0,4}$ && $port -le 65535 ]] || usage
local_dir="data/experiments/$name"
remote="/workspace/jobagent-$name"
[[ -d "$local_dir" && ! -L "$local_dir" && ! -L data/experiments ]] || usage
login="root@$host"
opts=(-o ConnectTimeout=15)
if [[ -n ${POD_KEY:-} ]]; then opts+=(-i "$POD_KEY" -o IdentitiesOnly=yes); fi
remote_command() {
    ssh "${opts[@]}" -p "$port" "$login" "$@"
}
copy_files() {
    scp "${opts[@]}" -P "$port" "$@"
}
case "$action" in
    upload-dev|upload-final)
        split=dev
        if [[ $action == upload-final ]]; then split=holdout; fi
        bundle="$local_dir/qlora-$split.json"
        [[ -f $bundle && ! -L $bundle ]] || { echo "Prepare $bundle first." >&2; exit 1; }
        echo "Sending private résumé facts, postings and $split request over SSH. Pod billing continues until you stop it."
        if [[ $split == dev ]]; then
            remote_command "umask 077 && mkdir '$remote'"
            copy_files training/qwen.py training/requirements.txt training/pod-task.sh "$login:$remote/"
        else
            remote_command "cd '$remote' && test -f run/dev-results.json && test ! -e qlora-holdout.json"
        fi
        copy_files "$bundle" "$login:$remote/"
        remote_command "cd '$remote' && (nohup bash pod-task.sh '$split' > '$split.log' 2>&1 < /dev/null &)"
        echo "Detached. Use status for progress and check the exit code."
        ;;
    status)
        remote_command "cd '$remote' && for log in *.log; do echo \"\$log\"; tail -n 10 \"\$log\"; done"
        ;;
    fetch-dev|fetch-final)
        split=dev
        flags=()
        if [[ $action == fetch-final ]]; then split=holdout; flags=(--final); fi
        response="$local_dir/$split-results.json"
        [[ ! -L $response ]] || exit 1
        copy_files "$login:$remote/run/$split-results.json" "$response"
        uv run --offline --no-sync jobagent qlora compare "$name" "${flags[@]}" --results "$response"
        ;;
    backup)
        dst="$local_dir/adapter-backup"
        mkdir -m 700 "$dst"
        for v in scores joint; do
            mkdir -m 700 "$dst/$v"
            for file in adapter_config.json adapter_model.safetensors; do
                copy_files "$login:$remote/run/$v/$file" "$dst/$v/$file"
            done
        done
        python3 - "$local_dir" <<'PY'
from pathlib import Path
from hashlib import sha256
import sys, json
root = Path(sys.argv[1])
expected = json.loads((root/'qlora-dev-report.json').read_bytes())['lock']['weights']
for variant in ('scores', 'joint'):
    for name in ('adapter_config.json', 'adapter_model.safetensors'):
        path = root/'adapter-backup'/variant/name
        if sha256(path.read_bytes()).hexdigest() != expected[variant][name]:
            raise SystemExit("Adapter backup hash mismatch")
print("Both private adapters verified. Check the Pod status and billing in RunPod.")
PY
        ;;
    *) usage ;;
esac
