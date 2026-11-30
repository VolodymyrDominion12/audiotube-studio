# 020 · Задачі

Кожна задача: тест першим (червоний) → код (зелений) → `pytest -q` для всього набору.

- [x] **T1** `SyncService.run(restore_deleted=...)`, `_run`, `_one`; `SyncReport.recovered`; `db.set_artifact_audio_deleted` — AC: SYNC-RESTORE-AC1..AC3 — тести: `test_file_cleanup.py::test_sync_restore_deleted_downloads`, `test_sync_restore_deleted_dry_run`, `test_sync_restore_deleted_existing_file_clears_flag`
- [x] **T2** `sync --restore-deleted`/`--with-deleted` + підсумок CLI; без прапорця behavior без змін — AC: SYNC-RESTORE-AC1..AC5 — тести: `test_sync_restore_deleted_limit`, `test_sync.py::test_parser_restore_deleted`
- [x] **T3** Після відновлення задача видима для `transcribe --missing` — AC: SYNC-RESTORE-AC6 — тест: `test_restored_audio_is_visible_to_transcribe_missing`
- [x] **T4** Docs: README, `docs/07_COMMANDS.md`, реєстр `specs/README.md`, статус → implemented
- [x] **T5** Повний `pytest -q`; ручна перевірка `sync --restore-deleted --dry-run` на реальній БД
