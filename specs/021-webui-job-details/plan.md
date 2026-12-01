# 021 · План

## Модулі

- `webui.py`
  - `job_json`: нові поля `has_subtitles`, `has_description`.
  - `_meta_safe(job)`: безпечне читання sidecar (відсутній або невалідний YAML → `None`).
  - `WebApp.job_details(job_id)`: збирає блоки `job`, `subtitles`, `transcript`,
    `description`, `youtube`; читає `workspace/<slug>/subtitles.srt` і `transcript.json`
    з фолбеком на шляхи з БД; обрізає тексти.
  - `_Handler.do_GET`: маршрут `GET /api/jobs/<id>/details`.
  - HTML: рядок кнопок-статусів `.facts`, діалог `#info-dlg`, стилі `.info-sec`, `.chip`.
  - JS: `openDetails`, `renderDetails`, `detailsDescribe`; картка показує
    «субтитри: є/немає» і «опис: є/немає»; кнопка опису стає «Перегенерувати опис»
    з `force=1`, коли `has_description`.

## Дані

Джерела правди — файли задачі:

| Що | Шлях |
|----|------|
| транскрипт | `job.transcript` або `workspace/<slug>/transcript.json` |
| субтитри | `job.subtitles` або `workspace/<slug>/subtitles.srt` |
| опис | sidecar `sidecar_path(job.audio)` (`<аудіо>.yaml`) |

БД не змінюється: деталі лише читаються.

## Ризики

- Великі транскрипти: ліміт `DETAILS_TEXT_LIMIT` (200 000 символів) + `truncated`.
- Невалідний YAML: `description.error` замість 500.
- Довгі дії: деталі читаються без `WebApp.lock`, щоб попап відкривався під час рендера.
- Кеш сторінки: `Cache-Control: no-store` уже стоїть на всіх відповідях.
