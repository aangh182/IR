from __future__ import annotations

import http.client
import json
import logging
import os
import ssl
import threading
import time
import urllib.parse
from collections import OrderedDict

from ..config import AppConfig

__all__ = ["GeminiTranslator", "TranslationError", "gemini_api_key"]

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "You translate Vietnamese search queries into English for a CLIP-based video retrieval system. "
    "Return only the English translation, with no quotes, notes, or explanations. "
    "If the query is already English, return it unchanged."
)

BATCH_SYSTEM_PROMPT = (
    "You translate Vietnamese search queries into English for a CLIP-based video retrieval system. "
    "Return only a JSON array of strings with the translations in the same order "
    "and length as the input. "
    "No notes, no markdown, no explanations. If a query is already English, return it unchanged."
)

MAX_OUTPUT_TOKENS = 512
CACHE_SIZE = 1024
MAX_ATTEMPTS = 3


class TranslationError(RuntimeError):
    pass


def gemini_api_key(cfg: AppConfig) -> str | None:
    env_name = cfg.translate.api_key_env or "GEMINI_API_KEY"
    return (
        os.environ.get(env_name)
        or os.environ.get("GOOGLE_API_KEY")
        or cfg.translate.api_key
        or _key_from_file(cfg)
    )


class _HttpPool:
    """Keep-alive HTTP connection reused per thread.

    A fresh TLS handshake per query was costing more than the model itself, so each
    worker thread holds one connection open and reconnects only when it breaks.
    """

    def __init__(self, base_url: str, timeout: float) -> None:
        parts = urllib.parse.urlsplit(base_url)
        self._secure = parts.scheme == "https"
        self._host = parts.hostname or ""
        self._port = parts.port
        self._prefix = parts.path.rstrip("/")
        self._timeout = timeout
        self._local = threading.local()

    def _connection(self) -> http.client.HTTPConnection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            if self._secure:
                conn = http.client.HTTPSConnection(
                    self._host,
                    self._port,
                    timeout=self._timeout,
                    context=ssl.create_default_context(),
                )
            else:
                conn = http.client.HTTPConnection(
                    self._host, self._port, timeout=self._timeout
                )
            self._local.conn = conn
        return conn

    def reset(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
            self._local.conn = None

    def post(self, path: str, body: bytes, headers: dict[str, str]) -> tuple[int, bytes]:
        conn = self._connection()
        conn.request("POST", self._prefix + path, body=body, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        if response.will_close:
            self.reset()
        return response.status, raw


class GeminiTranslator:
    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self._cache: OrderedDict[str, str] = OrderedDict()
        self._lock = threading.Lock()
        self._pool = _HttpPool(cfg.translate.base_url, cfg.translate.timeout_sec)
        self._key: str | None = None
        self._key_resolved = False

    @property
    def available(self) -> bool:
        return self.cfg.translate.enabled

    def translate(self, text: str) -> str:
        text = text.strip()
        if not text:
            return text
        if not self.cfg.translate.enabled:
            raise TranslationError("Translate đang tắt; bật translate.enabled để tìm kiếm.")

        with self._lock:
            cached = self._cache.get(text)
            if cached is not None:
                self._cache.move_to_end(text)
                return cached

        key = self._api_key()
        if not key:
            raise TranslationError("Thiếu Gemini API key để dịch query.")

        translated = self._request(text, key).strip()
        if not translated:
            raise TranslationError("Gemini trả về bản dịch rỗng")

        self._store({text: translated})
        return translated

    def translate_many(self, texts: list[str]) -> list[str]:
        cleaned = [text.strip() for text in texts]
        if not cleaned:
            return cleaned
        if not self.cfg.translate.enabled:
            raise TranslationError("Translate đang tắt; bật translate.enabled để tìm kiếm.")

        results: list[str | None] = [None] * len(cleaned)
        missing: list[str] = []
        with self._lock:
            for index, text in enumerate(cleaned):
                cached = self._cache.get(text)
                if cached is not None:
                    self._cache.move_to_end(text)
                    results[index] = cached
                elif text not in missing:
                    missing.append(text)

        def finish(mapping: dict[str, str]) -> list[str]:
            return [
                result if result is not None else mapping.get(cleaned[index], cleaned[index])
                for index, result in enumerate(results)
            ]

        if not missing:
            return finish({})

        key = self._api_key()
        if not key:
            raise TranslationError("Thiếu Gemini API key để dịch query.")

        try:
            translated = self._request_batch(missing, key)
        except TranslationError as exc:
            logger.warning("batch translate failed (%s); translating individually", exc)
            translated = [self.translate(text) for text in missing]

        mapping = dict(zip(missing, translated, strict=False))
        self._store(mapping)
        return finish(mapping)

    def _api_key(self) -> str | None:
        if not self._key_resolved:
            self._key = gemini_api_key(self.cfg)
            self._key_resolved = self._key is not None
        return self._key

    def _store(self, mapping: dict[str, str]) -> None:
        with self._lock:
            for text, value in mapping.items():
                if not value:
                    continue
                self._cache[text] = value
                self._cache.move_to_end(text)
                while len(self._cache) > CACHE_SIZE:
                    self._cache.popitem(last=False)

    def _request_batch(self, texts: list[str], key: str) -> list[str]:
        raw = self._request(
            json.dumps(texts, ensure_ascii=False),
            key,
            system=BATCH_SYSTEM_PROMPT,
        ).strip()
        if raw.startswith("```"):
            raw = raw.strip("`").strip()
            if raw.startswith("json"):
                raw = raw[4:].strip()
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise TranslationError("Gemini trả về danh sách dịch không phải JSON") from exc
        if not isinstance(parsed, list) or len(parsed) != len(texts):
            raise TranslationError("Gemini trả về danh sách dịch sai độ dài")
        result = [str(item).strip() for item in parsed]
        if any(not item for item in result):
            raise TranslationError("Gemini trả về bản dịch rỗng")
        return result

    def _request(self, text: str, key: str, system: str = SYSTEM_PROMPT) -> str:
        payload = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": text}]}],
            "generationConfig": {
                "temperature": 0.0,
                "maxOutputTokens": MAX_OUTPUT_TOKENS,
            },
        }
        raw = self._post(payload, key)

        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise TranslationError("Gemini trả về dữ liệu không phải JSON") from exc

        candidates = data.get("candidates") or []
        if not candidates:
            reason = (data.get("promptFeedback") or {}).get("blockReason")
            raise TranslationError(f"Gemini không trả về kết quả ({reason or 'empty'})")

        parts = ((candidates[0].get("content") or {}).get("parts")) or []
        translated = "".join(
            str(part.get("text", "")) for part in parts if isinstance(part, dict)
        )
        if not translated.strip():
            raise TranslationError("Gemini trả về bản dịch rỗng")
        return translated

    def _post(self, payload: dict, key: str) -> bytes:
        path = f"/models/{self.cfg.translate.model}:generateContent"
        body = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json", "x-goog-api-key": key}

        last_error: Exception | None = None
        for attempt in range(MAX_ATTEMPTS):
            try:
                status, raw = self._pool.post(path, body, headers)
            except (OSError, http.client.HTTPException) as exc:
                last_error = exc
                self._pool.reset()
                if attempt < MAX_ATTEMPTS - 1:
                    time.sleep(0.4 * (attempt + 1))
                    continue
                raise TranslationError(f"Không kết nối được Gemini: {exc}") from exc

            if status == 200:
                return raw
            if status in {429, 503} and attempt < MAX_ATTEMPTS - 1:
                time.sleep(1.5 * (attempt + 1))
                continue
            detail = raw.decode("utf-8", errors="replace")[:300]
            raise TranslationError(f"Gemini HTTP {status}: {detail}")

        raise TranslationError(f"Không kết nối được Gemini: {last_error}")


def _key_from_file(cfg: AppConfig) -> str | None:
    path = cfg.state_root / "gemini_api_key"
    if not path.is_file():
        return None
    value = path.read_text(encoding="utf-8").strip()
    return value or None
