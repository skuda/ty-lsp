#!/usr/bin/env bash
# Usage: bash benchmarks/setup.sh DIR (Linux x86-64)
set -euo pipefail

core=ea544d48df84f561b8f26dec7b3697edb2c4a49c
ty=1.5.0
pyright=1.1.414
node=v22.23.2
python=3.14

if [[ $# != 1 || $(uname -sm) != 'Linux x86_64' ]]; then
    echo 'Usage: bash benchmarks/setup.sh DIR (Linux x86-64)' >&2
    exit 1
fi
mkdir -- "$1"
cd -- "$1"

git init -q ha
git -C ha fetch --depth 1 https://github.com/home-assistant/core.git "$core"
git -C ha checkout -q FETCH_HEAD

archive=node-$node-linux-x64.tar.xz
curl -fsSLO "https://nodejs.org/dist/$node/$archive"
curl -fsSL "https://nodejs.org/dist/$node/SHASUMS256.txt" | grep -F "  $archive" | sha256sum -c -
mkdir node
tar xf "$archive" --strip-components=1 -C node
export PATH="$PWD/node/bin:$PATH"
mkdir pyright
npm install --prefix pyright "pyright@$pyright"

uv venv ty
uv pip install --python ty/bin/python "ty==$ty"
cd ha
uv venv --python "$python" .venv
# Four packages lack wheels. Pass the constraints separately since the new list is outside ha.
grep -Ev '^(-c |(home-assistant-bluetooth|pymicro-vad|pyspeex-noise|PyTurboJPEG)==)' requirements.txt > ../reqs.txt
uv pip install --python .venv/bin/python --only-binary :all: -c homeassistant/package_constraints.txt -r ../reqs.txt
