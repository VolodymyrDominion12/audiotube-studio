"""Локальний веб-інтерфейс без зовнішніх залежностей (stdlib http.server).

Запуск: `audiotube web` → http://127.0.0.1:8765

Дає те, що потрібно для ручної перевірки перед публікацією: черга задач, прев'ю,
редагування YAML-метаданих, кнопки транскрипції/рендеру/завантаження.
Кожен запит створює власне з'єднання SQLite і виконується в окремому потоці.

Сторінка `/notebooks` (spec 008) показує ноутбуки NotebookLM → перекази → відео і дає запустити
синк; справжній синк бере той самий `data/daemon.lock`, що й демон.
"""

from __future__ import annotations

import json
import mimetypes
import sqlite3
import threading
import webbrowser
from collections import Counter
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import yaml

from audiotube import AUDIO_EXTENSIONS
from audiotube.browser_publish import PRIVACY_VALUES, BrowserAuthError
from audiotube.config import Config
from audiotube.daemon import daemon_lock, next_upload_at
from audiotube.db import Database, Job, QuotaTracker
from audiotube.media import has_ffmpeg
from audiotube.metadata import (
    MetadataError,
    VideoMeta,
    dump_sidecar,
    load_meta,
    rename_sidecar_title,
    sidecar_path,
)
from audiotube.notebooklm import Adapter
from audiotube.pipeline import STATUS_ORDER, Pipeline
from audiotube.sync import SyncReport, SyncService, _short_id
from audiotube.transcribe import SUBTITLES_NAME, TRANSCRIPT_NAME
from audiotube.transcript import Transcript

MAX_BODY = 1_000_000
PREVIEW_SECONDS = 20.0
# spec 021: попап не має тягнути мегабайти тексту в браузер
DETAILS_TEXT_LIMIT = 200_000


class WebError(RuntimeError):
    pass


class NotFound(WebError):
    """404: запитаного об'єкта немає."""


class Busy(WebError):
    """409: ресурс зайнятий (напр. замок демона)."""


def _rel(cfg: Config, path: Path | None) -> str | None:
    if not path:
        return None
    try:
        return str(path.resolve().relative_to(cfg.root.resolve()))
    except ValueError:
        return None


def _size(path: Path | None) -> int | None:
    if not path:
        return None
    try:
        return path.stat().st_size if path.is_file() else None
    except OSError:
        return None


def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if value < 1024 or unit == "ТБ":
            return f"{value:.0f} {unit}" if unit == "Б" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} ТБ"


def _ensure_managed(path: Path, base: Path, label: str) -> None:
    """spec 014: видаляємо лише те, що лежить у керованій теці."""
    if not _is_under(path.resolve(), base.resolve()):
        raise WebError(f"{label} поза {base.name}/: {path} — видалення заборонено")


def _unlink_file(path: Path, base: Path, label: str) -> int:
    """Видаляє файл у межах base; повертає звільнені байти (0, якщо файлу немає)."""
    _ensure_managed(path, base, label)
    if not path.exists():
        return 0
    if not path.is_file():
        raise WebError(f"{label} не є файлом: {path}")
    size = path.stat().st_size
    path.unlink()
    return size


def _transcript_path(cfg: Config, job: Job) -> Path:
    """spec 021: шлях із БД, інакше стандартний файл у workspace."""
    if job.transcript and job.transcript.exists():
        return job.transcript
    return cfg.workspace / job.slug / TRANSCRIPT_NAME


def _subtitles_path(cfg: Config, job: Job) -> Path:
    if job.subtitles and job.subtitles.exists():
        return job.subtitles
    return cfg.workspace / job.slug / SUBTITLES_NAME


def _safe_meta(job: Job) -> tuple[VideoMeta | None, Path, str | None]:
    """Читає sidecar; відсутній або невалідний YAML не валить сторінку."""
    side = sidecar_path(job.audio)
    if not side.exists():
        return None, side, None
    try:
        return load_meta(job.audio), side, None
    except (MetadataError, OSError) as e:
        return None, side, str(e)


def _clip(text: str, limit: int = DETAILS_TEXT_LIMIT) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def job_json(cfg: Config, job: Job, *, audio_deleted: bool = False) -> dict:
    preview = cfg.output / f"{job.slug}_preview.mp4"
    video = job.video
    meta, _, _ = _safe_meta(job)
    return {
        "id": job.id,
        "slug": job.slug,
        "status": job.status,
        "title": job.title or job.audio.name,
        "audio": job.audio.name,
        "duration": job.duration,
        "error": job.error,
        "url": job.url,
        "video": _rel(cfg, video),
        "thumbnail": _rel(cfg, job.thumbnail),
        "preview": _rel(cfg, preview if preview.exists() else None),
        "subtitles": _rel(cfg, job.subtitles),
        "captions": bool(job.captions_id),
        "playlist": bool(job.playlist_id),
        "has_transcript": _transcript_path(cfg, job).exists(),
        # spec 021: статуси для кнопок-посилань у картці
        "has_subtitles": _subtitles_path(cfg, job).exists(),
        "has_description": bool(meta and meta.description.strip()),
        # spec 014: керування локальними файлами
        "audio_exists": job.audio.is_file(),
        "audio_size": _size(job.audio),
        "audio_deleted": bool(audio_deleted),
        "video_exists": bool(video and video.is_file()),
        "video_size": _size(video),
        # spec 024: архівний запис ховається з активної черги
        "archived": bool(job.archived_at),
        "archived_at": job.archived_at,
    }


def disk_stats(cfg: Config, jobs: list[Job]) -> dict:
    """WEB2-R4: скільки аудіо лежить на диску і скільки з них поза чергою."""
    registered = {job.audio.resolve() for job in jobs}
    inbox_audio = [
        p for p in cfg.inbox.rglob("*")
        if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in AUDIO_EXTENSIONS
    ]
    output_videos = [p for p in cfg.output.glob("*.mp4") if p.is_file()]
    return {
        "inbox_audio": len(inbox_audio),
        "inbox_unregistered": sum(1 for p in inbox_audio if p.resolve() not in registered),
        "inbox_bytes": sum(_size(p) or 0 for p in inbox_audio),
        "output_videos": len(output_videos),
        "output_bytes": sum(_size(p) or 0 for p in output_videos),
    }


def _yaml_for(cfg: Config, job: Job) -> str:
    side = sidecar_path(job.audio)
    if side.exists():
        return side.read_text(encoding="utf-8")
    return dump_sidecar(load_meta(job.audio), header=f"Нові метадані для {job.audio.name}")


def save_meta_text(job: Job, text: str) -> None:
    """Валідує YAML перед записом, щоб не зламати наступний рендер."""
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        raise WebError(f"некоректний YAML: {e}") from e
    if not isinstance(data, dict):
        raise WebError("метадані мають бути YAML-об'єктом")
    try:
        VideoMeta.model_validate({**data, "title": data.get("title") or job.title or job.audio.stem})
    except (ValueError, MetadataError) as e:
        raise WebError(f"метадані не пройшли перевірку: {e}") from e
    sidecar_path(job.audio).write_text(text, encoding="utf-8")


