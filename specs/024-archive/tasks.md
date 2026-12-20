# 024 · Задачі

Кожна задача: тест першим (червоний) → код (зелений) → `pytest -q` для всього набору.
Задачі з `[P]` незалежні й можуть іти паралельно.

- [x] **T1** Міграція `jobs.archived_at`, `Job.archived_at`, `Database.list()` без архіву,
  `archived_jobs()`/`archived_artifact_ids()`/`job_artifacts()`/`set_archived()` — AC: ARC-AC11 — тест:
  `tests/test_archive.py::ArchiveTests::test_migration_adds_archived_at`
- [x] **T2** Дія `archive`: перевірка шляхів, видалення аудіо/`.part`/відео/превʼю, `archived_at`,
  `audio_deleted=1`, `video=NULL`, збереження історії — AC: ARC-AC1, ARC-AC8 — тести:
  `test_archive_deletes_files_and_keeps_history`, `test_archive_never_deletes_outside_managed_dirs`
- [x] **T3** Приховування архівних задач з `/api/state`, `/api/overview`, `/api/groups`,
  `/api/groups/<key>/jobs`, `/api/jobs`; `GET /api/archive` — AC: ARC-AC2 — тест:
  `test_archived_job_hidden_from_queue_and_listed_in_archive`
- [x] **T4** Синк: `SyncReport.archived`, пропуск у `_one`, виняток у `_reconcile_artifacts`,
  `report_json`, CLI — AC: ARC-AC3..AC5 — тести: `test_sync_skips_archived_artifact`,
  `test_sync_does_not_mark_archived_missing`, `test_new_artifact_of_same_notebook_still_syncs`
- [x] **T5** `unarchive`: зняття `archived_at`/`audio_deleted`, повернення в активні вигляди,
  наступний синк качає аудіо — AC: ARC-AC6 — тест: `test_unarchive_returns_job_and_next_sync_downloads`
- [x] **T6** Ідемпотентність `archive`/`unarchive`; заборона інших дій над архівною задачею —
  AC: ARC-AC7 — тест: `test_archive_and_unarchive_are_idempotent`
- [x] **T7** Сторінка `/archive` (id аудіо, id відео, посилання, кнопка «Розархівувати») і
  посилання «Архів» на головній та сторінці ноутбуків — AC: ARC-AC9 — тест:
  `test_archive_page_markup`
- [x] **T8** Демон і `run`/`watch` не беруть архівні задачі — AC: ARC-AC10 — тест:
  `test_daemon_and_pipeline_ignore_archived`
- [x] **T9** Оновити README (сторінка «Архів»), реєстр у `specs/README.md`, статус спеки →
  implemented; повний `pytest -q`.

### v1.1 — архів ноутбука

- [x] **T10** Міграція `notebooks.archived_at`, `set_notebook_archived()`,
  `archived_notebook_ids()`, `jobs_for_notebook(include_archived=True)` — AC: ARC-AC17
- [x] **T11** `POST /api/notebooks/<id>/archive|unarchive`; архів усіх задач із попередньою
  перевіркою шляхів; приховування ноутбука з `/api/groups`, `/api/notebooks`, групових API;
  заборона `unarchive` задачі архівного ноутбука — AC: ARC-AC12, ARC-AC15, ARC-AC16
- [x] **T12** Синк: `SyncReport.archived_notebooks`, фільтр remote до `api.audio()`, виняток у
  `_reconcile_notebooks`, `report_json`, CLI — AC: ARC-AC13
- [x] **T13** `GET /api/archive` → `groups[]`; сторінка `/archive` малює папки й кнопки
  «Розархівувати ноутбук»; кнопка «Архівувати ноутбук» на групі головної — AC: ARC-AC14
- [x] **T14** Оновити README, реєстр, статус спеки; повний `pytest -q`
