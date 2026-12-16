#!/usr/bin/env bash
set -euo pipefail
exec docker run --init --hostname test-host -i --rm --network none --cap-drop=ALL --security-opt=no-new-privileges --pids-limit 256 --memory 3g --cpus 3 --shm-size=512m gptme-voice-e2e "$@"
