#!/usr/bin/env bash
# 在 WSL2 的 Ubuntu 內安裝 Docker Engine 與 NVIDIA Container Toolkit。
# 用法：bash install-docker.sh [代理網址]
set -euo pipefail

PROXY_URL="${1:-}"
# Windows 的 HTTPS_PROXY 可能只有 host:port
case "$PROXY_URL" in ""|*://*) ;; *) PROXY_URL="http://$PROXY_URL" ;; esac

if [ "$(id -u)" -eq 0 ]; then
    echo "請用一般使用者執行，不要用 root。" >&2
    exit 1
fi
if [ "$(ps -p 1 -o comm=)" != "systemd" ]; then
    echo "WSL 沒有啟用 systemd，請先在 /etc/wsl.conf 設定 [boot] systemd=true 並執行 wsl --shutdown。" >&2
    exit 1
fi

if [ -n "$PROXY_URL" ]; then
    export http_proxy="$PROXY_URL" https_proxy="$PROXY_URL"
    printf 'Acquire::http::Proxy "%s";\nAcquire::https::Proxy "%s";\n' "$PROXY_URL" "$PROXY_URL" |
        sudo tee /etc/apt/apt.conf.d/95omni-proxy >/dev/null
    sudo mkdir -p /etc/systemd/system/docker.service.d
    printf '[Service]\nEnvironment="HTTP_PROXY=%s" "HTTPS_PROXY=%s" "NO_PROXY=localhost,127.0.0.1"\n' "$PROXY_URL" "$PROXY_URL" |
        sudo tee /etc/systemd/system/docker.service.d/proxy.conf >/dev/null
fi

# 代理偶爾會回應錯誤，失敗時自動重試
echo 'Acquire::Retries "5";' | sudo tee /etc/apt/apt.conf.d/95omni-retries >/dev/null

sudo apt-get update
sudo apt-get install -y ca-certificates curl gpg

# Docker Engine（官方 apt 來源）
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo tee /etc/apt/keyrings/docker.asc >/dev/null
sudo chmod a+r /etc/apt/keyrings/docker.asc
. /etc/os-release
sudo tee /etc/apt/sources.list.d/docker.sources >/dev/null <<SOURCES
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: ${UBUNTU_CODENAME:-$VERSION_CODENAME}
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
SOURCES

# NVIDIA Container Toolkit（官方 apt 來源）
curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey |
    sudo gpg --dearmor --yes -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list |
    sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' |
    sudo tee /etc/apt/sources.list.d/nvidia-container-toolkit.list >/dev/null

sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin \
    docker-compose-plugin nvidia-container-toolkit

sudo nvidia-ctk runtime configure --runtime=docker
sudo usermod -aG docker "$USER"
sudo systemctl daemon-reload
sudo systemctl enable docker
sudo systemctl restart docker

echo
echo "安裝完成。請回到 PowerShell 執行 wsl --terminate，讓 docker 群組生效。"
