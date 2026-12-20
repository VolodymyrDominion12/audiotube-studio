# 024 · План реалізації

**Спека:** [spec.md](spec.md) (approved)

## 1. Підхід

Архів — це прапорець `jobs.archived_at` плюс ті самі локальні видалення, що вже є в spec 014.
`WebApp._archive` спершу перевіряє всі наявні файли на належність `inbox/`/`output/`, потім
видаляє їх, потім однією транзакцією ставить `archived_at`, `video=NULL` і
`artifacts.audio_deleted=1`. `unarchive` робить зворотне: знімає `archived_at` і
`audio_deleted`, не завантажуючи файлів.

Активні вигляди (черга, пошук, групи, демон, CLI, конвеєр) відсікаються в `Database.list()`
за замовчуванням; `jobs_for_notebook()` — тим самим фільтром. `SyncService` отримує набір
`archived_artifact_ids()` і пропускає ці артефакти до будь-яких перевірок, зокрема до звірки
`missing`/`restored`, тому NotebookLM для них не турбуємо.

Відкинута альтернатива — новий статус `archived`: статус описує етап конвеєра, а архів
ортогональний (опублікована задача лишається `uploaded`, але ховається).

## 2. Зміни по модулях

| Модуль | Зміна | Вимоги |
|--------|-------|--------|
| `audiotube/db.py` | `jobs.archived_at` у схемі й міграції; `Job.archived_at`; `list(include_archived=False)`, `jobs_for_notebook` без архіву; `archived_jobs()`, `archived_artifact_ids()`, `job_artifacts()`, `set_archived()` | ARC-R3, R4, R9, R10 |
| `audiotube/webui.py` | `job_json.archived`; дії `archive`/`unarchive`; `GET /api/archive`, сторінка `/archive`; кнопка «Архівувати», посилання «Архів»; `report_json.archived`, підсумок | ARC-R1..R3, R6..R9 |
| `audiotube/sync.py` | `SyncReport.archived`; пропуск архівних артефактів у `_one`; виняток для них у `_reconcile_artifacts` | ARC-R5 |
| `audiotube/cli.py` | рядок `□` і підсумок `в архіві: N` у `sync` | ARC-R5 |
| `tests/test_archive.py` | тести на всі AC | ARC-AC1..AC11 |

## 3. Дані

```sql
ALTER TABLE jobs ADD COLUMN archived_at TEXT;   -- NULL = активна
```

Міграція — через наявний `Database._migrate` (`_MIGRATIONS["archived_at"] = "TEXT"`).
Нових ключів `config.yaml` немає. `artifacts.audio_deleted` уже існує з spec 014.

## 4. Ризики й відкат

- **Приховані задачі в старих API.** `db.list()` без архіву змінює вибірку для всіх викликів;
  тести й ручні сценарії перевіряють, що активні задачі поводяться як раніше. Відкат —
  повернути `db.list()` до всіх рядків і додати фільтри в кожному місці.
- **Втрата локальних файлів.** Як і spec 014, спершу перевіряємо всі шляхи й лише потім
  видаляємо; поза керованими теками — 400 без змін у БД.
- **Артефакт зник із NotebookLM.** Звірка `missing`/`restored` виключає архівні id, інакше
  запис став би `missing` і після розархівації поводився б непередбачувано.
- **Розархівація без `repair_missing`.** Аудіо не повернеться, доки автор не увімкне
  `repair_missing` або не запустить `sync --restore-deleted`; це описано в повідомленні UI.

## 5. v1.1 — архів цілого ноутбука

`notebooks.archived_at` — незалежний прапорець ноутбука. `POST /api/notebooks/<id>/archive`
спершу збирає всі активні задачі ноутбука й перевіряє шляхи їхніх аудіо/відео, потім архівує
кожну задачу наявним `_archive`, і лише після цього ставить `notebooks.archived_at`. Так
помилка одного шляху не лишає ноутбук наполовину заархівованим.

`groups()` і `notebook_stats()` фільтрують `archived_at IS NULL`, а `start_notebook_sync`,
`notebook_sync`, `group_jobs` і `notebook` повертають 404/400 для архівного ноутбука.
`SyncService` фільтрує архівні ноутбуки зі списку remote до `_reconcile_notebooks` і до
`api.audio()`, тому NotebookLM для них не турбуємо; `_reconcile_notebooks` також їх пропускає.

`GET /api/archive` додає `groups[]`: папка ноутбука з `archived`/`archived_at`, навіть якщо
в ній один запис. Сторінка `/archive` малює папки; для архівного ноутбука — одна кнопка
«Розархівувати ноутбук», для активної папки — кнопки окремих записів. `unarchive` окремої
задачі з архівного ноутбука заборонено, доки ноутбук не розархівовано.

Розархівація ноутбука знімає `notebooks.archived_at` і повертає всі його задачі
(`jobs.archived_at=NULL`, `audio_deleted=0`), не завантажуючи аудіо; це робить наступний `sync`.
