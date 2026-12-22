# GLM-OCR 容器（`OCR_PROVIDER=vllm`）

GLM-OCR 0.9B 在官方 vLLM 映像中執行，並開啟 MTP 推測解碼。
單頁速度約為後端內 Transformers 推論（`OCR_PROVIDER=local`）的 8 倍。
例如一頁約 720 字的公文，在 RTX 5060 Ti 上從 27 秒降到 3.4 秒。

這個容器和 MOSS 共用同一個 WSL 發行版和映像，請先完成 [docker/moss/README.md](../moss/README.md) 的安裝。

## 一次性設定

1. 把模型下載到容器的 volume（約 2.7 GB）。需要代理時，把代理位址當參數傳入：

   ```powershell
   wsl -d Ubuntu-26.04 --cd /mnt/d/Omni-AI-Manager/docker/glm-ocr -- bash download-model.sh $env:HTTPS_PROXY
   ```

2. 在 `.env` 設定 `OCR_PROVIDER="vllm"`，然後重啟 Backend。

## 運作方式

- 第一個 OCR 請求會啟動容器。啟動約需 2–3 分鐘（見下方「啟動時間」），期間請求會等待。
- 沒有 OCR 請求超過 `OCR_VLLM_IDLE_SECONDS` 秒（預設 600）就關閉容器，釋放顯存。
- 容器約占 5.6 GB 顯存（`--gpu-memory-utilization=0.40`）。啟動前會先檢查可用顯存，至少需要 `OCR_VLLM_MIN_FREE_VRAM_MB`（預設 6700 MB）；不足時會先卸載後端內閒置的模型。
- 顯存無法同時容納 MOSS 和這個容器。轉錄任務開始前，會等進行中的 OCR 請求完成，再關閉這個容器；轉錄期間的 OCR 請求會排隊，轉錄結束後再處理。
- 容器以前景 `docker compose up` 執行，日誌寫在 `results/glm-ocr.log`。

## 啟動時間

冷啟動有一部分花在讀取磁碟：載入映像內的 Python 套件和模型權重。
在 RTX 5060 Ti 上實測，WSL 發行版放在傳統硬碟時約 155–207 秒，搬到 NVMe SSD 後約 105 秒；
其餘約 60 秒是 vLLM 在 GPU 上的初始化（profiling、KV cache、暖機），與磁碟無關。
搬移發行版可用 `wsl --manage <發行版> --move <新路徑>`。
OCR 請求頻繁時，可以把 `OCR_VLLM_IDLE_SECONDS` 調長，減少冷啟動次數。

## 手動測試

```powershell
wsl -d Ubuntu-26.04 --cd /mnt/d/Omni-AI-Manager/docker/glm-ocr -- docker compose up
```

就緒後（`curl.exe http://127.0.0.1:8101/health` 回傳 200），以 OpenAI chat completions 格式送出圖片，指令用 `Text Recognition:`。結束時按 Ctrl+C，或執行 `docker compose down`。
