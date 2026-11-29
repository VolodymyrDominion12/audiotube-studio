# 018 · Задачі

Кожна задача: тест першим (червоний) → код (зелений) → `pytest -q` для всього набору.

- [x] **T1** [P] `VideoMeta` з `extra="allow"`, `merge_missing_meta`, `chapters_block`, збереження службових ключів у `dump_sidecar` — AC: DESC-AC4, DESC-AC9 — тести: `test_descriptions.py::test_sidecar_preserves_service_keys`, `test_youtube_target_has_chapters_and_footer`
- [x] **T2** `Pipeline.describe` доповнює неповний sidecar, не чіпає повний, `--force` перегенеровує — AC: DESC-AC1, DESC-AC2, DESC-AC3 — тести: `test_describe_fills_incomplete_sync_sidecar`, `test_describe_keeps_complete_sidecar`, `test_describe_fills_only_missing_fields`
- [x] **T3** Промпт LLM: змістовний опис 4–6 речень, глави без таймкодів у полі опису — AC: DESC-AC9 — тест: покривається `test_youtube_target_has_chapters_and_footer`
- [x] **T4** CLI `backfill`: вибір `rendered/uploaded/done`, `--force`, `--limit`, `--dry-run`, пропуск без транскрипту — AC: DESC-AC5..AC8 — тести: `test_backfill_fills_rendered_job`, `test_backfill_dry_run_touches_nothing`, `test_backfill_limit`, `test_backfill_skips_without_transcript`
- [x] **T5** [P] `merge_youtube_description` + `Publisher.update_description` (лише `snippet.description`, квота, ідемпотентність) — AC: DESC-AC10..AC13, DESC-AC15 — тести: `test_api_update_preserves_snippet`, `test_api_skips_when_up_to_date`, `test_api_appends_chapters_to_existing_text`, `test_api_force_replaces_description`, `test_api_quota_stops_command`
- [x] **T6** CLI `youtube-descriptions` (API, `--force`, `--limit`, `--dry-run`) — AC: DESC-AC10..AC15 — тести з T5
- [x] **T7** [P] Браузерний режим: `StudioDriver.update_description`, `PlaywrightStudio`, `BrowserPublisher`, CLI `--browser` — AC: DESC-AC16 — тест: `test_browser_update_uses_driver`
- [x] **T8** Оновити spec 002/012 і старі тести під семантику «повний/неповний sidecar»; README, `docs/07_COMMANDS.md`, реєстр спек — AC: DESC-AC1, DESC-AC2
- [x] **T9** Повний `pytest -q`, ручна перевірка `--dry-run` на реальній БД (без запису)
