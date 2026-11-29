# Changelog

## 1.2.0 — 2026-11-29

Цикл тестов безопасности: закрыты утечка бот-токена, SSRF, отправка
credentials и предсказуемые коды pairing.

### Безопасность

- **Утечка бот-токена на чужой хост (критично).** `_download_attachment()`
  отправлял `Authorization: <bot token>` на любой URL, а `send_image()` /
  `send_animation()` принимают URL из ответа модели: одна инъекция в промпт —
  и токен ушёл на внешний сервер. Теперь заголовок уходит только на домены
  MAX/CDN (`security.host_allows_token`), остальные URL качаются без токена.
- **SSRF.** Скачивание по URL блокирует не-http(s) схемы, literal-IP и
  DNS-имена, ведущие в private / loopback / link-local / reserved / multicast
  (`security.validate_remote_url`), плюс потолок 100 МБ на вложение (было
  чтение всего тела в память без ограничения).
- **Отправка credentials.** `send_media()` (через него идут `send_document`,
  `send_image_file`, `send_voice`, `send_video`) проверяет путь
  `validate_media_delivery_path` Hermes и дополнительный denylist имён
  (`id_rsa`, `id_ed25519`, `auth.json`, `.env`, `credentials`, `kubeconfig` и
  т.п.). Раньше агент мог отправить `~/.hermes/config.yaml` с токенами.
- **Pairing.** Коды генерировались `random` (Mersenne Twister) → `secrets`;
  код больше не пишется в лог; добавлен лимит попыток ввода
  (5 за 10 минут на пользователя).
- **`verify_ssl=false`** теперь даёт явное предупреждение в лог.
- **Логи.** Токен вложения не печатается (только длина).

### Добавлено

- `security.py` — правила «кому можно токен» и «куда можно ходить», без
  зависимостей от Hermes (тестируются на любой машине).
- `tests/test_security.py` — 15 тестов: домены токена, SSRF (7 адресов),
  отправка credentials, pairing (код не в логе, лимит попыток,
  6 цифр, уникальность), имя файла и токены загрузки.
- CI: `py_compile` включает `security.py`, добавлен прогон тестов безопасности.

## 1.1.0 — 2026-11-29

Актуализация под MAX Bot API (изменения июля–ноября 2026) и проверка
совместимости с Hermes Agent 0.19.0 (плагинная система `gateway/platform_registry`).

### Исправлено

- **`upload.py`: отправка изображений.** MAX отдаёт токен изображения в
  вложенном поле `photos.photoIds.token`, а не в `token`. До правки
  `raw_upload()` всегда падал с «MAX API did not return upload token» на
  `type=image`. Добавлен `extract_upload_token()` (image / file / audio / video).
- **`upload.py`: имя файла.** MAX отклоняет загрузку, если имя длиннее
  200 символов (ограничение введено в ноябре 2026). Добавлен `safe_filename()`:
  имя укорачивается с сохранением расширения.
- **`upload.py`: `upload_and_send_media()`.** `chat_id` передавался в теле
  запроса; по документации это query-параметр `POST /messages?chat_id=`.
- **`adapter.py`: разбор ошибок.** С ноября 2026 часть методов MAX отвечает
  `HTTP 200` + `{"success": false, "code": "...", "message": "..."}`. Такие
  ответы считались успехом. Теперь `_api()` поднимает `RuntimeError` с полем
  `code` и пишет его в лог.

### Проверено

- Плагин регистрируется в Hermes 0.19.0: `register_platform(**kwargs)` →
  `PlatformEntry` без `TypeError` (включая `standalone_sender_fn`,
  `env_enablement_fn`, `apply_yaml_config_fn`), `register_tool` для
  `image_generate` совпадает по сигнатуре.
- Все абстрактные методы `BasePlatformAdapter` (`connect`, `disconnect`,
  `send`, `get_chat_info`) реализованы; поля `MessageEvent`/`SessionSource`
  совпадают с 0.19.0.
- `send()` без соединения возвращает `SendResult(success=False)`, а не падает.
- Домен `platform-api2.max.ru` и заголовок `Authorization` актуальны.

### Известные ограничения (в бэклоге продукта)

- Только Long Polling. С 2026 платформа прямо указывает: Long Polling не
  предназначен для production (лимиты скорости и срок хранения событий) —
  нужен режим Webhook (`POST /subscriptions`, `X-Max-Bot-Api-Secret`).
- Нет установки команд бота через `PATCH /me/commands` (метод с июля 2026).
- Событие `bot_admin_permissions_changed` (октябрь 2026, только Webhook)
  не обрабатывается.

## 1.0.0 — 2026-08-24

Первый публичный релиз: адаптер `max-platform` для Hermes Agent (long polling,
текст, медиа в обе стороны, pairing 6-значным кодом, групповые чаты,
опциональная подмена `image_generate` на qwen-image).
