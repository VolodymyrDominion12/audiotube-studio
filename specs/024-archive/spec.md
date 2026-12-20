# 024 · Архівація записів і ноутбуків

**Статус:** implemented · **Версія:** 1.1 · **Дата:** 2026-12-09
**Залежить від:** 001, 008, 011, 014, 017, 020 · **Модулі:** `db.py`, `sync.py`, `webui.py`, `daemon.py`, `cli.py`

## 1. Проблема

Після публікації запис більше не потрібен у робочій черзі, але його аудіо й `.mp4` далі
займають місце. «Видалити аудіо» і «Видалити відео» — дві окремі дії, після яких задача все
одно лишається в черзі, а `sync` щоразу перевіряє її артефакт у NotebookLM. Потрібна одна дія
«Архівувати»: прибрати локальні файли, сховати запис із робочих екранів і синку, але зберегти
історію — ноутбук, id аудіо, id відео та посилання на YouTube — доки автор не розархівує запис.

Ноутбук може містити десятки завершених записів. Прибирати їх по одному довго, а сам ноутбук
після цього все одно лишається на головній сторінці й у синку. Потрібна дія **«Архівувати
ноутбук»**: вона архівує всі його записи, ховає ноутбук зі сторінки задач і зі списку
`/notebooks`, а в архіві показує його як папку — навіть якщо в ній лише один запис.

## 2. User stories

- **US1** Як автор, я хочу однією кнопкою заархівувати готовий запис, щоб звільнити місце, не
  втративши історію публікації.
- **US2** Як автор, я не хочу, щоб `sync`, демон і конвеєр чіпали заархівований запис або
  зверталися до його аудіо в NotebookLM, поки я сам його не розархівую.
- **US3** Як автор, я хочу бачити на окремій сторінці «Архів» ноутбук, id аудіо, id відео та
  посилання на YouTube для кожного заархівованого запису.
- **US4** Як автор, я хочу розархівувати запис із тієї самої сторінки; після цього запис
  повертається в чергу, а аудіо завантажується наступним синком.
- **US5** Як обережний автор, я хочу, щоб архівація не чіпала файли поза `inbox/` та
  `output/` і не видаляла транскрипт, субтитри, YAML чи обкладинку.
- **US6** Як автор, я хочу заархівувати весь ноутбук однією кнопкою, щоб він зник зі сторінки
  задач і зі списку ноутбуків, а всі його записи прибралися з диска.
- **US7** Як автор, я хочу бачити в архіві папку ноутбука, навіть якщо в ній заархівовано лише
  один запис, і мати там кнопку «Розархівувати ноутбук».
- **US8** Як автор, я не хочу, щоб `sync` звертався до заархівованого ноутбука в NotebookLM,
  доки я не розархівую його.

## 3. Поза межами

- Видалення рядків `jobs`, `artifacts`, `notebooks`, `uploads` або самої папки ноутбука.
- Видалення `transcript.json`, `subtitles.srt`, YAML-метаданих і `*.jpg`.
- Будь-які зміни в NotebookLM або YouTube (видалення переказів/відео, зміна приватності).
- Автоматичні політики архівації («через N днів»), вибір кількох ноутбуків, кошик і остаточне
  видалення.
- Архівація групи «Без ноутбука» як ноутбука: там немає `notebooks.id`, тому доступний лише
  архів окремих записів.
- Негайне повторне завантаження аудіо під час `unarchive`: це робить наступний `sync`.

## 4. Функціональні вимоги