class WebApp:
    def __init__(
        self,
        cfg: Config,
        host: str = "127.0.0.1",
        port: int = 8765,
        adapter: Adapter | None = None,
    ):
        self.cfg = cfg
        self.host = host
        self.port = port
        self.adapter = adapter  # None → справжній NotebookLM (build_adapter у SyncService)
        self.lock = threading.Lock()
        self._sync_state_lock = threading.Lock()
        self.sync_run: dict | None = None
        # spec 016: браузерна публікація виконується у фоні, по одній за раз
        self._browser_lock = threading.Lock()
        self.browser_thread: threading.Thread | None = None
        self.browser_state: dict = {
            "status": "idle",
            "job": None,
            "review": False,
            "message": "",
            "log": [],
            "video_id": None,
        }
        # spec 023: відкладена браузерна черга з інтервалом (типово 30 хв)
        self._queue_lock = threading.Lock()
        self._queue_stop = threading.Event()
        self._queue_wake = threading.Event()
        self._queue_running = False
        self._queue_thread: threading.Thread | None = None
        with Database(self.cfg.db_path) as db:
            db.recover_browser_queue()
            queue_enabled = db.get_kv("browser_queue_enabled", "0") == "1"
        if queue_enabled:
            self._ensure_queue_thread()

    def _ensure_queue_thread(self) -> None:
        with self._queue_lock:
            if self._queue_stop.is_set():
                return
            if self._queue_thread is None or not self._queue_thread.is_alive():
                self._queue_thread = threading.Thread(
                    target=self._queue_loop, daemon=True, name="browser-queue"
                )
                self._queue_thread.start()

    def shutdown(self) -> None:
        """Зупиняє фоновий планувальник браузерної черги."""
        self._queue_stop.set()
        self._queue_wake.set()
        thread = self._queue_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)

    # --- браузерна публікація (spec 016) ------------------------------------
    def start_browser_upload(self, job_id: int, review: bool = False) -> dict:
        """Запускає фонову публікацію через Chrome; повторний запуск — Busy."""
        with self._browser_lock:
            if self.browser_thread is not None and self.browser_thread.is_alive():
                raise Busy("браузер уже працює — дочекайтеся завершення")
            pipe = Pipeline(self.cfg, log=lambda *_: None)
            try:
                job = pipe.db.get(job_id)
            finally:
                pipe.db.close()
            if job is None:
                raise NotFound(f"задачу {job_id} не знайдено")
            if job.status == "done":
                raise WebError("задача вже опублікована")
            if job.status not in ("rendered", "uploaded"):
                raise WebError("спершу відрендеріть відео")
            if not job.video_id and not (job.video and job.video.exists()):
                raise WebError("файл відео не знайдено")
            self.browser_state = {
                "status": "running",
                "job": job_id,
                "review": review,
                "message": "відкриваю браузер…",
                "log": ["відкриваю Chrome…"],
                "video_id": None,
            }
            self.browser_thread = threading.Thread(
                target=self._browser_upload, args=(job_id, review), daemon=True
            )
            self.browser_thread.start()
        return {"ok": True, "started": True, "job": job_id, "review": review}

    def _browser_upload(self, job_id: int, review: bool) -> None:
        from audiotube.browser_publish import BrowserPublisher

        logs: list[str] = []

        def log(message) -> None:
            logs.append(str(message))
            self.browser_state["log"] = logs[-200:]
            self.browser_state["message"] = str(message)

        pipe = Pipeline(self.cfg, log=log, interactive=True)
        try:
            job = pipe.db.get(job_id)
            if job is None:
                raise WebError(f"задачу {job_id} не знайдено")
            publisher = BrowserPublisher(pipe, log=log)
            try:
                job = publisher.publish(job, review=review)
            finally:
                publisher.close()
            self.browser_state["video_id"] = job.video_id
            self.browser_state["status"] = "done" if job.status == "done" else "error"
            self.browser_state["message"] = job.error or (
                f"готово: {job.url}" if job.video_id else "готово"
            )
            self.browser_state["log"] = logs[-200:]
        except Exception as exc:  # noqa: BLE001 — веб-сервер не має падати
            self.browser_state["status"] = "error"
            self.browser_state["message"] = str(exc)
            self.browser_state["log"] = (logs + [f"помилка: {exc}"])[-200:]
        finally:
            pipe.db.close()

    def browser_snapshot(self) -> dict:
        with self._browser_lock:
            return {"ok": True, **self.browser_state}

    # --- плейлисти й відкладена браузерна черга (spec 023) -----------------
    def playlists(self) -> dict:
        """BPL-AC1: повертає плейлисти з SQLite, доповнені plan.known_playlists без дублікатів."""
        with Database(self.cfg.db_path) as db:
            rows = [dict(r) for r in db.list_playlists()]
        seen: set[str] = set()
        items: list[dict] = []
        for row in rows:
            title = (row.get("title") or "").strip()
            if not title:
                continue
            seen.add(title.lower())
            row["source"] = (
                "youtube" if (row.get("synced_at") or row.get("youtube_id")) else "local"
            )
            items.append(row)
        for known in self.cfg.plan.known_playlists:
            clean = (known or "").strip()
            if not clean or clean.lower() in seen:
                continue
            seen.add(clean.lower())
            items.append({
                "id": None,
                "youtube_id": None,
                "title": clean,
                "privacy": "private",
                "video_count": None,
                "synced_at": None,
                "created_at": None,
                "source": "config",
            })
        items.sort(key=lambda p: (p.get("title") or "").lower())
        return {"ok": True, "playlists": items}

    def start_playlists_sync(self) -> dict:
        """BPL-AC2: запускає фонове зчитування плейлистів з YouTube Studio через Chrome."""
        with self._browser_lock:
            if self.browser_thread is not None and self.browser_thread.is_alive():
                raise Busy("браузер уже працює — дочекайтеся завершення")
            self.browser_state = {
                "status": "running",
                "job": None,
                "review": False,
                "message": "оновлюю список плейлистів у YouTube Studio…",
                "log": ["відкриваю Chrome для синхронізації плейлистів…"],
                "video_id": None,
            }
            self.browser_thread = threading.Thread(
                target=self._sync_playlists, daemon=True
            )
            self.browser_thread.start()
        return {"ok": True, "started": True, "op": "playlists_sync"}

    def _sync_playlists(self) -> None:
        from audiotube.browser_publish import BrowserPublisher

        logs: list[str] = []

        def log(message) -> None:
            logs.append(str(message))
            self.browser_state["log"] = logs[-200:]
            self.browser_state["message"] = str(message)

        pipe = Pipeline(self.cfg, log=log, interactive=True)
        try:
            publisher = BrowserPublisher(pipe, log=log)
            try:
                items = publisher.list_playlists()
            finally:
                publisher.close()
            pipe.db.replace_synced_playlists(items)
            msg = f"синхронізовано плейлистів: {len(items)}"
            self.browser_state["status"] = "done"
            self.browser_state["message"] = msg
            self.browser_state["log"] = (logs + [msg])[-200:]
        except Exception as exc:  # noqa: BLE001
            self.browser_state["status"] = "error"
            self.browser_state["message"] = str(exc)
            self.browser_state["log"] = (logs + [f"помилка: {exc}"])[-200:]
        finally:
            pipe.db.close()

    def start_playlist_create(self, title: str, privacy: str = "private") -> dict:
        """BPL-AC3: створює (або знаходить існуючий) плейлист через браузер і зберігає в БД."""
        clean = (title or "").strip()
        if not clean:
            raise WebError("вкажіть назву плейлиста")
        priv = (privacy or "private").strip() or "private"
        if priv not in PRIVACY_VALUES:
            raise WebError(f"невідома приватність: {priv}. Можливі: {', '.join(PRIVACY_VALUES)}")
        with self._browser_lock:
            if self.browser_thread is not None and self.browser_thread.is_alive():
                raise Busy("браузер уже працює — дочекайтеся завершення")
            self.browser_state = {
                "status": "running",
                "job": None,
                "review": False,
                "message": f"створюю плейлист «{clean}» ({priv})…",
                "log": [f"відкриваю Chrome для створення плейлиста «{clean}»…"],
                "video_id": None,
            }
            self.browser_thread = threading.Thread(
                target=self._create_playlist, args=(clean, priv), daemon=True
            )
            self.browser_thread.start()
        return {"ok": True, "started": True, "title": clean, "privacy": priv}

    def _create_playlist(self, title: str, privacy: str) -> None:
        from audiotube.browser_publish import BrowserPublisher

        logs: list[str] = []

        def log(message) -> None:
            logs.append(str(message))
            self.browser_state["log"] = logs[-200:]
            self.browser_state["message"] = str(message)

        pipe = Pipeline(self.cfg, log=log, interactive=True)
        try:
            publisher = BrowserPublisher(pipe, log=log)
            try:
                pl = publisher.ensure_playlist(title, privacy=privacy)
            finally:
                publisher.close()
            pipe.db.upsert_playlist(
                youtube_id=pl.get("id") or pl.get("youtube_id"),
                title=pl.get("title") or title,
                privacy=pl.get("privacy") or privacy,
                video_count=pl.get("video_count"),
                synced=True,
            )
            msg = f"плейлист «{pl.get('title') or title}» готовий"
            self.browser_state["status"] = "done"
            self.browser_state["message"] = msg
            self.browser_state["log"] = (logs + [msg])[-200:]
        except Exception as exc:  # noqa: BLE001
            self.browser_state["status"] = "error"
            self.browser_state["message"] = str(exc)
            self.browser_state["log"] = (logs + [f"помилка: {exc}"])[-200:]
        finally:
            pipe.db.close()

    @staticmethod
    def _parse_interval(value) -> int:
        try:
            interval = int(value)
        except (TypeError, ValueError) as exc:
            raise WebError("інтервал має бути цілим числом хвилин") from exc
        if interval < 1:
            raise WebError("інтервал має бути не менше 1 хвилини")
        return interval

    def browser_queue_state(self) -> dict:
        with Database(self.cfg.db_path) as db:
            enabled = db.get_kv("browser_queue_enabled", "0") == "1"
            interval_raw = db.get_kv("browser_queue_interval_min", "30")
            try:
                interval = max(1, int(interval_raw or 30))
            except ValueError:
                interval = 30
            next_at = db.get_kv("browser_queue_next_at") or None
            last_at = db.get_kv("browser_queue_last_at") or None
            items = db.list_browser_queue()
        return {
            "ok": True,
            "enabled": enabled,
            "running": bool(self._queue_running),
            "interval_minutes": interval,
            "next_run_at": next_at,
            "last_run_at": last_at,
            "items": items,
        }

    def enqueue_browser_queue(
        self,
        job_ids: list[int],
        *,
        playlist_title: str,
        playlist_privacy: str = "private",
        video_privacy: str = "private",
        interval_minutes: int = 30,
        start: bool = True,
    ) -> dict:
        clean_playlist = (playlist_title or "").strip()
        if not clean_playlist:
            raise WebError("вкажіть назву плейлиста")
        pl_priv = (playlist_privacy or "private").strip() or "private"
        vid_priv = (video_privacy or "private").strip() or "private"
        if pl_priv not in PRIVACY_VALUES:
            raise WebError(f"невідома приватність плейлиста: {pl_priv}")
        if vid_priv not in PRIVACY_VALUES:
            raise WebError(f"невідома приватність відео: {vid_priv}")
        interval = self._parse_interval(interval_minutes)
        if not isinstance(job_ids, list) or not job_ids:
            raise WebError("оберіть хоча б одне відео для черги")

        valid_ids: list[int] = []
        seen_ids: set[int] = set()
        with Database(self.cfg.db_path) as db:
            for raw_id in job_ids:
                try:
                    jid = int(raw_id)
                except (TypeError, ValueError) as exc:
                    raise WebError(f"некоректний id задачі: {raw_id}") from exc
                if jid in seen_ids:
                    continue
                seen_ids.add(jid)
                job = db.get(jid)
                if job is None:
                    raise NotFound(f"задачу {jid} не знайдено")
                if job.status == "done":
                    raise WebError(f"задача #{jid} уже опублікована")
                if job.status not in ("rendered", "uploaded"):
                    raise WebError(f"задача #{jid}: спершу відрендеріть відео")
                if not job.video_id and not (job.video and job.video.exists()):
                    raise WebError(f"задача #{jid}: файл відео не знайдено")
                valid_ids.append(jid)

            if db.find_playlist_by_title(clean_playlist) is None:
                db.upsert_playlist(title=clean_playlist, privacy=pl_priv)

            was_enabled = db.get_kv("browser_queue_enabled", "0") == "1"
            added = db.enqueue_browser_items(
                valid_ids,
                playlist_title=clean_playlist,
                playlist_privacy=pl_priv,
                video_privacy=vid_priv,
            )
            db.set_kv("browser_queue_interval_min", str(interval))
            if start:
                if not was_enabled:
                    db.set_kv("browser_queue_next_at", "")
                db.set_kv("browser_queue_enabled", "1")
        if start:
            self._ensure_queue_thread()
            self._queue_wake.set()
        return {"ok": True, "added": added, "queue": self.browser_queue_state()}

    def start_browser_queue(self, interval_minutes: int | None = None) -> dict:
        with Database(self.cfg.db_path) as db:
            if interval_minutes is not None:
                db.set_kv("browser_queue_interval_min", str(self._parse_interval(interval_minutes)))
            db.set_kv("browser_queue_enabled", "1")
        self._ensure_queue_thread()
        self._queue_wake.set()
        return self.browser_queue_state()

    def pause_browser_queue(self) -> dict:
        with Database(self.cfg.db_path) as db:
            db.set_kv("browser_queue_enabled", "0")
        self._queue_wake.set()
        return self.browser_queue_state()

    def run_next_browser_queue(self) -> dict:
        with Database(self.cfg.db_path) as db:
            db.set_kv("browser_queue_next_at", "")
            db.set_kv("browser_queue_enabled", "1")
        self._ensure_queue_thread()
        self._queue_wake.set()
        return self.browser_queue_state()

    def delete_browser_queue_item(self, item_id: int) -> dict:
        with Database(self.cfg.db_path) as db:
            item = db.get_browser_queue_item(item_id)
            if item is None:
                raise NotFound(f"запис черги {item_id} не знайдено")
            if item["status"] == "running":
                raise Busy("позиція зараз завантажується — дочекайтеся завершення")
            db.delete_browser_queue_item(item_id)
        return self.browser_queue_state()

    def clear_browser_queue(self) -> dict:
        with Database(self.cfg.db_path) as db:
            removed = db.clear_finished_browser_queue()
        state = self.browser_queue_state()
        state["removed"] = removed
        return state

    def _queue_loop(self) -> None:
        while not self._queue_stop.is_set():
            self._queue_wake.clear()
            if not self.cfg.db_path.exists():
                break
            try:
                with Database(self.cfg.db_path) as db:
                    enabled = db.get_kv("browser_queue_enabled", "0") == "1"
                    next_at_raw = db.get_kv("browser_queue_next_at") or ""
                    pending = db.next_pending_browser_item() if enabled else None
            except sqlite3.Error:
                if self._queue_stop.is_set():
                    break
                self._queue_wake.wait(timeout=1.0)
                continue

            if not enabled or pending is None:
                self._queue_wake.wait(timeout=5.0)
                continue

            wait_sec = 0.0
            if next_at_raw:
                try:
                    next_dt = datetime.fromisoformat(next_at_raw)
                    if next_dt.tzinfo is None:
                        next_dt = next_dt.replace(tzinfo=timezone.utc)
                    wait_sec = (next_dt - datetime.now(timezone.utc)).total_seconds()
                except ValueError:
                    wait_sec = 0.0

            if wait_sec > 0:
                self._queue_wake.wait(timeout=min(5.0, wait_sec))
                continue

            with self._browser_lock:
                if self.browser_thread is not None and self.browser_thread.is_alive():
                    busy = True
                    worker = None
                else:
                    busy = False
                    self._queue_running = True
                    self.browser_state = {
                        "status": "running",
                        "job": pending["job_id"],
                        "review": False,
                        "message": f"черга: завантажую #{pending['job_id']} у «{pending['playlist_title']}»…",
                        "log": [f"черга: старт #{pending['job_id']} → «{pending['playlist_title']}»"],
                        "video_id": None,
                    }
                    worker = threading.Thread(
                        target=self._run_queue_item, args=(pending,), daemon=True
                    )
                    self.browser_thread = worker
                    worker.start()

            if busy:
                self._queue_wake.wait(timeout=1.0)
                continue

            while worker.is_alive() and not self._queue_stop.is_set():
                worker.join(timeout=0.5)

    def _run_queue_item(self, item: dict) -> None:
        from audiotube.browser_publish import BrowserPublisher

        logs: list[str] = []

        def log(message) -> None:
            logs.append(str(message))
            self.browser_state["log"] = logs[-200:]
            self.browser_state["message"] = str(message)

        item_id = int(item["id"])
        job_id = int(item["job_id"])
        now_start = datetime.now(timezone.utc).isoformat(timespec="seconds")
        pipe = Pipeline(self.cfg, log=log, interactive=False)
        auth_error = False
        err_msg = ""
        job = None
        try:
            pipe.db.update_browser_queue_item(item_id, status="running", started_at=now_start)
            job = pipe.db.get(job_id)
            if job is None:
                raise NotFound(f"задачу {job_id} не знайдено")
            publisher = BrowserPublisher(pipe, log=log)
            try:
                job = publisher.publish(
                    job,
                    review=False,
                    playlist=item["playlist_title"],
                    playlist_privacy=item["playlist_privacy"],
                    privacy=item["video_privacy"],
                )
            finally:
                auth_error = bool(getattr(publisher, "last_auth_error", False))
                publisher.close()
            job = pipe.db.get(job_id) or job
            if auth_error:
                err_msg = (job.error if job and job.error else "") or "потрібен вхід у YouTube"
        except BrowserAuthError as exc:
            auth_error = True
            err_msg = str(exc)
        except Exception as exc:  # noqa: BLE001
            err_msg = str(exc)

        try:
            now_dt = datetime.now(timezone.utc)
            now_iso = now_dt.isoformat(timespec="seconds")
            interval_raw = pipe.db.get_kv("browser_queue_interval_min", "30")
            try:
                interval = max(1, int(interval_raw or 30))
            except ValueError:
                interval = 30
            next_iso = (now_dt + timedelta(minutes=interval)).isoformat(timespec="seconds")

            if auth_error:
                msg = err_msg or "немає входу в YouTube"
                pipe.db.update_browser_queue_item(
                    item_id, status="error", error=msg, finished_at=now_iso
                )
                pipe.db.set_kv("browser_queue_enabled", "0")
                pipe.db.set_kv("browser_queue_next_at", "")
                self.browser_state["status"] = "error"
                self.browser_state["message"] = msg
                self.browser_state["log"] = (logs + [f"помилка входу (пауза): {msg}"])[-200:]
            elif job is not None and job.status == "done" and not err_msg:
                pipe.db.update_browser_queue_item(
                    item_id,
                    status="done",
                    video_id=job.video_id,
                    playlist_id=job.playlist_id,
                    error=None,
                    finished_at=now_iso,
                )
                if job.playlist_id and str(job.playlist_id).startswith("PL"):
                    pipe.db.upsert_playlist(
                        youtube_id=str(job.playlist_id),
                        title=item["playlist_title"],
                        privacy=item["playlist_privacy"],
                    )
                pipe.db.set_kv("browser_queue_last_at", now_iso)
                pipe.db.set_kv("browser_queue_next_at", next_iso)
                done_msg = f"готово: {job.url}" if job.video_id else "готово"
                self.browser_state["video_id"] = job.video_id
                self.browser_state["status"] = "done"
                self.browser_state["message"] = done_msg
                self.browser_state["log"] = (logs + [done_msg])[-200:]
            else:
                msg = err_msg or (job.error if job and job.error else "помилка браузерного завантаження")
                pipe.db.update_browser_queue_item(
                    item_id,
                    status="error",
                    video_id=job.video_id if job else None,
                    error=msg,
                    finished_at=now_iso,
                )
                pipe.db.set_kv("browser_queue_last_at", now_iso)
                pipe.db.set_kv("browser_queue_next_at", next_iso)
                self.browser_state["status"] = "error"
                self.browser_state["message"] = msg
                self.browser_state["log"] = (logs + [f"помилка: {msg}"])[-200:]
        finally:
            self._queue_running = False
            pipe.db.close()

    # --- серіалізація стану --------------------------------------------------
    def _snapshot(self, *, with_jobs: bool) -> dict:
        with self.lock:
            pipe = Pipeline(self.cfg, log=lambda *_: None)
            try:
                rows = pipe.db.list()
                deleted = pipe.db.audio_deleted_job_ids()
                jobs = (
                    [job_json(self.cfg, j, audio_deleted=j.id in deleted) for j in rows]
                    if with_jobs else []
                )
                used = pipe.quota.used()
                limit = pipe.quota.daily_limit
                files = disk_stats(self.cfg, rows)
            finally:
                pipe.db.close()
        by_status = {status: 0 for status in STATUS_ORDER}
        for row in rows:
            by_status[row.status] = by_status.get(row.status, 0) + 1
        data: dict = {
            "counts": {
                "total": len(rows),
                "by_status": by_status,
                "published": sum(1 for row in rows if row.video_id),
                "ready_to_publish": by_status.get("rendered", 0),
            },
            "files": files,
            "quota": {"used": used, "limit": limit},
            "config": {
                "llm": f"{self.cfg.llm.provider}/{self.cfg.llm.model}",
                "transcribe": f"{self.cfg.transcribe.backend}/{self.cfg.transcribe.model}",
                "language": self.cfg.youtube.language,
                "auto_upload": self.cfg.youtube.auto_upload,
                "burn_subtitles": self.cfg.render.burn_subtitles,
                "ffmpeg": has_ffmpeg(),
            },
        }
        if with_jobs:
            data["jobs"] = jobs
        return data

    def state(self) -> dict:
        return self._snapshot(with_jobs=True)

    def overview(self) -> dict:
        """WEB3-R1: легкий знімок для головної сторінки — без важких карток задач."""
        data = self._snapshot(with_jobs=False)
        data["sync"] = self.sync_state()
        return data

    # --- групи черги (spec 017) ----------------------------------------------
    @staticmethod
    def _blank_group(nb) -> dict:
        return {
            "key": nb["id"] if nb else "__none__",
            "id": nb["id"] if nb else None,
            "short_id": _short_id(nb["id"]) if nb else None,
            "title": nb["title"] if nb else "Без ноутбука",
            "duplicate_title": False,
            "slug": nb["slug"] if nb else None,
            "url": nb["url"] if nb else None,
            "synced_at": nb["synced_at"] if nb else None,
            "jobs": 0,
            "by_status": {status: 0 for status in STATUS_ORDER},
            "published": 0,
            "errors": 0,
            "ready": 0,
            "audio_deleted": 0,
            "can_sync": nb is not None,
        }

    @staticmethod
    def _add_job_to_group(group: dict, job: Job, deleted: set[int]) -> None:
        group["jobs"] += 1
        group["by_status"][job.status] = group["by_status"].get(job.status, 0) + 1
        if job.video_id:
            group["published"] += 1
        elif job.error:
            group["errors"] += 1
        if job.status == "rendered":
            group["ready"] += 1
        if job.id in deleted:
            group["audio_deleted"] += 1

    def _job_json_with_group(self, job: Job, mapping: dict, deleted: set[int]) -> dict:
        data = job_json(self.cfg, job, audio_deleted=job.id in deleted)
        nb_id, nb_title = mapping.get(job.id, (None, None))
        data["notebook_id"] = nb_id
        data["notebook_title"] = nb_title
        return data

    def groups(self) -> dict:
        """WEB3-R2: ноутбуки й «Без ноутбука» з лічильниками задач."""
        with Database(self.cfg.db_path) as db:
            notebooks = [dict(nb) for nb in db.notebooks() if not nb["archived_at"]]
            jobs = db.list()
            mapping = db.job_notebooks()
            deleted = db.audio_deleted_job_ids()

        title_counts = Counter((nb["title"] or "").strip().casefold() for nb in notebooks)
        by_id = {nb["id"]: self._blank_group(nb) for nb in notebooks}
        for nb in notebooks:
            norm = (nb["title"] or "").strip().casefold()
            by_id[nb["id"]]["duplicate_title"] = title_counts[norm] > 1
        unassigned = self._blank_group(None)
        for job in jobs:
            nb_id, _ = mapping.get(job.id, (None, None))
            group = by_id.get(nb_id) or unassigned
            self._add_job_to_group(group, job, deleted)

        # спершу ноутбуки з більшою чергою, далі порожні; «Без ноутбука» — у кінці
        result = sorted(
            by_id.values(),
            key=lambda g: (g["jobs"] == 0, -g["jobs"], (g["title"] or "").lower()),
        )
        if unassigned["jobs"]:
            result.append(unassigned)
        return {"ok": True, "groups": result}

    def group_jobs(self, key: str) -> dict:
        """WEB3-R3: задачі однієї групи; key = id ноутбука або __none__."""
        nb = None
        if key != "__none__":
            with Database(self.cfg.db_path) as db:
                row = db.notebook(key)
            if row is None:
                raise NotFound(f"ноутбук {key} не знайдено")
            if row["archived_at"]:
                raise NotFound(f"ноутбук {key} в архіві")
            nb = dict(row)

        with Database(self.cfg.db_path) as db:
            jobs = db.jobs_for_notebook(nb["id"] if nb else None)
            mapping = db.job_notebooks()
            deleted = db.audio_deleted_job_ids()

        group = self._blank_group(nb)
        for job in jobs:
            self._add_job_to_group(group, job, deleted)
        return {
            "ok": True,
            "group": group,
            "jobs": [self._job_json_with_group(job, mapping, deleted) for job in jobs],
        }

    def search_jobs(self, q: str, status: str) -> dict:
        """WEB3-R4: пошук по всій черзі без завантаження всіх груп."""
        if status and status not in STATUS_ORDER:
            raise WebError(f"невідомий статус: {status}")
        with Database(self.cfg.db_path) as db:
            jobs = db.list((status,) if status else None)
            mapping = db.job_notebooks()
            deleted = db.audio_deleted_job_ids()

        needle = (q or "").strip().lower()
        result = []
        for job in jobs:
            _, nb_title = mapping.get(job.id, (None, None))
            haystack = f"{job.title or ''} {job.audio.name} {job.slug} {nb_title or ''}".lower()
            if needle and needle not in haystack:
                continue
            result.append(self._job_json_with_group(job, mapping, deleted))
        return {"ok": True, "jobs": result, "total": len(result)}

    # --- дії -----------------------------------------------------------------
    def action(self, job_id: int, action: str, force: bool = False, privacy: str = "public") -> dict:
        logs: list[str] = []
        with self.lock:
            pipe = Pipeline(self.cfg, log=logs.append, interactive=False)
            try:
                job = pipe.db.get(job_id)
                if not job:
                    raise WebError(f"задачу {job_id} не знайдено")
                if job.archived_at and action not in ("archive", "unarchive"):
                    raise WebError("задача в архіві — спершу розархівуйте її")
                if action == "transcribe":
                    job = pipe.transcribe(job, force=force)
                elif action == "describe":
                    job = pipe.describe(job, force=force)
                elif action == "render":
                    job = pipe.render(job, force=force)
                elif action == "preview":
                    job = pipe.render(job, preview=PREVIEW_SECONDS, force=True)
                elif action == "upload":
                    job = pipe.publish(job)
                elif action == "publish":
                    if not job.video_id:
                        raise WebError("відео ще не завантажено на YouTube (спершу upload)")
                    from audiotube.youtube import PRIVACY_VALUES, Publisher, build_service

                    if privacy not in PRIVACY_VALUES:
                        raise WebError(f"некоректна приватність: {privacy}")
                    Publisher(
                        build_service(self.cfg, interactive=False), self.cfg, pipe.quota
                    ).set_privacy(job.video_id, privacy)
                    logs.append(f"приватність {privacy}: {job.url}")
                elif action == "reset":
                    job = pipe.db.update(job.id, status="new", error=None, attempts=0)
                elif action == "delete_audio":
                    job = self._delete_audio(pipe, job, logs)
                elif action == "restore_audio":
                    job = self._restore_audio(pipe, job, logs)
                elif action == "delete_video":
                    job = self._delete_video(pipe, job, logs)
                elif action == "archive":
                    job = self._archive(pipe, job, logs)
                elif action == "unarchive":
                    job = self._unarchive(pipe, job, logs)
                else:
                    raise WebError(f"невідома дія: {action}")
                deleted = pipe.db.audio_deleted_job_ids()
                payload = {"job": job_json(self.cfg, job, audio_deleted=job.id in deleted)}
            finally:
                pipe.db.close()
        payload["ok"] = True
        payload["log"] = logs
        payload["message"] = logs[-1] if logs else "готово"
        return payload

    # --- локальні файли (spec 014) -------------------------------------------
    def _delete_audio(self, pipe: Pipeline, job: Job, logs: list[str]) -> Job:
        """Видаляє аудіофайл, лишаючи задачу, YAML і прапорець «уже скачано»."""
        candidates = [job.audio, job.audio.with_name(job.audio.name + ".part")]
        for path in candidates:
            if path.exists():
                _ensure_managed(path, self.cfg.inbox, "аудіо")
        removed, freed = [], 0
        for path in candidates:
            if path.exists():
                freed += _unlink_file(path, self.cfg.inbox, "аудіо")
                removed.append(path.name)
        if removed:
            logs.append(f"[{job.id}] видалено аудіо: {', '.join(removed)} ({_human_size(freed)})")
        else:
            logs.append(f"[{job.id}] аудіо вже немає на диску")
        logs.append(f"[{job.id}] транскрипт і субтитри лишаються у workspace")
        marked = pipe.db.set_audio_deleted(job.id, job.audio, deleted=True)
        if marked:
            logs.append(f"[{job.id}] синк не качатиме його повторно (позначено артефактів: {marked})")
        else:
            logs.append(f"[{job.id}] артефакту NotebookLM немає — повторного завантаження не буде")
        return pipe.db.get(job.id)

    def _restore_audio(self, pipe: Pipeline, job: Job, logs: list[str]) -> Job:
        """Знімає прапорець; саме завантаження робить наступний sync."""
        if job.audio.exists():
            logs.append(f"[{job.id}] аудіо вже на диску: {job.audio.name}")
        marked = pipe.db.set_audio_deleted(job.id, job.audio, deleted=False)
        if marked:
            logs.append(f"[{job.id}] аудіо позначено для повторного завантаження; натисніть «Синк»")
        elif job.audio.exists():
            logs.append(f"[{job.id}] прапорець знято")
        else:
            logs.append(f"[{job.id}] немає артефакту NotebookLM — відновлювати нічого")
        return pipe.db.get(job.id)

    def _delete_video(self, pipe: Pipeline, job: Job, logs: list[str]) -> Job:
        """Видаляє локальні mp4, лишаючи video_id і всю історію YouTube."""
        candidates: list[Path] = []
        if job.video:
            candidates.append(job.video)
        candidates.append(self.cfg.output / f"{job.slug}.mp4")
        candidates.append(self.cfg.output / f"{job.slug}_preview.mp4")
        unique: list[Path] = []
        for path in candidates:
            if path.resolve() not in {p.resolve() for p in unique}:
                unique.append(path)
        # спершу перевіряємо всі наявні файли, щоб не видалити частину й упасти
        for path in unique:
            if path.exists():
                _ensure_managed(path, self.cfg.output, "відео")
        removed, freed = [], 0
        for path in unique:
            if path.exists():
                freed += _unlink_file(path, self.cfg.output, "відео")
                removed.append(path.name)
        if removed:
            logs.append(f"[{job.id}] видалено відео: {', '.join(removed)} ({_human_size(freed)})")
        else:
            logs.append(f"[{job.id}] відео на диску вже немає")
        logs.append(f"[{job.id}] транскрипт і субтитри лишаються у workspace")
        if job.video_id:
            logs.append(f"[{job.id}] на YouTube лишається: {job.url}")
        else:
            logs.append(f"[{job.id}] локальне відео можна відрендерити знову")
        return pipe.db.update(job.id, video=None)

    # --- архів (spec 024) -----------------------------------------------------
    def _archive_candidates(self, job: Job) -> tuple[list[Path], list[Path]]:
        """Шляхи аудіо/відео задачі; усі наявні мають бути в керованих теках."""
        audio_paths = [job.audio, job.audio.with_name(job.audio.name + ".part")]
        video_paths: list[Path] = []
        if job.video:
            video_paths.append(job.video)
        video_paths.append(self.cfg.output / f"{job.slug}.mp4")
        video_paths.append(self.cfg.output / f"{job.slug}_preview.mp4")

        def unique(paths: list[Path], base: Path, label: str) -> list[Path]:
            seen: set[Path] = set()
            result: list[Path] = []
            for path in paths:
                key = path.resolve()
                if key in seen:
                    continue
                seen.add(key)
                result.append(path)
            # спершу перевіряємо всі наявні файли, щоб не видалити частину й упасти
            for path in result:
                if path.exists():
                    _ensure_managed(path, base, label)
            return result

        return (
            unique(audio_paths, self.cfg.inbox, "аудіо"),
            unique(video_paths, self.cfg.output, "відео"),
        )

    def _archive(self, pipe: Pipeline, job: Job, logs: list[str]) -> Job:
        """Прибирає локальні аудіо/відео, ховає задачу з черги, лишаючи історію."""
        if job.archived_at:
            logs.append(f"[{job.id}] уже в архіві: {job.archived_at}")
            return job

        audio_paths, video_paths = self._archive_candidates(job)

        removed_audio, freed_audio = [], 0
        for path in audio_paths:
            if path.exists():
                freed_audio += _unlink_file(path, self.cfg.inbox, "аудіо")
                removed_audio.append(path.name)
        removed_video, freed_video = [], 0
        for path in video_paths:
            if path.exists():
                freed_video += _unlink_file(path, self.cfg.output, "відео")
                removed_video.append(path.name)

        artifacts = pipe.db.job_artifacts(job.id, job.audio)
        audio_ids = [str(r["id"]) for r in artifacts]
        notebook_title = None
        for row in artifacts:
            nb = pipe.db.notebook(row["notebook_id"]) if row["notebook_id"] else None
            if nb and not notebook_title:
                notebook_title = nb["title"]

        job = pipe.db.set_archived(job.id, archived=True)
        marked = pipe.db.set_audio_deleted(job.id, job.audio, deleted=True)

        if removed_audio:
            logs.append(f"[{job.id}] видалено аудіо: {', '.join(removed_audio)} ({_human_size(freed_audio)})")
        else:
            logs.append(f"[{job.id}] аудіо на диску вже немає")
        if removed_video:
            logs.append(f"[{job.id}] видалено відео: {', '.join(removed_video)} ({_human_size(freed_video)})")
        else:
            logs.append(f"[{job.id}] відео на диску вже немає")
        if notebook_title:
            logs.append(f"[{job.id}] ноутбук у архіві: {notebook_title}")
        if audio_ids:
            logs.append(f"[{job.id}] збережено id аудіо: {', '.join(audio_ids)} (артефактів: {marked})")
        else:
            logs.append(f"[{job.id}] артефакту NotebookLM немає — id аудіо не збережено")
        if job.video_id:
            logs.append(f"[{job.id}] збережено id відео: {job.video_id}, посилання: {job.url}")
        else:
            logs.append(f"[{job.id}] відео ще не публікувалося")
        logs.append(f"[{job.id}] запис прибрано з черги й синку; розархівувати — сторінка «Архів»")
        return job

    def _unarchive(self, pipe: Pipeline, job: Job, logs: list[str]) -> Job:
        """Повертає задачу в чергу; аудіо завантажить наступний sync, не ця дія."""
        if not job.archived_at:
            logs.append(f"[{job.id}] не в архіві")
            return job
        for row in pipe.db.job_artifacts(job.id, job.audio):
            nb = pipe.db.notebook(row["notebook_id"]) if row["notebook_id"] else None
            if nb and nb["archived_at"]:
                raise WebError("ноутбук в архіві — спершу розархівуйте його")
        marked = pipe.db.set_audio_deleted(job.id, job.audio, deleted=False)
        job = pipe.db.set_archived(job.id, archived=False)
        logs.append(f"[{job.id}] розархівовано: запис повернуто в чергу")
        if marked:
            logs.append(f"[{job.id}] аудіо знову доступне для синку; натисніть «Синк»")
        else:
            logs.append(f"[{job.id}] артефакту NotebookLM немає — аудіо не повернеться")
        if job.video_id:
            logs.append(f"[{job.id}] історія YouTube лишається: {job.url}")
        return job

    def _archive_notebook(self, pipe: Pipeline, nb: sqlite3.Row, logs: list[str]) -> int:
        """Архівує всі активні задачі ноутбука; спершу перевіряє шляхи всіх файлів."""
        if nb["archived_at"]:
            logs.append(f"ноутбук «{nb['title']}» уже в архіві")
            return 0
        jobs = pipe.db.jobs_for_notebook(nb["id"])
        for job in jobs:
            self._archive_candidates(job)
        for job in jobs:
            self._archive(pipe, job, logs)
        pipe.db.set_notebook_archived(nb["id"], archived=True)
        if jobs:
            logs.append(f"ноутбук «{nb['title']}» заархівовано: записів {len(jobs)}")
        else:
            logs.append(f"ноутбук «{nb['title']}» заархівовано: активних записів не було")
        return len(jobs)

    def _unarchive_notebook(self, pipe: Pipeline, nb: sqlite3.Row, logs: list[str]) -> int:
        """Повертає всі задачі ноутбука; аудіо завантажить наступний sync."""
        if not nb["archived_at"]:
            logs.append(f"ноутбук «{nb['title']}» не в архіві")
            return 0
        jobs = pipe.db.jobs_for_notebook(nb["id"], include_archived=True)
        for job in jobs:
            pipe.db.set_archived(job.id, archived=False)
            pipe.db.set_audio_deleted(job.id, job.audio, deleted=False)
        pipe.db.set_notebook_archived(nb["id"], archived=False)
        logs.append(f"ноутбук «{nb['title']}» розархівовано: записів {len(jobs)}")
        if jobs:
            logs.append("аудіо повернеться наступним синком; натисніть «Синк»")
        return len(jobs)

    def notebook_archive(self, notebook_id: str, action: str) -> dict:
        """ARC-R11/R15: архів/розархів цілого ноутбука зі збереженням історії."""
        logs: list[str] = []
        with self.lock:
            pipe = Pipeline(self.cfg, log=logs.append, interactive=False)
            try:
                nb = pipe.db.notebook(notebook_id)
                if nb is None:
                    raise NotFound(f"ноутбук {notebook_id} не знайдено")
                if action == "archive":
                    count = self._archive_notebook(pipe, nb, logs)
                elif action == "unarchive":
                    count = self._unarchive_notebook(pipe, nb, logs)
                else:
                    raise WebError(f"невідома дія ноутбука: {action}")
                row = pipe.db.notebook(notebook_id)
                notebook = {
                    "id": row["id"],
                    "title": row["title"],
                    "slug": row["slug"],
                    "url": row["url"],
                    "archived": bool(row["archived_at"]),
                    "archived_at": row["archived_at"],
                }
            finally:
                pipe.db.close()
        return {
            "ok": True,
            "action": action,
            "notebook": notebook,
            "archived": count if action == "archive" else 0,
            "restored": count if action == "unarchive" else 0,
            "log": logs,
            "message": logs[-1] if logs else "готово",
        }

    def archive(self) -> dict:
        """ARC-R6/R13: заархівовані записи й папки ноутбуків."""
        with Database(self.cfg.db_path) as db:
            jobs = db.archived_jobs()
            notebook_by_id = {str(row["id"]): dict(row) for row in db.notebooks()}
            items = []
            for job in jobs:
                arts = db.job_artifacts(job.id, job.audio)
                audios, notebook = [], None
                for row in arts:
                    nb = notebook_by_id.get(str(row["notebook_id"]))
                    if nb and notebook is None:
                        notebook = {
                            "id": nb["id"],
                            "title": nb["title"],
                            "slug": nb["slug"],
                            "url": nb["url"],
                            "archived": bool(nb["archived_at"]),
                            "archived_at": nb["archived_at"],
                        }
                    audios.append(
                        {
                            "audio_id": str(row["id"]),
                            "title": row["title"],
                            "created_at": row["created_at"],
                            "duration": row["duration"],
                            "bytes": row["bytes"],
                            "state": row["state"],
                        }
                    )
                items.append(
                    {
                        "id": job.id,
                        "title": job.title or job.audio.name,
                        "slug": job.slug,
                        "status": job.status,
                        "archived_at": job.archived_at,
                        "notebook": notebook,
                        "audios": audios,
                        "video_id": job.video_id,
                        "video_url": job.url,
                        "playlist_id": job.playlist_id,
                        "captions_id": job.captions_id,
                        "thumbnail": _rel(self.cfg, job.thumbnail),
                        "has_transcript": _transcript_path(self.cfg, job).exists(),
                        "has_subtitles": _subtitles_path(self.cfg, job).exists(),
                        "audio_exists": job.audio.is_file(),
                        "video_exists": bool(job.video and job.video.is_file()),
                    }
                )
        groups: dict[str, dict] = {}
        for item in items:
            nb = item["notebook"]
            key = nb["id"] if nb else "__none__"
            group = groups.setdefault(
                key, {"key": key, "notebook": nb, "items": [], "total": 0}
            )
            group["items"].append(item)
            group["total"] += 1
        return {"ok": True, "items": items, "total": len(items), "groups": list(groups.values())}

    def scan(self) -> dict:
        logs: list[str] = []
        with self.lock:
            pipe = Pipeline(self.cfg, log=logs.append, interactive=False)
            try:
                added = pipe.scan()
                count = len(added)
            finally:
                pipe.db.close()
        return {"ok": True, "added": count, "log": logs, "message": f"нових аудіо: {count}"}

    def meta(self, job_id: int) -> dict:
        with self.lock:
            pipe = Pipeline(self.cfg, log=lambda *_: None)
            try:
                job = pipe.db.get(job_id)
                if not job:
                    raise WebError(f"задачу {job_id} не знайдено")
                return {"ok": True, "yaml": _yaml_for(self.cfg, job), "path": str(sidecar_path(job.audio))}
            finally:
                pipe.db.close()

    def save_meta(self, job_id: int, text: str) -> dict:
        with self.lock:
            pipe = Pipeline(self.cfg, log=lambda *_: None)
            try:
                job = pipe.db.get(job_id)
                if not job:
                    raise WebError(f"задачу {job_id} не знайдено")
                save_meta_text(job, text)
                meta = load_meta(job.audio)
                pipe.db.update(job.id, title=meta.title, error=None)
                deleted = pipe.db.audio_deleted_job_ids()
                return {
                    "ok": True, "message": "метадані збережено",
                    "job": job_json(self.cfg, job, audio_deleted=job.id in deleted),
                }
            finally:
                pipe.db.close()

    def rename_job(self, job_id: int, title: str) -> dict:
        """Швидко змінює локальну назву задачі й YAML (spec 025)."""
        clean = (title or "").strip()
        if not clean:
            raise WebError("назва відео не може бути порожньою")
        with self.lock:
            pipe = Pipeline(self.cfg, log=lambda *_: None)
            try:
                job = pipe.db.get(job_id)
                if not job:
                    raise NotFound(f"задачу {job_id} не знайдено")
                try:
                    rename_sidecar_title(job.audio, clean)
                except MetadataError as e:
                    raise WebError(str(e)) from e
                job = pipe.db.update(job.id, title=clean)
                deleted = pipe.db.audio_deleted_job_ids()
                return {
                    "ok": True,
                    "message": f"назву змінено: «{clean}»",
                    "job": job_json(self.cfg, job, audio_deleted=job.id in deleted),
                }
            finally:
                pipe.db.close()

    # --- деталі відео для попапа (spec 021) ---------------------------------
    def job_details(self, job_id: int) -> dict:
        """JDET-R7: SRT, транскрипт, опис і стан YouTube для однієї задачі."""
        with Database(self.cfg.db_path) as db:
            job = db.get(job_id)
            if job is None:
                raise NotFound(f"задачу {job_id} не знайдено")
            deleted = job.id in db.audio_deleted_job_ids()

        meta, side, meta_error = _safe_meta(job)
        srt_path = _subtitles_path(self.cfg, job)
        transcript_path = _transcript_path(self.cfg, job)

        srt_text, srt_error, cues = "", None, 0
        if srt_path.exists():
            try:
                srt_text = srt_path.read_text(encoding="utf-8")
                cues = sum(1 for line in srt_text.splitlines() if "-->" in line)
            except OSError as e:
                srt_error = f"{type(e).__name__}: {e}"
        srt_text, srt_truncated = _clip(srt_text)
        subtitles = {
            "exists": srt_path.exists(),
            "path": _rel(self.cfg, srt_path) or str(srt_path),
            "cues": cues,
            "bytes": _size(srt_path),
            "text": srt_text,
            "truncated": srt_truncated,
            "error": srt_error,
        }

        transcript = {
            "exists": transcript_path.exists(),
            "path": _rel(self.cfg, transcript_path) or str(transcript_path),
            "segments": 0,
            "language": "",
            "duration": 0,
            "text": "",
            "truncated": False,
            "error": None,
        }
        if transcript_path.exists():
            try:
                parsed = Transcript.load(transcript_path)
                text, truncated = _clip(parsed.text)
                transcript.update(
                    segments=len(parsed.segments),
                    language=parsed.language,
                    duration=parsed.duration,
                    text=text,
                    truncated=truncated,
                )
            except (OSError, ValueError, KeyError, TypeError) as e:
                transcript["error"] = f"{type(e).__name__}: {e}"

        description_text, desc_truncated = _clip(meta.description if meta else "")
        description = {
            "exists": bool(meta and meta.description.strip()),
            "path": _rel(self.cfg, side) or str(side),
            "title": meta.title if meta else None,
            "text": description_text.strip(),
            "truncated": desc_truncated,
            "chapters": [{"time": c.time, "title": c.title} for c in (meta.chapters if meta else [])],
            "tags": list(meta.tags) if meta else [],
            "playlist": meta.playlist if meta else None,
            "error": meta_error,
        }
        return {
            "ok": True,
            "job": job_json(self.cfg, job, audio_deleted=deleted),
            "subtitles": subtitles,
            "transcript": transcript,
            "description": description,
            "youtube": {
                "url": job.url,
                "captions": bool(job.captions_id),
                "captions_id": job.captions_id,
            },
        }

    # --- ноутбуки (spec 008) -------------------------------------------------
    def notebooks(self) -> dict:
        """WEB-R1: ноутбуки з лічильниками."""
        with Database(self.cfg.db_path) as db:
            rows = db.notebook_stats()
        keys = ("id", "title", "slug", "url", "sources", "synced_at",
                "downloaded", "missing", "deleted", "published", "errors", "queued")
        title_counts = Counter((r["title"] or "").strip().casefold() for r in rows)
        items = []
        for r in rows:
            item = {k: r[k] for k in keys}
            item["short_id"] = _short_id(r["id"])
            item["duplicate_title"] = title_counts[(r["title"] or "").strip().casefold()] > 1
            items.append(item)
        return {"ok": True, "notebooks": items}

    def notebook(self, notebook_id: str) -> dict:
        """WEB-R2: перекази одного ноутбука."""
        with Database(self.cfg.db_path) as db:
            nb = db.notebook(notebook_id)
            if nb is None:
                raise NotFound(f"ноутбук {notebook_id} не знайдено")
            if nb["archived_at"]:
                raise NotFound(f"ноутбук {notebook_id} в архіві")
            rows = db.notebook_items(notebook_id)
        items = [
            {
                "id": r["id"],
                "title": r["title"],
                "created_at": r["created_at"],
                "duration": r["duration"],
                "state": r["state"],
                "job_id": r["job_id"],
                "job_status": r["job_status"],
                "attempts": r["attempts"],
                "audio_deleted": bool(r["audio_deleted"]),
                "audio_exists": bool(r["path"] and Path(r["path"]).is_file()),
                "url": f"https://youtu.be/{r['video_id']}" if r["video_id"] else None,
                "error": r["error"].splitlines()[0] if r["error"] else None,
            }
            for r in rows
        ]
        notebook = {k: nb[k] for k in ("id", "title", "slug", "url", "sources", "synced_at")}
        return {"ok": True, "notebook": notebook, "items": items}

    def daemon_state(self) -> dict:
        """WEB-R5: бюджет, квота, наступне вікно публікації, чи працює демон."""
        with Database(self.cfg.db_path) as db:
            quota = QuotaTracker(db, self.cfg.youtube.daily_quota)
            nxt = next_upload_at(self.cfg, db)
            data = {
                "uploads_today": db.uploads_count(),
                "videos_per_day": self.cfg.daemon.videos_per_day,
                "quota": {"remaining": quota.remaining(), "limit": quota.daily_limit},
                "next_upload_at": nxt.isoformat(timespec="seconds") if nxt else None,
            }
        data["running"] = daemon_lock(self.cfg).is_locked()
        data["ok"] = True
        return data

    def sync(self, dry_run: bool) -> dict:
        """WEB-R3/R4: синк з UI. Справжній — лише під замком демона, dry-run — без замка."""
        logs: list[str] = []
        lock = daemon_lock(self.cfg)
        if not dry_run and not lock.acquire():
            raise Busy("демон уже працює (замок зайнятий) — синк з UI не запущено, спробуйте пізніше")
        try:
            with Database(self.cfg.db_path) as db:
                service = SyncService(self.cfg, db=db, adapter=self.adapter, log=logs.append)
                report = service.run(dry_run=dry_run)
        finally:
            lock.release()
        return {
            "ok": True,
            "dry_run": dry_run,
            "report": report_json(report),
            "log": logs,
            "message": _sync_summary(report, dry_run),
        }

    # --- синк одного ноутбука (spec 017) ------------------------------------
    @staticmethod
    def _run_json(run: dict) -> dict:
        return {
            "notebook_id": run["notebook_id"],
            "title": run["title"],
            "status": run["status"],
            "started_at": run["started_at"],
            "finished_at": run["finished_at"],
            "processed": run["processed"],
            "total": run["total"],
            "remaining": run["remaining"],
            "error": run["error"],
            "message": run["message"],
            "report": run["report"],
            "jobs": list(run["jobs"]),
            "log": list(run["log"][-40:]),
        }

    def sync_state(self) -> dict | None:
        with self._sync_state_lock:
            return self._run_json(self.sync_run) if self.sync_run else None

    def _run_set(self, run: dict, **fields) -> None:
        with self._sync_state_lock:
            run.update(fields)

    def _run_log(self, run: dict, line: str) -> None:
        with self._sync_state_lock:
            run["log"].append(str(line))
            run["message"] = str(line)

    def start_notebook_sync(self, notebook_id: str) -> dict:
        """WEB3-R5: синк + рендер одного ноутбука у фоні (без публікації)."""
        with Database(self.cfg.db_path) as db:
            row = db.notebook(notebook_id)
        if row is None:
            raise NotFound(f"ноутбук {notebook_id} не знайдено")
        if row["archived_at"]:
            raise WebError("ноутбук в архіві — спершу розархівуйте його")
        nb = dict(row)

        with self._sync_state_lock:
            active = self.sync_run
            if active and active["status"] == "running":
                raise Busy(f"уже виконується синк ноутбука «{active['title']}»")

        lock = daemon_lock(self.cfg)
        if not lock.acquire():
            raise Busy(
                "демон уже працює (замок зайнятий) — синк ноутбука не запущено, спробуйте пізніше"
            )
        run = {
            "notebook_id": notebook_id,
            "title": nb["title"],
            "status": "running",
            "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "finished_at": None,
            "processed": 0,
            "total": 0,
            "remaining": 0,
            "error": None,
            "message": "синхронізую…",
            "report": None,
            "jobs": [],
            "log": [],
        }
        with self._sync_state_lock:
            self.sync_run = run
        try:
            threading.Thread(
                target=self._notebook_sync_worker, args=(run, lock), daemon=True
            ).start()
        except Exception:
            lock.release()
            with self._sync_state_lock:
                self.sync_run = None
            raise
        with self._sync_state_lock:
            snapshot = self._run_json(run)
        return {"ok": True, "run": snapshot}

    def notebook_sync(self, notebook_id: str) -> dict:
        """WEB3-R9: стан фонового прогону для конкретного ноутбука."""
        with Database(self.cfg.db_path) as db:
            row = db.notebook(notebook_id)
            if row is None:
                raise NotFound(f"ноутбук {notebook_id} не знайдено")
            if row["archived_at"]:
                raise NotFound(f"ноутбук {notebook_id} в архіві")
        with self._sync_state_lock:
            run = (
                self._run_json(self.sync_run)
                if self.sync_run and self.sync_run["notebook_id"] == notebook_id
                else None
            )
        return {"ok": True, "run": run}

    def _notebook_sync_worker(self, run: dict, lock) -> None:
        db = None
        try:
            db = Database(self.cfg.db_path)
            log = lambda line: self._run_log(run, line)  # noqa: E731 — короткий колбек
            pipe = Pipeline(self.cfg, db=db, log=log, interactive=False)
            service = SyncService(self.cfg, db=db, adapter=self.adapter, log=log)
            report = service.run(notebook=run["notebook_id"])
            self._run_set(run, report=report_json(report))
            self._run_log(run, _sync_summary(report, False))

            deleted = db.audio_deleted_job_ids()
            all_jobs = db.jobs_for_notebook(run["notebook_id"])
            pending = [
                job
                for job in all_jobs
                if job.video_id is None
                and STATUS_ORDER.get(job.status, 0) < STATUS_ORDER["rendered"]
            ]
            no_audio = [job for job in pending if job.id in deleted]
            missing = [job for job in pending if job.id not in deleted and not job.audio.exists()]
            exhausted = [
                job for job in pending if job.attempts >= self.cfg.daemon.max_attempts
            ]
            if no_audio:
                self._run_log(run, f"пропущено задач з видаленим аудіо: {len(no_audio)}")
            if missing:
                self._run_log(run, f"пропущено задач без аудіофайлу: {len(missing)}")
            if exhausted:
                self._run_log(
                    run,
                    f"пропущено задач після {self.cfg.daemon.max_attempts} спроб: {len(exhausted)}",
                )
            candidates = [
                job
                for job in pending
                if job.id not in deleted
                and job.audio.exists()
                and job.attempts < self.cfg.daemon.max_attempts
            ]
            limit = self.cfg.notebooklm.max_per_run
            selected = candidates[:limit]
            self._run_set(
                run, total=len(selected), remaining=max(0, len(candidates) - len(selected))
            )

            for job in selected:
                self._run_log(run, f"[{job.id}] {job.title or job.audio.name}: обробка…")
                job = db.update(job.id, error=None)
                job = self._advance_job(pipe, job)
                if job.error:
                    attempts = db.bump_attempt(job.id)
                    first = job.error.splitlines()[0]
                    self._run_log(run, f"[{job.id}] помилка (спроба {attempts}): {first}")
                else:
                    with self._sync_state_lock:
                        run["processed"] += 1
                        run["jobs"].append(
                            {
                                "id": job.id,
                                "title": job.title or job.audio.name,
                                "status": job.status,
                                "url": job.url,
                            }
                        )
                    self._run_log(run, f"[{job.id}] готово: {job.status}")

            with self._sync_state_lock:
                processed = run["processed"]
                remaining = run["remaining"]
            if not candidates:
                if pending:
                    message = f"синк готово; задач для рендеру немає (пропущено {len(pending)})"
                else:
                    message = "синк готово; незавершених задач немає"
            else:
                message = f"готово: відео {processed}"
                if remaining:
                    message += f"; ще {remaining} у черзі — натисніть «Синк + відео» ще раз"
            self._run_set(
                run,
                status="done",
                finished_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                message=message,
            )
        except Exception as e:  # noqa: BLE001 — фоновий прогін не має валити сервер
            self._run_set(
                run,
                status="error",
                error=f"{type(e).__name__}: {e}",
                finished_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                message=f"помилка: {e}",
            )
            self._run_log(run, f"ПОМИЛКА: {e}")
        finally:
            if db is not None:
                db.close()
            lock.release()

    def _advance_job(self, pipe: Pipeline, job: Job) -> Job:
        """Транскрипт → метадані → рендер для однієї задачі (без публікації)."""
        if STATUS_ORDER.get(job.status, 0) < STATUS_ORDER["transcribed"]:
            job = pipe.transcribe(job)
        if job.error:
            return job
        if STATUS_ORDER.get(job.status, 0) < STATUS_ORDER["described"]:
            job = pipe.describe(job)
        if job.error:
            return job
        if STATUS_ORDER.get(job.status, 0) < STATUS_ORDER["rendered"]:
            job = pipe.render(job)
        return job

    # --- медіа ---------------------------------------------------------------
    def media_path(self, rel: str) -> Path | None:
        rel = unquote(rel).lstrip("/")
        if not rel:
            return None
        root = self.cfg.root.resolve()
        target = (root / rel).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            return None
        allowed = [self.cfg.output.resolve(), self.cfg.workspace.resolve()]
        if not any(_is_under(target, base) for base in allowed):
            return None
        return target if target.is_file() else None


