# Changelog

本專案的重要變更記錄於此。格式參考 [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)，版本採 [Semantic Versioning](https://semver.org/)；正式版本與日期以 Git tag / GitHub Release 為準。

## [Unreleased]

### Added

- OCR provider `vllm`：GLM-OCR 在專案的 vLLM 容器中執行（`docker/glm-ocr`，開啟 MTP 推測解碼），單頁速度約為後端內 Transformers 推論的 8 倍。有 OCR 請求時才啟動、閒置 `OCR_VLLM_IDLE_SECONDS` 秒後關閉；轉錄需要 GPU 時，會等進行中的 OCR 完成後先關閉此容器，轉錄結束後再恢復。

- BGE 相容 API：設定 `BGE_COMPAT_PORT`（例如 80）後，後端在該埠提供與 VSCC AI FAQ `BGE_Api.py` 相同的 `/rerank`、`/embed`、`/semantic_search`、`/health`（不需登入），可取代獨立的 BGE 服務，避免同一組 BGE 模型載入兩份。開啟時 BGE 模型常駐，不受閒置卸載與容器啟動前的顯存清理影響。另新增需登入的 `/semantic/semantic_search`。
- CLIP 相容 API：設定 `CLIP_COMPAT_PORT`（例如 8081）後，後端在該埠提供與 web-PaddleOCR `clip_service.py` 相同的 `/match-page`、`/api/extract-feature`、`/health`（不需登入），使用相同的 CLIP ViT-B/32 模型，分數與 512 維向量與舊服務一致。廢止頁面檢查改用本系統的 OCR provider。

### Fixed

- Transformers 5 的 CLIP `get_image_features` 改為回傳物件，以圖搜頁與向量提取因此失敗；改為取用 `pooler_output`。
- 在 Manager 修改 `.env` 後只重啟後端時，新設定不會生效（後端會沿用 Manager 啟動當時的值）。

### Changed

- 語音辨識改用 MOSS-Transcribe-Diarize 0.9B（`vllm/vllm-openai:v0.35.0` 容器，WSL2 內執行），一次完成轉錄、語者分離與段落時間；長音訊分段並以重疊區對應語者。容器在有轉錄任務時才啟動、全部完成後停止；啟動前會先卸載閒置的 OCR／CLIP／BGE 模型以騰出顯存。
- 新增選填的「熱詞」欄位；語言選單改為自動偵測（MOSS 不使用語言參數）。

### Removed

- Qwen3-ASR、Qwen3-ForcedAligner 與 pyannote 語者分離，以及 `torchaudio`、`pyannote.audio`、`librosa`、`nagisa`、`soynlp` 依賴與 `ASR_MAX_NEW_TOKENS`、`ASR_ATTN_IMPLEMENTATION` 設定。舊任務的結果仍可檢視、重新分句與匯出。
- 不再支援以 CPU 執行語音辨識；需要約 10 GB 可用顯存且驅動支援 CUDA 13.2 以上（Tesla P40 等舊 GPU 無法使用）。

## [1.1.8] - 2026-07-24

### Added

- `SMTP_SECURITY`（`auto`／`ssl`／`starttls`／`none`），讓自建 SMTP 可明確選擇加密方式。

### Changed

- SMTP 帳密改為選填；`SMTP_PORT` 可自訂；`SMTP_USER` 可為純使用者名稱。

### Fixed

- Email OTP 不再僅因 `SMTP_PORT=465` 強制 `SMTP_SSL`，避免自建伺服器出現 `SSL: WRONG_VERSION_NUMBER`。

[Unreleased]: https://github.com/zx90316/Omni-AI-GUI/compare/v1.1.8...HEAD
[1.1.8]: https://github.com/zx90316/Omni-AI-GUI/compare/v1.1.7...v1.1.8