| ID | Вимога |
|----|--------|
| ARC-R1 | Веб-UI МУСИТЬ давати на картці активної задачі дію «Архівувати» з підтвердженням, що пояснює видалення аудіо й відео та збереження історії. |
| ARC-R2 | `POST /api/jobs/<id>/archive` МУСИТЬ видалити `job.audio`, `job.audio + ".part"`, `job.video`, `output/<slug>.mp4` і `output/<slug>_preview.mp4` — лише в межах `inbox/` та `output/`. Якщо хоч один наявний файл лежить поза керованою текою — 400, жоден файл і жодне поле БД не змінюються. |
| ARC-R3 | Архівація МУСИТЬ встановити `jobs.archived_at`, `jobs.video=NULL` і `artifacts.audio_deleted=1` для артефактів задачі. `video_id`, `playlist_id`, `captions_id`, `status`, `uploads`, `thumbnail`, YAML, транскрипт і субтитри МУСЯТЬ лишитися без змін. |
| ARC-R4 | Заархівована задача НЕ МОЖЕ потрапляти до `GET /api/state.jobs`, лічильників `/api/overview`, `/api/groups`, `/api/groups/<key>/jobs`, пошуку `/api/jobs`, вибірок демона, `run`/`watch`, CLI-команд і `subtitles`. Виняток — `GET /api/archive` і сторінка `/archive`. |
| ARC-R5 | `SyncService` НЕ МОЖЕ завантажувати, перевіряти, позначати `missing`/`restored` або знімати `audio_deleted` для архівного артефакту — ні звичайним прогоном, ні `--force`, ні `--restore-deleted`, ні `--dry-run`. Звіт МУСИТЬ мати лічильник `archived`; CLI — рядок і підсумок для нього. Нові артефакти того самого ноутбука синкаються як звичайно. |
| ARC-R6 | `GET /api/archive` МУСИТЬ віддавати заархівовані записи з `id`, `title`, `slug`, `status`, `archived_at`, ноутбуком (`id`, `title`, `url`), списком аудіо (`audio_id`, `title`, `created_at`, `duration`, `bytes`, `state`), `video_id`, `video_url`, `playlist_id`, `captions_id`, `has_transcript`, `has_subtitles`. |
| ARC-R7 | Сторінка `/archive` МУСИТЬ показувати заархівовані записи, id аудіо, id відео й посилання на відео, а також кнопку «Розархівувати» для кожного запису. |
| ARC-R8 | `POST /api/jobs/<id>/unarchive` МУСИТЬ зняти `jobs.archived_at` і `artifacts.audio_deleted` для артефактів задачі, лишивши `video=NULL`. Аудіо під час дії НЕ завантажується; наступний `sync` МУСИТЬ перекачати його штатним `repair`, якщо `repair_missing` увімкнено. Задача повертається в усі активні вигляди. |
| ARC-R9 | Архівація й розархівація ідемпотентні: повторний виклик успішний, `archived_at` першого архіву не перезаписується, повторне зняття не падає. Усі зміни стану — лише POST; GET нічого не змінює. |
| ARC-R10 | Стара БД без колонки `jobs.archived_at` МУСИТЬ отримати її міграцією зі значенням `NULL`; наявні задачі лишаються активними. |
| ARC-R11 | Група ноутбука на головній сторінці МУСИТЬ мати кнопку «Архівувати ноутбук» з підтвердженням. `POST /api/notebooks/<id>/archive` МУСИТЬ заархівувати всі активні задачі ноутбука тим самим способом, що й ARC-R2/R3, і встановити `notebooks.archived_at`. Якщо хоч один наявний файл лежить поза керованими теками — 400 і жодних змін (спершу перевіряються шляхи всіх задач). |
| ARC-R12 | Заархівований ноутбук НЕ МОЖЕ потрапляти до `GET /api/groups`, `/api/groups/<key>/jobs` (404), `GET /api/notebooks`, `/api/notebooks/<id>` (404), `/api/state` і демона. `sync` НЕ МОЖЕ викликати `Adapter.audio()` для нього, створювати/оновлювати його папку чи позначати його артефакти `missing`/`restored` — навіть із `--force`, `--notebook <id>` і `--dry-run`. Звіт МУСИТЬ мати лічильник `archived_notebooks`. |
| ARC-R13 | `GET /api/archive` МУСИТЬ групувати записи за ноутбуком: `groups[]` з ноутбуком (`id`, `title`, `url`, `archived`, `archived_at`) і його записами. Папка ноутбука МУСИТЬ бути в архіві навіть за одного заархівованого запису. Записи без ноутбука — окрема група `__none__`. |
| ARC-R14 | Сторінка `/archive` МУСИТЬ малювати папки ноутбуків; для ноутбука з `archived=true` — кнопку «Розархівувати ноутбук», для активної папки — кнопки «Розархівувати» окремих записів. `POST /api/jobs/<id>/unarchive` для задачі заархівованого ноутбука МУСИТЬ повертати 400 з підказкою розархівувати ноутбук. |
| ARC-R15 | `POST /api/notebooks/<id>/unarchive` МУСИТЬ зняти `notebooks.archived_at`, а також `jobs.archived_at` і `artifacts.audio_deleted` для всіх задач ноутбука. Аудіо не завантажується; наступний `sync` качає його штатним `repair`. Дія ідемпотентна. |

## 5. Нефункціональні вимоги

- Один SQL-фільтр `archived_at IS NULL` для активних вибірок; архівна сторінка — окремий
  запит за `archived_at IS NOT NULL`.
- Файли спершу перевіряються всі, потім видаляються, потім фіксуються прапорці; якщо `unlink`
  упав — БД не змінюється.
- Архівація не звертається до NotebookLM, YouTube чи LLM.
- Архівація ноутбука спершу перевіряє шляхи всіх його задач і лише потім видаляє файли:
  часткового архіву ноутбука через помилку шляху бути не має.
