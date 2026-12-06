# 023 · Плейлисти та відкладена браузерна черга завантаження (кожні 30 хв)

**Статус:** implemented · **Версія:** 1.0 · **Дата:** 2026-12-06
**Залежить від:** 016 (браузерна публікація), 017 (веб-UI груп) · **Модулі:** `browser_publish.py`, `db.py`, `webui.py`, `config.py`
**Детальний дизайн:** [plan.md](plan.md)

## 1. Проблема

Зараз у веб-інтерфейсі браузерна публікація запускає лише одне відео одразу і не керує
плейлистами на YouTube. Автору потрібно на веб-сторінці вибрати існуючий плейлист або
ввести назву нового (щоб він створився через браузер), відмітити потрібні готові відео й
запустити їхнє поступове завантаження через браузер кожні 30 хвилин (поки як `private`,
але вже у вибраному плейлисті), без використання YouTube Data API і квоти.

## 2. User stories

- **US1** Як автор, я хочу бачити у веб-інтерфейсі список своїх плейлистів YouTube
  (підтягнутий через браузер і закешований у SQLite) та мати змогу ввести назву нового
  плейлиста.
- **US2** Як автор, я хочу, щоб за відсутності плейлиста з такою назвою він створювався
  на YouTube через браузер (типово як `private`, із можливістю змінити приватність).
- **US3** Як автор, я хочу вибрати у веб-UI потрібні відео (галочками) і додати їх у
  чергу завантаження у вказаний плейлист із заданою приватністю відео (типово `private`).
- **US4** Як автор, я хочу, щоб вибрані відео автоматично завантажувались через браузер
  кожні 30 хвилин, а стан черги та таймер наступного завантаження зберігались у SQLite
  і відображались на сторінці.

## 3. Поза межами

- Завантаження через YouTube Data API (`youtube.py`) та списання API-квоти.
- Автоматичний вибір плейлиста через LLM під час цієї черги (плейлист обирає користувач у веб-UI).
- Видалення чи перейменування плейлистів на YouTube.
- Режим `--review` у фоновій 30-хвилинній черзі (автоматична черга натискає публікацію сама).

## 4. Функціональні вимоги

| ID | Вимога |
|----|--------|
| BPL-R1 | Таблиця `playlists` у SQLite МУСИТЬ зберігати відомі плейлисти (`youtube_id`, `title`, `privacy`, `video_count`, `synced_at`, `created_at`). `GET /api/playlists` повертає кеш із БД (доповнений назвами з `plan.known_playlists`, яких ще немає в таблиці). |
| BPL-R2 | `POST /api/playlists/sync` МУСИТЬ запускати фонову браузерну задачу (`202`), яка відкриває YouTube Studio через Chrome, зчитує наявні плейлисти каналу та оновлює таблицю `playlists`. Якщо браузер уже зайнятий — `409`. |
| BPL-R3 | `POST /api/playlists` з `{title, privacy}` (типово `privacy = "private"`) МУСИТЬ перевіряти валідність назви й приватності, та запускати фонову браузерну задачу (`202`) для створення (або знаходження існуючого) плейлиста в YouTube Studio й збереження в `playlists`. |
| BPL-R4 | `PlaywrightStudio` МУСИТЬ підтримувати: зчитування списку плейлистів (`list_playlists`), створення плейлиста за відсутності (`ensure_playlist`), а також вибір або створення плейлиста під час публікації відео (`publish(..., playlist=..., playlist_privacy=...)`) з фолбеком на `/edit`, якщо в діалозі не вдалося. |
| BPL-R5 | `BrowserPublisher.publish` МУСИТЬ приймати необовʼязкові `playlist`, `playlist_privacy` (типово `"private"`) та `privacy` (перекриття приватності відео); при успіху зберігати `playlist_id` у таблиці `jobs`. Без переданого `playlist` поведінка сумісна зі spec 016. |
| BPL-R6 | Таблиця `browser_queue` у SQLite МУСИТЬ зберігати чергу відкладеного браузерного завантаження (`job_id`, `playlist_title`, `playlist_privacy`, `video_privacy`, `status`: `pending`/`running`/`done`/`error`/`canceled`, `error`, `video_id`, `playlist_id`, часові мітки). |
| BPL-R7 | `POST /api/browser-queue` МУСИТЬ приймати `{job_ids, playlist_title, playlist_privacy, video_privacy, interval_minutes, start}`, перевіряти коректність параметрів і готовність задач (`rendered`/`uploaded`, не `done`, наявність відеофайлу якщо немає `video_id`), уникати дублювання активних (`pending`/`running`) записів для того ж `job_id`, зберігати задачі в `browser_queue` і за `start=true` вмикати планувальник. |
| BPL-R8 | Фоновий планувальник у `WebApp` МУСИТЬ брати наступний `pending` запис із `browser_queue`, публікувати його через `BrowserPublisher` із вказаним `playlist_title`, `playlist_privacy` та `video_privacy` (типово `"private"`), після завершення ставити інтервал очікування (типово `30` хвилин, `next_run_at`) у SQLite і переходити до наступного після спливання таймера. |
| BPL-R9 | Якщо під час перезапуску `WebApp` у `browser_queue` лишився запис у стані `running`, його стан МУСИТЬ безпечно відновлюватися (`done`, якщо відповідний `job` уже `done`, або повернення в `pending`). При `BrowserAuthError` планувальник ставить себе на паузу, щоб не спамити помилками входу. |
| BPL-R10 | Веб-UI МУСИТЬ надавати API керування чергою: `GET /api/browser-queue`, `POST /api/browser-queue/start`, `POST /api/browser-queue/pause`, `POST /api/browser-queue/run-next`, `POST /api/browser-queue/clear`, `DELETE /api/browser-queue/<id>`. |
| BPL-R11 | Головна сторінка веб-UI МУСИТЬ мати: вибір існуючого плейлиста або поле для введення нового, вибір приватності плейлиста і відео (типово `private`), кнопки «Оновити з YouTube» і «Створити плейлист», чекбокси вибору на картках готових відео (і кнопку вибору всіх готових у групі), налаштування інтервалу (типово `30` хв), кнопку запуску черги та панель статусу черги з таймером і діями. |

