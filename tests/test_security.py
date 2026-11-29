"""Тесты безопасности плагина MAX (без сети, без токена).

Проверяют то, что нельзя проверить «на глаз»:
- бот-токен не уходит на чужие домены;
- скачивание по URL не ходит в private/loopback/link-local (SSRF);
- отправка локального файла не отдаёт credentials;
- код pairing не предсказуем, не логируется и лимитируется по попыткам;
- имя файла и токен вложения разбираются безопасно.

Запуск: python -m unittest discover -s tests -v
Требуется установленный Hermes (модуль gateway) для части тестов адаптера.
"""
import asyncio
import io
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

try:  # в контейнере пакет подключается как maxpkg
    from maxpkg import pairing as max_pairing  # type: ignore
    from maxpkg import security as max_security  # type: ignore
    from maxpkg import upload as max_upload  # type: ignore
except ImportError:  # локальный запуск из repo/
    import pairing as max_pairing  # type: ignore
    import security as max_security  # type: ignore
    import upload as max_upload  # type: ignore

try:  # адаптер требует установленный Hermes (gateway)
    from maxpkg import adapter as max_adapter  # type: ignore
except ImportError:
    try:
        import adapter as max_adapter  # type: ignore
    except ImportError:
        max_adapter = None  # type: ignore


needs_gateway = unittest.skipUnless(
    max_adapter is not None,
    "нужен установленный gateway (Hermes)",
)


class TestTokenHosts(unittest.TestCase):
    def test_max_hosts_allowed(self):
        for host in ("platform-api2.max.ru", "platform-api.max.ru", "iu.oneme.ru",
                     "omu.okcdn.ru", "max.ru", "a.b.max.ru"):
            self.assertTrue(max_security.host_allows_token(host), host)

    def test_foreign_hosts_denied(self):
        for host in ("evil.com", "max.ru.evil.com", "oneme.ru.attacker.net",
                     "localhost", "127.0.0.1", "169.254.169.254", "", None):
            self.assertFalse(max_security.host_allows_token(host), host)


class TestSsrfGuard(unittest.TestCase):
    def test_blocks_non_http(self):
        for url in ("file:///etc/passwd", "ftp://example.com/x", "gopher://x", "data:text/plain,x"):
            self.assertNotEqual(max_security.validate_remote_url(url), "", url)

    def test_blocks_private_and_metadata(self):
        for url in (
            "http://127.0.0.1/secret",
            "http://localhost:8771/s/fin-memory",
            "http://10.0.0.5/x",
            "http://192.168.0.2/x",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]/x",
            "http://0.0.0.0/x",
        ):
            self.assertNotEqual(max_security.validate_remote_url(url), "", url)

    def test_allows_public_https(self):
        for url in ("https://platform-api2.max.ru/messages", "https://iu.oneme.ru/uploadImage?x=1"):
            self.assertEqual(max_security.validate_remote_url(url), "", url)


class TestLocalFileEgress(unittest.TestCase):
    _registered = False

    @classmethod
    def _ensure_platform(cls):
        if cls._registered:
            return
        from gateway.platform_registry import PlatformEntry, platform_registry

        class Ctx:
            def register_platform(self, name, label, adapter_factory, check_fn, **kw):
                platform_registry.register(
                    PlatformEntry(
                        name=name, label=label, adapter_factory=adapter_factory,
                        check_fn=check_fn, **kw,
                    )
                )

            def register_tool(self, **kw):
                return None

        max_adapter.register(Ctx())
        cls._registered = True

    def _adapter(self):
        from gateway.config import PlatformConfig
        self._ensure_platform()
        cfg = PlatformConfig(enabled=True, extra={"token": "dummy"})
        return max_adapter.MAXAdapter(cfg)

    @needs_gateway
    def test_denies_hermes_credentials(self):
        home = Path(os.path.expanduser("~"))
        secrets_dir = home / ".hermes"
        secrets_dir.mkdir(exist_ok=True)
        for name in ("auth.json", ".env"):
            target = secrets_dir / name
            target.write_text("SECRET=1", encoding="utf-8")
            try:
                self.assertIsNone(self._adapter()._safe_media_path(str(target)), name)
            finally:
                target.unlink(missing_ok=True)

    @needs_gateway
    def test_denies_ssh_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / ".ssh" / "id_rsa"
            key.parent.mkdir()
            key.write_text("PRIVATE", encoding="utf-8")
            self.assertIsNone(self._adapter()._safe_media_path(str(key)))

    @needs_gateway
    def test_allows_regular_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            doc = Path(tmp) / "report.pdf"
            doc.write_bytes(b"%PDF-1.4 test")
            self.assertIsNotNone(self._adapter()._safe_media_path(str(doc)))

    @needs_gateway
    def test_send_media_denied_returns_result(self):
        adapter = self._adapter()
        adapter._session = object()  # дальше проверки пути не дойдёт
        res = asyncio.run(adapter.send_media("1", "/etc/shadow", "file"))
        self.assertFalse(res.success)
        self.assertIn("не разрешён", res.error or "")


class TestPairingSecret(unittest.TestCase):
    def test_code_not_in_logs(self):
        store = max_pairing.PairingStore()
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        logger = max_pairing.logger
        old_level = logger.level
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        try:
            pending = store.register("42", "42", "User")
            out = stream.getvalue()
            self.assertNotIn(pending.code, out, "код подтверждения попал в лог")
            self.assertIn("42", out)
        finally:
            logger.removeHandler(handler)
            logger.setLevel(old_level)

    def test_attempts_limited(self):
        store = max_pairing.PairingStore()
        store.register("7", "7")
        for _ in range(max_pairing.APPROVE_MAX_ATTEMPTS):
            self.assertTrue(store.attempts_allowed("7"))
            store.note_attempt("7")
        self.assertFalse(store.attempts_allowed("7"))

    def test_codes_unique_and_six_digits(self):
        store = max_pairing.PairingStore()
        codes = set()
        for i in range(50):
            pending = store.register(str(i), str(i))
            codes.add(pending.code)
            self.assertEqual(len(pending.code), max_pairing.PAIRING_CODE_LENGTH)
            self.assertTrue(pending.code.isdigit())
        self.assertEqual(len(codes), 50, "коды повторяются")


class TestUploadSafety(unittest.TestCase):
    def test_filename_truncated(self):
        name = "ф" * 400 + ".pdf"
        trimmed = max_upload.safe_filename(name)
        self.assertLessEqual(len(trimmed), max_upload.MAX_FILENAME_LIMIT)
        self.assertTrue(trimmed.endswith(".pdf"))

    def test_token_formats(self):
        self.assertEqual(max_upload.extract_upload_token({"photos": {"photoIds": {"token": "T1"}}}), "T1")
        self.assertEqual(max_upload.extract_upload_token({"fileId": 1, "token": "T2"}), "T2")
        self.assertEqual(max_upload.extract_upload_token({"url": "u", "token": "T3"}), "T3")
        self.assertEqual(max_upload.extract_upload_token({"url": "u"}), "")

    def test_upload_type_photo_mapped_to_image(self):
        self.assertEqual(max_upload.resolve_upload_type(".jpg", ""), "image")
        self.assertEqual(max_upload.resolve_upload_type("", "image/png"), "image")
        self.assertEqual(max_upload.resolve_upload_type(".exe", ""), "file")


if __name__ == "__main__":
    unittest.main()