- Архів не тримає окремих копій файлів: лише id, метадані та посилання в SQLite.
- Тести без мережі, FFmpeg, Whisper і LLM.

## 6. Інтерфейси

**БД (міграція через `Database._migrate`):**

```sql
ALTER TABLE jobs ADD COLUMN archived_at TEXT;
ALTER TABLE notebooks ADD COLUMN archived_at TEXT;
```

`archived_at IS NULL` — активна задача/ноутбук; непорожнє ISO-значення — архів. Прапорець
`artifacts.audio_deleted` (spec 014) під час архівації встановлюється, під час розархівації
знімається.

**Веб-API:**

```
POST /api/jobs/<id>/archive          # видалити локальні файли + jobs.archived_at
POST /api/jobs/<id>/unarchive        # jobs.archived_at=NULL, audio_deleted=0
POST /api/notebooks/<id>/archive     # усі активні задачі + notebooks.archived_at
POST /api/notebooks/<id>/unarchive   # notebooks.archived_at=NULL, усі задачі активні
GET  /api/archive                    # items + groups (папки ноутбуків)
GET  /archive                        # окрема сторінка «Архів»
```

`job_json` активної задачі додає `archived` і `archived_at`.

**Sync:** `SyncReport.archived` — скільки архівних артефактів пропущено; `SyncReport.archived_notebooks`
— скільки заархівованих ноутбуків пропущено повністю. У веб-звіті — `report.archived` і
`report.archived_notebooks`, у CLI — рядок `□` для артефактів і підсумки `в архіві: N` /
`архівних ноутбуків: N`.

## 7. Критерії приймання

| ID | Given / When / Then | Тест |
|----|---------------------|------|
| ARC-AC1 | **Given** аудіо, відео, превʼю й публікація **When** POST `archive` **Then** файлів немає, `archived_at` і `audio_deleted=1`, `video=NULL`, а `video_id`/`status`/`uploads`/YAML/транскрипт/субтитри/обкладинка збережені | `test_archive.py::ArchiveTests::test_archive_deletes_files_and_keeps_history` |
| ARC-AC2 | **Given** заархівована задача **When** GET `/api/state`, `/api/groups`, `/api/jobs`, `/api/overview` **Then** її немає; `GET /api/archive` віддає ноутбук, `audio_id`, `video_id` і `video_url` | `test_archive.py::ArchiveTests::test_archived_job_hidden_from_queue_and_listed_in_archive` |
| ARC-AC3 | **Given** заархівований артефакт **When** `sync`, `--force`, `--restore-deleted`, `--dry-run` **Then** файл не качається, `state` не стає `missing`, прапорець не знімається, `report.archived=1` | `test_archive.py::ArchiveTests::test_sync_skips_archived_artifact` |
| ARC-AC4 | **Given** архівний артефакт зник із NotebookLM **When** `sync` **Then** `missing=0`, стан артефакту без змін | `test_archive.py::ArchiveTests::test_sync_does_not_mark_archived_missing` |
| ARC-AC5 | **Given** у ноутбуку є новий переказ **When** `sync` **Then** новий артефакт скачується, архівний лишається архівним | `test_archive.py::ArchiveTests::test_new_artifact_of_same_notebook_still_syncs` |
| ARC-AC6 | **Given** заархівована задача **When** POST `unarchive` **Then** `archived_at=NULL`, `audio_deleted=0`, задача в `/api/state`, а наступний `sync` качає аудіо | `test_archive.py::ArchiveTests::test_unarchive_returns_job_and_next_sync_downloads` |
| ARC-AC7 | **Given** архівна задача **When** повторити `archive`/`unarchive` **Then** успіх, `archived_at` першого архіву не змінюється | `test_archive.py::ArchiveTests::test_archive_and_unarchive_are_idempotent` |
| ARC-AC8 | **Given** відео або аудіо поза `inbox/`/`output/` **When** POST `archive` **Then** 400, файли на місці, БД без змін | `test_archive.py::ArchiveTests::test_archive_never_deletes_outside_managed_dirs` |
| ARC-AC9 | **When** GET `/archive` і `/` **Then** сторінка архіву має `unarchive`/`audio_id`/`video_url`, а головна — посилання «Архів» | `test_archive.py::ArchiveTests::test_archive_page_markup` |
| ARC-AC10 | **Given** заархівована незавершена задача **When** демон і `run` планують цикл **Then** її не беруть | `test_archive.py::ArchiveTests::test_daemon_and_pipeline_ignore_archived` |
| ARC-AC11 | **Given** стара БД без `jobs.archived_at` **When** відкрити `Database` **Then** колонку додано, наявні задачі активні | `test_archive.py::ArchiveTests::test_migration_adds_archived_at` |
| ARC-AC12 | **Given** ноутбук із двома задачами й файлами **When** POST `/api/notebooks/<id>/archive` **Then** обидва записи заархівовані, файли зникли, `notebooks.archived_at` стоїть, `/api/groups` і `/api/notebooks` його не показують | `test_archive.py::ArchiveTests::test_archive_notebook_hides_it_and_archives_all_jobs` |
| ARC-AC13 | **Given** заархівований ноутбук **When** `sync`, `--force`, `--notebook <id>`, `--dry-run` **Then** `Adapter.audio()` для нього не викликається, `archived_notebooks=1`, папка й артефакти без змін | `test_archive.py::ArchiveTests::test_sync_skips_archived_notebook_completely` |
| ARC-AC14 | **Given** один заархівований запис ноутбука **When** GET `/api/archive` **Then** є папка цього ноутбука з одним записом і `archived=false` | `test_archive.py::ArchiveTests::test_archive_page_groups_single_item_under_notebook` |
| ARC-AC15 | **Given** ноутбук в архіві **When** POST `unarchive` окремої задачі **Then** 400; після POST `/api/notebooks/<id>/unarchive` усі задачі активні, наступний `sync` качає аудіо | `test_archive.py::ArchiveTests::test_unarchive_notebook_restores_jobs_and_audio` |
| ARC-AC16 | **Given** файл задачі ноутбука поза `inbox/`/`output/` **When** POST архів ноутбука **Then** 400, жодна задача не заархівована, файли на місці | `test_archive.py::ArchiveTests::test_archive_notebook_validates_all_paths_first` |
| ARC-AC17 | **Given** стара БД без `notebooks.archived_at` **When** відкрити `Database` **Then** колонку додано, наявні ноутбуки активні | `test_archive.py::ArchiveTests::test_migration_adds_notebook_archived_at` |