## 5. Нефункціональні вимоги

- Усі браузерні операції ділять єдине блокування браузера (`WebApp._browser_lock`): одночасно працює лише один екземпляр Chrome на профілі `data/browser/youtube`.
- Ніяких звернень до YouTube Data API і списання квоти.
- Стан плейлистів, черги, інтервалу і `next_run_at` зберігається в SQLite і переживає перезапуск сервера.
- Без нових зовнішніх залежностей, ванільний JS, український інтерфейс; тести без мережі й без справжнього Chrome.

## 6. Інтерфейси

HTTP API:

```
GET    /api/playlists
POST   /api/playlists/sync            → 202
POST   /api/playlists                 → 202 {title, privacy}
GET    /api/browser-queue
POST   /api/browser-queue             → 201/200 {items, queue}
POST   /api/browser-queue/start
POST   /api/browser-queue/pause
POST   /api/browser-queue/run-next
POST   /api/browser-queue/clear
DELETE /api/browser-queue/<id>
```

Таблиці SQLite (`data/audiotube.db`): `playlists`, `browser_queue`, `kv`.

## 7. Критерії приймання

| ID | Given / When / Then | Тест |
|----|---------------------|------|
| BPL-AC1 | **Given** таблиця `playlists` і `plan.known_playlists` **When** `GET /api/playlists` **Then** повертаються плейлисти з БД без дублікатів із конфігом | `tests/test_browser_playlists_queue.py::test_get_playlists_merges_db_and_config` |
| BPL-AC2 | **Given** фейковий драйвер з плейлистами **When** `POST /api/playlists/sync` **Then** плейлисти зберігаються в SQLite `playlists`; повторний браузерний запуск під час роботи → `409` | `tests/test_browser_playlists_queue.py::test_sync_playlists_stores_in_db_and_busy_409` |
| BPL-AC3 | **Given** назва нового плейлиста **When** `POST /api/playlists` **Then** драйвер створює плейлист із `privacy="private"` і зберігає в SQLite; існуючий не дублюється | `tests/test_browser_playlists_queue.py::test_create_playlist_via_browser` |
| BPL-AC4 | **Given** `BrowserPublisher.publish` з `playlist` та `privacy="private"` **When** публікація **Then** драйвер отримує `playlist`, `playlist_privacy`, `meta.privacy="private"`, а `job.playlist_id` оновлюється; без `playlist` старий контракт збережено | `tests/test_browser_playlists_queue.py::test_browser_publisher_passes_playlist_and_privacy` |
| BPL-AC5 | **Given** відрендерені задачі **When** `POST /api/browser-queue` **Then** записи створюються в `browser_queue` з `video_privacy="private"`, `playlist_privacy="private"`, дублікати не створюються, невалідні задачі відхиляються | `tests/test_browser_playlists_queue.py::test_enqueue_videos_and_validation` |
| BPL-AC6 | **Given** черга з 2 відео та інтервал 30 хв **When** планувальник обробляє 1-ше відео **Then** 1-ше стає `done`, виставляється `next_run_at` (~30 хв), 2-ге чекає; `run-next` дозволяє запустити 2-ге негайно | `tests/test_browser_playlists_queue.py::test_scheduler_uploads_with_interval_and_run_next` |
| BPL-AC7 | **Given** запис `running` у БД після падіння **When** ініціалізується `WebApp` **Then** він відновлюється у `pending` (або `done`, якщо задача вже `done`) | `tests/test_browser_playlists_queue.py::test_recover_interrupted_running_queue_item` |
| BPL-AC8 | **Given** головна сторінка `/` **When** `GET /` **Then** HTML містить панель плейлистів, поле нової назви, вибір приватності, чекбокси задач і елементи черги кожні 30 хв | `tests/test_browser_playlists_queue.py::test_webui_contains_playlist_queue_controls` |

## 8. Відповідність конституції

- **I** — детермінована черга і фіксована послідовність кроків у UI Studio, без LLM.
- **II** — плейлисти, черга й таймери (`next_run_at`, `enabled`, `interval_minutes`) зберігаються в SQLite.
- **III** — повторна синхронізація плейлистів робить upsert; повторне додавання в чергу пропускає активні дублікати; відновлення після падіння не дублює вже `done` відео.
- **IV** — відео й метадані на диску не змінюються без потреби.
- **V** — усі UI-селектори плейлистів ізольовані в `PlaywrightStudio` (`browser_publish.py`) за протоколом `StudioDriver`.
- **VI** — типова приватність і для відео, і для нових плейлистів — `private`; чергова обробка суворо послідовна (один Chrome).
- **VII** — усі тести використовують `FakeDriver` / моки без мережі та браузера.
- **VIII** — усе локально, без зовнішніх сервісів окрім самого YouTube через браузер користувача.
- **IX** — UI, повідомлення й спека українською.

## 9. Відкриті питання

Немає. Поведінку погоджено з користувачем 2026-12-06.
