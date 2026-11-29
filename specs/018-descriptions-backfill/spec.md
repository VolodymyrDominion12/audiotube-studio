# 018 · Описи й таймкоди для готових відео

**Статус:** implemented · **Версія:** 1.0 · **Дата:** 2026-11-29
**Залежить від:** 002 (конвеєр), 003 (YouTube API), 016 (браузерна публікація)
**Модулі:** `metadata.py`, `planner.py`, `pipeline.py`, `youtube.py`, `browser_publish.py`, `cli.py`

## 1. Проблема

`sync` створює YAML-заготовку з назвою, а `describe` вважає будь-який наявний YAML готовими
метаданими. Через це у вже відрендерених та опублікованих відео немає опису й глав, навіть
якщо транскрипт і відео давно готові. Окремо потрібно вміти дописати опис і таймкоди в уже
завантажені на YouTube відео, не перезавантажуючи їх.

## 2. User stories

- **US1** Як автор, я хочу, щоб кожне нове відео автоматично отримувало змістовний опис
  (про що відео і що глядач зрозуміє) і список розділів із таймкодами.
- **US2** Як автор, я хочу однією командою догенерувати описи й таймкоди для всіх уже
  зроблених відео, не перерендерюючи їх.
- **US3** Як автор, я хочу однією командою оновити опис і таймкоди вже завантажених на
  YouTube відео, не змінюючи назву, теги й приватність.
- **US4** Як обережний автор, я хочу бачити план (`--dry-run`) і не втрачати ручний текст,
  який уже є в описі на YouTube.

## 3. Поза межами

- Перегенерація назв, тегів, обкладинок і плейлистів на YouTube.
- Повторна транскрипція під час backfill: якщо транскрипту немає, задача пропускається.
- Автоматичне перезавантаження відео або зміна приватності.
- Оновлення описів через веб-UI (окрема фіча).
- YouTube Shorts, прямі ефіри, чужі відео й канали.

## 4. Функціональні вимоги

| ID | Вимога |
|----|--------|
| DESC-R1 | `describe` МУСИТЬ вважати sidecar повним лише тоді, коли в ньому є непорожній `description` І непорожні `chapters`. Неповний sidecar (зокрема заготовка від `sync`) доповнюється без `--force`; повний без `--force` не змінюється. |
| DESC-R2 | Доповнення sidecar без `--force` МУСИТЬ зберігати наявні непорожні поля: `title`, `description`, `tags`, `playlist`, `chapters`, `thumbnail_text`, `visual_keywords`, `mode`, `category`, `background`, `privacy`, `publish_at`, а також невідомі службові ключі (`notebook`, `artifact_id`, `source`, `generated_at` тощо). |
| DESC-R3 | LLM-план МУСИТЬ містити змістовний опис (про що відео, які питання розбирає, що глядач зрозуміє; 4–6 речень) і 4–10 глав із таймкодами. |
| DESC-R4 | Опис для YouTube МУСИТЬ складатися з `description`, блоку `Зміст:` з главами (перша — `00:00`) і footer з конфігу; розмір — не більше 5000 байт. |
| DESC-R5 | `audiotube backfill [ids...] [--force] [--limit N] [--dry-run]` МУСИТЬ проходити задачі зі статусами `rendered`, `uploaded`, `done` (або явно задані id), догенеровувати опис і глави з наявного транскрипту й писати їх у sidecar. |
| DESC-R6 | `backfill` без `--force` МУСИТЬ пропускати задачі, у яких уже є і опис, і глави; з `--force` — перегенеровувати назву, опис, теги, плейлист, глави й `visual_keywords`, зберігаючи `mode`, `category`, `background`, `privacy`, `publish_at`, `thumbnail_text` і службові ключі. |
| DESC-R7 | `backfill` МУСИТЬ пропускати задачу без транскрипту з повідомленням, не запускаючи Whisper; `--limit N` обмежує кількість реально оброблених задач; повторний запуск ідемпотентний. |
| DESC-R8 | `audiotube youtube-descriptions [ids...] [--force] [--limit N] [--dry-run] [--browser] [--keep-open]` МУСИТЬ оновлювати опис лише тих задач, у яких є `video_id`. |
| DESC-R9 | Без `--force` команда оновлення МУСИТЬ лише доповнювати: порожній опис на YouTube → повний локальний текст; опис без блоку `Зміст:` → локальний текст додається після наявного; опис уже з таймкодами або ідентичний → задача пропускається. `--force` замінює опис повним локальним текстом. |
| DESC-R10 | API-режим МУСИТЬ зберігати назву, теги, категорію й мови відео, змінюючи лише `snippet.description`; перед читанням і записом перевіряється квота, повторний запуск не витрачає квоту на записи. |
| DESC-R11 | Браузерний режим (`--browser`) МУСИТЬ відкривати сторінку редагування Studio для `video_id`, замінювати опис і зберігати сторінку без Data API й квоти; помилка однієї задачі не зупиняє решту. |
| DESC-R12 | `--dry-run` МУСИТЬ не звертатися до LLM, YouTube API чи браузера, не змінювати БД, sidecar чи YouTube і друкувати план. |
| DESC-R13 | Помилка однієї задачі не зупиняє решту; вичерпана квота зупиняє API-команду з повідомленням. |
| DESC-R14 | Повідомлення CLI, документація й тести — українською; тести не ходять у мережу, не потребують LLM, Whisper, FFmpeg чи браузера. |

## 5. Нефункціональні вимоги