def report_json(report: SyncReport) -> dict:
    return {
        "notebooks": report.notebooks,
        "downloaded": report.downloaded,
        "skipped": report.skipped,
        "planned": report.planned,
        "missing": report.missing,
        "restored": report.restored,
        "changed": report.changed,
        "deleted": report.deleted,
        "recovered": report.recovered,
        "excluded": report.excluded,
        "archived": report.archived,
        "archived_notebooks": report.archived_notebooks,
        "errors": list(report.errors),
        "items": [
            {"action": i.action, "notebook": i.notebook, "title": i.title, "message": i.message}
            for i in report.items
        ],
    }


def _sync_summary(report: SyncReport, dry_run: bool) -> str:
    head = f"план: до завантаження {report.planned}" if dry_run else f"скачано {report.downloaded}"
    parts = [head, f"пропущено {report.skipped}"]
    if report.missing:
        parts.append(f"зникли {report.missing}")
    if report.restored:
        parts.append(f"повернулися {report.restored}")
    if report.deleted:
        parts.append(f"видалено локально {report.deleted}")
    if report.recovered:
        parts.append(f"відновлено видалених {report.recovered}")
    if report.excluded:
        parts.append(f"виключено ноутбуків {report.excluded}")
    if report.archived:
        parts.append(f"в архіві {report.archived}")
    if report.archived_notebooks:
        parts.append(f"архівних ноутбуків {report.archived_notebooks}")
    if report.errors:
        parts.append(f"помилок {len(report.errors)}")
    return ", ".join(parts)


