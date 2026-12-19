#!/usr/bin/env bash
set -eu -o pipefail
umask 077
trap 'echo "Worker exit code $?"' EXIT
export HF_HOME="$PWD/hf-cache"
export PYTHONUNBUFFERED=1
if [[ $1 == dev ]]; then
    python3 -m venv --system-site-packages env
    env/bin/python -m pip install --disable-pip-version-check -r requirements.txt
    env/bin/python qwen.py qlora-dev.json --out run
elif [[ $1 == holdout ]]; then
    env/bin/python qwen.py qlora-holdout.json --out run --final
else
    exit 2
fi
echo 'Complete. The Pod is still running.'
