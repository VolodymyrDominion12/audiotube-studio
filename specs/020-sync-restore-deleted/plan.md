# 020 · План реалізації

**Спека:** [spec.md](spec.md) (implemented)

## 1. Підхід

`SyncService._one` уже має гілку `row["audio_deleted"]` → `deleted`/skip. Додаємо явний
параметр `restore_deleted`, який:
- для `audio_deleted=1` з відсутнім файлом продовжує звичайний download;
- для `audio_deleted=1` з наявним файлом лише знімає прапорець;
- у dry-run показує план і не змінює ні файлів, ні БД.

`save_artifact` уже скидає `audio_deleted` під час успішного завантаження. Для випадку
«файл уже є» додаємо `Database.set_artifact_audio_deleted`.

## 2. Зміни по модулях

| Модуль | Зміна | Вимоги |
|--------|-------|--------|
| `audiotube/sync.py` | `run(..., restore_deleted=False)`, `_run`, `_one`; `SyncReport.recovered` | R1–R5 |
| `audiotube/db.py` | `set_artifact_audio_deleted(artifact_id, deleted=False)` | R2 |
| `audiotube/cli.py` | `sync --restore-deleted`/`--with-deleted`, підсумок `recovered` | R4, R5 |
| `tests/test_file_cleanup.py` | AC1–AC6 | R1–R7 |
| `tests/test_sync.py` | парсер прапорців | R7 |
| `README.md`, `docs/07_COMMANDS.md`, `specs/README.md` | документація й реєстр | R7 |

## 3. Дані

Міграцій немає: використовується наявна `artifacts.audio_deleted`.
`save_artifact` уже виставляє `audio_deleted=0` в UPSERT.

## 4. Ризики й відкат

- **Масове відновлення** — `--limit` і `max_per_run`; dry-run показує кількість.
- **Місце на диску** — відновлені аудіо лишаються, поки їх не видалять знову; у документації
  попередження.
- **Випадкове відновлення** — лише явний прапорець; демон і веб-UI його не передають.
- **Відкат** — прибрати прапорець; дані не мігрують.

## 5. Тести

`FakeAdapter` з `test_sync.py`; без мережі, FFmpeg і Whisper. Перевіряємо файл, прапорець,
`report.recovered`, `jobs`/YAML, dry-run, limit і видимість для `transcribe --missing`.