def _is_under(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
        return True
    except ValueError:
        return False


class _Handler(BaseHTTPRequestHandler):
    app: WebApp
    server_version = "AudioTubeStudio"

    # --- утиліти -------------------------------------------------------------
    def _send(self, code: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_file(self, path: Path, content_type: str) -> None:
        """Віддає файл потоком, з підтримкою Range (потрібно для перемотування відео)."""
        size = path.stat().st_size
        start, end, code = 0, size - 1, 200
        header = self.headers.get("Range")
        if header and header.startswith("bytes="):
            raw = header.removeprefix("bytes=").split("-", 1)
            try:
                start = int(raw[0]) if raw[0] else 0
                end = int(raw[1]) if len(raw) > 1 and raw[1] else size - 1
            except ValueError:
                start, end = 0, size - 1
            if start >= size or start > end:
                self._send(416, b"", "text/plain", {"Content-Range": f"bytes */{size}"})
                return
            end = min(end, size - 1)
            code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        with path.open("rb") as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def _json(self, code: int, data: dict) -> None:
        self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _error(self, code: int, message: str) -> None:
        self._json(code, {"ok": False, "message": message})

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise WebError("занадто великий запит")
        if not length:
            return {}
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise WebError(f"некоректний JSON: {e}") from e
        return data if isinstance(data, dict) else {}

    def _parts(self) -> list[str]:
        return [p for p in urlparse(self.path).path.split("/") if p]

    # --- маршрути ------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        parts = self._parts()
        try:
            if not parts or parts[0] == "index.html":
                self._send(200, HTML.encode("utf-8"), "text/html; charset=utf-8")
            elif parts[0] == "notebooks" and len(parts) <= 2:
                self._send(200, NOTEBOOKS_HTML.encode("utf-8"), "text/html; charset=utf-8")
            elif parts == ["archive"]:
                self._send(200, ARCHIVE_HTML.encode("utf-8"), "text/html; charset=utf-8")
            elif parts == ["api", "archive"]:
                self._json(200, self.app.archive())
            elif parts == ["api", "state"]:
                self._json(200, self.app.state())
            elif parts == ["api", "overview"]:
                self._json(200, self.app.overview())
            elif parts == ["api", "groups"]:
                self._json(200, self.app.groups())
            elif parts == ["api", "jobs"]:
                query = parse_qs(urlparse(self.path).query)
                self._json(
                    200,
                    self.app.search_jobs(
                        query.get("q", [""])[0], query.get("status", [""])[0]
                    ),
                )
            elif len(parts) == 4 and parts[:2] == ["api", "groups"] and parts[3] == "jobs":
                self._json(200, self.app.group_jobs(unquote(parts[2])))
            elif len(parts) == 4 and parts[:2] == ["api", "groups"] and parts[3] == "sync":
                self._json(200, self.app.notebook_sync(unquote(parts[2])))
            elif parts == ["api", "notebooks"]:
                self._json(200, self.app.notebooks())
            elif len(parts) == 3 and parts[:2] == ["api", "notebooks"]:
                self._json(200, self.app.notebook(unquote(parts[2])))
            elif parts == ["api", "daemon"]:
                self._json(200, self.app.daemon_state())
            elif parts == ["api", "browser"]:
                self._json(200, self.app.browser_snapshot())
            elif parts == ["api", "playlists"]:
                self._json(200, self.app.playlists())
            elif parts == ["api", "browser-queue"]:
                self._json(200, self.app.browser_queue_state())
            elif len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] == "meta":
                self._json(200, self.app.meta(int(parts[2])))
            elif len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] == "details":
                self._json(200, self.app.job_details(int(parts[2])))
            elif len(parts) >= 2 and parts[0] == "media":
                path = self.app.media_path("/".join(parts[1:]))
                if not path:
                    self._error(404, "файл не знайдено")
                    return
                ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                self._send_file(path, ctype)
            else:
                self._error(404, "немає такого маршруту")
        except NotFound as e:
            self._error(404, str(e))
        except (WebError, RuntimeError) as e:
            self._error(400, str(e))
        except Exception as e:  # noqa: BLE001 — веб-сервер не має падати через одну дію
            self._error(500, f"{type(e).__name__}: {e}")

    def do_POST(self) -> None:  # noqa: N802
        parts = self._parts()
        try:
            if parts == ["api", "scan"]:
                self._json(200, self.app.scan())
            elif parts == ["api", "sync"]:
                dry_run = "dry_run=1" in (urlparse(self.path).query or "")
                self._json(200, self.app.sync(dry_run=dry_run))
            elif parts == ["api", "playlists", "sync"]:
                self._json(202, self.app.start_playlists_sync())
            elif parts == ["api", "playlists"]:
                data = self._body()
                self._json(
                    202,
                    self.app.start_playlist_create(
                        str(data.get("title") or ""),
                        str(data.get("privacy") or "private"),
                    ),
                )
            elif parts == ["api", "browser-queue"]:
                data = self._body()
                interval_val = 30 if data.get("interval_minutes") is None else data.get("interval_minutes")
                self._json(
                    200,
                    self.app.enqueue_browser_queue(
                        data.get("job_ids") or [],
                        playlist_title=str(data.get("playlist_title") or ""),
                        playlist_privacy=str(data.get("playlist_privacy") or "private"),
                        video_privacy=str(data.get("video_privacy") or "private"),
                        interval_minutes=interval_val,
                        start=bool(data.get("start", True)),
                    ),
                )
            elif parts == ["api", "browser-queue", "start"]:
                data = self._body()
                self._json(
                    200,
                    self.app.start_browser_queue(interval_minutes=data.get("interval_minutes")),
                )
            elif parts == ["api", "browser-queue", "pause"]:
                self._json(200, self.app.pause_browser_queue())
            elif parts == ["api", "browser-queue", "run-next"]:
                self._json(200, self.app.run_next_browser_queue())
            elif parts == ["api", "browser-queue", "clear"]:
                self._json(200, self.app.clear_browser_queue())
            elif len(parts) == 4 and parts[:2] == ["api", "groups"] and parts[3] == "sync":
                self._json(202, self.app.start_notebook_sync(unquote(parts[2])))
            elif (
                len(parts) == 4
                and parts[:2] == ["api", "notebooks"]
                and parts[3] in ("archive", "unarchive")
            ):
                self._json(200, self.app.notebook_archive(unquote(parts[2]), parts[3]))
            elif len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] == "browser-upload":
                query = parse_qs(urlparse(self.path).query)
                review = query.get("review", ["0"])[0] in ("1", "true")
                self._json(202, self.app.start_browser_upload(int(parts[2]), review=review))
            elif len(parts) == 4 and parts[:2] == ["api", "jobs"]:
                query = parse_qs(urlparse(self.path).query)
                force = query.get("force", ["0"])[0] in ("1", "true")
                privacy = query.get("privacy", ["public"])[0]
                self._json(
                    200,
                    self.app.action(int(parts[2]), parts[3], force=force, privacy=privacy),
                )
            else:
                self._error(404, "немає такого маршруту")
        except Busy as e:
            self._error(409, str(e))
        except NotFound as e:
            self._error(404, str(e))
        except RuntimeError as e:  # WebError, YouTubeError, TranscriptionError, LLMError, NotebookLMError
            self._error(400, str(e))
        except Exception as e:  # noqa: BLE001
            self._error(500, f"{type(e).__name__}: {e}")

    def do_PUT(self) -> None:  # noqa: N802
        parts = self._parts()
        try:
            if len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] == "meta":
                data = self._body()
                self._json(200, self.app.save_meta(int(parts[2]), str(data.get("yaml", ""))))
            elif len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] == "title":
                data = self._body()
                self._json(200, self.app.rename_job(int(parts[2]), str(data.get("title") or "")))
            else:
                self._error(404, "немає такого маршруту")
        except NotFound as e:
            self._error(404, str(e))
        except RuntimeError as e:  # WebError, YouTubeError, TranscriptionError, LLMError
            self._error(400, str(e))
        except Exception as e:  # noqa: BLE001
            self._error(500, f"{type(e).__name__}: {e}")

    def do_DELETE(self) -> None:  # noqa: N802
        parts = self._parts()
        try:
            if len(parts) == 3 and parts[:2] == ["api", "browser-queue"]:
                try:
                    item_id = int(parts[2])
                except ValueError as exc:
                    raise WebError("некоректний id запису черги") from exc
                self._json(200, self.app.delete_browser_queue_item(item_id))
            else:
                self._error(404, "немає такого маршруту")
        except Busy as e:
            self._error(409, str(e))
        except NotFound as e:
            self._error(404, str(e))
        except RuntimeError as e:
            self._error(400, str(e))
        except Exception as e:  # noqa: BLE001
            self._error(500, f"{type(e).__name__}: {e}")

    def log_message(self, fmt: str, *args) -> None:  # тихіше в консолі
        return


def make_server(app: WebApp) -> ThreadingHTTPServer:
    handler = type("AudioTubeHandler", (_Handler,), {"app": app})
    return ThreadingHTTPServer((app.host, app.port), handler)


def serve(cfg: Config, host: str = "127.0.0.1", port: int = 8765, open_browser: bool = False) -> int:
    app = WebApp(cfg, host, port)
    try:
        server = make_server(app)
    except OSError as e:
        app.shutdown()
        print(f"не вдалося відкрити {host}:{port}: {e}. Спробуйте інший --port")
        return 1
    url = f"http://{host}:{server.server_address[1]}/"
    print(f"AudioTube Studio: {url}  (Ctrl+C — зупинити)")
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nзупинено")
    finally:
        app.shutdown()
        server.server_close()
    return 0


