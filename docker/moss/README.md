# MOSS 語音辨識容器：安裝說明

只有 MOSS 在容器內執行，Omni-AI-GUI 仍直接在 Windows 上執行。
容器不會開機自動啟動。

> 過程需要重開機，這台電腦上正在執行的服務都會中斷，請先安排時間。

以下指令都在 PowerShell 執行。標示「系統管理員」的步驟，要用系統管理員身分開啟 PowerShell。

## 1. 下載安裝檔

如果網路環境封鎖 Windows Update，`wsl --install` 會失敗（`0x80244018`）。
需要代理才能上網時，NVIDIA App 的背景服務不走使用者代理，線上更新也會失敗。
因此這裡使用官方離線安裝檔，`curl.exe` 會自動使用 `HTTPS_PROXY`。

```powershell
New-Item -ItemType Directory -Force D:\WSL\installers
```

NVIDIA 驅動 621.47（約 1 GB，適用 RTX 5060 Ti；其他顯示卡請到 NVIDIA 網站另選）：

```powershell
curl.exe -fL --retry 5 -C - -o D:\WSL\installers\nvidia-621.47.exe https://us.download.nvidia.com/Windows/621.47/621.47-desktop-win10-win11-64bit-international-dch-whql.exe
```

WSL 3.0.5（約 368 MB）：

```powershell
curl.exe -fL --retry 5 -C - -o D:\WSL\installers\wsl.3.0.5.0.x64.msi https://github.com/microsoft/WSL/releases/download/3.0.5/wsl.3.0.5.0.x64.msi
```

檢查檔案：

```powershell
Get-FileHash D:\WSL\installers\*.msi | Format-List Path, Hash; Get-AuthenticodeSignature D:\WSL\installers\*.exe, D:\WSL\installers\*.msi | Format-List Path, Status, SignerCertificate
```

- WSL：`2313EFC5873E3F8552F42E77F950FABD913C0289078FA89D2100F3421A525EAA`
- 驅動和 WSL 的簽章狀態都要是 `Valid`，簽署者分別是 NVIDIA 和 Microsoft。

## 2. 安裝驅動與 WSL2（系統管理員）

執行 `D:\WSL\installers\nvidia-621.47.exe` 更新驅動。
不要在 WSL 的 Ubuntu 內安裝 NVIDIA 驅動，它會直接使用 Windows 的驅動。

啟用虛擬機器平台。已經啟用時再執行一次也沒關係：

```powershell
dism.exe /online /enable-feature /featurename:VirtualMachinePlatform /all /norestart
```

安裝 WSL：

```powershell
msiexec.exe /i D:\WSL\installers\wsl.3.0.5.0.x64.msi
```

**重開機**，然後檢查。`CUDA Version` 要在 13.2 以上：

```powershell
nvidia-smi; wsl --version
```

## 3. 限制 WSL 的記憶體

建立 `%USERPROFILE%\.wslconfig`，內容如下。若檔案已存在，把設定併進去，不要覆蓋。

```ini
[wsl2]
memory=8GB
swap=16GB
swapFile=D:\\WSL\\swap.vhdx
```

套用設定：

```powershell
wsl --shutdown
```

## 4. 安裝 Ubuntu 到 D 槽

映像很大，不要放在 C 槽。

```powershell
wsl --install -d Ubuntu-26.04 --location D:\WSL\Ubuntu-26.04
```

依畫面建立 Linux 使用者，然後輸入 `exit` 離開。

如果已經裝在預設位置（C 槽），關閉所有 Ubuntu 視窗後搬過去：

```powershell
wsl --shutdown; wsl --manage Ubuntu-26.04 --move D:\WSL\Ubuntu-26.04
```

## 5. 安裝 Docker Engine 與 NVIDIA Container Toolkit

最後一個參數是代理網址。沒有設定代理時，`$env:HTTPS_PROXY` 是空的，指令一樣可用。

```powershell
wsl -d Ubuntu-26.04 --cd D:\Omni-AI-Manager\docker\moss -- bash install-docker.sh "$env:HTTPS_PROXY"
```

讓 docker 群組生效：

```powershell
wsl --terminate Ubuntu-26.04
```

## 6. 下載映像與模型

映像壓縮後約 9.3 GB，模型約 1.8 GB。

```powershell
wsl -d Ubuntu-26.04 --cd D:\Omni-AI-Manager\docker\moss -- docker compose pull
```

```powershell
wsl -d Ubuntu-26.04 --cd D:\Omni-AI-Manager\docker\moss -- bash download-model.sh "$env:HTTPS_PROXY"
```

## 7. 冒煙測試

測試會自行啟動容器，完成後關閉。請指定一個 26 分鐘以上的錄音：

```powershell
.\.venv\Scripts\python.exe docker\moss\smoke_test.py "錄音檔路徑"
```

結果會存到 `results\moss_smoke.json`，容器日誌在 `results\moss.log`。

## 手動關閉容器

正常情況不需要。若要強制釋放顯存：

```powershell
wsl -d Ubuntu-26.04 --cd D:\Omni-AI-Manager\docker\moss -- docker compose down
```

## 可調整的設定

寫在專案根目錄的 `.env`：

| 變數 | 預設值 | 說明 |
|---|---|---|
| `MOSS_WSL_DISTRO` | `Ubuntu-26.04` | WSL 發行版名稱 |
| `MOSS_BASE_URL` | `http://127.0.0.1:8100` | 服務網址 |
| `MOSS_MIN_FREE_VRAM_MB` | `10500` | 啟動前要求的可用顯存 |
| `MOSS_START_TIMEOUT` | `900` | 等待服務就緒的秒數 |

改用其他顯示卡時，`compose.yaml` 的 `--gpu-memory-utilization` 和 `MOSS_MIN_FREE_VRAM_MB` 要一起調整。
Tesla P40（Pascal）不在這個映像支援的 GPU 架構內。
