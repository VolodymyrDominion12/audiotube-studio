# 020 · Повторне завантаження видалених аудіо

**Статус:** implemented · **Версія:** 1.0 · **Дата:** 2026-11-30
**Залежить від:** 001 (sync), 014 (видалення аудіо), 019 (транскрипт)
**Модулі:** `sync.py`, `db.py`, `cli.py`

## 1. Проблема

Після публікації відео аудіо часто видаляють через веб-UI (`audio_deleted=1`). `sync` за
spec 014 більше ніколи його не качає — навіть `--force`. Але для генерації опису потрібен
`transcript.json`, а якщо транскрипту немає, потрібне саме аудіо. Зараз єдиний шлях —
вручну натиснути «Відновити аудіо» для кожного переказу й потім знову запустити синк.

## 2. User stories

- **US1** Як автор, я хочу однією командою повернути аудіо всіх переказів, які були видалені
  після публікації, щоб згенерувати для них описи.
- **US2** Як автор, я не хочу випадково повертати видалені аудіо звичайним `sync` або демоном.
- **US3** Як обережний автор, я хочу бачити план (`--dry-run`) і кількість відновлених файлів.

## 3. Поза межами

- Автоматичне видалення аудіо після генерації опису.
- Відновлення відеофайлів або повторна публікація на YouTube.
- Зміна поведінки `restore_audio` для однієї задачі (spec 014) і демона.

## 4. Функціональні вимоги

| ID | Вимога |
|----|--------|
| SYNC-RESTORE-R1 | `audiotube sync --restore-deleted` (аліас `--with-deleted`) МУСИТЬ завантажувати артефакти з `audio_deleted=1`, навіть якщо `repair_missing` вимкнено. |
| SYNC-RESTORE-R2 | Після успішного завантаження прапорець `audio_deleted` МУСИТЬ ставати `0`; якщо файл уже є на диску — прапорець знімається без повторного завантаження. |
| SYNC-RESTORE-R3 | `--dry-run` МУСИТЬ показувати ці артефакти як заплановані, не качати файли й не змінювати прапорці. |
| SYNC-RESTORE-R4 | `--limit N` МУСИТЬ обмежувати кількість завантажень (разом зі звичайними новими); `SyncReport.recovered` і підсумок CLI МУСЯТЬ показувати кількість відновлених видалених аудіо. |
| SYNC-RESTORE-R5 | Без прапорця `sync`, демон і веб-UI МУСЯТЬ поводитись як раніше: видалені аудіо не качаються, лічильник `deleted` зберігається. |
| SYNC-RESTORE-R6 | Наявні YAML, `jobs`, `video_id`, `uploads` і зв'язок `artifacts.job_id` МУСЯТЬ зберігатися; `_write_sidecar` не перезаписує існуючий YAML. |
| SYNC-RESTORE-R7 | Після відновлення задача МУСИТЬ знову потрапляти в `transcribe --missing` (spec 019) і в кнопку «Згенерувати опис». |

## 5. Нефункціональні вимоги

- Один процес, послідовні завантаження; `--limit` і `max_per_run` діють як для нових файлів.
- Помилка одного артефакту не зупиняє решту; `.part` прибирається.
- Жодних звернень до YouTube чи LLM.
- Повідомлення CLI й документація українською.

## 6. Інтерфейси

```bash
audiotube sync --restore-deleted --dry-run
audiotube sync --restore-deleted --limit 5
audiotube sync --restore-deleted
audiotube sync --with-deleted --notebook Docker
```

`SyncReport.recovered` — кількість відновлених видалених артефактів (у dry-run — запланованих).

## 7. Критерії приймання

| ID | Given / When / Then | Тест |
|----|---------------------|------|
| SYNC-RESTORE-AC1 | **Given** аудіо видалено **When** `sync --restore-deleted` **Then** файл скачано, `audio_deleted=0`, `recovered=1`, `jobs` і YAML збережені | `test_file_cleanup.py::FileCleanupTests::test_sync_restore_deleted_downloads` |
| SYNC-RESTORE-AC2 | **Given** аудіо видалено **When** `--restore-deleted --dry-run` **Then** файлу немає, прапорець 1, `planned=1`/`recovered=1` | `test_file_cleanup.py::FileCleanupTests::test_sync_restore_deleted_dry_run` |
| SYNC-RESTORE-AC3 | **Given** `audio_deleted=1`, але файл уже на диску **When** `sync --restore-deleted` **Then** повторного завантаження немає, прапорець 0 | `test_file_cleanup.py::FileCleanupTests::test_sync_restore_deleted_existing_file_clears_flag` |
| SYNC-RESTORE-AC4 | **Given** аудіо видалено **When** звичайний `sync` **Then** `deleted=1`, файл не качається | `test_file_cleanup.py::FileCleanupTests::test_sync_does_not_redownload_deleted_audio` |
| SYNC-RESTORE-AC5 | **Given** 3 видалені аудіо **When** `--restore-deleted --limit 2` **Then** скачано 2, третій лишається видаленим | `test_file_cleanup.py::FileCleanupTests::test_sync_restore_deleted_limit` |
| SYNC-RESTORE-AC6 | **Given** задача після відновлення **When** `transcribe --missing --dry-run` **Then** вона є в плані | `test_file_cleanup.py::FileCleanupTests::test_restored_audio_is_visible_to_transcribe_missing` |
| SYNC-RESTORE-AC7 | прапорці `--restore-deleted`/`--with-deleted` доступні в CLI | `test_sync.py::SyncTests::test_parser_restore_deleted` |

## 8. Відповідність конституції

- **I** — синк без LLM, детермінований код.
- **II** — прапорці й історія в SQLite; `save_artifact` скидає `audio_deleted`.
- **III** — повторний запуск без нових видалених артефактів нічого не качає; наявний файл
  лише знімає прапорець.
- **IV** — YAML, задача й історія YouTube не змінюються; файл спершу `.part`, потім
  атомарний `os.replace`.
- **V** — NotebookLM лише через `Adapter`.
- **VI** — `--dry-run`; жодних зовнішніх записів, крім NotebookLM-завантаження.
- **VII** — тести без мережі й FFmpeg (`FakeAdapter`, `_probe` не потрібен).
- **VIII** — локальні бекенди за замовчуванням.
- **IX** — повідомлення й документація українською.

## 9. Відкриті питання

Немає. Прапорець явний і не вмикається автоматично; після відновлення аудіо лишається на
диску, поки його знову не видалять через UI.