HTML = r"""<!doctype html>
<html lang="uk">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AudioTube Studio</title>
<style>
  :root { --bg:#101418; --panel:#171d24; --panel2:#1f2731; --text:#e8eef5; --muted:#93a4b5;
          --accent:#4ea1ff; --ok:#41c98a; --warn:#ffb454; --err:#ff6b6b; --line:#2a3542; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--text); font:15px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
  header { position:sticky; top:0; z-index:5; background:rgba(16,20,24,.96); border-bottom:1px solid var(--line);
           padding:14px 22px; display:flex; gap:16px; align-items:center; flex-wrap:wrap; }
  h1 { font-size:18px; margin:0; font-weight:650; letter-spacing:.2px; }
  .pill { padding:2px 9px; border-radius:99px; background:var(--panel2); color:var(--muted); font-size:12px; }
  .spacer { flex:1; }
  a.navlink { color:var(--accent); text-decoration:none; font-size:14px; }
  a.navlink:hover { text-decoration:underline; }
  button { background:var(--panel2); color:var(--text); border:1px solid var(--line); border-radius:8px;
           padding:7px 12px; font:inherit; font-size:13px; cursor:pointer; }
  button:hover { border-color:var(--accent); }
  button.primary { background:var(--accent); border-color:var(--accent); color:#06121f; font-weight:600; }
  button.ghost { background:transparent; }
  button.danger { color:var(--err); }
  button.danger:hover { border-color:var(--err); }
  button:disabled { opacity:.45; cursor:wait; }
  main { padding:18px 22px 60px; max-width:1100px; margin:0 auto; }
  .empty { color:var(--muted); padding:40px 0; text-align:center; }
  .job { background:var(--panel); border:1px solid var(--line); border-radius:12px; padding:14px 16px; margin-bottom:12px; }
  .job .top { display:flex; gap:10px; align-items:center; flex-wrap:wrap; }
  .job .title { font-weight:600; font-size:16px; }
  .job .title-edit { background:transparent; border:0; color:var(--muted); padding:2px 5px;
                     font-size:15px; line-height:1; }
  .job .title-edit:hover { color:var(--accent); }
  .job .sub { color:var(--muted); font-size:12px; margin-top:4px; }
  .badge { font-size:11px; text-transform:uppercase; letter-spacing:.4px; padding:3px 8px; border-radius:6px;
           background:#25303c; color:#b9c6d3; }
  .badge.transcribed { background:#20384a; color:#7cc4ff; }
  .badge.described { background:#2b2c4d; color:#a9a6ff; }
  .badge.rendered { background:#1f3d2f; color:#66d19e; }
  .badge.uploaded { background:#3d3320; color:#ffcd7a; }
  .badge.done { background:#1d3f38; color:#5fe0c0; }
  .err { color:var(--err); font-size:13px; margin-top:8px; white-space:pre-wrap; }
  .actions { display:flex; gap:7px; flex-wrap:wrap; margin-top:12px; }
  .files { display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin-top:10px; padding-top:10px;
           border-top:1px dashed var(--line); font-size:13px; }
  .files .f { color:var(--muted); }
  .files .gone { color:var(--warn); }
  .meta-box { display:flex; gap:14px; align-items:flex-start; margin-top:12px; }
  .meta-box img { width:180px; border-radius:8px; border:1px solid var(--line); }
  .facts { display:flex; gap:7px; flex-wrap:wrap; margin-top:10px; }
  .fact { font-size:12px; border-radius:99px; padding:4px 10px; background:var(--panel2); color:var(--muted); }
  .fact.yes { color:var(--ok); border-color:#2f5b49; }
  .fact.no { color:var(--warn); border-color:#5c4a2b; }
  .fact:hover { border-color:var(--accent); }
  .info-body { max-height:62vh; overflow:auto; display:flex; flex-direction:column; gap:12px; }
  .info-sec { border:1px solid var(--line); border-radius:10px; padding:10px 12px; background:rgba(0,0,0,.08); }
  .info-sec.focus { border-color:var(--accent); }
  .info-sec h3 { font-size:13.5px; margin:0 0 8px; display:flex; gap:7px; align-items:center; flex-wrap:wrap; }
  .info-sec .kv { color:var(--muted); font-size:12.5px; display:flex; gap:6px; flex-wrap:wrap; }
  .info-sec pre { max-height:32vh; overflow:auto; background:#0d1217; border:1px solid var(--line); border-radius:8px;
                  padding:10px; font:12px/1.5 ui-monospace, monospace; white-space:pre-wrap; word-break:break-word;
                  margin:8px 0 0; }
  .info-sec details { margin-top:8px; }
  .info-sec summary { cursor:pointer; }
  .chips { display:flex; gap:6px; flex-wrap:wrap; margin-top:8px; }
  .chip { border:1px solid var(--line); border-radius:99px; padding:2px 8px; font-size:12px; color:var(--muted); }
  .state-ok { color:var(--ok); }
  .state-no { color:var(--warn); }
  #info-foot { padding-top:14px; border-top:1px solid var(--line); align-items:center; justify-content:flex-start; }
  #info-foot .hint { margin-right:auto; }
  audio, video { max-width:100%; border-radius:8px; }
  #log { position:fixed; left:0; right:0; bottom:0; max-height:26vh; overflow:auto; background:#0b0f13;
         border-top:1px solid var(--line); font:12px/1.5 ui-monospace, monospace; padding:8px 14px; color:#a9bccd;
         white-space:pre-wrap; display:none; }
  #log.on { display:block; }
  #log b { color:#dfe9f3; }
  dialog { background:var(--panel); color:var(--text); border:1px solid var(--line); border-radius:12px;
           width:min(860px, 94vw); padding:0; }
  dialog::backdrop { background:rgba(0,0,0,.6); }
  .dlg-head { display:flex; align-items:center; gap:10px; padding:14px 16px; border-bottom:1px solid var(--line); }
  .dlg-head h2 { font-size:15px; margin:0; }
  .dlg-body { padding:14px 16px; }
  textarea { width:100%; height:52vh; background:#0d1217; color:#dbe6f1; border:1px solid var(--line);
             border-radius:8px; padding:12px; font:13px/1.5 ui-monospace, monospace; resize:vertical; }
  .dlg-foot { display:flex; gap:8px; justify-content:flex-end; padding:0 16px 16px; }
  .busy { position:fixed; inset:0; background:rgba(8,11,14,.55); display:none; align-items:center;
          justify-content:center; z-index:20; font-size:15px; }
  .busy.on { display:flex; }
  .spin { width:28px; height:28px; border:3px solid #35455a; border-top-color:var(--accent);
          border-radius:50%; animation:sp 0.8s linear infinite; margin-right:12px; }
  @keyframes sp { to { transform:rotate(360deg); } }
  .hint { color:var(--muted); font-size:12px; }
  .muted { color:var(--muted); }
  .filters { display:flex; gap:10px; margin-bottom:14px; flex-wrap:wrap; }
  .filters input[type="search"], .filters select { background:var(--panel2); color:var(--text); border:1px solid var(--line);
           border-radius:8px; padding:8px 11px; font:inherit; font-size:14px; }
  .filters input[type="search"] { flex:1; min-width:220px; }
  .filters input[type="checkbox"] { width:15px; height:15px; margin:0; padding:0; flex:none; accent-color:var(--accent); }
  .filters .hint { align-self:center; }
  .grp { background:var(--panel); border:1px solid var(--line); border-radius:12px; margin-bottom:8px; overflow:hidden; }
  .grp-row { display:flex; align-items:stretch; }
  .grp-head { flex:1; min-width:0; display:flex; gap:10px; align-items:flex-start; background:none; border:0;
              border-radius:0; padding:11px 14px; color:inherit; text-align:left; font:inherit; cursor:pointer; }
  .grp-head:hover { background:var(--panel2); }
  .grp-head:focus-visible { outline:2px solid var(--accent); outline-offset:-2px; }
  .chev { color:var(--muted); font-size:11px; line-height:20px; transition:transform .15s ease; }
  .grp.open .chev { transform:rotate(90deg); }
  .grp-main { flex:1; min-width:0; }
  .grp-title { display:flex; align-items:center; gap:7px; min-width:0; font-weight:600; font-size:14.5px; line-height:1.3; }
  .grp-title-text { min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .grp-id { flex:none; font:11px/1.2 ui-monospace, monospace; color:var(--muted); background:var(--panel2);
            border:1px solid var(--line); border-radius:6px; padding:1px 6px; }
  .grp-nblink { flex:none; align-self:center; color:var(--accent); font-size:12px; text-decoration:none;
                white-space:nowrap; padding:6px 4px 6px 8px; }
  .grp-nblink:hover { text-decoration:underline; }
  .grp-meta { display:block; margin-top:3px; color:var(--muted); font-size:12px; line-height:1.5; }
  .grp-meta b { color:var(--text); font-weight:600; font-variant-numeric:tabular-nums; }
  .grp-meta .warn b { color:var(--warn); }
  .grp-meta .bad b { color:var(--err); }
  .grp-meta .ok b { color:var(--ok); }
  .grp-syncdate { color:var(--muted); font-size:11.5px; white-space:nowrap; margin-top:3px; }
  .grp-sync { flex:none; align-self:center; margin:0 12px; font-size:12px; padding:6px 10px; }
  .grp-archive { flex:none; align-self:center; margin:0 12px 0 0; font-size:12px; padding:6px 10px;
                 color:var(--err); }
  .grp-archive:hover { border-color:var(--err); }
  .grp-body { border-top:1px solid var(--line); padding:0 14px 4px; background:rgba(0,0,0,.08); }
  .grp-jobs { padding-top:12px; }
  .grp-jobs .job { margin-bottom:12px; }
  .grp-status { margin-top:12px; padding:8px 10px; border:1px solid var(--line); border-radius:8px;
                font-size:12.5px; color:var(--muted); display:none; }
  .grp-status.on { display:block; }
  .grp-status.running { border-color:var(--accent); color:var(--text); }
  .grp-status.done { border-color:var(--ok); color:var(--ok); }
  .grp-status.error { border-color:var(--err); color:var(--err); }
  .grp-status .bar { height:4px; background:var(--line); border-radius:99px; margin-top:6px; overflow:hidden; }
  .grp-status .bar i { display:block; height:100%; background:var(--accent); width:0; transition:width .3s; }
  .search-head { color:var(--muted); font-size:13px; margin:0 0 10px; }
  .job .nb-tag { color:var(--accent); }
  .job .nb-tag::before { content:" · "; color:var(--muted); }
  @media (max-width:640px) {
    .grp-row { flex-wrap:wrap; }
    .grp-sync { margin:0 14px 12px 34px; }
    .grp-archive { margin:0 14px 12px 0; }
    .grp-nblink { margin:0 0 12px 34px; padding:0; }
    .grp-title { flex-wrap:wrap; }
    .grp-title-text { white-space:normal; }
    .grp-syncdate { margin-left:20px; }
  }
  select.privacy { background:var(--panel2); color:var(--text); border:1px solid var(--line);
           border-radius:8px; padding:7px 10px; font:inherit; font-size:13px; }
  .bpl-panel { background:var(--panel); border:1px solid var(--line); border-radius:12px;
               padding:14px 16px; margin-bottom:16px; display:flex; flex-direction:column; gap:10px; }
  .bpl-head { display:flex; gap:10px; align-items:center; flex-wrap:wrap; }
  .bpl-head h2 { font-size:15px; margin:0; font-weight:650; }
  .bpl-row { display:flex; gap:10px; flex-wrap:wrap; align-items:flex-end; }
  .bpl-field { display:flex; flex-direction:column; gap:4px; font-size:12px; color:var(--muted); }
  .bpl-field input, .bpl-field select { background:var(--panel2); color:var(--text); border:1px solid var(--line);
           border-radius:8px; padding:7px 10px; font:inherit; font-size:13px; }
  .bpl-btns { display:flex; gap:8px; flex-wrap:wrap; align-items:center; }
  .bpl-qbar { display:flex; gap:8px; align-items:center; flex-wrap:wrap; padding-top:8px;
              border-top:1px dashed var(--line); }
  .bpl-queue { display:flex; flex-direction:column; gap:6px; }
  .bpl-qitem { display:flex; gap:8px; align-items:center; flex-wrap:wrap; background:var(--panel2);
               border:1px solid var(--line); border-radius:8px; padding:7px 10px; font-size:13px; }
  .bpl-qitem .qtitle { font-weight:600; }
  .bpl-qitem .qerr { color:var(--err); font-size:12px; flex-basis:100%; }
  .job-pick-label { display:inline-flex; align-items:center; gap:5px; font-size:12px; color:var(--accent);
                    cursor:pointer; margin-left:auto; }
  .job-pick { width:16px; height:16px; accent-color:var(--accent); cursor:pointer; }
</style>
</head>
<body>
<header>
  <h1>AudioTube Studio</h1>
  <span class="pill" id="quota">квота: …</span>
  <span class="pill" id="cfg">…</span>
  <span class="pill" id="counts">…</span>
  <span class="spacer"></span>
  <a class="navlink" href="/archive">Архів</a>
  <a class="navlink" href="/notebooks">Ноутбуки</a>
  <button class="ghost" id="toggle-log">Журнал</button>
  <button class="primary" id="scan">Сканувати inbox</button>
</header>
<main>
  <section class="bpl-panel" id="bpl-panel">
    <div class="bpl-head">
      <h2>Плейлисти YouTube та черга через браузер</h2>
      <span class="pill" id="bpl-status-pill">чергу не запущено</span>
    </div>
    <div class="bpl-row">
      <label class="bpl-field">
        <span>Існуючий плейлист</span>
        <select id="pl-select"><option value="">— оберіть або введіть новий —</option></select>
      </label>
      <label class="bpl-field" style="flex:1;min-width:200px">
        <span>Назва плейлиста (новий створиться через браузер)</span>
        <input id="pl-name" type="text" placeholder="напр. Архітектура або Новий курс">
      </label>
      <label class="bpl-field">
        <span>Приватність плейлиста</span>
        <select id="pl-privacy">
          <option value="private" selected>private (приватний)</option>
          <option value="unlisted">unlisted (за посиланням)</option>
          <option value="public">public (публічний)</option>
        </select>
      </label>
      <div class="bpl-btns">
        <button type="button" id="pl-sync-btn">Оновити з YouTube</button>
        <button type="button" id="pl-create-btn">Створити плейлист</button>
      </div>
    </div>
    <div class="bpl-row">
      <label class="bpl-field">
        <span>Приватність відео</span>
        <select id="pl-video-privacy">
          <option value="private" selected>private (приватне)</option>
          <option value="unlisted">unlisted (за посиланням)</option>
          <option value="public">public (публічне)</option>
        </select>
      </label>
      <label class="bpl-field">
        <span>Інтервал (хв)</span>
        <input id="pl-interval" type="number" min="1" value="30" style="width:90px">
      </label>
      <div class="bpl-btns">
        <button type="button" class="ghost" id="pl-select-ready">Обрати готові у групі</button>
        <button type="button" class="ghost" id="pl-clear-sel">Зняти вибір</button>
        <span class="pill" id="pl-selected-count">обрано: 0</span>
        <button type="button" class="primary" id="pl-enqueue-btn">Завантажити в чергу (кожні 30 хв)</button>
      </div>
    </div>
    <div class="bpl-qbar">
      <span class="hint" id="bpl-next-info">Черга порожня</span>
      <span class="spacer"></span>
      <button type="button" id="bpl-toggle-btn">Продовжити</button>
      <button type="button" id="bpl-run-next-btn">Запустити зараз</button>
      <button type="button" class="ghost" id="bpl-clear-done-btn">Очистити завершені</button>
    </div>
    <div class="bpl-queue" id="browser-queue-list"></div>
  </section>
  <div class="filters">
    <input id="q" type="search" placeholder="пошук за задачею, файлом або ноутбуком">
    <select id="st">
      <option value="">усі статуси</option>
      <option value="new">нове</option>
      <option value="transcribed">транскрипт</option>
      <option value="described">метадані</option>
      <option value="rendered">відрендерено</option>
      <option value="uploaded">на YouTube</option>
      <option value="done">готово</option>
    </select>
    <label class="hint" style="display:flex;align-items:center;gap:6px">
      <input type="checkbox" id="browser-review"> перегляд перед публікацією
    </label>
    <span class="hint" id="result-info"></span>
  </div>
  <div id="jobs"><div class="empty">Завантаження…</div></div>
</main>
<div id="log"></div>
<div class="busy" id="busy"><div class="spin"></div><span id="busy-text">працюю…</span></div>

<dialog id="meta-dlg">
  <div class="dlg-head">
    <h2>Метадані</h2>
    <span class="hint" id="meta-path"></span>
    <span class="spacer" style="flex:1"></span>
    <button class="ghost" onclick="document.getElementById('meta-dlg').close()">Закрити</button>
  </div>
  <div class="dlg-body"><textarea id="meta-text" spellcheck="false"></textarea></div>
  <div class="dlg-foot">
    <span class="hint" style="margin-right:auto">YAML перевіряється перед збереженням</span>
    <button class="primary" id="meta-save">Зберегти</button>
  </div>
</dialog>

<dialog id="info-dlg">
  <div class="dlg-head">
    <h2 id="info-title">Інформація про відео</h2>
    <span class="hint" id="info-sub"></span>
    <span class="spacer" style="flex:1"></span>
    <button class="ghost" onclick="document.getElementById('info-dlg').close()">Закрити</button>
  </div>
  <div class="dlg-body info-body" id="info-body"></div>
  <div class="dlg-foot" id="info-foot"></div>
</dialog>

<script>

const UA = {new:"нове", transcribed:"транскрипт", described:"метадані", rendered:"відрендерено",
            uploaded:"на YouTube", done:"готово"};
let overview = {counts:{}, files:{}, quota:{used:0, limit:0}, config:{}, sync:null};
let groups = [];
let groupsByKey = new Map();
let openKey = null;
let jobsCache = new Map();
let jobsLoading = new Set();
let busyCount = 0;
let searchTimer = null;
let searchSeq = 0;
let activeRun = null;
let syncPoll = null;
let browserPoll = null;
let detailsSeq = 0;
let playlistsCache = [];
let selectedJobIds = new Set();
let queueState = {enabled: false, running: false, interval_minutes: 30, next_run_at: null, items: []};
let queuePoll = null;
let lastQueueProgressSig = null;
let lastOverviewSig = null;

function setBusy(on, text) {
  busyCount = Math.max(0, busyCount + (on ? 1 : -1));
  document.getElementById("busy").classList.toggle("on", busyCount > 0);
  if (text) document.getElementById("busy-text").textContent = text;
}
function setLog(lines) {
  const el = document.getElementById("log");
  el.classList.add("on");
  el.innerHTML = (lines || []).filter(Boolean).map(l => esc(l)).join("\n");
  el.scrollTop = el.scrollHeight;
}
function esc(s) { return String(s ?? "").replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function fmtDur(s) {
  if (!s) return "—";
  s = Math.round(s); const m = Math.floor(s/60), r = s%60;
  return Math.floor(m/60) ? `${Math.floor(m/60)}:${String(m%60).padStart(2,'0')}:${String(r).padStart(2,'0')}`
                          : `${m}:${String(r).padStart(2,'0')}`;
}
function fmtSize(n) {
  if (n === null || n === undefined) return "—";
  const units = ["Б", "КБ", "МБ", "ГБ", "ТБ"];
  let value = n, i = 0;
  while (value >= 1024 && i < units.length - 1) { value /= 1024; i++; }
  return `${i ? value.toFixed(1) : Math.round(value)} ${units[i]}`;
}
function fmtDate(iso) {
  if (!iso) return "не синкався";
  const d = String(iso).slice(0, 10);
  return /^\d{4}-\d{2}-\d{2}$/.test(d) ? `синк ${d.split("-").reverse().join(".")}` : esc(iso);
}
function plural(n, one, few, many) {
  const a = Math.abs(n) % 100, b = a % 10;
  if (a > 10 && a < 20) return many;
  if (b > 1 && b < 5) return few;
  if (b === 1) return one;
  return many;
}
async function api(path, opts = {}) {
  const res = await fetch(path, {headers: {"Content-Type": "application/json"}, ...opts});
  let data;
  try { data = await res.json(); } catch { throw new Error(`HTTP ${res.status}`); }
  if (!res.ok || data.ok === false) throw new Error(data.message || `HTTP ${res.status}`);
  return data;
}
function isFiltering() {
  return !!(document.getElementById("q").value.trim() || document.getElementById("st").value);
}
function renderHeader() {
  const q = overview.quota || {used: 0, limit: 0};
  const c = overview.config || {};
  const cnt = overview.counts || {};
  const f = overview.files || {};
  document.getElementById("quota").textContent = `квота: ${q.used} / ${q.limit}`;
  document.getElementById("cfg").textContent =
    `${c.llm || "—"} · ${c.transcribe || "—"} · ffmpeg: ${c.ffmpeg ? "ok" : "немає"}`;
  document.getElementById("counts").textContent =
    `${cnt.total || 0} ${plural(cnt.total || 0, "задача", "задачі", "задач")} · ` +
    `на YouTube ${cnt.published || 0} · готових ${cnt.ready_to_publish || 0} · ` +
    `inbox ${f.inbox_audio || 0} (поза чергою ${f.inbox_unregistered || 0}) · аудіо ${fmtSize(f.inbox_bytes || 0)} · ` +
    `mp4 ${f.output_videos || 0} · відео ${fmtSize(f.output_bytes || 0)}`;
}

function groupMeta(g) {
  if (!g.jobs) return `<span class="muted">порожньо</span>`;
  const bits = [`<b>${g.jobs}</b> ${plural(g.jobs, "задача", "задачі", "задач")}`];
  const st = g.by_status || {};
  if (st.new) bits.push(`<span class="warn"><b>${st.new}</b> нових</span>`);
  if (g.ready) bits.push(`<b>${g.ready}</b> відео`);
  if (g.published) bits.push(`<span class="ok"><b>${g.published}</b> на YouTube</span>`);
  if (g.errors) bits.push(`<span class="bad"><b>${g.errors}</b> ${plural(g.errors, "помилка", "помилки", "помилок")}</span>`);
  if (g.audio_deleted) bits.push(`<span class="warn"><b>${g.audio_deleted}</b> без аудіо</span>`);
  return bits.join(" · ");
}
function shortId(id) {
  const s = String(id || "").replace(/[^a-zA-Z0-9]/g, "").slice(0, 6).toLowerCase();
  return s || "";
}
function groupHtml(g) {
  const key = esc(g.key);
  const safe = key.replace(/[^a-zA-Z0-9_-]/g, "_");
  const sid = g.short_id || shortId(g.id);
  const isDup = !!g.duplicate_title;
  const idTag = (isDup && sid)
    ? `<span class="grp-id" title="ID ноутбука: ${esc(g.id || "")}">#${esc(sid)}</span>`
    : "";
  const nbLink = (isDup && g.url)
    ? `<a class="grp-nblink" href="${esc(g.url)}" target="_blank" rel="noreferrer" title="Відкрити ноутбук у NotebookLM">NotebookLM ↗</a>`
    : "";
  const sync = g.can_sync
    ? `<button class="grp-sync" type="button" data-sync="${key}">Синк + відео</button>`
    : `<span class="hint" style="align-self:center;margin:0 12px">без NotebookLM</span>`;
  const archive = g.can_sync
    ? `<button class="grp-archive" type="button" data-archive="${key}"
               title="Архівувати всі записи ноутбука">Архівувати</button>`
    : "";
  const syncDate = g.can_sync ? fmtDate(g.synced_at) : "";
  return `<div class="grp" data-key="${key}">
    <div class="grp-row">
      <button class="grp-head" type="button" aria-expanded="false" aria-controls="grp-body-${safe}">
        <span class="chev" aria-hidden="true">▶</span>
        <span class="grp-main">
          <span class="grp-title"><span class="grp-title-text">${esc(g.title)}</span>${idTag}</span>
          <span class="grp-meta">${groupMeta(g)}</span>
        </span>
        <span class="grp-syncdate" title="${esc(g.synced_at || "")}">${syncDate}</span>
      </button>
      ${nbLink}
      ${sync}
      ${archive}
    </div>
    <div class="grp-body" id="grp-body-${safe}" role="region" hidden></div>
  </div>`;
}
function rowForGroup(key) {
  return Array.from(document.querySelectorAll(".grp")).find(r => r.dataset.key === key) || null;
}
function ensureGroupBody(row) {
  const body = row.querySelector(".grp-body");
  if (!body) return null;
  if (!body.dataset.ready) {
    body.innerHTML = `<div class="grp-status" role="status" aria-label="Прогрес синку"></div>
      <div class="grp-jobs"><div class="empty">Завантаження задач…</div></div>`;
    body.dataset.ready = "1";
  }
  return body;
}
function setGroupOpen(row, open) {
  row.classList.toggle("open", open);
  const head = row.querySelector(".grp-head");
  if (head) head.setAttribute("aria-expanded", open ? "true" : "false");
  const body = row.querySelector(".grp-body");
  if (body) {
    body.hidden = !open;
    if (open) ensureGroupBody(row);
  }
}
function openGroup(key, {push = true} = {}) {
  if (!groupsByKey.has(key)) return;
  if (openKey === key) {
    const same = rowForGroup(key);
    if (same) setGroupOpen(same, true);
    loadGroupJobs(key);
    return;
  }
  if (openKey) {
    const prev = rowForGroup(openKey);
    if (prev) setGroupOpen(prev, false);
  }
  openKey = key;
  const row = rowForGroup(key);
  if (row) setGroupOpen(row, true);
  if (push) history.pushState({group: key}, "", `/?group=${encodeURIComponent(key)}`);
  if (row) loadGroupJobs(key);
  if (activeRun && activeRun.notebook_id === key) showSyncStatus(key, activeRun);
}
function closeGroup({push = true} = {}) {
  if (!openKey) return;
  const row = rowForGroup(openKey);
  if (row) setGroupOpen(row, false);
  openKey = null;
  if (push) history.pushState({}, "", "/");
}
function toggleGroup(key) {
  if (openKey === key) closeGroup();
  else openGroup(key);
}
function renderJobsInto(box, jobs, key) {
  if (!jobs.length) {
    box.innerHTML = key === "__none__"
      ? `<div class="empty">Задач без ноутбука немає.</div>`
      : `<div class="empty">Тут ще немає задач. Натисніть «Синк + відео».</div>`;
    return;
  }
  box.innerHTML = jobs.map(j => jobCard(j)).join("");
}
async function loadGroupJobs(key, {force = false} = {}) {
  const row = rowForGroup(key);
  if (!row) return;
  const body = ensureGroupBody(row);
  const box = body ? body.querySelector(".grp-jobs") : null;
  if (!box) return;
  if (!force && jobsCache.has(key)) {
    renderJobsInto(box, jobsCache.get(key), key);
    return;
  }
  if (jobsLoading.has(key)) return;
  jobsLoading.add(key);
  if (!jobsCache.has(key)) box.innerHTML = `<div class="empty">Завантаження задач…</div>`;
  try {
    const data = await api(`/api/groups/${encodeURIComponent(key)}/jobs`);
    jobsCache.set(key, data.jobs);
    if (openKey === key) {
      const current = rowForGroup(key);
      const currentBox = current ? current.querySelector(".grp-jobs") : null;
      if (currentBox) renderJobsInto(currentBox, data.jobs, key);
    }
  } catch (e) {
    if (openKey === key) {
      const current = rowForGroup(key);
      const currentBox = current ? current.querySelector(".grp-jobs") : null;
      if (currentBox) currentBox.innerHTML = `<div class="empty bad">Помилка: ${esc(e.message)}</div>`;
    }
  } finally {
    jobsLoading.delete(key);
  }
}
function jobCard(j, showGroup = false) {
  const badge = `<span class="badge ${j.status}">${UA[j.status] || j.status}</span>`;
  const yt = j.url ? ` · <a href="${esc(j.url)}" target="_blank" style="color:var(--accent)">${esc(j.url)}</a>` : "";
  const flags = [j.captions ? "субтитри YT" : "",
                 j.playlist ? "плейлист" : ""].filter(Boolean).join(" · ");
  const nb = showGroup && j.notebook_title ? `<span class="nb-tag">${esc(j.notebook_title)}</span>` : "";
  const thumb = j.thumbnail ? `<img src="/media/${encodeURI(j.thumbnail)}" alt="">` : "";
  const preview = j.preview ? `<video controls preload="metadata" src="/media/${encodeURI(j.preview)}"></video>` : "";
  const audioInfo = j.audio_exists
    ? `аудіо ${fmtSize(j.audio_size)}`
    : (j.audio_deleted ? `<span class="gone">аудіо видалено (було скачано)</span>`
                       : `<span class="gone">аудіо відсутнє</span>`);
  const videoInfo = j.video_exists
    ? `відео ${fmtSize(j.video_size)}`
    : (j.url ? `<span class="gone">відео видалено · на YouTube є</span>` : "відео не відрендерено");
  const files = `<div class="files">
    <span class="f">${audioInfo}</span>
    ${j.audio_exists ? `<button class="ghost danger" onclick="deleteAudio(${j.id})">Видалити аудіо</button>` : ""}
    ${j.audio_deleted ? `<button class="ghost" onclick="restoreAudio(${j.id})">Відновити аудіо</button>` : ""}
    <span class="f">${videoInfo}</span>
    ${j.video_exists ? `<button class="ghost danger" onclick="deleteVideo(${j.id})">Видалити відео</button>` : ""}
  </div>`;
  const facts = `<div class="facts">
    <button type="button" class="fact ${j.has_subtitles ? "yes" : "no"}"
            title="субтитри, SRT і транскрипт цього відео"
            onclick="openDetails(${j.id},'subtitles')">субтитри: ${j.has_subtitles ? "є" : "немає"}</button>
    <button type="button" class="fact ${j.has_description ? "yes" : "no"}"
            title="опис, глави, теги й транскрипт цього відео"
            onclick="openDetails(${j.id},'description')">опис: ${j.has_description ? "є" : "немає"}</button>
  </div>`;
  const noAudio = j.audio_exists ? "" : `disabled title="немає аудіо — відновіть його"`;
  const describeButton = (!j.audio_exists && !j.has_transcript)
    ? `<button disabled title="немає ні аудіо, ні транскрипту — відновіть аудіо">Згенерувати опис</button>`
    : (j.has_description
      ? `<button title="опис уже є — натиск перегенерує його: опис, глави й теги буде перезаписано"
                 onclick="act(${j.id},'describe',true)">Перегенерувати опис</button>`
      : `<button title="створить транскрипт, якщо його немає, і згенерує опис, глави та метадані"
                 onclick="act(${j.id},'describe')">Згенерувати опис</button>`);
  const canPick = j.status === "rendered" || j.status === "uploaded";
  const picked = canPick && selectedJobIds.has(j.id);
  const pickBox = canPick
    ? `<label class="job-pick-label" title="Обрати для завантаження в плейлист"><input type="checkbox" class="job-pick" data-job-id="${j.id}" ${picked ? "checked" : ""}> у чергу</label>`
    : "";
  return `<div class="job">
    <div class="top">${badge}<span class="title">${esc(j.title)}</span>
      <button type="button" class="title-edit" data-title="${esc(j.title)}"
              title="Перейменувати відео" aria-label="Перейменувати відео"
              onclick="renameJob(${j.id}, this.dataset.title)">✎</button>
      <span class="hint">${fmtDur(j.duration)}</span>${pickBox}</div>
    <div class="sub">#${j.id} · ${esc(j.audio)}${nb} · ${esc(j.status)}${yt}${flags ? " · " + flags : ""}</div>
    ${j.error ? `<div class="err">${esc(j.error)}</div>` : ""}
    <div class="meta-box">${thumb}<div>${preview}</div></div>
    ${files}
    ${facts}
    <div class="actions">
      <button ${noAudio} onclick="act(${j.id},'transcribe')">Транскрипт</button>
      ${describeButton}
      <button class="ghost" onclick="editMeta(${j.id})">Редагувати</button>
      <button class="ghost" ${noAudio} onclick="act(${j.id},'preview')">Прев'ю 20с</button>
      <button ${noAudio} onclick="act(${j.id},'render',${j.video_exists ? "false" : "true"})">Рендер</button>
      ${j.url
        ? `<select class="privacy" id="privacy-${j.id}">
             <option value="public">public</option>
             <option value="unlisted">unlisted</option>
             <option value="private">private</option>
           </select>
           <button onclick="publishJob(${j.id})">Змінити приватність</button>`
        : `<button class="primary" onclick="act(${j.id},'upload')">Опублікувати</button>
           ${j.video_exists ? `<button class="ghost" onclick="browserUpload(${j.id})">Через браузер</button>` : ""}`}
      <button class="ghost" onclick="act(${j.id},'reset')">Скинути</button>
      <button class="ghost danger" onclick="archiveJob(${j.id})">Архівувати</button>
    </div>
  </div>`;
}
function renderGroups() {
  if (isFiltering()) { runSearch(); return; }
  const box = document.getElementById("jobs");
  document.getElementById("result-info").textContent = "";
  if (!groups.length) {
    box.innerHTML = `<div class="empty">Ще немає ноутбуків. Натисніть «Сканувати inbox» або синхронізуйте з NotebookLM.</div>`;
    return;
  }
  box.innerHTML = groups.map(groupHtml).join("");
  if (openKey) {
    const row = rowForGroup(openKey);
    if (row) {
      setGroupOpen(row, true);
      loadGroupJobs(openKey);
    }
  }
  if (activeRun && activeRun.status === "running") {
    setSyncButtonsDisabled(true, activeRun.notebook_id);
  }
}
async function loadGroups({force = false} = {}) {
  try {
    const data = await api("/api/groups");
    groups = data.groups || [];
    groupsByKey = new Map(groups.map(g => [g.key, g]));
    if (force) jobsCache.clear();
    renderGroups();
    maybeResumeSync();
  } catch (e) {
    document.getElementById("jobs").innerHTML = `<div class="empty bad">Помилка: ${esc(e.message)}</div>`;
  }
}
async function loadOverview() {
  try {
    const data = await api("/api/overview");
    overview = data;
    activeRun = data.sync || null;
    renderHeader();
    const cnt = data.counts || {};
    const sig = `${cnt.total || 0}:${cnt.published || 0}:${cnt.ready_to_publish || 0}:${cnt.errors || 0}`;
    const changed = lastOverviewSig !== null && sig !== lastOverviewSig;
    lastOverviewSig = sig;
    if (changed) {
      jobsCache.clear();
      loadGroups();
    }
  } catch (e) {
    setLog([`Помилка: ${e.message}`]);
  }
}
function scheduleSearch() {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    if (isFiltering()) runSearch();
    else loadGroups();
  }, 250);
}
async function runSearch() {
  const q = document.getElementById("q").value.trim();
  const st = document.getElementById("st").value;
  const seq = ++searchSeq;
  const box = document.getElementById("jobs");
  const info = document.getElementById("result-info");
  box.innerHTML = `<div class="empty">Пошук…</div>`;
  try {
    const params = new URLSearchParams();
    if (q) params.set("q", q);
    if (st) params.set("status", st);
    const data = await api(`/api/jobs?${params.toString()}`);
    if (seq !== searchSeq) return;
    if (!data.jobs.length) {
      box.innerHTML = `<div class="empty">Нічого не знайдено.</div>`;
      info.textContent = "Знайдено 0";
      return;
    }
    info.textContent = `Знайдено ${data.total}`;
    box.innerHTML = data.jobs.map(j => jobCard(j, true)).join("");
  } catch (e) {
    if (seq === searchSeq) {
      box.innerHTML = `<div class="empty bad">Помилка: ${esc(e.message)}</div>`;
      info.textContent = "";
    }
  }
}
async function afterChange() {
  jobsCache.clear();
  await Promise.all([loadOverview(), loadGroups(), loadPlaylists(), loadBrowserQueue()]);
}
async function act(id, action, force = false) {
  setBusy(true, action === "render" ? "рендер… це може тривати кілька хвилин"
              : action === "describe" ? "транскрипт → LLM генерує опис…"
              : action === "upload" ? "завантаження на YouTube…"
              : action === "delete_audio" ? "видаляю аудіо…"
              : action === "delete_video" ? "видаляю відео…"
              : action === "restore_audio" ? "відновлюю позначку…"
              : action === "archive" ? "архівую запис…"
              : action === "unarchive" ? "повертаю з архіву…" : "працюю…");
  try {
    const data = await api(`/api/jobs/${id}/${action}${force ? "?force=1" : ""}`, {method: "POST"});
    setLog(data.log && data.log.length ? data.log : [data.message]);
  } catch (e) {
    setLog([`Помилка: ${e.message}`]);
  } finally {
    setBusy(false);
    await afterChange();
  }
}
async function deleteAudio(id) {
  if (!confirm("Видалити аудіофайл? Задача, метадані, транскрипт, субтитри й відео на YouTube лишаться. " +
               "Синк не качатиме це аудіо повторно; можна відновити кнопкою «Відновити аудіо».")) return;
  await act(id, "delete_audio");
}
async function renameJob(id, current) {
  const value = prompt("Нова назва відео", current || "");
  if (value === null) return;
  const title = value.trim();
  if (!title) { setLog(["назва відео не може бути порожньою"]); return; }
  setBusy(true, "змінюю назву…");
  try {
    const data = await api(`/api/jobs/${id}/title`, {
      method: "PUT", body: JSON.stringify({title}),
    });
    setLog([data.message]);
  } catch (e) {
    setLog([`Помилка: ${e.message}`]);
  } finally {
    setBusy(false);
    await afterChange();
  }
}
async function deleteVideo(id) {
  if (!confirm("Видалити локальні mp4 (відео і прев'ю)? Якщо відео вже на YouTube, воно там лишиться; " +
               "транскрипт і субтитри теж лишаться, файл можна відрендерити знову.")) return;
  await act(id, "delete_video");
}
async function restoreAudio(id) { await act(id, "restore_audio"); }
async function archiveJob(id) {
  if (!confirm("Архівувати запис? Локальні аудіо та mp4 (відео й прев'ю) буде видалено. " +
               "Ноутбук, id аудіо, id відео й посилання на YouTube лишаться; " +
               "запис зникне з черги, і синк більше не чіпатиме його аудіо в NotebookLM. " +
               "Повернути можна на сторінці «Архів».")) return;
  await act(id, "archive");
}
async function publishJob(id) {
  const sel = document.getElementById(`privacy-${id}`);
  const privacy = sel ? sel.value : "public";
  setBusy(true, `зміна приватності → ${privacy}…`);
  try {
    const data = await api(`/api/jobs/${id}/publish?privacy=${encodeURIComponent(privacy)}`, {method: "POST"});
    setLog(data.log && data.log.length ? data.log : [data.message]);
  } catch (e) {
    setLog([`Помилка: ${e.message}`]);
  } finally {
    setBusy(false);
    await afterChange();
  }
}
async function browserUpload(id) {
  const box = document.getElementById("browser-review");
  const review = box ? box.checked : false;
  try {
    await api(`/api/jobs/${id}/browser-upload${review ? "?review=1" : ""}`, {method: "POST"});
    setLog(["браузер відкрито. Заповнюю поля у YouTube Studio…",
            review ? "перевірте відео й натисніть «Опублікувати» у вікні браузера"
                   : "публікую автоматично…"]);
    pollBrowser();
  } catch (e) { setLog([`Помилка: ${e.message}`]); }
}
function pollBrowser() {
  if (browserPoll) return;
  browserPoll = setInterval(async () => {
    try {
      const s = await api("/api/browser");
      setLog(s.log && s.log.length ? s.log : [s.message || "працюю…"]);
      if (s.status !== "running") {
        clearInterval(browserPoll); browserPoll = null;
        await afterChange();
      }
    } catch (e) {
      clearInterval(browserPoll); browserPoll = null;
      setLog([`Помилка: ${e.message}`]);
    }
  }, 2000);
}
async function maybeResumeBrowser() {
  try {
    const s = await api("/api/browser");
    if (s.status === "running") {
      setLog(s.log && s.log.length ? s.log : [s.message || "працюю…"]);
      pollBrowser();
    }
  } catch {}
}
async function editMeta(id) {
  try {
    const data = await api(`/api/jobs/${id}/meta`);
    document.getElementById("meta-text").value = data.yaml;
    document.getElementById("meta-path").textContent = data.path.split("/").slice(-1)[0];
    document.getElementById("meta-save").onclick = () => saveMeta(id);
    document.getElementById("meta-dlg").showModal();
  } catch (e) { setLog([`Помилка: ${e.message}`]); }
}
async function saveMeta(id) {
  const yamlText = document.getElementById("meta-text").value;
  try {
    const data = await api(`/api/jobs/${id}/meta`, {method: "PUT", body: JSON.stringify({yaml: yamlText})});
    document.getElementById("meta-dlg").close();
    setLog([data.message]);
  } catch (e) { setLog([`Помилка: ${e.message}`]); }
  await afterChange();
}
function detailState(ok, yes = "є", no = "немає") {
  return ok ? `<span class="state-ok">${yes}</span>` : `<span class="state-no">${no}</span>`;
}
function detailKv(rows) {
  const items = (rows || []).filter(Boolean).map(r => `<span>${r}</span>`).join("");
  return items ? `<div class="kv">${items}</div>` : "";
}
function detailChips(items) {
  const chips = (items || []).filter(Boolean).map(x => `<span class="chip">${esc(x)}</span>`).join("");
  return chips ? `<div class="chips">${chips}</div>` : "";
}
function renderDetails(data, focus) {
  const j = data.job || {};
  const s = data.subtitles || {};
  const t = data.transcript || {};
  const m = data.description || {};
  const yt = data.youtube || {};
  document.getElementById("info-title").textContent = `#${j.id} · ${j.title || ""}`;
  const subParts = [UA[j.status] || j.status, j.slug].filter(Boolean).map(x => esc(x));
  if (j.url) subParts.push(`<a href="${esc(j.url)}" target="_blank" style="color:var(--accent)">YouTube</a>`);
  document.getElementById("info-sub").innerHTML = subParts.join(" · ");

  const subSection = `<section class="info-sec ${focus === "subtitles" ? "focus" : ""}">
    <h3>Субтитри ${detailState(s.exists)}
      ${s.exists ? `<span class="chip">${s.cues} ${plural(s.cues, "титр", "титри", "титрів")}</span>
                    <span class="chip">${fmtSize(s.bytes)}</span>` : ""}
    </h3>
    ${detailKv([
      `файл: ${esc(s.path || "—")}`,
      `субтитри YouTube: ${yt.captions ? "є" : "немає"}`,
      `транскрипт: ${t.exists ? "є" : "немає"}`,
    ])}
    ${s.error ? `<div class="err">${esc(s.error)}</div>` : ""}
    ${s.exists
      ? `<details><summary class="hint">Показати SRT</summary><pre>${esc(s.text || "")}</pre></details>`
      : `<div class="hint" style="margin-top:8px">Файлу subtitles.srt немає. Кнопка «Транскрипт» створить і текст, і субтитри.</div>`}
  </section>`;

  const chapters = (m.chapters || []).map(c => `${c.time} ${c.title}`);
  const descSection = `<section class="info-sec ${focus === "description" ? "focus" : ""}">
    <h3>Опис ${detailState(m.exists)}
      ${m.exists ? `<span class="chip">${(m.text || "").length} символів</span>` : ""}
      ${chapters.length ? `<span class="chip">${chapters.length} ${plural(chapters.length, "глава", "глави", "глав")}</span>` : ""}
    </h3>
    ${detailKv([
      `файл: ${esc(m.path || "—")}`,
      m.title ? `назва: ${esc(m.title)}` : "",
      m.playlist ? `плейлист: ${esc(m.playlist)}` : "",
      m.tags && m.tags.length ? `теги: ${esc(m.tags.join(", "))}` : "",
    ])}
    ${m.error ? `<div class="err">${esc(m.error)}</div>` : ""}
    ${m.exists
      ? `<pre>${esc(m.text || "")}</pre>`
      : `<div class="hint" style="margin-top:8px">Опису ще немає — натисніть «Згенерувати опис».</div>`}
    ${chapters.length ? `<div class="hint" style="margin-top:10px">Глави</div>${detailChips(chapters)}` : ""}
  </section>`;

  const trSection = `<section class="info-sec">
    <h3>Транскрипт ${detailState(t.exists)}
      ${t.exists ? `<span class="chip">${t.segments} ${plural(t.segments, "сегмент", "сегменти", "сегментів")}</span>` : ""}
      ${t.language ? `<span class="chip">${esc(t.language)}</span>` : ""}
      ${t.duration ? `<span class="chip">${fmtDur(t.duration)}</span>` : ""}
    </h3>
    ${detailKv([`файл: ${esc(t.path || "—")}`])}
    ${t.error ? `<div class="err">${esc(t.error)}</div>` : ""}
    ${t.exists
      ? `<pre>${esc(t.text || "")}</pre>${t.truncated ? `<div class="hint">показано початок тексту</div>` : ""}`
      : `<div class="hint" style="margin-top:8px">Транскрипту ще немає. Кнопка «Транскрипт» на картці створить його з аудіо.</div>`}
  </section>`;

  const sections = focus === "description"
    ? [descSection, subSection, trSection]
    : [subSection, descSection, trSection];
  document.getElementById("info-body").innerHTML = sections.join("");

  const canDescribe = !!(j.audio_exists || t.exists);
  const label = m.exists ? "Перегенерувати опис" : "Згенерувати опис";
  const hint = m.exists
    ? "опис уже є — натиск перезапише опис, глави й теги"
    : "транскрипт створиться автоматично, якщо його немає";
  document.getElementById("info-foot").innerHTML =
    `<span class="hint">${hint}</span>
     <button ${canDescribe ? "" : `disabled title="немає ні аудіо, ні транскрипту"`}
             onclick="detailsDescribe(${j.id}, ${m.exists ? "true" : "false"})">${label}</button>`;
}
async function openDetails(id, focus) {
  const dlg = document.getElementById("info-dlg");
  const body = document.getElementById("info-body");
  document.getElementById("info-title").textContent = "Інформація про відео";
  document.getElementById("info-sub").textContent = "";
  document.getElementById("info-foot").innerHTML = "";
  body.innerHTML = `<div class="empty">Завантаження…</div>`;
  if (!dlg.open) dlg.showModal();
  const seq = ++detailsSeq;
  try {
    const data = await api(`/api/jobs/${id}/details`);
    if (seq !== detailsSeq) return;
    renderDetails(data, focus);
  } catch (e) {
    if (seq === detailsSeq) body.innerHTML = `<div class="empty bad">Помилка: ${esc(e.message)}</div>`;
  }
}
async function detailsDescribe(id, exists) {
  document.getElementById("info-dlg").close();
  await act(id, "describe", exists);
}
function setSyncButtonsDisabled(disabled, runningKey = null) {
  document.querySelectorAll(".grp-sync").forEach(btn => {
    btn.disabled = disabled;
    if (disabled && runningKey && btn.dataset.sync === runningKey) btn.textContent = "Синк…";
    else btn.textContent = "Синк + відео";
  });
}
function showSyncStatus(key, run, {forceOpen = false} = {}) {
  const row = rowForGroup(key);
  if (!row) return;
  if (openKey !== key) {
    if (!forceOpen) return;
    openGroup(key, {push: false});
  }
  const body = ensureGroupBody(row);
  if (!body) return;
  const status = body.querySelector(".grp-status");
  if (!status) return;
  status.classList.add("on");
  status.classList.remove("running", "done", "error");
  status.classList.add(run.status);
  let line = run.message || (run.status === "running" ? "синхронізую…" : "");
  if (run.status === "error" && run.error) line = `Помилка: ${run.error}`;
  if (run.total) line += ` · ${run.processed || 0}/${run.total}`;
  if (run.status === "done" && run.remaining) line += ` · залишилось ${run.remaining}`;
  let progress = "";
  if (run.status === "running" && run.total) {
    const pct = Math.max(0, Math.min(100, Math.round((run.processed || 0) / run.total * 100)));
    progress = `<div class="bar"><i style="width:${pct}%"></i></div>`;
  }
  status.innerHTML = `<div>${esc(line)}</div>${progress}`;
}
function stopSyncPolling() {
  if (syncPoll) { clearInterval(syncPoll); syncPoll = null; }
}
function startSyncPolling(key) {
  stopSyncPolling();
  syncPoll = setInterval(async () => {
    try {
      const data = await api(`/api/groups/${encodeURIComponent(key)}/sync`);
      if (!data.run) {
        stopSyncPolling();
        setSyncButtonsDisabled(false);
        return;
      }
      activeRun = data.run;
      showSyncStatus(key, activeRun);
      if (activeRun.status === "running") return;
      stopSyncPolling();
      setSyncButtonsDisabled(false);
      const lines = [activeRun.message || "синк завершено"];
      if (activeRun.report) {
        if (activeRun.report.errors && activeRun.report.errors.length) {
          lines.push(...activeRun.report.errors.map(e => "помилка: " + e));
        }
      }
      if (activeRun.log && activeRun.log.length) lines.push(...activeRun.log.slice(-8));
      setLog(lines);
      jobsCache.delete(key);
      await loadOverview();
      await loadGroups();
      showSyncStatus(key, activeRun);
    } catch (e) {
      stopSyncPolling();
      setSyncButtonsDisabled(false);
      setLog([`Помилка: ${e.message}`]);
    }
  }, 1500);
}
async function syncGroup(key) {
  if (activeRun && activeRun.status === "running") {
    setLog(["інший синк уже виконується — дочекайтеся завершення"]);
    return;
  }
  const g = groupsByKey.get(key);
  if (!g || !g.can_sync) return;
  const sid = g.short_id || shortId(g.id);
  const label = g.duplicate_title && sid ? `«${g.title}» (#${sid})` : `«${g.title}»`;
  if (!confirm(`Синхронізувати ${label}?\n\n` +
               "Завантажаться нові аудіо цього ноутбука, потім відрендеряться відео " +
               "для незавершених задач. Публікації на YouTube не буде. Це може тривати.")) return;
  openGroup(key, {push: true});
  setSyncButtonsDisabled(true, key);
  try {
    const data = await api(`/api/groups/${encodeURIComponent(key)}/sync`, {method: "POST"});
    activeRun = data.run;
    showSyncStatus(key, activeRun, {forceOpen: true});
    startSyncPolling(key);
  } catch (e) {
    setLog([`Помилка: ${e.message}`]);
    setSyncButtonsDisabled(false);
  }
}
async function archiveNotebook(key) {
  const g = groupsByKey.get(key);
  if (!g || !g.can_sync) return;
  const sid = g.short_id || shortId(g.id);
  const label = g.duplicate_title && sid ? `«${g.title}» (#${sid})` : `«${g.title}»`;
  if (!confirm(`Архівувати весь ноутбук ${label}?\n\n` +
               "Буде видалено аудіо та локальні mp4 усіх його записів; записи про ноутбук, " +
               "id аудіо, id відео й посилання на YouTube лишаться. Ноутбук зникне зі сторінки " +
               "задач і синку; повернути його можна на сторінці «Архів».")) return;
  setBusy(true, "архівую ноутбук…");
  try {
    const data = await api(`/api/notebooks/${encodeURIComponent(key)}/archive`, {
      method: "POST", body: "{}",
    });
    setLog(data.log && data.log.length ? data.log : [data.message]);
  } catch (e) {
    setLog([`Помилка: ${e.message}`]);
  } finally {
    setBusy(false);
    await afterChange();
  }
}
function maybeResumeSync() {
  const run = overview.sync;
  if (!run || run.status !== "running" || syncPoll) return;
  if (!groupsByKey.has(run.notebook_id)) return;
  activeRun = run;
  openGroup(run.notebook_id, {push: false});
  setSyncButtonsDisabled(true, run.notebook_id);
  showSyncStatus(run.notebook_id, run, {forceOpen: true});
  startSyncPolling(run.notebook_id);
}
function syncFromUrl() {
  const key = new URLSearchParams(location.search).get("group");
  if (!key) { closeGroup({push: false}); return; }
  if (groupsByKey.has(key) && openKey !== key) openGroup(key, {push: false});
}
function updateSelectedCount() {
  const el = document.getElementById("pl-selected-count");
  if (el) el.textContent = `обрано: ${selectedJobIds.size}`;
}
function renderPlaylists() {
  const sel = document.getElementById("pl-select");
  if (!sel) return;
  const cur = sel.value;
  const opts = [`<option value="">— оберіть або введіть новий —</option>`];
  for (const p of playlistsCache) {
    const meta = [];
    if (p.privacy) meta.push(p.privacy);
    if (p.video_count !== null && p.video_count !== undefined) meta.push(`${p.video_count} відео`);
    const suffix = meta.length ? ` (${meta.join(", ")})` : "";
    opts.push(`<option value="${esc(p.title)}">${esc(p.title)}${esc(suffix)}</option>`);
  }
  sel.innerHTML = opts.join("");
  if (cur && playlistsCache.some(p => p.title === cur)) sel.value = cur;
}
async function loadPlaylists() {
  try {
    const data = await api("/api/playlists");
    playlistsCache = data.playlists || [];
    renderPlaylists();
  } catch (e) { setLog([`Помилка плейлистів: ${e.message}`]); }
}
async function syncPlaylists() {
  try {
    await api("/api/playlists/sync", {method: "POST", body: "{}"});
    setLog(["оновлюю список плейлистів через YouTube Studio…"]);
    pollBrowser();
  } catch (e) { setLog([`Помилка: ${e.message}`]); }
}
async function createPlaylist() {
  const title = document.getElementById("pl-name").value.trim();
  const privacy = document.getElementById("pl-privacy").value || "private";
  if (!title) { setLog(["вкажіть назву плейлиста"]); return; }
  try {
    await api("/api/playlists", {method: "POST", body: JSON.stringify({title, privacy})});
    setLog([`створюю плейлист «${title}» (${privacy}) у браузері…`]);
    pollBrowser();
  } catch (e) { setLog([`Помилка: ${e.message}`]); }
}
function fmtCountdown(iso) {
  if (!iso) return "";
  const sec = Math.max(0, Math.round((new Date(iso).getTime() - Date.now()) / 1000));
  if (sec <= 0) return "зараз";
  const m = Math.floor(sec / 60), s = sec % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}
function renderQueue() {
  const pill = document.getElementById("bpl-status-pill");
  const info = document.getElementById("bpl-next-info");
  const toggle = document.getElementById("bpl-toggle-btn");
  const list = document.getElementById("browser-queue-list");
  if (!list) return;
  const items = queueState.items || [];
  const pending = items.filter(i => i.status === "pending").length;
  const running = items.filter(i => i.status === "running").length;
  const done = items.filter(i => i.status === "done").length;
  const interval = queueState.interval_minutes || 30;

  if (pill) {
    pill.textContent = queueState.running
      ? "завантажує зараз…"
      : (queueState.enabled ? `черга активна · кожні ${interval} хв` : "черга на паузі");
  }
  if (toggle) toggle.textContent = queueState.enabled ? "Пауза" : "Продовжити";
  if (info) {
    if (!items.length) info.textContent = "Черга порожня";
    else if (queueState.running || running) info.textContent = `Завантажується відео… · у черзі ще ${pending}`;
    else if (!queueState.enabled) info.textContent = `На паузі · очікує ${pending} · готово ${done}`;
    else if (pending && queueState.next_run_at) {
      info.textContent = `Наступне через ${fmtCountdown(queueState.next_run_at)} · очікує ${pending} · готово ${done}`;
    } else if (pending) info.textContent = `Старт найближчої секунди · очікує ${pending}`;
    else info.textContent = `Усе оброблено · готово ${done}`;
  }
  const stUa = {pending:"очікує", running:"завантаження…", done:"готово", error:"помилка", canceled:"скасовано"};
  list.innerHTML = items.map(it => {
    const title = it.job_title || `#${it.job_id}`;
    const yt = it.url ? `<a href="${esc(it.url)}" target="_blank" style="color:var(--accent)">${esc(it.url)}</a>` : "";
    const del = it.status !== "running"
      ? `<button type="button" class="ghost danger" onclick="deleteQueueItem(${it.id})">✕</button>` : "";
    return `<div class="bpl-qitem">
      <span class="badge ${esc(it.status)}">${esc(stUa[it.status] || it.status)}</span>
      <span class="qtitle">#${it.job_id} ${esc(title)}</span>
      <span class="hint">→ «${esc(it.playlist_title)}» (відео: ${esc(it.video_privacy)}, плейлист: ${esc(it.playlist_privacy)})</span>
      ${yt}
      <span class="spacer"></span>
      ${del}
      ${it.error ? `<div class="qerr">${esc(it.error)}</div>` : ""}
    </div>`;
  }).join("");
}
function queueProgressSig(data) {
  return (data.items || [])
    .filter(i => i.status === "done" || i.status === "error")
    .map(i => `${i.id}:${i.status}:${i.video_id || ""}:${i.job_status || ""}`)
    .join("|");
}
async function loadBrowserQueue() {
  try {
    const wasRunning = !!queueState.running;
    const data = await api("/api/browser-queue");
    queueState = data;
    for (const it of data.items || []) {
      if (it.status === "done") selectedJobIds.delete(it.job_id);
    }
    updateSelectedCount();
    const intervalEl = document.getElementById("pl-interval");
    if (intervalEl && document.activeElement !== intervalEl && data.interval_minutes) {
      intervalEl.value = String(data.interval_minutes);
    }
    renderQueue();
    const sig = queueProgressSig(data);
    const finishedItem = (lastQueueProgressSig !== null && sig !== lastQueueProgressSig) || (wasRunning && !data.running);
    lastQueueProgressSig = sig;
    if (finishedItem) {
      jobsCache.clear();
      await Promise.all([loadOverview(), loadGroups(), loadPlaylists()]);
    }
    if (data.running || (data.enabled && (data.items || []).some(i => i.status === "pending"))) {
      ensureQueuePoll();
    }
    return finishedItem;
  } catch {
    return false;
  }
}
function ensureQueuePoll() {
  if (queuePoll) return;
  queuePoll = setInterval(async () => {
    const refreshed = await loadBrowserQueue();
    if (!queueState.running && (!queueState.enabled || !(queueState.items || []).some(i => i.status === "pending"))) {
      clearInterval(queuePoll); queuePoll = null;
      if (!refreshed) await afterChange();
    }
  }, 5000);
}
async function enqueueSelected() {
  const title = document.getElementById("pl-name").value.trim();
  const plPrivacy = document.getElementById("pl-privacy").value || "private";
  const videoPrivacy = document.getElementById("pl-video-privacy").value || "private";
  const interval = parseInt(document.getElementById("pl-interval").value || "30", 10) || 30;
  const ids = Array.from(selectedJobIds);
  if (!title) { setLog(["вкажіть або оберіть плейлист"]); return; }
  if (!ids.length) { setLog(["поставте галочки на відео, які треба додати в чергу"]); return; }
  try {
    const data = await api("/api/browser-queue", {
      method: "POST",
      body: JSON.stringify({
        job_ids: ids,
        playlist_title: title,
        playlist_privacy: plPrivacy,
        video_privacy: videoPrivacy,
        interval_minutes: interval,
        start: true,
      }),
    });
    ids.forEach(id => selectedJobIds.delete(id));
    document.querySelectorAll(".job-pick").forEach(cb => { cb.checked = false; });
    updateSelectedCount();
    queueState = data.queue || queueState;
    renderQueue();
    ensureQueuePoll();
    await loadPlaylists();
    setLog([`додано в чергу (${data.added.length}) → «${title}», інтервал ${interval} хв`]);
  } catch (e) { setLog([`Помилка: ${e.message}`]); }
}
async function deleteQueueItem(id) {
  try {
    queueState = await api(`/api/browser-queue/${id}`, {method: "DELETE"});
    renderQueue();
  } catch (e) { setLog([`Помилка: ${e.message}`]); }
}
document.getElementById("pl-select").addEventListener("change", e => {
  const title = e.target.value;
  if (!title) return;
  document.getElementById("pl-name").value = title;
  const found = playlistsCache.find(p => p.title === title);
  if (found && found.privacy) document.getElementById("pl-privacy").value = found.privacy;
});
document.getElementById("pl-sync-btn").onclick = syncPlaylists;
document.getElementById("pl-create-btn").onclick = createPlaylist;
document.getElementById("pl-enqueue-btn").onclick = enqueueSelected;
document.getElementById("pl-select-ready").onclick = () => {
  document.querySelectorAll(".job-pick").forEach(cb => {
    cb.checked = true;
    selectedJobIds.add(Number(cb.dataset.jobId));
  });
  updateSelectedCount();
};
document.getElementById("pl-clear-sel").onclick = () => {
  selectedJobIds.clear();
  document.querySelectorAll(".job-pick").forEach(cb => { cb.checked = false; });
  updateSelectedCount();
};
document.getElementById("bpl-toggle-btn").onclick = async () => {
  try {
    if (queueState.enabled) {
      queueState = await api("/api/browser-queue/pause", {method: "POST", body: "{}"});
    } else {
      const interval = parseInt(document.getElementById("pl-interval").value || "30", 10) || 30;
      queueState = await api("/api/browser-queue/start", {
        method: "POST", body: JSON.stringify({interval_minutes: interval}),
      });
      ensureQueuePoll();
    }
    renderQueue();
  } catch (e) { setLog([`Помилка: ${e.message}`]); }
};
document.getElementById("bpl-run-next-btn").onclick = async () => {
  try {
    queueState = await api("/api/browser-queue/run-next", {method: "POST", body: "{}"});
    renderQueue();
    ensureQueuePoll();
  } catch (e) { setLog([`Помилка: ${e.message}`]); }
};
document.getElementById("bpl-clear-done-btn").onclick = async () => {
  try {
    queueState = await api("/api/browser-queue/clear", {method: "POST", body: "{}"});
    renderQueue();
  } catch (e) { setLog([`Помилка: ${e.message}`]); }
};
document.getElementById("jobs").addEventListener("change", e => {
  const cb = e.target.closest(".job-pick");
  if (!cb) return;
  const id = Number(cb.dataset.jobId);
  if (cb.checked) selectedJobIds.add(id);
  else selectedJobIds.delete(id);
  updateSelectedCount();
});
document.getElementById("jobs").addEventListener("click", e => {
  const sync = e.target.closest(".grp-sync");
  if (sync) { syncGroup(sync.dataset.sync); return; }
  const archive = e.target.closest(".grp-archive");
  if (archive) { archiveNotebook(archive.dataset.archive); return; }
  const head = e.target.closest(".grp-head");
  if (head) {
    const row = head.closest(".grp");
    if (row) toggleGroup(row.dataset.key);
  }
});
document.getElementById("q").addEventListener("input", scheduleSearch);
document.getElementById("st").addEventListener("change", () => {
  if (isFiltering()) runSearch();
  else loadGroups();
});
window.addEventListener("popstate", syncFromUrl);
document.getElementById("scan").onclick = async () => {
  setBusy(true, "сканую inbox…");
  try {
    const data = await api("/api/scan", {method: "POST"});
    setLog(data.log && data.log.length ? data.log : [data.message]);
  } catch (e) { setLog([`Помилка: ${e.message}`]); }
  finally { setBusy(false); await afterChange(); }
};
document.getElementById("toggle-log").onclick = () => document.getElementById("log").classList.toggle("on");
async function init() {
  const fromUrl = new URLSearchParams(location.search).get("group");
  if (fromUrl) openKey = fromUrl;
  await Promise.all([loadOverview(), loadGroups(), loadPlaylists(), loadBrowserQueue()]);
  if (overview.sync) activeRun = overview.sync;
  maybeResumeSync();
  maybeResumeBrowser();
}
init();
setInterval(loadOverview, 15000);
setInterval(() => { if (queueState.enabled && queueState.next_run_at) renderQueue(); }, 1000);

</script>
</body>
</html>
"""


