# 021 · Задачі

Кожна задача: тест першим (червоний) → код (зелений) → `pytest -q` для всього набору.

- [x] **T1** `job_json`: `has_subtitles`, `has_description` з безпечним читанням sidecar — AC: JDET-AC1 — тест: `test_webui.py::test_job_json_reports_subtitles_and_description`
- [x] **T2** `WebApp.job_details` + `GET /api/jobs/<id>/details`; блоки, 404, обрізання текстів — AC: JDET-AC2, JDET-AC3 — тести: `test_job_details_returns_subtitles_transcript_and_description`, `test_job_details_missing_files_and_unknown_job`
- [x] **T3** HTML/JS: кнопки-статуси, попап, транскрипт знизу, «Перегенерувати опис» з `force=1` — AC: JDET-AC4 — тест: `test_page_has_status_buttons_and_details_popup`
- [x] **T4** `force=1` справді перегенеровує наявний опис — AC: JDET-AC5 — тест: `test_force_describe_overwrites_existing_description`
- [x] **T5** Docs: README, `docs/07_COMMANDS.md`, реєстр `specs/README.md`, статус → implemented
- [x] **T6** Повний `pytest -q`; ручна перевірка сторінки й попапа
