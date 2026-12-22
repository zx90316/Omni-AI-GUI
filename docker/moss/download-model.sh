#!/usr/bin/env bash
# 把 MOSS 模型下載到 compose 的 volume，只需執行一次。
# 用法：bash download-model.sh [代理網址]
set -euo pipefail
cd "$(dirname "$0")"

PROXY_URL="${1:-}"
# Windows 的 HTTPS_PROXY 可能只有 host:port
case "$PROXY_URL" in ""|*://*) ;; *) PROXY_URL="http://$PROXY_URL" ;; esac

docker compose run --rm \
    -e HF_HUB_OFFLINE=0 \
    -e HTTPS_PROXY="$PROXY_URL" \
    --entrypoint python3 moss -c '
from huggingface_hub import snapshot_download
print(snapshot_download(
    "OpenMOSS-Team/MOSS-Transcribe-Diarize",
    revision="10304d926740cf5a5cee05a268086e3265197910",
))'
