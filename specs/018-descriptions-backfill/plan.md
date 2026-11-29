# 018 · План реалізації

**Спека:** [spec.md](spec.md) (implemented)

## 1. Підхід

1. **Неповний sidecar більше не блокує LLM.** `Pipeline.describe` розрізняє повний
   (`description` і `chapters` непорожні) та неповний YAML. Неповний доповнюється через
   `merge_missing_meta`, повний без `--force` не чіпається.
2. **Службові ключі YAML зберігаються.** `VideoMeta` отримує `extra="allow"`, а
   `dump_sidecar` дописує невідомі ключі після основних полів. Так `sync`-поля
   (`notebook`, `artifact_id`, `source`, `generated_at`) не губляться під час backfill.
3. **Backfill — окрема команда.** Вона вибирає `rendered/uploaded/done`, перевіряє наявність
   транскрипту й викликає `describe` з `force=False` (доповнити) або `force=True`
   (перегенерувати). Whisper не запускається.
4. **Оновлення YouTube — окрема команда.** API-режим читає `snippet`, вирішує, чи треба
   змінювати опис, і робить `videos.update(part="snippet")`, зберігаючи назву, теги,
   категорію й мови. Браузерний режим відкриває `/video/<id>/edit`, заповнює опис і зберігає.
5. **Політика безпеки:** без `--force` наявний текст на YouTube не видаляється — або
   повний локальний опис у порожнє поле, або блок `Зміст:` у кінець наявного тексту.

## 2. Зміни по модулях

| Модуль | Зміна | Вимоги |
|--------|-------|--------|
| `audiotube/metadata.py` | `extra="allow"`, `merge_missing_meta`, `chapters_block`, `dump_sidecar` з службовими ключами | R1, R2, R4 |
| `audiotube/planner.py` | промпт: змістовний опис 4–6 речень; без таймкодів у полі `description` | R3 |
| `audiotube/pipeline.py` | `describe` доповнює неповний sidecar, зберігає ручні поля | R1, R2, R6 |
| `audiotube/youtube.py` | `merge_youtube_description`, `Publisher.update_description` | R9, R10, R13 |
| `audiotube/browser_publish.py` | `StudioDriver.update_description`, `PlaywrightStudio.update_description`, `BrowserPublisher.update_description` | R11 |
| `audiotube/cli.py` | `backfill`, `youtube-descriptions`, правки `describe` | R5–R13 |
| `tests/test_descriptions.py` | нові тести на AC | R14 |
| `README.md`, `docs/07_COMMANDS.md`, `specs/README.md` | документація й реєстр | R14 |

## 3. Дані

Міграцій SQLite немає: використовуються наявні `jobs.video_id`, `jobs.transcript`,
`jobs.status`, `jobs.error`, `quota`. Нові поля в БД не потрібні.

Sidecar YAML лишається сумісним зі старими файлами; невідомі ключі зберігаються.

## 4. Ризики й відкат

- **Довгий backfill** — 200+ задач по ~20 хв на CPU. `--limit`, `--dry-run`, прогрес по задачі;
  перерваний прогін продовжується.
- **Ручний опис на YouTube** — без `--force` не видаляється; `--force` явно замінює.
- **Квота API** — 1 + 50 одиниць на відео; перевірка перед кожним викликом, зупинка при
  вичерпанні, повторний запуск пропускає вже оновлені.
- **Зміна DOM Studio** — селектор опису той самий, що вже використовується при публікації;
  помилка супроводжується скриншотом, одна задача не валить решту.
- **Відкат** — нові команди не змінюють поведінку `run`/`upload`/`daemon`, окрім описаного
  доповнення неповного sidecar.

## 5. Тести

`tests/test_descriptions.py`: фейкові `generate_plan`, YouTube service і `StudioDriver`;
жодного мережевого виклику, Whisper, FFmpeg чи браузера. Старий тест `NIGHT-AC2`
оновлюється під нову семантику «повний/неповний sidecar».