NOTEBOOKS_HTML = r"""<!doctype html>
<html lang="uk">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Ноутбуки · AudioTube Studio</title>
<style>
  :root { --bg:#101418; --panel:#171d24; --panel2:#1f2731; --text:#e8eef5; --muted:#93a4b5;
          --accent:#4ea1ff; --ok:#41c98a; --warn:#ffb454; --err:#ff6b6b; --line:#2a3542; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--text); font:15px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
  header { position:sticky; top:0; z-index:5; background:rgba(16,20,24,.96); border-bottom:1px solid var(--line);
           padding:14px 22px; display:flex; gap:16px; align-items:center; flex-wrap:wrap; }
  h1 { font-size:18px; margin:0; font-weight:650; }
  h2 { font-size:16px; margin:22px 0 10px; }
  a { color:var(--accent); text-decoration:none; }
  a:hover { text-decoration:underline; }
  .spacer { flex:1; }
  main { padding:18px 22px 60px; max-width:1100px; margin:0 auto; }
  button { background:var(--panel2); color:var(--text); border:1px solid var(--line); border-radius:8px;
           padding:7px 12px; font:inherit; font-size:13px; cursor:pointer; }
  button:hover { border-color:var(--accent); }
  button:disabled { opacity:.45; cursor:wait; }
  button.primary { background:var(--accent); border-color:var(--accent); color:#06121f; font-weight:600; }
  .panel { background:var(--panel); border:1px solid var(--line); border-radius:12px; padding:14px 16px;
           display:flex; gap:22px; flex-wrap:wrap; }
  .stat .k { color:var(--muted); font-size:12px; }
  .stat .v { font-size:17px; font-weight:600; font-variant-numeric:tabular-nums; }
  .table-wrap { overflow-x:auto; }
  table { width:100%; border-collapse:collapse; background:var(--panel); border:1px solid var(--line);
          border-radius:12px; overflow:hidden; }
  th, td { text-align:left; padding:9px 12px; border-bottom:1px solid var(--line); font-size:14px; }
  th { color:var(--muted); font-weight:500; font-size:12px; }
  td.n { text-align:right; font-variant-numeric:tabular-nums; }
  tr:last-child td { border-bottom:none; }
  .ok { color:var(--ok); } .warn { color:var(--warn); } .bad { color:var(--err); } .muted { color:var(--muted); }
  .empty { color:var(--muted); padding:40px 0; text-align:center; }
  .toolbar { display:flex; gap:10px; align-items:center; flex-wrap:wrap; margin:14px 0 10px; }
  .toolbar input[type="search"], .toolbar select { background:var(--panel); color:var(--text);
    border:1px solid var(--line); border-radius:8px; padding:8px 12px; font:inherit; font-size:14px; }
  .toolbar input[type="search"] { flex:1; min-width:200px; }
  .toolbar input[type="search"]:focus, .toolbar select:focus { outline:none; border-color:var(--accent); }
  .toolbar input:disabled, .toolbar select:disabled { opacity:.5; }
  .nb-list { display:flex; flex-direction:column; gap:8px; }
  .nb { background:var(--panel); border:1px solid var(--line); border-radius:12px; overflow:hidden; }
  .nb.hidden { display:none; }
  .nb-row { display:flex; align-items:stretch; }
  .nb-head { flex:1; min-width:0; display:flex; gap:10px; align-items:flex-start; background:none; border:0;
             border-radius:0; padding:11px 14px; color:inherit; text-align:left; font:inherit; cursor:pointer; }
  .nb-head:hover { background:var(--panel2); }
  .nb-head:focus-visible { outline:2px solid var(--accent); outline-offset:-2px; }
  .chev { color:var(--muted); font-size:11px; line-height:20px; transition:transform .15s ease; }
  .nb.open .chev { transform:rotate(90deg); }
  .nb-main { flex:1; min-width:0; }
  .nb-title { display:flex; align-items:center; gap:7px; min-width:0; font-weight:600; font-size:14.5px; line-height:1.3; }
  .nb-title-text { min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .nb-id { flex:none; font:11px/1.2 ui-monospace, monospace; color:var(--muted); background:var(--panel2);
           border:1px solid var(--line); border-radius:6px; padding:1px 6px; }
  .nb-nblink { flex:none; align-self:center; color:var(--accent); font-size:12px; text-decoration:none;
               white-space:nowrap; padding:6px 12px 6px 4px; }
  .nb-nblink:hover { text-decoration:underline; }
  .nb-meta { display:block; margin-top:3px; color:var(--muted); font-size:12px; line-height:1.5; }
  .nb-meta .cnt b { color:var(--text); font-weight:600; font-variant-numeric:tabular-nums; }
  .nb-meta .cnt.ok b { color:var(--ok); }
  .nb-meta .cnt.warn b { color:var(--warn); }
  .nb-meta .cnt.bad b { color:var(--err); }
  .nb-sync { color:var(--muted); font-size:11.5px; white-space:nowrap; margin-top:3px; }
  .nb-body { border-top:1px solid var(--line); padding:0 14px 14px; background:rgba(0,0,0,.08); }
  .nb-body-head { display:flex; gap:12px; align-items:center; flex-wrap:wrap; margin-top:12px;
                  font-size:13px; color:var(--muted); }
  .nb-body .table-wrap { margin-top:12px; }
  .nb-body table { background:transparent; }
  .nb-body .empty { padding:22px 0; }
  @media (max-width:640px) {
    .nb-row { flex-wrap:wrap; }
    .nb-head { flex-wrap:wrap; }
    .nb-title { flex-wrap:wrap; }
    .nb-title-text { white-space:normal; }
    .nb-sync { margin-left:20px; }
    .nb-nblink { margin:0 14px 10px 34px; padding:0; }
  }
  #log { margin-top:18px; background:#0b0f13; border:1px solid var(--line); border-radius:10px;
         font:12px/1.5 ui-monospace, monospace; padding:10px 14px; color:#a9bccd; white-space:pre-wrap; display:none; }
  #log.on { display:block; }
  @media (max-width:640px) { header, main { padding-left:16px; padding-right:16px; } }
</style>
</head>
<body>
<header>
  <h1><a href="/notebooks" style="color:inherit">Ноутбуки</a></h1>
  <a href="/">← Черга задач</a>
  <a href="/archive">Архів</a>
  <span class="spacer"></span>
  <button id="sync-plan">Синк (план)</button>
  <button class="primary" id="sync-run">Синк</button>
</header>
<main>
  <div class="panel" id="daemon">Завантаження…</div>
  <div class="toolbar">
    <input id="nb-search" type="search" placeholder="Пошук ноутбука за назвою…" autocomplete="off"
           aria-label="Пошук ноутбука">
    <select id="nb-filter" aria-label="Фільтр ноутбуків за станом">
      <option value="all">Усі ноутбуки</option>
      <option value="queued">З чергою</option>
      <option value="errors">З помилками</option>
      <option value="published">З публікаціями</option>
      <option value="empty">Без переказів</option>
    </select>
    <span class="muted" id="nb-count"></span>
  </div>
  <div id="content"><div class="empty">Завантаження…</div></div>
  <div id="log"></div>
</main>
<script>
const UA = {new:"нове", transcribed:"транскрипт", described:"метадані", rendered:"відрендерено",
            uploaded:"на YouTube", done:"готово"};
let notebooks = [];
let byId = new Map();
let openId = null;
let itemCache = new Map();
let loadingItems = new Set();
let query = "";
let filter = "all";
let firstLoad = true;

function esc(s) { return String(s ?? "").replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function fmtDur(s) {
  if (!s) return "—";
  s = Math.round(s); const m = Math.floor(s/60), r = s%60;
  return Math.floor(m/60) ? `${Math.floor(m/60)}:${String(m%60).padStart(2,'0')}:${String(r).padStart(2,'0')}`
                          : `${m}:${String(r).padStart(2,'0')}`;
}
function fmtTime(iso) {
  if (!iso) return "зараз";
  const d = new Date(iso);
  return d.toLocaleString("uk-UA", {day:"2-digit", month:"2-digit", hour:"2-digit", minute:"2-digit"});
}
function fmtDate(iso) {
  if (!iso) return "не синкався";
  const d = String(iso).slice(0, 10);
  return /^\d{4}-\d{2}-\d{2}$/.test(d) ? `синк ${d.split("-").reverse().join(".")}` : esc(iso);
}
function plural(n, one, few, many) {
  const a = Math.abs(n) % 100, b = a % 10;
  if (a > 10 && a < 20) return many;
  if (b > 1 && b < 5) return few;
  if (b === 1) return one;
  return many;
}
async function api(path, opts = {}) {
  const res = await fetch(path, {headers: {"Content-Type": "application/json"}, ...opts});
  let data;
  try { data = await res.json(); } catch { throw new Error(`HTTP ${res.status}`); }
  if (!res.ok || data.ok === false) throw new Error(data.message || `HTTP ${res.status}`);
  return data;
}
function setLog(lines) {
  const el = document.getElementById("log");
  el.classList.add("on");
  el.textContent = lines.join("\n");
}
function stat(k, v, cls = "") { return `<div class="stat"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`; }

async function loadDaemon() {
  const el = document.getElementById("daemon");
  try {
    const d = await api("/api/daemon");
    el.innerHTML =
      stat("Демон", d.running ? "працює" : "не запущено", d.running ? "ok" : "muted") +
      stat("Опубліковано сьогодні", `${d.uploads_today} / ${d.videos_per_day}`) +
      stat("Квота YouTube", `${d.quota.remaining} / ${d.quota.limit}`, d.quota.remaining < 1700 ? "warn" : "") +
      stat("Наступне вікно", esc(fmtTime(d.next_upload_at)));
  } catch (e) { el.innerHTML = `<span class="bad">Помилка: ${esc(e.message)}</span>`; }
}
function counters(n) {
  const bits = [`<span class="cnt"><b>${n.downloaded}</b> ${plural(n.downloaded, "переказ", "перекази", "переказів")}</span>`];
  if (n.queued) bits.push(`<span class="cnt warn"><b>${n.queued}</b> у черзі</span>`);
  if (n.published) bits.push(`<span class="cnt ok"><b>${n.published}</b> на YouTube</span>`);
  if (n.errors) bits.push(`<span class="cnt bad"><b>${n.errors}</b> ${plural(n.errors, "помилка", "помилки", "помилок")}</span>`);
  if (n.missing) bits.push(`<span class="cnt warn"><b>${n.missing}</b> ${plural(n.missing, "зник", "зникли", "зникли")}</span>`);
  if (n.deleted) bits.push(`<span class="cnt warn"><b>${n.deleted}</b> без аудіо</span>`);
  return bits.join(" · ");
}
function shortId(id) {
  const s = String(id || "").replace(/[^a-zA-Z0-9]/g, "").slice(0, 6).toLowerCase();
  return s || "";
}
function rowHtml(n) {
  const id = esc(n.id);
  const sid = n.short_id || shortId(n.id);
  const isDup = !!n.duplicate_title;
  const idTag = (isDup && sid)
    ? `<span class="nb-id" title="ID ноутбука: ${id}">#${esc(sid)}</span>`
    : "";
  const nbLink = (isDup && n.url)
    ? `<a class="nb-nblink" href="${esc(n.url)}" target="_blank" rel="noreferrer" title="Відкрити ноутбук у NotebookLM">NotebookLM ↗</a>`
    : "";
  return `<div class="nb" data-id="${id}">
    <div class="nb-row">
      <button class="nb-head" type="button" id="nb-head-${id}" aria-expanded="false"
              aria-controls="nb-body-${id}">
        <span class="chev" aria-hidden="true">▶</span>
        <span class="nb-main">
          <span class="nb-title"><span class="nb-title-text">${esc(n.title)}</span>${idTag}</span>
          <span class="nb-meta">${counters(n)}</span>
        </span>
        <span class="nb-sync" title="${esc(n.synced_at || "")}">${fmtDate(n.synced_at)}</span>
      </button>
      ${nbLink}
    </div>
    <div class="nb-body" id="nb-body-${id}" role="region" aria-labelledby="nb-head-${id}" hidden></div>
  </div>`;
}
function itemsHtml(data) {
  const nb = data.notebook || {};
  const sid = nb.id ? shortId(nb.id) : "";
  const idBadge = sid ? `<span class="nb-id" title="ID ноутбука: ${esc(nb.id)}">#${esc(sid)}</span>` : "";
  const link = nb.url
    ? `<a href="${esc(nb.url)}" target="_blank" rel="noreferrer">відкрити в NotebookLM</a>` : "";
  const count = `<b>${data.items.length}</b> ${plural(data.items.length, "переказ", "перекази", "переказів")}`;
  if (!data.items.length) {
    return `<div class="nb-body-head"><span>${count}</span>${idBadge}<span class="spacer"></span>${link}</div>
      <div class="empty">Переказів ще немає.</div>`;
  }
  const rows = data.items.map(i => {
    const status = i.job_status ? (UA[i.job_status] || i.job_status) : "без задачі";
    const audio = i.audio_deleted
      ? `<span class="warn">аудіо видалено</span>`
      : (i.audio_exists ? "" : `<span class="warn">аудіо відсутнє</span>`);
    const state = [i.state === "missing" ? `<span class="warn">зник з NotebookLM</span>` : "", audio]
      .filter(Boolean).join(" · ");
    const yt = i.url
      ? `<a href="${esc(i.url)}" target="_blank" rel="noreferrer">${esc(i.url.replace("https://", ""))}</a>`
      : "—";
    return `<tr>
      <td>${esc(i.title)}<div class="muted" style="font-size:12px">${esc((i.created_at || "").slice(0, 10))}${state ? " · " + state : ""}</div></td>
      <td class="n">${fmtDur(i.duration)}</td>
      <td>${esc(status)}${i.job_id ? ` <span class="muted">#${i.job_id}</span>` : ""}</td>
      <td>${yt}</td>
      <td class="bad">${esc(i.error || "")}</td>
    </tr>`;
  }).join("");
  return `<div class="nb-body-head"><span>${count}</span>${idBadge}<span class="spacer"></span>${link}</div>
    <div class="table-wrap"><table>
      <tr><th>Переказ</th><th>Тривалість</th><th>Задача</th><th>YouTube</th><th>Помилка</th></tr>
      ${rows}</table></div>`;
}
function rowFor(id) {
  return Array.from(document.querySelectorAll(".nb")).find(r => r.dataset.id === id) || null;
}
function setExpanded(row, open) {
  row.classList.toggle("open", open);
  const head = row.querySelector(".nb-head");
  if (head) head.setAttribute("aria-expanded", open ? "true" : "false");
  const body = row.querySelector(".nb-body");
  if (body) body.hidden = !open;
}
function updateTitle() {
  const nb = openId ? byId.get(openId) : null;
  document.title = nb ? `${nb.title} · Ноутбуки · AudioTube Studio` : "Ноутбуки · AudioTube Studio";
}
function matchesFilter(n) {
  if (filter === "queued") return n.queued > 0;
  if (filter === "errors") return n.errors > 0;
  if (filter === "published") return n.published > 0;
  if (filter === "empty") return n.downloaded === 0;
  return true;
}
function applyFilter() {
  const q = query.trim().toLowerCase();
  let shown = 0;
  document.querySelectorAll(".nb").forEach(row => {
    const n = byId.get(row.dataset.id);
    if (!n) return;
    const ok = matchesFilter(n) && (!q || String(n.title || "").toLowerCase().includes(q));
    row.classList.toggle("hidden", !ok);
    if (ok) shown++;
  });
  const el = document.getElementById("nb-count");
  if (el) el.textContent = notebooks.length ? `Показано ${shown} з ${notebooks.length}` : "";
}
function renderList() {
  const box = document.getElementById("content");
  const search = document.getElementById("nb-search");
  const select = document.getElementById("nb-filter");
  const has = notebooks.length > 0;
  if (search) search.disabled = !has;
  if (select) select.disabled = !has;
  if (!has) {
    box.innerHTML = `<div class="empty">Ще немає ноутбуків. Натисніть «Синк (план)», щоб побачити, що є в NotebookLM.</div>`;
    if (document.getElementById("nb-count")) document.getElementById("nb-count").textContent = "";
    return;
  }
  box.innerHTML = `<div class="nb-list" id="nb-list">${notebooks.map(rowHtml).join("")}</div>`;
  const row = openId ? rowFor(openId) : null;
  if (row) {
    setExpanded(row, true);
    ensureItems(openId);
  }
  applyFilter();
  updateTitle();
}
async function ensureItems(id, {force = false} = {}) {
  const row = rowFor(id);
  if (!row) return;
  const body = row.querySelector(".nb-body");
  if (!body) return;
  if (!force && itemCache.has(id)) {
    body.innerHTML = itemsHtml(itemCache.get(id));
    return;
  }
  if (loadingItems.has(id)) return;
  loadingItems.add(id);
  body.innerHTML = `<div class="empty">Завантаження переказів…</div>`;
  try {
    const data = await api(`/api/notebooks/${encodeURIComponent(id)}`);
    itemCache.set(id, data);
    if (openId === id) body.innerHTML = itemsHtml(data);
  } catch (e) {
    if (openId === id) {
      body.innerHTML = `<div class="empty bad">Помилка: ${esc(e.message)}<br>
        <button type="button" data-retry="${esc(id)}">Повторити</button></div>`;
    }
  } finally {
    loadingItems.delete(id);
  }
}
function notebookFromPath() {
  const parts = location.pathname.split("/").filter(Boolean);
  return parts[0] === "notebooks" && parts.length > 1 ? decodeURIComponent(parts[1]) : null;
}
function openNotebook(id, {push = true} = {}) {
  if (!byId.has(id) || openId === id) return;
  const prev = openId ? rowFor(openId) : null;
  if (prev) setExpanded(prev, false);
  openId = id;
  const row = rowFor(id);
  if (row) setExpanded(row, true);
  if (push) history.pushState({notebook: id}, "", `/notebooks/${encodeURIComponent(id)}`);
  ensureItems(id);
  updateTitle();
}
function closeNotebook({push = true} = {}) {
  if (!openId) return;
  const row = rowFor(openId);
  if (row) setExpanded(row, false);
  openId = null;
  if (push) history.pushState({}, "", "/notebooks");
  updateTitle();
}
function toggleNotebook(id) {
  if (openId === id) closeNotebook();
  else openNotebook(id);
}
function syncFromLocation() {
  const id = notebookFromPath();
  if (id === openId) return;
  if (id && byId.has(id)) openNotebook(id, {push: false});
  else if (!id) closeNotebook({push: false});
}
async function refresh({force = false} = {}) {
  if (force) itemCache.clear();
  loadDaemon();
  const box = document.getElementById("content");
  try {
    const data = await api("/api/notebooks");
    notebooks = data.notebooks;
    byId = new Map(notebooks.map(n => [n.id, n]));
    const fromUrl = notebookFromPath();
    if (fromUrl && byId.has(fromUrl)) {
      openId = fromUrl;
    } else {
      if (openId && !byId.has(openId)) openId = null;
      if (fromUrl) {
        if (firstLoad) setLog([`Ноутбук ${fromUrl} не знайдено — можливо, його видалено.`]);
        history.replaceState({}, "", "/notebooks");
      }
    }
    firstLoad = false;
    renderList();
  } catch (e) {
    box.innerHTML = `<div class="empty bad">Помилка: ${esc(e.message)}</div>`;
  }
}
async function runSync(dryRun) {
  const buttons = [document.getElementById("sync-plan"), document.getElementById("sync-run")];
  buttons.forEach(b => b.disabled = true);
  setLog([dryRun ? "будую план синку…" : "синхронізую з NotebookLM…"]);
  try {
    const data = await api(`/api/sync${dryRun ? "?dry_run=1" : ""}`, {method: "POST"});
    const items = data.report.items.map(i => `${i.action.padEnd(9)} ${i.notebook} — ${i.title}${i.message ? " (" + i.message + ")" : ""}`);
    setLog([data.message, ...items, ...data.report.errors.map(e => "помилка: " + e)]);
  } catch (e) { setLog([`Помилка: ${e.message}`]); }
  finally { buttons.forEach(b => b.disabled = false); refresh({force: true}); }
}
document.getElementById("content").addEventListener("click", e => {
  const head = e.target.closest(".nb-head");
  if (head) {
    const row = head.closest(".nb");
    if (row) toggleNotebook(row.dataset.id);
    return;
  }
  const retry = e.target.closest("[data-retry]");
  if (retry) ensureItems(retry.dataset.retry, {force: true});
});
document.getElementById("nb-search").addEventListener("input", e => {
  query = e.target.value;
  applyFilter();
});
document.getElementById("nb-filter").addEventListener("change", e => {
  filter = e.target.value;
  applyFilter();
});
window.addEventListener("popstate", syncFromLocation);
document.getElementById("sync-plan").onclick = () => runSync(true);
document.getElementById("sync-run").onclick = () => {
  if (confirm("Запустити справжній синк? Нові перекази буде скачано (не більше max_per_run).")) runSync(false);
};
refresh();
setInterval(loadDaemon, 30000);
</script>
</body>
</html>
"""


