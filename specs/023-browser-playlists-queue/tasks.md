# 023 · Задачі

- [x] **T1** Додати таблиці `playlists`, `browser_queue`, `kv` та методи роботи з ними в `audiotube/db.py` (`BPL-AC1`, `BPL-AC5`, `BPL-AC7`).
- [x] **T2** Розширити `audiotube/browser_publish.py`: `PublishPlan`/`build_plan`, `PlaywrightStudio.list_playlists`, `ensure_playlist`, вибір/створення плейлиста в діалозі завантаження й на `/edit`, та `BrowserPublisher.publish(..., playlist, playlist_privacy, privacy)` (`BPL-AC3`, `BPL-AC4`).
- [x] **T3** Реалізувати методи і HTTP-ендпоінти `WebApp` для плейлистів і 30-хвилинного планувальника черги в `audiotube/webui.py` (`BPL-AC1`, `BPL-AC2`, `BPL-AC3`, `BPL-AC5`, `BPL-AC6`, `BPL-AC7`).
- [x] **T4** Оновити фронтенд `HTML` у `audiotube/webui.py`: вибір/введення плейлиста, вибір відео чекбоксами, налаштування приватності та інтервалу 30 хв, панель черги й опитування стану (`BPL-AC8`).
- [x] **T5** Оновити `specs/README.md` і прогнати весь набір тестів `.venv/bin/python -m pytest -q`.
