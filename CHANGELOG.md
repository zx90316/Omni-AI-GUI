# Changelog

本專案的重要變更記錄於此。格式參考 [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)，版本採 [Semantic Versioning](https://semver.org/)；正式版本與日期以 Git tag / GitHub Release 為準。

## [Unreleased]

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
