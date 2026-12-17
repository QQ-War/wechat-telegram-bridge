"""Cloudflare Workers AI speech-to-text client (default: @cf/openai/whisper-large-v3-turbo)."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Any
from urllib.parse import quote

import httpx

from .botapi import _make_http_client

log = logging.getLogger("bridge.stt")

DEFAULT_MODEL = "@cf/openai/whisper-large-v3-turbo"
DEFAULT_PROMPT = "以下是普通话简体中文语音转写，请使用规范简体中文和标点。"
API_BASE = "https://api.cloudflare.com/client/v4"
REQUEST_TIMEOUT = 60.0
MAX_AUDIO_BYTES = 20 * 1024 * 1024
MAX_CONCURRENCY = 2
_STT_OFFLOAD_BYTES = 256 * 1024


def _encode_stt_body(audio: bytes, eff_lang: str, eff_prompt: str) -> bytes:
    payload: dict[str, Any] = {
        "audio": base64.b64encode(audio).decode("ascii"),
        "task": "transcribe",
        "vad_filter": True,
    }
    if eff_lang:
        payload["language"] = eff_lang
    if eff_prompt:
        payload["initial_prompt"] = eff_prompt
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class STTError(Exception):
    """User-facing error raised when voice transcription fails."""

    def __init__(self, message: str, *, code: str = "error", retryable: bool = True):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


def _extract_cf_error(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    errs = data.get("errors")
    if isinstance(errs, list):
        for item in errs:
            if isinstance(item, dict):
                msg = str(item.get("message") or "").strip()
                if msg:
                    return msg
            elif isinstance(item, str) and item.strip():
                return item.strip()
    msgs = data.get("messages")
    if isinstance(msgs, list):
        for item in msgs:
            if isinstance(item, dict):
                msg = str(item.get("message") or "").strip()
                if msg:
                    return msg
            elif isinstance(item, str) and item.strip():
                return item.strip()
    return ""


class CloudflareWhisperClient:
    """Async REST client for Cloudflare Workers AI Whisper transcription."""

    def __init__(
        self,
        account_id: str,
        api_token: str,
        *,
        model: str = DEFAULT_MODEL,
        language: str = "",
        prompt: str = DEFAULT_PROMPT,
        proxy: str = "",
        timeout: float = REQUEST_TIMEOUT,
        api_base: str = API_BASE,
        http_client: httpx.AsyncClient | None = None,
        max_concurrency: int = MAX_CONCURRENCY,
    ):
        self.account_id = str(account_id or "").strip()
        self.api_token = str(api_token or "").strip()
        self.model = str(model or "").strip() or DEFAULT_MODEL
        self.language = str(language or "").strip()
        self.prompt = str(prompt or "").strip()
        self.proxy = str(proxy or "").strip()
        self.timeout = max(5.0, float(timeout))
        self.api_base = str(api_base or API_BASE).strip().rstrip("/") or API_BASE
        self._max_concurrency = max(1, int(max_concurrency))
        self._external_http = http_client is not None
        self._http: httpx.AsyncClient | None = http_client
        self._sem: asyncio.Semaphore | None = None

    def _ensure_http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = _make_http_client(self.proxy, httpx.Timeout(self.timeout, connect=15.0))
        return self._http

    def _ensure_sem(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(self._max_concurrency)
        return self._sem

    async def close(self) -> None:
        if self._http is not None and not self._external_http:
            try:
                await self._http.aclose()
            except Exception:
                pass
            self._http = None

    async def transcribe(
        self,
        audio: bytes,
        *,
        language: str | None = None,
        prompt: str | None = None,
    ) -> str:
        if not audio:
            raise STTError("音频内容为空", code="empty_audio", retryable=False)
        if len(audio) > MAX_AUDIO_BYTES:
            raise STTError("语音文件过大，超出转写限制", code="audio_too_large", retryable=False)

        account_seg = quote(self.account_id, safe="")
        model_seg = quote(self.model.lstrip("/"), safe="@/")
        url = f"{self.api_base}/accounts/{account_seg}/ai/run/{model_seg}"

        eff_lang = (self.language if language is None else language).strip()
        eff_prompt = (self.prompt if prompt is None else prompt).strip()
        if len(audio) >= _STT_OFFLOAD_BYTES:
            body = await asyncio.to_thread(_encode_stt_body, audio, eff_lang, eff_prompt)
        else:
            body = _encode_stt_body(audio, eff_lang, eff_prompt)

        headers = {
            "Authorization": f"Bearer {self.api_token}",
            "Content-Type": "application/json",
        }

        http = self._ensure_http()
        sem = self._ensure_sem()
        async with sem:
            try:
                resp = await http.post(url, headers=headers, content=body)
            except httpx.TimeoutException:
                raise STTError("语音转写超时，请稍后重试", code="timeout") from None
            except httpx.HTTPError as e:
                raise STTError(f"连接 Cloudflare Workers AI 失败：{e}", code="network") from None

        try:
            data = resp.json()
        except ValueError:
            raise STTError(f"Cloudflare 返回异常（HTTP {resp.status_code}）", code="bad_response") from None

        if not isinstance(data, dict):
            raise STTError(f"Cloudflare 返回格式异常（HTTP {resp.status_code}）", code="bad_response")

        if resp.status_code >= 400 or data.get("success") is False:
            err_msg = _extract_cf_error(data)
            low = err_msg.lower()
            if resp.status_code in (401, 403):
                raise STTError(
                    "Cloudflare 鉴权失败，请检查 CF_ACCOUNT_ID 和 CF_API_TOKEN 权限（需 Workers AI: Read）",
                    code="auth",
                    retryable=False,
                )
            if resp.status_code == 429 or any(k in low for k in ("quota", "neuron", "rate limit", "daily")):
                raise STTError(
                    "Cloudflare Workers AI 今日免费额度已用完或触发限流，请稍后再试",
                    code="rate_limit",
                )
            if resp.status_code == 413:
                raise STTError("语音文件过大，超出 Cloudflare 接口限制", code="too_large", retryable=False)
            short = err_msg[:120] + ("…" if len(err_msg) > 120 else "")
            msg = (
                f"Cloudflare 转写失败（HTTP {resp.status_code}）：{short}"
                if short
                else f"Cloudflare 转写失败（HTTP {resp.status_code}）"
            )
            raise STTError(msg, code="api_error")

        res = data.get("result")
        if isinstance(res, dict):
            text = str(res.get("text") or "").strip()
            if not text and isinstance(res.get("segments"), list):
                parts = [str(seg.get("text") or "") for seg in res["segments"] if isinstance(seg, dict)]
                text = "".join(parts).strip()
            return text
        if isinstance(res, str):
            return res.strip()
        return ""
