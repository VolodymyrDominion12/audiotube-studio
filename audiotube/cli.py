"""Командний рядок AudioTube Studio.

    audiotube init                     створити папки і config.yaml
    audiotube sync                     завантажити аудіо з NotebookLM у inbox/<ноутбук>/
    audiotube import <шлях>            додати вже завантажені вручну аудіо
    audiotube meta <аудіо>             створити шаблон метаданих поруч з аудіо
    audiotube scan                     зареєструвати нові аудіо з inbox/
    audiotube transcribe [id ...]      транскрипція -> transcript.json + subtitles.srt
    audiotube subtitles [id ...]       перебудувати subtitles.srt з транскрипту (без Whisper)
    audiotube describe [id ...]        LLM-генерація назви/опису/тегів/глав/плейлиста
    audiotube backfill [id ...]        догенерувати описи й таймкоди готових відео
    audiotube youtube-descriptions     оновити опис і таймкоди на YouTube
    audiotube render [id ...]          відрендерити відео й обкладинку
    audiotube auth                     авторизація YouTube (один раз)
    audiotube upload [id ...]          завантажити на YouTube + субтитри + плейлист
    audiotube captions <id>            додати субтитри до вже завантаженого відео
    audiotube run                      scan + transcribe + describe + render (+ upload)
    audiotube watch                    стежити за inbox/ і обробляти нові файли
    audiotube daemon                   автоматика: sync + рендер + публікація в межах квоти
    audiotube notify --test            тестове сповіщення в Telegram
    audiotube status                   таблиця задач і квота
    audiotube playlists                плейлисти каналу
    audiotube reset <id> [--to new]    повернути задачу на попередній крок
    audiotube web                      локальний веб-інтерфейс
    audiotube doctor                   діагностика середовища
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time
from pathlib import Path

from audiotube import __version__
from audiotube.config import Config, load_config
from audiotube.daemon import Daemon
from audiotube.db import STATUSES, Database
from audiotube.media import FFmpegError, ffprobe_bin, fmt_time, require_ffmpeg
from audiotube.metadata import write_sidecar_template
from audiotube.notebooklm import NotebookLMError
from audiotube.pipeline import STATUS_ORDER, Pipeline, resolve_audio_arg
from audiotube.sync import SyncService, build_adapter, import_audio

STATUS_UA = {
    "new": "нове",
    "transcribed": "транскрипт",
    "described": "метадані",
    "rendered": "відрендерено",
    "uploaded": "на YouTube",
    "done": "готово",
}


def _cfg(args) -> Config:
    return load_config(args.config, root=Path(args.root) if args.root else None)


def cmd_init(args) -> int:
    cfg = _cfg(args)
    cfg.ensure_dirs()
    target = cfg.root / "config.yaml"
    example = cfg.root / "config.example.yaml"
    if not target.exists() and example.exists():
        shutil.copyfile(example, target)
        print(f"створено {target}")
    print(f"папки готові в {cfg.root}")
    print(f"  покладіть аудіо в   {cfg.inbox}")
    print(f"  фонові картинки в   {cfg.assets / 'images' / '<категорія>'}")
    print(f"  відеолупи в         {cfg.assets / 'loops' / '<категорія>'}")
    from audiotube.transcribe import resolve_backend

    try:
        print(f"  транскрипція:       {resolve_backend(cfg)}")
    except Exception as e:  # noqa: BLE001
        print(f"  транскрипція:       недоступна — {e}")
    return 0


def cmd_meta(args) -> int:
    cfg = _cfg(args)
    for a in args.audio:
        side = write_sidecar_template(resolve_audio_arg(cfg, a), cfg, overwrite=args.overwrite)
        print(f"метадані: {side}")
    return 0


def cmd_sync(args) -> int:
    cfg = _cfg(args)
    cfg.ensure_dirs()
    db = Database(cfg.db_path)
    service = SyncService(cfg, db=db, adapter=build_adapter(cfg))
    try:
        report = service.run(
            dry_run=args.dry_run,
            notebook=args.notebook,
            limit=args.limit,
            force=args.force,
            restore_deleted=args.restore_deleted,
        )
    except NotebookLMError as e:
        print(f"NotebookLM: {e}", file=sys.stderr)
        return 2
    finally:
        db.close()

    marks = {
        "plan": "~", "download": "+", "repair": "+", "missing": "-", "restored": "↺",
        "restore": "↺", "changed": "?", "deleted": "×", "archived": "□",
    }
    notes = {
        "missing": "  (зник із NotebookLM; локальний файл лишається)",
        "restored": "  (знову є в NotebookLM)",
        "restore": "  (файл уже є; прапорець видалення знято)",
        "changed": "  (вміст змінився в NotebookLM; локальний файл не змінено)",
        "deleted": "  (аудіо видалено локально — не качаємо повторно; spec 014)",
        "archived": "  (запис в архіві — NotebookLM не чіпаємо; spec 024)",
    }
    for item in report.items:
        if item.action in marks:
            name = item.path.name if item.path else item.title
            print(f" {marks[item.action]} [{item.notebook}] {name}{notes.get(item.action, '')}")
    for err in report.errors:
        print(f" ! {err}", file=sys.stderr)

    prefix = "заплановано" if args.dry_run else "завантажено"
    print(
        f"ноутбуків: {report.notebooks}, {prefix}: {report.total_new}, "
        f"пропущено: {report.skipped}, помилок: {len(report.errors)}"
    )
    extra = [
        (label, n)
        for label, n in (
            ("зникло з NotebookLM", report.missing),
            ("повернулося", report.restored),
            ("змінилося", report.changed),
            ("видалено локально", report.deleted),
            ("відновлено видалених", report.recovered),
            ("виключено ноутбуків", report.excluded),
            ("в архіві", report.archived),
            ("архівних ноутбуків", report.archived_notebooks),
        )
        if n
    ]
    if extra:
        print(", ".join(f"{label}: {n}" for label, n in extra))
    print(f"тека: {cfg.inbox}")
    return 0 if not report.errors else 1


def cmd_import(args) -> int:
    cfg = _cfg(args)
    cfg.ensure_dirs()
    copied, skipped = import_audio(cfg, args.paths, move=args.move)
    for path in copied:
        print(f"+ {path}")
    print(f"скопійовано: {len(copied)}, пропущено (уже є): {len(skipped)}")
    pipe = Pipeline(cfg)
    try:
        added = pipe.scan()
    finally:
        pipe.db.close()
    print(f"нових аудіо в черзі: {len(added)}")
    return 0


def cmd_daemon(args) -> int:
    cfg = _cfg(args)
    cfg.ensure_dirs()
    daemon = Daemon(cfg)
    try:
        return daemon.run(
            once=args.once,
            dry_run=args.dry_run,
            max_videos=args.max,
            sync=False if args.no_sync else None,
        )
    except KeyboardInterrupt:
        print("\nзупинено")
        return 0


def cmd_scan(args) -> int:
    pipe = Pipeline(_cfg(args))
    added = pipe.scan()
    for j in added:
        print(f"+ [{j.id}] {j.audio.name}  ->  {j.slug}")
    print(f"нових аудіо: {len(added)}")
    return 0


def cmd_transcribe(args) -> int:
    pipe = Pipeline(_cfg(args))
    pipe.scan()

    if args.ids:
        jobs = pipe.select(args.ids, STATUSES)
    elif args.missing:
        # spec 019: усі задачі без transcript.json, включно з uploaded/done
        deleted = pipe.db.audio_deleted_job_ids()
        without = [job for job in pipe.db.list() if not _has_transcript(pipe, job)]
        for job in without:
            if job.id in deleted:
                print(f"[{job.id}] без транскрипту, але аудіо видалено — пропускаю")
            elif not job.audio.is_file():
                print(f"[{job.id}] без транскрипту, але немає аудіо — пропускаю")
        jobs = [
            job for job in without
            if job.id not in deleted and job.audio.is_file()
        ]
    else:
        jobs = pipe.select(None, ("new", "transcribed", "described", "rendered"))

    if args.limit:
        jobs = jobs[: args.limit]
    if not jobs:
        print("немає задач для транскрипції")
        return 0
    if args.dry_run:
        for job in jobs:
            print(f"[{job.id}] {job.status}: транскрипт буде створено")
        print(f"[dry-run] задач: {len(jobs)}, нічого не змінено")
        return 0

    failed = 0
    for job in jobs:
        job = pipe.transcribe(job, force=args.force)
        failed += bool(job.error)
    return 1 if failed else 0


def cmd_subtitles(args) -> int:
    """Spec 009: субтитри за поточними правилами з наявного transcript.json."""
    from audiotube.subtitles import describe, rebuild_subtitles

    cfg = _cfg(args)
    with Database(cfg.db_path) as db:
        report = rebuild_subtitles(cfg, db, args.ids or None, force=args.force, dry_run=args.dry_run)
    if not report.items:
        print("задач немає")
    for item in report.items:
        print(describe(item, dry_run=args.dry_run))
    if args.dry_run:
        print("[dry-run] нічого не змінено")
    return report.exit_code


def cmd_describe(args) -> int:
    pipe = Pipeline(_cfg(args))
    pipe.scan()
    jobs = pipe.select(args.ids, ("new", "transcribed", "described"))
    if not jobs:
        print("немає задач для генерації метаданих")
        return 0
    failed = 0
    for job in jobs:
        job = pipe.describe(job, force=args.force)
        failed += bool(job.error)
    return 1 if failed else 0


def cmd_backfill(args) -> int:
    """Spec 018: доповнити опис і глави у вже зроблених відео (без Whisper)."""
    from audiotube.metadata import MetadataError, load_meta
    from audiotube.transcribe import TRANSCRIPT_NAME

    pipe = Pipeline(_cfg(args))
    jobs = pipe.select(args.ids, STATUSES) if args.ids else pipe.db.list(
        ("rendered", "uploaded", "done")
    )
    candidates = []
    failed = 0
    for job in jobs:
        try:
            meta = load_meta(job.audio)
        except MetadataError as e:
            print(f"[{job.id}] ПОМИЛКА {e}")
            failed += 1
            continue
        if meta.description.strip() and meta.chapters and not args.force:
            continue
        candidates.append((job, meta))

    if args.limit:
        candidates = candidates[: args.limit]
    if not candidates:
        print("усі вибрані відео вже мають опис і таймкоди")
        return 1 if failed else 0

    if args.dry_run:
        for job, meta in candidates:
            missing = []
            if not meta.description.strip():
                missing.append("опис")
            if not meta.chapters:
                missing.append("глави")
            transcript = (
                job.transcript
                if job.transcript and job.transcript.exists()
                else (pipe.cfg.workspace / job.slug / TRANSCRIPT_NAME)
            )
            note = "" if transcript.exists() else " (немає транскрипту — буде пропущено)"
            print(f"[{job.id}] {job.status}: додати {', '.join(missing) or '—'}{note}")
        print(f"[dry-run] задач: {len(candidates)}, нічого не згенеровано")
        return 1 if failed else 0

    for job, _meta in candidates:
        transcript = (
            job.transcript
            if job.transcript and job.transcript.exists()
            else (pipe.cfg.workspace / job.slug / TRANSCRIPT_NAME)
        )
        if not transcript.exists():
            print(
                f"[{job.id}] немає транскрипту — пропускаю "
                f"(спершу: audiotube transcribe {job.id})"
            )
            failed += 1
            continue
        job = pipe.describe(job, force=args.force)
        failed += bool(job.error)

    print(f"backfill: задач {len(candidates)}, помилок {failed}")
    return 1 if failed else 0


def cmd_youtube_descriptions(args) -> int:
    """Spec 018: оновити опис і таймкоди вже завантажених відео."""
    from audiotube.metadata import MetadataError, load_meta
    from audiotube.youtube import Publisher, QuotaExceeded, build_service

    cfg = _cfg(args)
    pipe = Pipeline(cfg)
    jobs = pipe.select(args.ids, STATUSES) if args.ids else [
        job for job in pipe.db.list() if job.video_id
    ]
    selected, failed = [], 0
    for job in jobs:
        if not job.video_id:
            print(f"[{job.id}] відео ще не завантажено на YouTube (спершу upload)")
            failed += 1
            continue
        try:
            meta = load_meta(job.audio)
        except MetadataError as e:
            print(f"[{job.id}] ПОМИЛКА {e}")
            failed += 1
            continue
        if not (meta.description.strip() or meta.chapters):
            print(f"[{job.id}] немає опису й глав — спершу: audiotube backfill {job.id}")
            failed += 1
            continue
        selected.append((job, meta))

    if args.limit:
        selected = selected[: args.limit]
    if not selected:
        print("немає відео на YouTube для оновлення опису")
        return 1 if failed else 0

    if args.dry_run:
        for job, meta in selected:
            target = meta.youtube_description(cfg.description.footer)
            print(
                f"[{job.id}] {job.url}: опис {len(target)} симв., "
                f"глав {len(meta.chapters)} (dry-run, без запитів)"
            )
        print(f"[dry-run] відео: {len(selected)}, нічого не змінено")
        return 1 if failed else 0

    if args.browser:
        from audiotube.browser_publish import BrowserPublisher

        pub = BrowserPublisher(pipe)
        updated = 0
        try:
            for job, _meta in selected:
                if pub.update_description(job):
                    updated += 1
                else:
                    failed += 1
        finally:
            pub.close(keep_open=args.keep_open or cfg.youtube.browser.keep_open)
        print(f"описи через браузер: оновлено {updated}, помилок {failed}")
        return 1 if failed else 0

    pub = Publisher(build_service(cfg, interactive=False), cfg, pipe.quota)
    updated = unchanged = 0
    for job, meta in selected:
        try:
            result = pub.update_description(
                job.video_id,
                meta.youtube_description(cfg.description.footer),
                meta.chapters_block(),
                force=args.force,
            )
        except QuotaExceeded as e:
            print(f"! {e}")
            failed += 1
            break
        except Exception as e:  # noqa: BLE001 — одна задача не зупиняє решту
            print(f"[{job.id}] ПОМИЛКА YouTube: {e}")
            failed += 1
            continue
        if result == "updated":
            updated += 1
            print(f"[{job.id}] опис оновлено: {job.url}")
        else:
            unchanged += 1
            print(f"[{job.id}] опис без змін (актуальний або вже має таймкоди): {job.url}")

    print(
        f"квота сьогодні: {pipe.quota.used()} / {pipe.quota.daily_limit}; "
        f"оновлено {updated}, без змін {unchanged}, помилок {failed}"
    )
    return 1 if failed else 0


def cmd_render(args) -> int:
    require_ffmpeg()
    pipe = Pipeline(_cfg(args))
    pipe.scan()
    statuses = ("new", "transcribed", "described") if not args.force else STATUSES
    jobs = pipe.select(args.ids, statuses)
    if not jobs:
        print("немає що рендерити (нові аудіо кладіть в inbox/)")
        return 0
    failed = 0
    for job in jobs:
        res = pipe.render(job, preview=args.preview, force=args.force)
        failed += bool(res.error)
    return 1 if failed else 0


def cmd_auth(args) -> int:
    from audiotube.youtube import build_service

    cfg = _cfg(args)
    yt = build_service(cfg, interactive=True)
    ch = yt.channels().list(part="snippet", mine=True).execute().get("items", [])
    name = ch[0]["snippet"]["title"] if ch else "(канал не знайдено)"
    print(f"авторизовано. Канал: {name}")
    return 0


def cmd_browser_auth(args) -> int:
    """spec 016: ручний вхід у Google у справжньому Chrome із виділеним профілем."""
    from audiotube.browser_publish import BrowserPublisher

    cfg = _cfg(args)
    pipe = Pipeline(cfg)
    pub = BrowserPublisher(pipe)
    try:
        name = pub.sign_in(interactive=True)
        print(f"авторизовано. Канал: {name}")
        print(f"профіль: {cfg.path(cfg.youtube.browser.profile_dir)}")
        return 0
    finally:
        pub.close(keep_open=args.keep_open or cfg.youtube.browser.keep_open)


def cmd_browser_upload(args) -> int:
    """spec 016: публікація через UI YouTube Studio, без Data API і квоти."""
    from audiotube.browser_publish import BrowserPublisher

    pipe = Pipeline(_cfg(args))
    jobs = pipe.select(args.ids, ("rendered", "uploaded"))
    if not jobs:
        print("немає відрендерених відео для браузерної публікації")
        return 0
    pub = BrowserPublisher(pipe)
    failed = 0
    try:
        for job in jobs:
            res = pub.publish(job, review=args.review, dry_run=args.dry_run)
            failed += bool(res.error)
    finally:
        pub.close(keep_open=args.keep_open or pipe.cfg.youtube.browser.keep_open)
    print(f"браузерна публікація: успішно {len(jobs) - failed}, помилок {failed}")
    return 1 if failed else 0


def cmd_upload(args) -> int:
    pipe = Pipeline(_cfg(args))
    jobs = pipe.select(args.ids, ("rendered", "uploaded"))
    if not jobs:
        print("немає відрендерених відео для завантаження")
        return 0
    failed = 0
    for job in jobs:
        res = pipe.publish(job)
        failed += bool(res.error)
    print(f"квота сьогодні: використано {pipe.quota.used()} з {pipe.quota.daily_limit}")
    return 1 if failed else 0


def cmd_captions(args) -> int:
    from audiotube.pipeline import Pipeline as _Pipeline
    from audiotube.youtube import Publisher, build_service

    cfg = _cfg(args)
    pipe = _Pipeline(cfg)
    job = pipe.db.get(args.id)
    if not job:
        print(f"задачу {args.id} не знайдено")
        return 1
    if not job.video_id:
        print("відео ще не завантажено на YouTube (спершу upload)")
        return 1
    srt = pipe._subtitles_path(job, cfg.workspace / job.slug)
    if not srt or not srt.exists():
        print("немає файлу субтитрів (спершу transcribe)")
        return 1
    pub = Publisher(build_service(cfg, interactive=True), cfg, pipe.quota)
    cid = pub.set_captions(job.video_id, srt)
    if cid:
        pipe.db.update(job.id, captions_id=cid)
        print(f"субтитри додано: {srt.name} (id {cid})")
        return 0
    print("YouTube не прийняв субтитри (див. повідомлення вище)")
    return 1


def cmd_publish(args) -> int:
    from audiotube.pipeline import Pipeline as _Pipeline
    from audiotube.youtube import Publisher, QuotaExceeded, build_service

    cfg = _cfg(args)
    pipe = _Pipeline(cfg)
    jobs, failed = [], 0
    for raw in args.ids:
        job = pipe.db.get(raw)
        if not job:
            print(f"задачу {raw} не знайдено")
            failed += 1
            continue
        if not job.video_id:
            print(f"[{job.id}] відео ще не завантажено на YouTube (спершу upload)")
            failed += 1
            continue
        jobs.append(job)

    if not jobs:
        return 1

    if args.dry_run:
        for job in jobs:
            print(f"[{job.id}] {job.video_id}: {args.privacy} (dry-run, нічого не змінено)")
        return 1 if failed else 0

    pub = Publisher(build_service(cfg, interactive=False), cfg, pipe.quota)
    for job in jobs:
        try:
            privacy = pub.set_privacy(job.video_id, args.privacy)
        except QuotaExceeded as e:
            print(f"! {e}")
            failed += 1
            break
        except Exception as e:  # noqa: BLE001 — одна помилка не зупиняє решту
            print(f"! [{job.id}] {e}")
            failed += 1
            continue
        print(f"[{job.id}] {job.title or job.slug}: {privacy} → {job.url}")
    print(f"квота сьогодні: {pipe.quota.used()} / {pipe.quota.daily_limit}")
    return 1 if failed else 0


def _has_transcript(pipe: Pipeline, job) -> bool:
    from audiotube.transcribe import TRANSCRIPT_NAME

    # path у БД міг застаріти; перевіряємо і типове місце у workspace
    candidates = [job.transcript, pipe.cfg.workspace / job.slug / TRANSCRIPT_NAME]
    return any(path is not None and path.exists() for path in candidates)


def _has_video(job) -> bool:
    """Чи має задача відео: локальний файл або вже завантажене на YouTube (spec 013)."""
    if job.video_id:
        return True
    return bool(job.video and job.video.is_file())


def _process(
    pipe: Pipeline,
    *,
    transcribe: bool,
    describe: bool,
    render: bool,
    upload: bool,
    force: bool = False,
    force_describe: bool = False,
    limit: int | None = None,
    missing_video: bool = False,
    no_upload: bool = False,
) -> None:
    """Один прохід конвеєра по незавершених задачах (опційно — лише перші N).

    `missing_video`: брати всі задачі без відео, незалежно від статусу (spec 013).
    `no_upload`: жодної публікації, навіть якщо `youtube.auto_upload: true`.
    """
    cfg = pipe.cfg
    pipe.scan()
    if missing_video:
        jobs = [job for job in pipe.db.list() if not _has_video(job)]
    else:
        jobs = pipe.db.list(("new", "transcribed", "described"))
    # spec 014: без аудіо транскрипція/рендер неможливі — не витрачаємо спроби задачі
    deleted = pipe.db.audio_deleted_job_ids()
    jobs = [job for job in jobs if job.id not in deleted]
    if limit is not None:
        jobs = jobs[:limit]
    for job in jobs:
        needs_transcript = job.status == "new" or (
            missing_video and not _has_transcript(pipe, job)
        )
        if transcribe and cfg.pipeline.auto_transcribe and needs_transcript:
            job = pipe.transcribe(job, force=force)

        needs_describe = (
            STATUS_ORDER[job.status] < STATUS_ORDER["described"] or force_describe
        )
        if (
            describe
            and cfg.pipeline.auto_describe
            and cfg.llm.provider != "none"
            and needs_describe
            and _has_transcript(pipe, job)
        ):
            job = pipe.describe(job, force=force or force_describe)

        needs_render = STATUS_ORDER[job.status] < STATUS_ORDER["rendered"] or missing_video
        if render and cfg.pipeline.auto_render and needs_render:
            pipe.render(job, force=force or missing_video)

    if not no_upload and (upload or cfg.youtube.auto_upload):
        for job in pipe.db.list(("rendered", "uploaded")):
            pipe.publish(job)


def cmd_run(args) -> int:
    cfg = _cfg(args)
    if args.missing_video and args.upload:
        raise SystemExit("--missing-video не поєднується з --upload: публікація на YouTube вимкнена")
    if not args.no_render:
        require_ffmpeg()
    pipe = Pipeline(cfg)
    added = pipe.scan()
    if added:
        print(f"нових аудіо: {len(added)}")
    _process(
        pipe,
        transcribe=not args.no_transcribe,
        describe=not args.no_describe,
        render=not args.no_render,
        upload=args.upload,
        force_describe=args.force_describe,
        limit=args.limit,
        missing_video=args.missing_video,
        no_upload=args.no_upload or args.missing_video,
    )
    return cmd_status(args)


def cmd_watch(args) -> int:
    cfg = _cfg(args)
    if not args.no_render:
        require_ffmpeg()
    pipe = Pipeline(cfg)
    print(f"стежу за {cfg.inbox} (інтервал {args.interval} с, Ctrl+C — вихід)")
    while True:
        _process(
            pipe,
            transcribe=not args.no_transcribe,
            describe=not args.no_describe,
            render=not args.no_render,
            upload=args.upload,
        )
        if args.once:
            return cmd_status(args)
        try:
            time.sleep(args.interval)
        except KeyboardInterrupt:
            print("\nзупинено")
            return 0


def cmd_status(args) -> int:
    pipe = Pipeline(_cfg(args))
    if getattr(args, "missing", False):
        try:
            return _print_missing(pipe.db)
        finally:
            pipe.db.close()
    jobs = pipe.db.list()
    if not jobs:
        print("задач поки немає. Покладіть аудіо в inbox/ і виконайте: audiotube scan")
    else:
        print(f"{'id':>3}  {'статус':<13} {'трив.':>7}  назва / посилання")
        print("-" * 82)
        for j in jobs:
            dur = fmt_time(j.duration) if j.duration else "—"
            title = j.title or j.audio.name
            print(f"{j.id:>3}  {STATUS_UA.get(j.status, j.status):<13} {dur:>7}  {title[:48]}")
            if j.url:
                print(f"{'':>26}{j.url}")
            if j.error:
                tries = f" (спроб: {j.attempts})" if j.attempts else ""
                print(f"{'':>26}! {j.error.splitlines()[0][:60]}{tries}")
    print(f"\nквота YouTube сьогодні: {pipe.quota.used()} / {pipe.quota.daily_limit}")
    return 0


def _print_missing(db: Database) -> int:
    rows = db.artifacts(state="missing")
    if not rows:
        print("усі синхронізовані перекази є в NotebookLM")
        return 0
    titles = {r["id"]: r["title"] for r in db.notebooks()}
    print(f"зникли з NotebookLM ({len(rows)}); локальні файли й задачі не змінено:")
    for r in rows:
        job = db.get(r["job_id"]) if r["job_id"] else None
        state = STATUS_UA.get(job.status, job.status) if job else "без задачі"
        print(f" - [{titles.get(r['notebook_id'], r['notebook_id'])}] {r['title']}  ({state})")
        if r["path"]:
            print(f"   {r['path']}")
    return 0


def cmd_playlists(args) -> int:
    from audiotube.youtube import Publisher, build_service

    cfg = _cfg(args)
    pipe = Pipeline(cfg)
    pub = Publisher(build_service(cfg), cfg, pipe.quota)
    for p in pub.list_playlists():
        count = p.get("contentDetails", {}).get("itemCount", "?")
        print(f"{p['snippet']['title']:<50} {count:>4} відео  [{p['status']['privacyStatus']}]  {p['id']}")
    return 0


def cmd_reset(args) -> int:
    pipe = Pipeline(_cfg(args))
    job = pipe.db.get(args.id)
    if not job:
        print(f"задачу {args.id} не знайдено")
        return 1
    fields = {"status": args.to, "error": None, "attempts": 0}
    if args.to == "new" and job.video_id and not args.forget_youtube:
        print("! відео вже на YouTube; рендер можна повторити, але завантаження не повториться.")
        print("  Щоб завантажити заново (як нове відео), додайте --forget-youtube")
    if args.forget_youtube:
        fields.update(video_id=None, playlist_id=None, captions_id=None)
    pipe.db.update(job.id, **fields)
    print(f"[{job.id}] статус -> {args.to}")
    return 0


def cmd_web(args) -> int:
    from audiotube.webui import serve

    cfg = _cfg(args)
    cfg.ensure_dirs()
    return serve(cfg, host=args.host, port=args.port, open_browser=args.open)


def cmd_notify(args) -> int:
    """NTF-R6: перевірити Telegram-бота до того, як вмикати `daemon.notify: telegram`."""
    from audiotube.notify import ENV_CHAT, ENV_TOKEN, telegram_env, telegram_transport

    if not args.test:
        print("вкажіть --test, щоб надіслати тестове повідомлення")
        return 2
    cfg = _cfg(args)
    text = f"🔔 AudioTube Studio: тестове сповіщення ({cfg.root.name}). Якщо ви це бачите — бот налаштований."
    if args.dry_run:
        print(f"[dry-run] буде надіслано в Telegram:\n{text}")
        return 0
    creds = telegram_env()
    if creds is None:
        print(f"не задано {ENV_TOKEN} і/або {ENV_CHAT} (у середовищі або .env) — див. docs/06_AUTOMATION.md")
        return 1
    if not telegram_transport(*creds, log=print)(text):
        return 1
    print(f"надіслано в чат {creds[1]}")
    return 0


def cmd_doctor(args) -> int:
    cfg = _cfg(args)
    problems = 0

    def line(ok: bool | None, title: str, detail: str = "") -> None:
        mark = "OK " if ok else ("!  " if ok is False else "—  ")
        print(f"{mark}{title}" + (f": {detail}" if detail else ""))

    print(f"AudioTube Studio {__version__} · {cfg.root}\n")
    line(None, "конфіг", str(cfg.root / "config.yaml"))

    ffmpeg = shutil.which("ffmpeg")
    try:
        ffprobe = ffprobe_bin()
    except FFmpegError:
        ffprobe = None
    line(bool(ffmpeg and ffprobe), "ffmpeg/ffprobe", f"{ffmpeg or 'немає'}, {ffprobe or 'немає'}")
    if not (ffmpeg and ffprobe):
        problems += 1
    elif ffmpeg:
        try:
            filters = subprocess.run(
                [ffmpeg, "-hide_banner", "-filters"], capture_output=True, text=True, timeout=15
            ).stdout
        except (OSError, subprocess.TimeoutExpired):
            filters = ""
        has_text = " drawtext " in filters
        line(has_text, "фільтр drawtext", "назва на відео" if has_text else "потрібен ffmpeg з libfreetype")
        if not has_text:
            problems += 1
        line(" subtitles " in filters, "фільтр subtitles", "для вшитих субтитрів (опційно)")

    from audiotube.render import find_font

    try:
        line(True, "шрифт", str(find_font(cfg)))
    except Exception as e:  # noqa: BLE001
        line(False, "шрифт", str(e))
        problems += 1

    from audiotube.transcribe import backend_report, resolve_backend

    for name, ok, note in backend_report(cfg):
        line(ok, f"транскрипція: {name}", note)
    try:
        line(True, "обраний бекенд", resolve_backend(cfg))
    except Exception as e:  # noqa: BLE001
        line(False, "обраний бекенд", str(e).splitlines()[0])
        problems += 1

    from audiotube.llm import provider_report

    ok, note = provider_report(cfg.llm)
    line(ok, f"LLM: {cfg.llm.provider}/{cfg.llm.model}", note)
    if not ok:
        problems += 1

    import importlib.util

    has_notebooklm = importlib.util.find_spec("notebooklm") is not None
    line(
        has_notebooklm,
        "NotebookLM клієнт",
        "є" if has_notebooklm else 'опційно: pip install "notebooklm-py[browser]"',
    )

    secret = cfg.path(cfg.youtube.client_secret)
    token = cfg.path(cfg.youtube.token)
    line(token.exists(), "YouTube токен", "є" if token.exists() else "запустіть audiotube auth")
    line(secret.exists(), "YouTube client_secret", "є" if secret.exists() else "див. docs/02_YOUTUBE_SETUP.md")
    if not token.exists() or not secret.exists():
        problems += 1

    from audiotube.browser_publish import find_chrome

    chrome = find_chrome(cfg)
    has_playwright = importlib.util.find_spec("playwright") is not None
    line(
        None,
        "браузерна публікація (spec 016)",
        f"Chrome: {chrome or 'не знайдено'}; Playwright: {'є' if has_playwright else 'немає'}",
    )

    from audiotube.notify import telegram_status

    tg_ok, tg_note = telegram_status(cfg)
    line(tg_ok, "Telegram-сповіщення", tg_note)
    if tg_ok is False:
        problems += 1

    nvidia = shutil.which("nvidia-smi")
    gpu_ok = False
    if nvidia:
        try:
            gpu_ok = subprocess.run(
                [nvidia, "-L"], capture_output=True, text=True, timeout=10
            ).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            gpu_ok = False
    line(gpu_ok, "NVIDIA GPU", "nvenc доступний" if gpu_ok else "CPU-рендер (libx264)")
    line(None, "квота YouTube", f"{cfg.youtube.daily_quota} од./добу, завантаження ~{cfg.youtube.upload_cost}")

    print(f"\nпапки: {cfg.inbox}, {cfg.output}, {cfg.workspace}")
    print(f"висновок: {'усе готово' if problems == 0 else f'проблем: {problems}'}")
    return 0 if problems == 0 else 1


def _positive_int(value: str) -> int:
    """argparse-тип для лічильників: ціле >= 1 (NIGHT-R3)."""
    try:
        number = int(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"очікується ціле число, отримано {value!r}") from e
    if number < 1:
        raise argparse.ArgumentTypeError("значення має бути >= 1")
    return number


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="audiotube", description="Аудіорозбори -> YouTube-відео")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("-c", "--config", help="шлях до config.yaml (за замовчуванням ./config.yaml)")
    p.add_argument("--root", help="корінь проєкту (за замовчуванням поточна папка)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="створити папки і config.yaml").set_defaults(func=cmd_init)

    s = sub.add_parser("sync", help="завантажити аудіо з NotebookLM у inbox/<ноутбук>/")
    s.add_argument("--dry-run", action="store_true", help="лише показати план, нічого не качати")
    s.add_argument("--notebook", help="id, назва або частина назви ноутбука")
    s.add_argument("--limit", type=int, help="не більше N нових файлів за запуск")
    s.add_argument("--force", action="store_true", help="перекачати навіть наявні файли")
    s.add_argument(
        "--restore-deleted", "--with-deleted",
        dest="restore_deleted", action="store_true",
        help="докачати аудіо, які були видалені після публікації (для описів)",
    )
    s.set_defaults(func=cmd_sync)

    s = sub.add_parser("import", help="додати вже завантажені вручну аудіо")
    s.add_argument("paths", nargs="+", help="файл або тека")
    s.add_argument("--move", action="store_true", help="перемістити замість копіювання")
    s.set_defaults(func=cmd_import)

    s = sub.add_parser("meta", help="шаблон метаданих (.yaml) поруч з аудіо")
    s.add_argument("audio", nargs="+")
    s.add_argument("--overwrite", action="store_true")
    s.set_defaults(func=cmd_meta)

    sub.add_parser("scan", help="зареєструвати нові аудіо з inbox/").set_defaults(func=cmd_scan)

    s = sub.add_parser("transcribe", help="транскрипція аудіо -> текст + субтитри")
    s.add_argument("ids", nargs="*", type=int)
    s.add_argument("--force", action="store_true", help="перезаписати наявний транскрипт")
    s.add_argument(
        "--missing", action="store_true",
        help="усі задачі без транскрипту, включно з uploaded/done",
    )
    s.add_argument("--limit", type=_positive_int, metavar="N", help="щонайбільше N задач за запуск")
    s.add_argument("--dry-run", action="store_true", help="лише показати план, без Whisper")
    s.set_defaults(func=cmd_transcribe)

    s = sub.add_parser("subtitles", help="перебудувати subtitles.srt з транскрипту за правилами spec 009")
    s.add_argument("ids", nargs="*", type=int, help="id задач (без id — усі з транскриптом)")
    s.add_argument("--force", action="store_true", help="перебудувати наявні SRT (стара версія → .bak)")
    s.add_argument("--dry-run", action="store_true", help="показати, що зміниться, нічого не писати")
    s.set_defaults(func=cmd_subtitles)

    s = sub.add_parser("describe", aliases=["plan"], help="LLM: назва, опис, теги, глави, плейлист")
    s.add_argument("ids", nargs="*", type=int)
    s.add_argument("--force", action="store_true", help="перегенерувати наявні метадані")
    s.set_defaults(func=cmd_describe)

    s = sub.add_parser("backfill", help="догенерувати описи й таймкоди для готових відео")
    s.add_argument("ids", nargs="*", type=int)
    s.add_argument("--force", action="store_true", help="перегенерувати навіть повні метадані")
    s.add_argument("--limit", type=_positive_int, metavar="N", help="щонайбільше N задач за запуск")
    s.add_argument("--dry-run", action="store_true", help="лише показати план, без LLM")
    s.set_defaults(func=cmd_backfill)

    s = sub.add_parser(
        "youtube-descriptions", help="оновити опис і таймкоди вже завантажених відео"
    )
    s.add_argument("ids", nargs="*", type=int)
    s.add_argument("--force", action="store_true", help="замінити наявний опис на YouTube")
    s.add_argument("--limit", type=_positive_int, metavar="N", help="щонайбільше N відео за запуск")
    s.add_argument("--dry-run", action="store_true", help="лише показати план, без запитів")
    s.add_argument(
        "--browser", action="store_true", help="через UI YouTube Studio, без Data API і квоти"
    )
    s.add_argument("--keep-open", action="store_true", help="не закривати Chrome після роботи")
    s.set_defaults(func=cmd_youtube_descriptions)

    s = sub.add_parser("render", help="відрендерити відео")
    s.add_argument("ids", nargs="*", type=int)
    s.add_argument("--preview", type=float, metavar="СЕК", help="лише перші N секунд (швидка перевірка вигляду)")
    s.add_argument("--force", action="store_true", help="перерендерити навіть уже готові")
    s.set_defaults(func=cmd_render)

    sub.add_parser("auth", help="авторизація YouTube").set_defaults(func=cmd_auth)

    s = sub.add_parser("browser-auth", help="вхід у Google у справжньому браузері (spec 016)")
    s.add_argument("--keep-open", action="store_true", help="не закривати Chrome після входу")
    s.set_defaults(func=cmd_browser_auth)

    s = sub.add_parser(
        "browser-upload", help="завантажити відео через UI YouTube Studio, без Data API"
    )
    s.add_argument("ids", nargs="*", type=int)
    s.add_argument(
        "--review", action="store_true",
        help="заповнити все й зупинитися: кнопку «Опублікувати» натискає людина",
    )
    s.add_argument("--dry-run", action="store_true", help="заповнити форму, не публікувати")
    s.add_argument("--keep-open", action="store_true", help="не закривати Chrome після роботи")
    s.set_defaults(func=cmd_browser_upload)

    s = sub.add_parser("upload", help="завантажити на YouTube, додати субтитри й плейлист")
    s.add_argument("ids", nargs="*", type=int)
    s.set_defaults(func=cmd_upload)

    s = sub.add_parser("captions", help="додати субтитри до вже завантаженого відео")
    s.add_argument("id", type=int)
    s.set_defaults(func=cmd_captions)

    s = sub.add_parser("publish", help="змінити приватність завантаженого відео")
    s.add_argument("ids", nargs="+", type=int)
    s.add_argument("--privacy", choices=("public", "unlisted", "private"), default="public")
    s.add_argument("--dry-run", action="store_true", help="лише показати, нічого не змінювати")
    s.set_defaults(func=cmd_publish)

    s = sub.add_parser("run", help="scan + transcribe + describe + render (+ upload)")
    publish = s.add_mutually_exclusive_group()
    publish.add_argument("--upload", action="store_true", help="завантажити навіть якщо auto_upload вимкнено")
    publish.add_argument(
        "--no-upload", action="store_true",
        help="не публікувати навіть якщо youtube.auto_upload: true",
    )
    s.add_argument("--no-transcribe", action="store_true", help="не робити транскрипцію")
    s.add_argument("--no-describe", action="store_true", help="не генерувати метадані через LLM")
    s.add_argument("--no-render", action="store_true", help="тільки підготувати дані, без відео")
    s.add_argument(
        "--force-describe", action="store_true",
        help="перегенерувати метадані LLM навіть якщо YAML уже існує (напр. від sync)",
    )
    s.add_argument(
        "--limit", type=_positive_int, metavar="N",
        help="обробити щонайбільше N задач черги за цей запуск",
    )
    s.add_argument(
        "--missing-video", action="store_true",
        help="дорендерити всі аудіо, у яких немає відео (без публікації на YouTube)",
    )
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("watch", help="стежити за inbox/ і обробляти нові аудіо")
    s.add_argument("--interval", type=int, default=60, help="період перевірки, секунд (типово 60)")
    s.add_argument("--upload", action="store_true", help="одразу завантажувати на YouTube")
    s.add_argument("--once", action="store_true", help="один прохід і вихід")
    s.add_argument("--no-transcribe", action="store_true")
    s.add_argument("--no-describe", action="store_true")
    s.add_argument("--no-render", action="store_true")
    s.set_defaults(func=cmd_watch)

    s = sub.add_parser("daemon", help="автоматика: sync + рендер + публікація в межах квоти")
    s.add_argument("--once", action="store_true", help="один цикл і вихід (для cron/systemd timer)")
    s.add_argument("--dry-run", action="store_true", help="показати, що буде зроблено, і вийти")
    s.add_argument("--no-sync", action="store_true", help="не звертатися до NotebookLM")
    s.add_argument("--max", type=int, help="не більше N відео за цикл")
    s.set_defaults(func=cmd_daemon)

    s = sub.add_parser("notify", help="сповіщення: перевірка Telegram-бота")
    s.add_argument("--test", action="store_true", help="надіслати тестове повідомлення")
    s.add_argument("--dry-run", action="store_true", help="лише показати текст, нічого не надсилати")
    s.set_defaults(func=cmd_notify)

    s = sub.add_parser("status", help="стан задач")
    s.add_argument("--missing", action="store_true", help="перекази, що зникли з NotebookLM")
    s.set_defaults(func=cmd_status)
    sub.add_parser("playlists", help="плейлисти каналу").set_defaults(func=cmd_playlists)

    s = sub.add_parser("reset", help="повернути задачу на крок")
    s.add_argument("id", type=int)
    s.add_argument("--to", choices=STATUSES, default="new")
    s.add_argument("--forget-youtube", action="store_true", help="забути video_id (наступний upload створить нове відео)")
    s.set_defaults(func=cmd_reset)

    s = sub.add_parser("web", help="локальний веб-інтерфейс")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--open", action="store_true", help="відкрити браузер")
    s.set_defaults(func=cmd_web)

    sub.add_parser("doctor", help="діагностика середовища").set_defaults(func=cmd_doctor)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args) or 0
    except FFmpegError as e:
        print(f"помилка FFmpeg: {e}", file=sys.stderr)
        return 2
    except RuntimeError as e:  # YouTubeError, TranscriptionError, LLMError тощо — без трейсбеку
        print(f"помилка: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nперервано", file=sys.stderr)
        return 130
    except ImportError as e:
        print(f"бракує залежності: {e}. Виконайте: pip install -e .", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
