# 019 · Задачі

Кожна задача: тест першим (червоний) → код (зелений) → `pytest -q` для всього набору.

- [x] **T1** `_has_transcript` з фолбеком на `workspace/<slug>/transcript.json`; `transcribe --missing`, `--limit`, `--dry-run` — AC: TR-AC1..AC4 — тести: `test_transcript_backfill.py::test_missing_transcribes_all_statuses`, `test_missing_dry_run_touches_nothing`, `test_missing_limit`, `test_missing_skips_without_audio`
- [x] **T2** `Pipeline.describe` перевіряє повний sidecar до транскрипції й транскрибує за будь-якого статусу — AC: TR-AC5, TR-AC6 — тести: `test_describe_transcribes_rendered_job`, `test_describe_complete_sidecar_does_not_transcribe`
- [x] **T3** [P] Тести й повідомлення про збереження транскрипту/субтитрів після видалення аудіо та відео — AC: TR-AC7, TR-AC8 — тести: `test_file_cleanup.py::test_delete_audio_keeps_transcript`, `test_delete_video_keeps_transcript`
- [x] **T4** [P] Веб-UI: кнопка «Згенерувати опис», підказка, недоступність без джерела, журнал етапів — AC: TR-AC9, TR-AC10 — тести: `test_webui.py::test_page_has_generate_description_button`, `test_describe_action_uses_transcript_without_audio`
- [x] **T5** Docs: README, `docs/07_COMMANDS.md`, реєстр `specs/README.md`, статус → implemented
- [x] **T6** Повний `pytest -q`; ручна перевірка `transcribe --missing --dry-run` на реальній БД
