from __future__ import annotations

import json

import pytest

import ir.search.translate as translate_module
from ir.config import AppConfig, TranslateConfig
from ir.search.translate import GeminiTranslator, TranslationError, gemini_api_key


class _Response:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self.status = status
        self._raw = json.dumps(payload).encode("utf-8")
        self.will_close = False

    def read(self) -> bytes:
        return self._raw


class _FakePool:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[bytes] = []

    def post(self, path, body, headers):
        self.calls.append(body)
        result = self.handler(body)
        if isinstance(result, Exception):
            raise result
        if isinstance(result, _Response):
            return result.status, result._raw
        return result

    def reset(self) -> None:
        pass


def _cfg(tmp_path, **kwargs) -> AppConfig:
    return AppConfig(
        artifacts_dir=tmp_path / "artifacts",
        translate=TranslateConfig(**kwargs),
    )


def _translator(tmp_path, handler, **kwargs) -> GeminiTranslator:
    translator = GeminiTranslator(_cfg(tmp_path, **kwargs))
    translator._pool = _FakePool(handler)
    return translator


def _text_response(text: str) -> _Response:
    return _Response({"candidates": [{"content": {"parts": [{"text": text}]}}]})


def test_disabled_raises(tmp_path) -> None:
    translator = GeminiTranslator(_cfg(tmp_path, enabled=False))
    with pytest.raises(TranslationError):
        translator.translate("  người đàn ông  ")


def test_missing_key_raises(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    translator = GeminiTranslator(_cfg(tmp_path))
    with pytest.raises(TranslationError):
        translator.translate("người đàn ông")


def test_translate_many_uses_one_batch_call(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    def handler(body):
        return _text_response(json.dumps(["a man", "audience", "clapping"]))

    translator = _translator(tmp_path, handler)
    result = translator.translate_many(["một người đàn ông", "khán giả", "vỗ tay"])
    assert result == ["a man", "audience", "clapping"]
    assert len(translator._pool.calls) == 1


def test_translates_vietnamese_and_caches(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    translator = _translator(tmp_path, lambda body: _text_response(" a man speaking "))
    assert translator.translate("một người đàn ông đang nói") == "a man speaking"
    assert translator.translate("một người đàn ông đang nói") == "a man speaking"
    assert len(translator._pool.calls) == 1
    sent = json.loads(translator._pool.calls[0])
    assert sent["contents"][0]["parts"][0]["text"] == "một người đàn ông đang nói"


def test_api_key_from_file(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    cfg = _cfg(tmp_path)
    cfg.state_root.mkdir(parents=True)
    (cfg.state_root / "gemini_api_key").write_text("file-key\n", encoding="utf-8")

    assert gemini_api_key(cfg) == "file-key"


def test_http_error_raises_translation_error(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    translator = _translator(
        tmp_path, lambda body: (400, b'{"error": "bad"}')
    )

    with pytest.raises(TranslationError):
        translator.translate("xin chào")


def test_blocked_response_raises_translation_error(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    translator = _translator(
        tmp_path, lambda body: _Response({"promptFeedback": {"blockReason": "SAFETY"}})
    )

    with pytest.raises(TranslationError):
        translator.translate("xin chào")


def test_retries_rate_limit_then_succeeds(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(translate_module.time, "sleep", lambda _seconds: None)

    calls = {"n": 0}

    def handler(body):
        calls["n"] += 1
        if calls["n"] == 1:
            return (429, b"rate limited")
        return _text_response("a man")

    translator = _translator(tmp_path, handler)
    assert translator.translate("một người đàn ông") == "a man"
    assert calls["n"] == 2


def test_reconnects_after_connection_error(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(translate_module.time, "sleep", lambda _seconds: None)

    calls = {"n": 0}

    def handler(body):
        calls["n"] += 1
        if calls["n"] == 1:
            return ConnectionResetError("stale keep-alive")
        return _text_response("a man")

    translator = _translator(tmp_path, handler)
    assert translator.translate("một người đàn ông") == "a man"
    assert calls["n"] == 2


def test_http_pool_reuses_connection(monkeypatch) -> None:
    created: list[object] = []

    class _Conn:
        def __init__(self, *args, **kwargs) -> None:
            created.append(self)
            self.requests = 0

        def request(self, *args, **kwargs) -> None:
            self.requests += 1

        def getresponse(self):
            return _Response({"candidates": []})

        def close(self) -> None:
            pass

    monkeypatch.setattr(
        translate_module.http.client, "HTTPSConnection", _Conn
    )

    pool = translate_module._HttpPool("https://example.test/v1beta", 5.0)
    pool.post("/models/x:generateContent", b"{}", {})
    pool.post("/models/x:generateContent", b"{}", {})

    assert len(created) == 1
    assert created[0].requests == 2
