# 023 · План реалізації: плейлисти та черга завантаження кожні 30 хв

## Архітектура

1. **База даних (`audiotube/db.py`)**
   - Додати таблиці у `_SCHEMA`:
     - `playlists(id, youtube_id UNIQUE, title, privacy, video_count, synced_at, created_at)`
     - `browser_queue(id, job_id, playlist_title, playlist_privacy, video_privacy, status, error, video_id, playlist_id, position, created_at, updated_at, started_at, finished_at)`
     - `kv(key PRIMARY KEY, value)` для збереження стану планувальника (`browser_queue_enabled`, `browser_queue_interval_min`, `browser_queue_next_at`, `browser_queue_last_at`).
   - Додати методи на `Database`:
     - `list_playlists()`, `upsert_playlist(...)`, `replace_synced_playlists(...)`
     - `enqueue_browser_items(...)`, `list_browser_queue()`, `next_pending_browser_item()`, `update_browser_queue_item(...)`, `delete_browser_queue_item(...)`, `clear_finished_browser_queue()`, `recover_browser_queue()`
     - `get_kv(key, default=None)`, `set_kv(key, value)`

2. **Браузерний драйвер і публікатор (`audiotube/browser_publish.py`)**
   - Розширити `PublishPlan` і `PublishOutcome` полями `playlist`, `playlist_privacy`, `playlist_id`, `playlist_done`.
   - Розширити `build_plan(..., playlist=None, playlist_privacy="private", privacy=None)`.
   - У `PlaywrightStudio`:
     - `list_playlists() -> list[dict]` — перехід на `/channel/<id>/playlists` (або пункт меню «Плейлисти» / «Playlists»), розбір рядків плейлистів (`id`, `title`, `privacy`, `video_count`).
     - `ensure_playlist(title: str, privacy: str = "private") -> dict` — перевіряє `list_playlists()`; якщо немає — відкриває діалог створення плейлиста в Studio, вводить назву, виставляє приватність, тисне «Створити», повертає створений плейлист.
     - У `publish(..., playlist=None, playlist_privacy="private")` — під час заповнення деталей (`_fill_details`) викликає `_select_or_create_playlist(plan.playlist, plan.playlist_privacy)` через дропдаун `ytcp-video-metadata-playlists` (обирає чекбокс, або тисне «Новий плейлист» і створює з потрібною приватністю, тисне «Готово»); якщо в діалозі не вдалося — у `_finish_assets` пробує на `/video/<id>/edit` і зберігає.
   - У `BrowserPublisher`:
     - `publish(job, *, review=False, dry_run=False, playlist=None, playlist_privacy="private", privacy=None)` — якщо `privacy` передано, застосовує його до `meta`; якщо `playlist` передано, передає `playlist`/`playlist_privacy` у драйвер (лише коли `playlist` задано, щоб зберегти сумісність із наявними фейками) та зберігає `playlist_id` в `jobs` і в таблиці `playlists`.
     - `list_playlists()` та `ensure_playlist(title, privacy="private")`.

3. **Веб-бекенд і планувальник (`audiotube/webui.py`)**
   - При старті `WebApp` викликає `recover_browser_queue()` у БД; тримає фоновий потік-планувальник (`_queue_thread`, `_queue_wake = threading.Event()`, `_queue_stop = threading.Event()`).
   - Усі браузерні дії (ручна публікація, синк плейлистів, створення плейлиста, крок черги) ділять один `self._browser_lock` / `self.browser_thread` (єдиний профіль Chrome).
   - Ручки HTTP: `GET /api/playlists`, `POST /api/playlists/sync`, `POST /api/playlists`, `GET /api/browser-queue`, `POST /api/browser-queue`, `POST /api/browser-queue/start`, `POST /api/browser-queue/pause`, `POST /api/browser-queue/run-next`, `POST /api/browser-queue/clear`, `DELETE /api/browser-queue/<id>`.
   - Завершення `WebApp.shutdown()` чисто зупиняє потік планувальника.

4. **Веб-фронтенд (`audiotube/webui.py` `HTML`)**
   - Панель «Завантаження в плейлист через браузер (кожні 30 хв)»:
     - Селектор існуючого плейлиста + текстове поле для введення нової назви + приватність плейлиста (`private` за замовчуванням).
     - Кнопки «Оновити з YouTube» і «Створити плейлист».
     - Селектор приватності відео (`private` за замовчуванням), інтервал у хвилинах (`30` за замовчуванням).
     - Чекбокси на картках готових відео (`rendered`/`uploaded` без `done`), кнопка «Обрати всі готові» / «Зняти вибір», кнопка «Додати в чергу і запустити».
     - Відображення черги, таймера до наступного завантаження, кнопок «Пауза»/«Продовжити», «Запустити зараз», «Очистити завершені», видалення позицій.