ARCHIVE_HTML = r"""<!doctype html>
<html lang="uk">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Архів · AudioTube Studio</title>
<style>
  :root { --bg:#101418; --panel:#171d24; --panel2:#1f2731; --text:#e8eef5; --muted:#93a4b5;
          --accent:#4ea1ff; --ok:#41c98a; --warn:#ffb454; --err:#ff6b6b; --line:#2a3542; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--text); font:15px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
  header { position:sticky; top:0; z-index:5; background:rgba(16,20,24,.96); border-bottom:1px solid var(--line);
           padding:14px 22px; display:flex; gap:16px; align-items:center; flex-wrap:wrap; }
  h1 { font-size:18px; margin:0; font-weight:650; }
  a { color:var(--accent); text-decoration:none; }
  a:hover { text-decoration:underline; }
  .spacer { flex:1; }
  .pill { padding:2px 9px; border-radius:99px; background:var(--panel2); color:var(--muted); font-size:12px; }
  main { padding:18px 22px 60px; max-width:1100px; margin:0 auto; }
  .hint { color:var(--muted); font-size:13px; }
  button { background:var(--panel2); color:var(--text); border:1px solid var(--line); border-radius:8px;
           padding:7px 12px; font:inherit; font-size:13px; cursor:pointer; }
  button:hover { border-color:var(--accent); }
  button.primary { background:var(--accent); border-color:var(--accent); color:#06121f; font-weight:600; }
  button:disabled { opacity:.45; cursor:wait; }
  .item { background:var(--panel); border:1px solid var(--line); border-radius:12px; padding:14px 16px;
          margin-bottom:12px; }
  .folder { border:1px solid var(--line); border-radius:12px; margin-bottom:16px; overflow:hidden; }
  .folder-head { display:flex; gap:10px; align-items:center; flex-wrap:wrap; padding:11px 14px;
                 background:var(--panel2); border-bottom:1px solid var(--line); }
  .folder-mark { color:var(--accent); font-size:12px; }
  .folder-title { font-weight:650; font-size:15px; }
  .folder-body { padding:12px 14px 2px; background:rgba(0,0,0,.08); }
  .folder-body .item { background:var(--panel); }
  .chip.archived { color:var(--warn); border-color:#5c4a2b; }
  .row { display:flex; gap:10px; align-items:center; flex-wrap:wrap; }
  .title { font-weight:600; font-size:16px; }
  .badge { font-size:11px; text-transform:uppercase; letter-spacing:.4px; padding:3px 8px; border-radius:6px;
           background:#25303c; color:#b9c6d3; }
  .badge.uploaded { background:#3d3320; color:#ffcd7a; }
  .badge.done { background:#1d3f38; color:#5fe0c0; }
  .badge.rendered { background:#1f3d2f; color:#66d19e; }
  .meta { display:flex; flex-direction:column; gap:5px; margin-top:10px; font-size:13px; }
  .meta .k { color:var(--muted); display:inline-block; min-width:92px; }
  .audio { margin:2px 0; }
  code { font:12px/1.3 ui-monospace, monospace; background:var(--panel2); border:1px solid var(--line);
         border-radius:5px; padding:1px 5px; }
  .muted { color:var(--muted); }
  .foot { display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin-top:12px; padding-top:10px;
          border-top:1px dashed var(--line); }
  .chip { border:1px solid var(--line); border-radius:99px; padding:2px 8px; font-size:12px; color:var(--muted); }
  .chip.yes { color:var(--ok); border-color:#2f5b49; }
  .empty { color:var(--muted); padding:40px 0; text-align:center; }
  .bad { color:var(--err); }
  #log { margin-top:18px; background:#0b0f13; border:1px solid var(--line); border-radius:10px;
         font:12px/1.5 ui-monospace, monospace; padding:10px 14px; color:#a9bccd; white-space:pre-wrap; display:none; }
  #log.on { display:block; }
  @media (max-width:640px) { header, main { padding-left:16px; padding-right:16px; } }
</style>
</head>
<body>
<header>
  <h1>Архів</h1>
  <a href="/">← Черга задач</a>
  <a href="/notebooks">Ноутбуки</a>
  <span class="spacer"></span>
  <span class="pill" id="total">…</span>
</header>
<main>
  <p class="hint">Тут записи, чиї локальні аудіо й відео видалені, згруповані за ноутбуками.
  Ноутбук, id аудіо, id відео та посилання збережені; синк і демон не чіпають їх у NotebookLM,
  доки ви не розархівуєте запис або цілий ноутбук.</p>
  <div id="content"><div class="empty">Завантаження…</div></div>
  <div id="log"></div>
</main>
<script>
const UA = {new:"нове", transcribed:"транскрипт", described:"метадані", rendered:"відрендерено",
            uploaded:"на YouTube", done:"готово"};
function esc(s) { return String(s ?? "").replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function fmtDur(s) {
  if (!s) return "—";
  s = Math.round(s); const m = Math.floor(s / 60), r = s % 60;
  return Math.floor(m / 60) ? `${Math.floor(m / 60)}:${String(m % 60).padStart(2,'0')}:${String(r).padStart(2,'0')}`
                            : `${m}:${String(r).padStart(2,'0')}`;
}
function fmtSize(n) {
  if (n == null) return "—";
  let v = Number(n);
  for (const u of ["Б", "КБ", "МБ", "ГБ", "ТБ"]) {
    if (v < 1024 || u === "ТБ") return `${u === "Б" ? Math.round(v) : v.toFixed(1)} ${u}`;
    v /= 1024;
  }
  return `${v.toFixed(1)} ТБ`;
}
function fmtDate(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return esc(iso);
  return d.toLocaleString("uk-UA", {day:"2-digit", month:"2-digit", year:"numeric",
                                    hour:"2-digit", minute:"2-digit"});
}
async function api(path, opts = {}) {
  const res = await fetch(path, {headers: {"Content-Type": "application/json"}, ...opts});
  let data;
  try { data = await res.json(); } catch { throw new Error(`HTTP ${res.status}`); }
  if (!res.ok || data.ok === false) throw new Error(data.message || `HTTP ${res.status}`);
  return data;
}
function setLog(lines) {
  const el = document.getElementById("log");
  el.classList.add("on");
  el.textContent = (lines || []).join("\n");
}
function itemHtml(i, canUnarchive = true) {
  const nb = i.notebook
    ? (i.notebook.url
        ? `<a href="${esc(i.notebook.url)}" target="_blank" rel="noreferrer">${esc(i.notebook.title)}</a>`
        : esc(i.notebook.title))
    : `<span class="muted">без ноутбука</span>`;
  const audios = (i.audios || []).length
    ? i.audios.map(a => `<div class="audio"><code>${esc(a.audio_id)}</code>
        ${esc(a.title || "—")}
        <span class="muted">· ${fmtDur(a.duration)} · ${fmtSize(a.bytes)} · ${esc(a.state)}</span></div>`).join("")
    : `<span class="muted">—</span>`;
  const video = i.video_id
    ? `<code>${esc(i.video_id)}</code> ·
       <a href="${esc(i.video_url)}" target="_blank" rel="noreferrer">${esc(i.video_url)}</a>`
    : `<span class="muted">ще не публікувалося</span>`;
  const extra = [
    i.playlist_id ? `<span class="chip">плейлист ${esc(i.playlist_id)}</span>` : "",
    i.captions_id ? `<span class="chip">субтитри YouTube</span>` : "",
  ].filter(Boolean).join("");
  return `<div class="item">
    <div class="row">
      <span class="badge ${esc(i.status)}">${esc(UA[i.status] || i.status)}</span>
      <span class="title">${esc(i.title)}</span>
      <span class="muted">#${i.id} · ${esc(i.slug)}</span>
      <span class="spacer"></span>
      <span class="muted">в архіві ${fmtDate(i.archived_at)}</span>
    </div>
    <div class="meta">
      <div><span class="k">Ноутбук:</span> ${nb}</div>
      <div><span class="k">id аудіо:</span> ${audios}</div>
      <div><span class="k">id відео:</span> ${video}</div>
    </div>
    <div class="foot">
      <span class="chip ${i.has_transcript ? "yes" : ""}">транскрипт: ${i.has_transcript ? "є" : "немає"}</span>
      <span class="chip ${i.has_subtitles ? "yes" : ""}">субтитри: ${i.has_subtitles ? "є" : "немає"}</span>
      ${extra}
      <span class="spacer"></span>
      ${canUnarchive
        ? `<button class="primary" onclick="unarchive(${i.id})">Розархівувати</button>`
        : ""}
    </div>
  </div>`;
}
function groupHtml(g) {
  const nb = g.notebook;
  const title = nb ? nb.title : "Без ноутбука";
  const archived = !!(nb && nb.archived);
  const count = Number(g.total || (g.items || []).length || 0);
  const word = count === 1 ? "запис" : (count > 1 && count < 5 ? "записи" : "записів");
  const link = nb && nb.url
    ? `<a href="${esc(nb.url)}" target="_blank" rel="noreferrer">NotebookLM ↗</a>` : "";
  const badge = archived ? `<span class="chip archived">ноутбук в архіві</span>` : "";
  const button = archived && nb
    ? `<button class="primary" onclick="unarchiveNotebook('${esc(nb.id)}')">Розархівувати ноутбук</button>`
    : "";
  return `<section class="folder">
    <div class="folder-head">
      <span class="folder-mark" aria-hidden="true">▸</span>
      <span class="folder-title">${esc(title)}</span>
      <span class="muted">${count} ${word}</span>
      ${badge}${link}<span class="spacer"></span>${button}
    </div>
    <div class="folder-body">${(g.items || []).map(i => itemHtml(i, !archived)).join("")}</div>
  </section>`;
}
async function load() {
  const box = document.getElementById("content");
  try {
    const data = await api("/api/archive");
    const groups = data.groups || [];
    document.getElementById("total").textContent = `записів: ${data.total || 0}`;
    box.innerHTML = groups.length
      ? groups.map(groupHtml).join("")
      : `<div class="empty">Архів порожній. Натисніть «Архівувати» на картці задачі або «Архівувати» біля ноутбука.</div>`;
  } catch (e) {
    box.innerHTML = `<div class="empty bad">Помилка: ${esc(e.message)}</div>`;
  }
}
async function unarchiveNotebook(id) {
  if (!confirm("Розархівувати ноутбук? Усі його записи повернуться в чергу; " +
               "аудіо завантажиться наступним «Синк».")) return;
  try {
    const data = await api(`/api/notebooks/${encodeURIComponent(id)}/unarchive`, {
      method: "POST", body: "{}",
    });
    setLog(data.log && data.log.length ? data.log : [data.message]);
    await load();
  } catch (e) {
    setLog([`Помилка: ${e.message}`]);
  }
}
async function unarchive(id) {
  if (!confirm("Розархівувати запис? Він повернеться в чергу; аудіо завантажиться наступним «Синк».")) return;
  try {
    const data = await api(`/api/jobs/${id}/unarchive`, {method: "POST", body: "{}"});
    setLog(data.log && data.log.length ? data.log : [data.message]);
    await load();
  } catch (e) {
    setLog([`Помилка: ${e.message}`]);
  }
}
load();
</script>
</body>
</html>
"""