- Один процес, послідовна обробка: LLM і браузер не запускаються паралельно.
- `backfill` може тривати годинами; прогрес друкується по задачі, `--limit` дозволяє працювати
  частинами, перерваний прогін продовжується з того самого місця.
- Sidecar — людиночитний YAML; службові ключі зберігаються після основних полів.
- API-оновлення не змінює `status`, `privacyStatus`, `publishAt` і не створює запис у `uploads`.

## 6. Інтерфейси

```bash
audiotube describe [ids...] [--force]          # тепер доповнює неповний sidecar
audiotube backfill [ids...] [--force] [--limit N] [--dry-run]
audiotube youtube-descriptions [ids...] [--force] [--limit N] [--dry-run]
audiotube youtube-descriptions [ids...] --browser [--keep-open]
```

## 7. Критерії приймання

| ID | Given / When / Then | Тест |
|----|---------------------|------|
| DESC-AC1 | **Given** sidecar від `sync` без опису/глав **When** `describe` без `--force` **Then** LLM викликано, опис і глави додано, назва й `privacy` збережені | `test_descriptions.py::test_describe_fills_incomplete_sync_sidecar` |
| DESC-AC2 | **Given** повний sidecar **When** `describe` без `--force` **Then** LLM не викликано, файл не змінено | `test_descriptions.py::test_describe_keeps_complete_sidecar` |
| DESC-AC3 | **Given** sidecar з описом, але без глав **When** `describe` **Then** глави додано, опис не перезаписано | `test_descriptions.py::test_describe_fills_only_missing_fields` |
| DESC-AC4 | **Given** службові ключі в YAML **When** `describe` доповнює або перегенеровує sidecar **Then** ключі збережено | `test_descriptions.py::test_sidecar_preserves_service_keys`, `test_describe_force_preserves_service_keys` |
| DESC-AC5 | **Given** відрендерена задача з транскриптом **When** `backfill` **Then** sidecar має опис/глави, статус не змінився | `test_descriptions.py::test_backfill_fills_rendered_job` |
| DESC-AC6 | **Given** задачі для backfill **When** `--dry-run` **Then** LLM не викликано, YAML не змінено | `test_descriptions.py::test_backfill_dry_run_touches_nothing` |
| DESC-AC7 | **Given** 3 задачі **When** `backfill --limit 2` **Then** оброблено 2 | `test_descriptions.py::test_backfill_limit` |
| DESC-AC8 | **Given** задача без транскрипту **When** `backfill` **Then** повідомлення й код 1, Whisper не викликано | `test_descriptions.py::test_backfill_skips_without_transcript` |
| DESC-AC9 | **Given** метадані з описом, главами й footer **When** YouTube-опис **Then** є опис, `Зміст:` з `00:00` і footer | `test_descriptions.py::test_youtube_target_has_chapters_and_footer` |
| DESC-AC10 | **Given** API-відео **When** оновлення опису **Then** `videos.update` змінює лише `description`, назва й теги збережені | `test_descriptions.py::test_api_update_preserves_snippet` |
| DESC-AC11 | **Given** на YouTube уже повний опис або є таймкоди **When** повторний запуск без `--force` **Then** запису немає, витрачено лише читання | `test_descriptions.py::test_api_skips_when_up_to_date`, `test_api_skips_when_current_has_chapters` |
| DESC-AC12 | **Given** на YouTube опис без таймкодів **When** оновлення без `--force` **Then** наявний текст збережено, блок `Зміст:` додано | `test_descriptions.py::test_api_appends_chapters_to_existing_text` |
| DESC-AC13 | **Given** будь-який опис **When** `--force` **Then** опис замінено повним локальним текстом | `test_descriptions.py::test_api_force_replaces_description` |
| DESC-AC14 | **Given** `--dry-run` **When** `youtube-descriptions` **Then** API не викликано, квота 0 | `test_descriptions.py::test_api_dry_run_no_calls` |
| DESC-AC15 | **Given** квоти не вистачає **When** `youtube-descriptions` **Then** `videos.update` не викликано, команда зупиняється | `test_descriptions.py::test_api_quota_stops_command` |
| DESC-AC16 | **Given** `--browser` **When** оновлення **Then** драйвер отримує `video_id` і метадані, Data API не викликається | `test_descriptions.py::test_browser_update_uses_driver` |

## 8. Відповідність конституції

- **I** — LLM лише в `describe`/`backfill`; API/браузер — детермінований код.
- **II** — стан у SQLite; backfill і оновлення можна перервати й повторити.
- **III** — повторний `describe`/`backfill` не перегенеровує готове; повторне API-оновлення
  не робить запис, якщо текст уже той самий.
- **IV** — непорожні поля й невідомі службові ключі YAML зберігаються; API-оновлення не чіпає
  назву, теги й статус; без `--force` ручний текст на YouTube не видаляється.
- **V** — UI Studio ізольовано в `browser_publish.py` за протоколом `StudioDriver`.
- **VI** — кожна зовнішня команда має `--dry-run`; квота перевіряється перед кожним викликом.
- **VII** — тести з фейковими LLM, YouTube і браузером, без мережі й FFmpeg.
- **VIII** — LLM і Whisper локальні за замовчуванням; секретів у репозиторії немає.
- **IX** — повідомлення й документація українською.

## 9. Відкриті питання

Немає. Рішення: за замовчуванням не перезаписувати наявний опис на YouTube; `--force` —
явна заміна; backfill не запускає Whisper.
