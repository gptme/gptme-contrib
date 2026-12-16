#!/usr/bin/env bash
# Linux Docker host. Only staged git archives and named test scripts enter the build.
set -euo pipefail
cd "$(dirname "$0")"
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
mkdir "$stage"/{core,contrib,test}
core=${CORE:?Set CORE to the absolute path of a gptme checkout}
contrib=$(git rev-parse --show-toplevel)
cr=$(git -C "$core" rev-parse --verify "${CORE_REF:-HEAD}^{commit}")
vr=$(git -C "$contrib" rev-parse --verify "${VOICE_REF:-HEAD}^{commit}")
ar=$(git -C "$contrib" rev-parse --verify "${ADAPTERS_REF:-$vr}^{commit}")
echo "gptme=$cr contrib=$vr adapters=$ar"
git -C "$core" archive "$cr" gptme webui media pyproject.toml README.md LICENSE | tar -xf - -C "$stage/core"
git -C "$contrib" archive "$vr" packages/{gptme-voice,gptme-body-protocol,gptme-rag,gptme-sessions} | tar -xf - -C "$stage/contrib"
git -C "$contrib" archive "$ar" packages/gptme-session-adapters | tar -xf - -C "$stage/contrib"
cp call.py peer.py provider.py transport.py "$stage/test/"
docker build -t gptme-voice-e2e --label "core=$cr" --label "contrib=$vr" --label "adapters=$ar" -f Dockerfile "$stage"