## 8. Відповідність конституції

- **I** — архівація детермінована, без LLM.
- **II** — стан в SQLite (`jobs.archived_at`, `notebooks.archived_at`, `artifacts.audio_deleted`),
  після рестарту той самий.
- **III** — повторні `archive`/`unarchive`/`sync` нічого не дублюють.
- **IV** — видаляються лише явно вибрані локальні аудіо/відео; історія, YAML, транскрипт,
  субтитри й обкладинка лишаються; поза керованими теками нічого не чіпаємо.
- **V** — NotebookLM не викликається під час архівації; синк архівних артефактів і ноутбуків
  не робить жодних запитів до них.
- **VI** — жодних записів у YouTube; `video_id` і посилання лише зберігаються.
- **VII** — тести без мережі, FFmpeg, Whisper і LLM.
- **IX** — інтерфейс, повідомлення й документація українською.

## 9. Рішення

- **2026-12-09:** архівуємо окремий запис, а не ноутбук: автор підтвердив, що ноутбук може
  містити інші активні записи, і вони мають далі синкатися.
- **2026-12-09 (v1.1):** додано архів цілого ноутбука. Він архівує всі активні задачі й ставить
  `notebooks.archived_at`; `sync` повністю пропускає такий ноутбук, не викликаючи `audio()`.
  Окремий архів запису лишається для випадків, коли ноутбук ще активний.
- **2026-12-09 (v1.1):** папки в архіві групуються за ноутбуком завжди, навіть за одного
  запису: автор просив бачити звичну структуру «ноутбук → записи».
- **2026-12-09 (v1.1):** розархівація ноутбука повертає всі його задачі, зокрема ті, що були
  заархівовані окремо раніше: інакше частина записів лишилася б невидимою в архівному
  ноутбуці.
- **2026-12-09:** прапорець `jobs.archived_at`, а не новий статус: архів ортогональний до
  `status` (опублікований запис лишається `uploaded`/`done`, але ховається з черги).
- **2026-12-09:** `audio_deleted=1` під час архівації переиспользує наявний захист spec 014;
  `unarchive` знімає його, тому наступний `sync` повертає аудіо штатним `repair`.
- **2026-12-09:** `db.list()` за замовчуванням не повертає архівні задачі — так демон, CLI,
  конвеєр і веб-UI отримують однакове правило без дублювання фільтрів.
- **2026-12-09:** `video` обнуляється, а `video_id`, `playlist_id`, `captions_id` і `uploads`
  лишаються: локальне відео можна відрендерити знову, а історія публікації не втрачається.
- **2026-12-09:** розархівація не запускає синк автоматично (погоджено з автором): вона лише
  знімає позначки, завантаження робить звичайний «Синк».
