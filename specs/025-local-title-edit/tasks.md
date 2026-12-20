# 025 · Задачі

Кожна задача: тест першим (червоний) → код (зелений) → `pytest -q` для всього набору.

- [x] **T1** Тести на API: успіх, порожня назва, невалідний YAML, відсутній sidecar,
  неіснуюча задача, спецсимволи, відсутність побічних ефектів — AC: TITLE-AC1..AC7,
  TITLE-AC9 — тести: `tests/test_title_edit.py`
- [x] **T2** `rename_sidecar_title` у `metadata.py`: валідація, заміна лише `title`,
  створення sidecar, атомарний запис — AC: TITLE-AC1, AC3, AC4, AC7
- [x] **T3** `WebApp.rename_job` і маршрут `PUT /api/jobs/<id>/title` — AC: TITLE-AC1,
  AC2, AC5, AC6, AC9
- [x] **T4** Кнопка «Перейменувати відео» й `renameJob()` на картці — AC: TITLE-AC8
- [x] **T5** Оновити README, реєстр спецій, статус спеки; повний `pytest -q`
