"""Архівація записів (spec 024): без мережі, FFmpeg і Whisper."""

import contextlib
import io
import json
import shutil
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from audiotube.cli import _process, main
from audiotube.config import load_config
from audiotube.daemon import Daemon
from audiotube.db import Database
from audiotube.notebooklm import RemoteNotebook
from audiotube.pipeline import Pipeline
from audiotube.sync import SyncService
from audiotube.webui import WebApp, make_server
from test_sync import FakeAdapter, artifact


OLD_JOBS_SCHEMA = """
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    audio TEXT NOT NULL UNIQUE,
    slug TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'new',
    title TEXT,
    video TEXT,
    thumbnail TEXT,
    duration REAL,
    video_id TEXT,
    playlist_id TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE quota (day TEXT PRIMARY KEY, used INTEGER NOT NULL DEFAULT 0);
"""


OLD_NOTEBOOKS_SCHEMA = """
CREATE TABLE notebooks (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    slug TEXT NOT NULL UNIQUE,
    url TEXT,
    sources INTEGER,
    synced_at TEXT
);
INSERT INTO notebooks (id, title, slug) VALUES ('nb-old', 'Старий ноутбук', 'old');
"""


class ArchiveTests(unittest.TestCase):
    """Задача з аудіо, відео, превʼю, публікацією і транскриптом."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "config.yaml").write_text(
            "notebooklm:\n  delay_seconds: 0\n  max_per_run: 20\n"
            "daemon:\n  videos_per_day: 2\n  min_hours_between: 0\n  pause_seconds: 0\n",
            encoding="utf-8",
        )
        self.cfg = load_config(root=self.tmp)
        self.cfg.ensure_dirs()

        self.nb = RemoteNotebook(id="nb1abc123456", title="Docker за 20 хвилин")
        self.adapter = FakeAdapter([self.nb], {self.nb.id: [artifact()]})
        self.db = Database(self.cfg.db_path)
        SyncService(self.cfg, db=self.db, adapter=self.adapter, log=lambda _m: None).run()

        self.row = self.db.artifact("a1")
        self.audio = Path(self.row["path"])
        self.part = self.audio.with_name(self.audio.name + ".part")
        self.job_id = self.row["job_id"]
        self.job = self.db.get(self.job_id)
        self.sidecar = self.audio.with_suffix(".yaml")
        self.workspace = self.cfg.workspace / self.job.slug
        self.transcript = self.workspace / "transcript.json"
        self.subtitles = self.workspace / "subtitles.srt"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.transcript.write_text(
            '{"language": "uk", "duration": 8, "segments": []}', encoding="utf-8"
        )
        self.subtitles.write_text(
            "1\n00:00:00,000 --> 00:00:02,000\nТест\n", encoding="utf-8"
        )
        self.db.update(self.job_id, transcript=self.transcript, subtitles=self.subtitles)

        self.video = self.cfg.output / f"{self.job.slug}.mp4"
        self.preview = self.cfg.output / f"{self.job.slug}_preview.mp4"
        self.thumb = self.cfg.output / f"{self.job.slug}.jpg"
        for path, data in ((self.video, b"video"), (self.preview, b"preview"), (self.thumb, b"jpg")):
            path.write_bytes(data)
        self.part.write_bytes(b"part")
        self.db.update(
            self.job_id, status="uploaded", video=self.video, thumbnail=self.thumb,
            video_id="VID1", playlist_id="PL1", captions_id="CAP1",
        )
        self.db.record_upload(self.job_id, "VID1")

        self.app = WebApp(self.cfg, "127.0.0.1", 0, adapter=self.adapter)
        self.server = make_server(self.app)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- утиліти -------------------------------------------------------------
    def request(self, path, method="GET", data=None):
        import urllib.error
        import urllib.request

        body = json.dumps(data).encode("utf-8") if data is not None else None
        req = urllib.request.Request(
            self.base + path, data=body, method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read())
            finally:
                e.close()

    def page(self, path):
        import urllib.request

        with urllib.request.urlopen(self.base + path, timeout=15) as resp:
            return resp.status, resp.read().decode("utf-8")

    def action(self, name, job_id=None, expect=200):
        status, data = self.request(
            f"/api/jobs/{job_id or self.job_id}/{name}", method="POST", data={}
        )
        self.assertEqual(status, expect, data)
        return data

    def sync(self, dry_run=False):
        status, data = self.request(
            f"/api/sync{'?dry_run=1' if dry_run else ''}", method="POST", data={}
        )
        self.assertEqual(status, 200, data)
        return data

    def notebook_action(self, notebook_id, action, expect=200):
        status, data = self.request(
            f"/api/notebooks/{notebook_id}/{action}", method="POST", data={}
        )
        self.assertEqual(status, expect, data)
        return data

    def add_artifact(self, aid="a2", title="Друга тема", day=3):
        self.adapter._artifacts[self.nb.id].append(artifact(aid, title, day=day))
        SyncService(self.cfg, db=self.db, adapter=self.adapter, log=lambda _m: None).run()
        row = self.db.artifact(aid)
        job = self.db.get(row["job_id"])
        video = self.cfg.output / f"{job.slug}.mp4"
        video.write_bytes(b"video-" + aid.encode())
        self.db.update(
            job.id, status="uploaded", video=video, video_id=f"VID-{aid.upper()}"
        )
        return Path(row["path"]), job.id, video

    # --- критерії -------------------------------------------------------------
    def test_archive_deletes_files_and_keeps_history(self):
        """ARC-AC1: архівація видаляє аудіо/відео, лишаючи історію, id і посилання."""
        data = self.action("archive")

        self.assertFalse(self.audio.exists())
        self.assertFalse(self.part.exists())
        self.assertFalse(self.video.exists())
        self.assertFalse(self.preview.exists())
        self.assertTrue(self.thumb.exists(), "обкладинка не є відео й лишається")
        self.assertTrue(self.sidecar.exists(), "YAML-метадані мають лишитися")
        self.assertTrue(self.transcript.exists())
        self.assertTrue(self.subtitles.exists())

        job = self.db.get(self.job_id)
        self.assertIsNotNone(job.archived_at)
        self.assertIsNone(job.video)
        self.assertEqual(job.video_id, "VID1")
        self.assertEqual(job.playlist_id, "PL1")
        self.assertEqual(job.captions_id, "CAP1")
        self.assertEqual(job.status, "uploaded")
        self.assertEqual(self.db.uploads_count(), 1)
        self.assertEqual(self.db.artifact("a1")["audio_deleted"], 1)
        self.assertEqual(self.db.artifact("a1")["sha256"], self.row["sha256"])
        self.assertEqual(self.db.artifact("a1")["downloaded_at"], self.row["downloaded_at"])

        self.assertTrue(data["job"]["archived"])
        self.assertFalse(data["job"]["audio_exists"])
        self.assertFalse(data["job"]["video_exists"])
        self.assertEqual(data["job"]["url"], "https://youtu.be/VID1")

    def test_archived_job_hidden_from_queue_and_listed_in_archive(self):
        """ARC-AC2: архівна задача зникає з активної черги й видима на сторінці архіву."""
        self.action("archive")

        status, state = self.request("/api/state")
        self.assertEqual(status, 200, state)
        self.assertEqual(state["counts"]["total"], 0)
        self.assertEqual(state["jobs"], [])

        status, overview = self.request("/api/overview")
        self.assertEqual(status, 200, overview)
        self.assertEqual(overview["counts"]["total"], 0)
        self.assertNotIn("jobs", overview)

        status, groups = self.request("/api/groups")
        self.assertEqual(status, 200, groups)
        nb_group = next(g for g in groups["groups"] if g["id"] == self.nb.id)
        self.assertEqual(nb_group["jobs"], 0)

        status, jobs = self.request(f"/api/groups/{self.nb.id}/jobs")
        self.assertEqual(status, 200, jobs)
        self.assertEqual(jobs["jobs"], [])

        status, found = self.request("/api/jobs")
        self.assertEqual(status, 200, found)
        self.assertEqual(found["total"], 0)

        status, archive = self.request("/api/archive")
        self.assertEqual(status, 200, archive)
        self.assertEqual(archive["total"], 1)
        item = archive["items"][0]
        self.assertEqual(item["id"], self.job_id)
        self.assertEqual(item["title"], "Вступ")
        self.assertEqual(item["status"], "uploaded")
        self.assertTrue(item["archived_at"])
        self.assertEqual(item["notebook"]["title"], "Docker за 20 хвилин")
        self.assertIn(self.nb.id, item["notebook"]["url"])
        self.assertEqual(item["audios"][0]["audio_id"], "a1")
        self.assertEqual(item["video_id"], "VID1")
        self.assertEqual(item["video_url"], "https://youtu.be/VID1")
        self.assertEqual(item["playlist_id"], "PL1")
        self.assertEqual(item["captions_id"], "CAP1")
        self.assertTrue(item["has_transcript"])
        self.assertTrue(item["has_subtitles"])

    def test_sync_skips_archived_artifact(self):
        """ARC-AC3: sync, --force, --restore-deleted і dry-run не чіпають архів."""
        self.action("archive")
        downloads = len(self.adapter.downloads)

        data = self.sync()
        self.assertEqual(data["report"]["archived"], 1)
        self.assertEqual(data["report"]["downloaded"], 0)
        self.assertEqual(data["report"]["deleted"], 0)
        self.assertIn("в архіві 1", data["message"])
        self.assertTrue(any(
            i["action"] == "archived" and "запис в архіві" in i["message"]
            for i in data["report"]["items"]
        ))
        self.assertFalse(self.audio.exists())
        self.assertEqual(self.db.artifact("a1")["audio_deleted"], 1)
        self.assertEqual(self.db.artifact("a1")["state"], "downloaded")

        for kwargs in ({"force": True}, {"restore_deleted": True}, {"dry_run": True}):
            report = SyncService(
                self.cfg, db=self.db, adapter=self.adapter, log=lambda _m: None
            ).run(**kwargs)
            self.assertEqual(report.archived, 1, kwargs)
            self.assertEqual(report.downloaded, 0, kwargs)
            self.assertEqual(report.deleted, 0, kwargs)

        self.assertEqual(len(self.adapter.downloads), downloads)
        self.assertFalse(self.audio.exists())
        self.assertEqual(self.db.artifact("a1")["audio_deleted"], 1)
        self.assertIsNotNone(self.db.get(self.job_id).archived_at)

    def test_sync_does_not_mark_archived_missing(self):
        """ARC-AC4: зникнення архіву з NotebookLM не робить артефакт missing."""
        self.action("archive")
        self.adapter._artifacts[self.nb.id] = []

        report = SyncService(
            self.cfg, db=self.db, adapter=self.adapter, log=lambda _m: None
        ).run()

        self.assertEqual(report.missing, 0)
        self.assertEqual(report.archived, 0)
        self.assertEqual(self.db.artifact("a1")["state"], "downloaded")
        self.assertEqual(self.db.artifact("a1")["audio_deleted"], 1)
        self.assertIsNotNone(self.db.get(self.job_id).archived_at)

    def test_new_artifact_of_same_notebook_still_syncs(self):
        """ARC-AC5: новий переказ того самого ноутбука синкається, архівний лишається."""
        self.action("archive")
        self.adapter._artifacts[self.nb.id].append(artifact("a2", "Нове відео", day=3))

        report = SyncService(
            self.cfg, db=self.db, adapter=self.adapter, log=lambda _m: None
        ).run()

        self.assertEqual(report.archived, 1)
        self.assertEqual(report.downloaded, 1)
        self.assertTrue(Path(self.db.artifact("a2")["path"]).exists())
        self.assertIsNotNone(self.db.artifact("a2")["job_id"])
        self.assertIsNotNone(self.db.get(self.job_id).archived_at)
        self.assertFalse(self.audio.exists())

    def test_unarchive_returns_job_and_next_sync_downloads(self):
        """ARC-AC6: розархівація повертає запис, а sync качає аудіо знову."""
        self.action("archive")
        downloads = len(self.adapter.downloads)

        data = self.action("unarchive")
        self.assertFalse(data["job"]["archived"])
        self.assertIsNone(self.db.get(self.job_id).archived_at)
        self.assertEqual(self.db.artifact("a1")["audio_deleted"], 0)
        self.assertIsNone(self.db.get(self.job_id).video)

        status, state = self.request("/api/state")
        self.assertEqual(status, 200, state)
        self.assertEqual(state["counts"]["total"], 1)
        self.assertEqual(state["jobs"][0]["id"], self.job_id)

        status, archive = self.request("/api/archive")
        self.assertEqual(status, 200, archive)
        self.assertEqual(archive["total"], 0)

        data = self.sync()
        self.assertEqual(data["report"]["downloaded"], 1)
        self.assertEqual(data["report"]["archived"], 0)
        self.assertTrue(self.audio.exists())
        self.assertEqual(len(self.adapter.downloads), downloads + 1)
        self.assertIsNone(self.db.get(self.job_id).archived_at)

    def test_archive_and_unarchive_are_idempotent(self):
        """ARC-AC7: повторні archive/unarchive успішні й не переписують дату архіву."""
        self.action("archive")
        archived_at = self.db.get(self.job_id).archived_at
        self.assertIsNotNone(archived_at)

        data = self.action("archive")
        self.assertEqual(data["job"]["archived_at"], archived_at)
        self.assertEqual(self.db.get(self.job_id).archived_at, archived_at)

        status, data = self.request(
            f"/api/jobs/{self.job_id}/transcribe", method="POST", data={}
        )
        self.assertEqual(status, 400, data)
        self.assertIn("архів", data["message"])

        self.action("unarchive")
        data = self.action("unarchive")
        self.assertFalse(data["job"]["archived"])
        self.assertIsNone(self.db.get(self.job_id).archived_at)
        self.assertEqual(self.db.artifact("a1")["audio_deleted"], 0)

    def test_archive_notebook_hides_it_and_archives_all_jobs(self):
        """ARC-AC12: архів ноутбука прибирає всі записи й ноутбук з активних виглядів."""
        audio2, job2, video2 = self.add_artifact()

        data = self.notebook_action(self.nb.id, "archive")
        self.assertGreaterEqual(data["archived"], 2)
        nb = self.db.notebook(self.nb.id)
        self.assertIsNotNone(nb["archived_at"])
        for job_id in (self.job_id, job2):
            job = self.db.get(job_id)
            self.assertIsNotNone(job.archived_at)
            self.assertIsNone(job.video)

        self.assertFalse(self.audio.exists())
        self.assertFalse(audio2.exists())
        self.assertFalse(self.video.exists())
        self.assertFalse(video2.exists())

        status, state = self.request("/api/state")
        self.assertEqual(status, 200, state)
        self.assertEqual(state["counts"]["total"], 0)

        status, groups = self.request("/api/groups")
        self.assertEqual(status, 200, groups)
        self.assertFalse(any(g["id"] == self.nb.id for g in groups["groups"]))

        status, notebooks = self.request("/api/notebooks")
        self.assertEqual(status, 200, notebooks)
        self.assertFalse(any(n["id"] == self.nb.id for n in notebooks["notebooks"]))

        status, data = self.request(f"/api/groups/{self.nb.id}/jobs")
        self.assertEqual(status, 404, data)
        status, data = self.request(f"/api/notebooks/{self.nb.id}")
        self.assertEqual(status, 404, data)

        status, archive = self.request("/api/archive")
        self.assertEqual(status, 200, archive)
        self.assertEqual(archive["total"], 2)
        self.assertEqual(len(archive["groups"]), 1)
        group = archive["groups"][0]
        self.assertEqual(group["notebook"]["id"], self.nb.id)
        self.assertTrue(group["notebook"]["archived"])
        self.assertEqual(group["total"], 2)

        archived_at = self.db.notebook(self.nb.id)["archived_at"]
        second = self.notebook_action(self.nb.id, "archive")
        self.assertEqual(second["archived"], 0)
        self.assertEqual(self.db.notebook(self.nb.id)["archived_at"], archived_at)

    def test_sync_skips_archived_notebook_completely(self):
        """ARC-AC13: sync не викликає audio() для архівного ноутбука."""
        self.notebook_action(self.nb.id, "archive")
        calls = []
        orig = self.adapter.audio

        async def counted(notebook_id):
            calls.append(notebook_id)
            return await orig(notebook_id)

        self.adapter.audio = counted
        for kwargs in ({}, {"force": True}, {"notebook": self.nb.id}, {"dry_run": True}):
            report = SyncService(
                self.cfg, db=self.db, adapter=self.adapter, log=lambda _m: None
            ).run(**kwargs)
            self.assertEqual(report.archived_notebooks, 1, kwargs)
            self.assertEqual(report.notebooks, 0, kwargs)
            self.assertEqual(report.downloaded, 0, kwargs)

        self.assertEqual(calls, [])
        self.assertIsNotNone(self.db.notebook(self.nb.id)["archived_at"])
        self.assertEqual(self.db.artifact("a1")["state"], "downloaded")
        self.assertFalse(self.audio.exists())

        # навіть якщо ноутбук зник із NotebookLM, архівне не стає missing
        self.adapter._notebooks = []
        report = SyncService(
            self.cfg, db=self.db, adapter=self.adapter, log=lambda _m: None
        ).run()
        self.assertEqual(report.missing, 0)
        self.assertEqual(self.db.artifact("a1")["state"], "downloaded")

    def test_archive_page_groups_single_item_under_notebook(self):
        """ARC-AC14: папка ноутбука в архіві навіть за одного запису."""
        self.action("archive")
        status, data = self.request("/api/archive")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["total"], 1)
        self.assertEqual(len(data["groups"]), 1)
        group = data["groups"][0]
        self.assertEqual(group["notebook"]["id"], self.nb.id)
        self.assertEqual(group["notebook"]["title"], "Docker за 20 хвилин")
        self.assertFalse(group["notebook"]["archived"])
        self.assertEqual(group["total"], 1)
        self.assertEqual(group["items"][0]["id"], self.job_id)

    def test_unarchive_notebook_restores_jobs_and_audio(self):
        """ARC-AC15: розархівація ноутбука повертає задачі, а sync качає аудіо."""
        audio2, job2, _ = self.add_artifact()
        self.notebook_action(self.nb.id, "archive")

        status, data = self.request(
            f"/api/jobs/{self.job_id}/unarchive", method="POST", data={}
        )
        self.assertEqual(status, 400, data)
        self.assertIn("ноутбук", data["message"].lower())

        data = self.notebook_action(self.nb.id, "unarchive")
        self.assertIsNone(self.db.notebook(self.nb.id)["archived_at"])
        for job_id in (self.job_id, job2):
            self.assertIsNone(self.db.get(job_id).archived_at)
        self.assertEqual(self.db.artifact("a1")["audio_deleted"], 0)
        self.assertEqual(self.db.artifact("a2")["audio_deleted"], 0)

        status, groups = self.request("/api/groups")
        self.assertEqual(status, 200, groups)
        self.assertTrue(any(g["id"] == self.nb.id for g in groups["groups"]))
        status, notebooks = self.request("/api/notebooks")
        self.assertEqual(status, 200, notebooks)
        self.assertTrue(any(n["id"] == self.nb.id for n in notebooks["notebooks"]))

        data = self.sync()
        self.assertEqual(data["report"]["downloaded"], 2)
        self.assertTrue(self.audio.exists())
        self.assertTrue(audio2.exists())

        self.notebook_action(self.nb.id, "unarchive")

    def test_archive_notebook_validates_all_paths_first(self):
        """ARC-AC16: помилка шляху не лишає ноутбук наполовину заархівованим."""
        audio2, job2, _ = self.add_artifact()
        external = self.tmp / "external2.m4a"
        shutil.move(str(audio2), external)
        self.db.update(job2, audio=external)

        status, data = self.request(
            f"/api/notebooks/{self.nb.id}/archive", method="POST", data={}
        )
        self.assertEqual(status, 400, data)
        self.assertTrue(self.audio.exists())
        self.assertTrue(self.video.exists())
        self.assertTrue(external.exists())
        self.assertIsNone(self.db.get(self.job_id).archived_at)
        self.assertIsNone(self.db.get(job2).archived_at)
        self.assertIsNone(self.db.notebook(self.nb.id)["archived_at"])

    def test_migration_adds_notebook_archived_at(self):
        """ARC-AC17: стара БД без notebooks.archived_at отримує колонку."""
        path = self.tmp / "old-notebooks.db"
        conn = sqlite3.connect(path)
        conn.executescript(OLD_NOTEBOOKS_SCHEMA)
        conn.commit()
        conn.close()

        db = Database(path)
        try:
            nb = db.notebook("nb-old")
            columns = {r["name"] for r in db.conn.execute("PRAGMA table_info(notebooks)")}
        finally:
            db.close()

        self.assertIn("archived_at", columns)
        self.assertIsNotNone(nb)
        self.assertIsNone(nb["archived_at"])

    def test_archive_never_deletes_outside_managed_dirs(self):
        """ARC-AC8: файли поза inbox/ і output/ не видаляються, БД не змінюється."""
        external_audio = self.tmp / "external.mp3"
        external_audio.write_bytes(b"audio")
        external_job = self.db.add_job(external_audio, "external")
        status, data = self.request(
            f"/api/jobs/{external_job.id}/archive", method="POST", data={}
        )
        self.assertEqual(status, 400, data)
        self.assertTrue(external_audio.exists())
        self.assertIsNone(self.db.get(external_job.id).archived_at)

        external_video = self.tmp / "external.mp4"
        external_video.write_bytes(b"video")
        self.db.update(self.job_id, video=external_video)
        status, data = self.request(
            f"/api/jobs/{self.job_id}/archive", method="POST", data={}
        )
        self.assertEqual(status, 400, data)
        self.assertTrue(external_video.exists())
        self.assertTrue(self.audio.exists())
        self.assertTrue(self.video.exists(), "часткового видалення бути не має")
        self.assertIsNone(self.db.get(self.job_id).archived_at)
        self.assertEqual(self.db.artifact("a1")["audio_deleted"], 0)

    def test_archive_page_markup(self):
        """ARC-AC9: сторінка архіву має id/посилання й кнопку, головна — посилання."""
        self.action("archive")
        status, html = self.page("/archive")
        self.assertEqual(status, 200)
        for marker in (
            "Розархівувати", "Розархівувати ноутбук", "/api/archive",
            "audio_id", "video_url", "unarchive", "groups", "unarchiveNotebook",
        ):
            self.assertIn(marker, html)

        status, index = self.page("/")
        self.assertEqual(status, 200)
        self.assertIn('href="/archive"', index)
        for marker in ("grp-archive", "archiveNotebook"):
            self.assertIn(marker, index)

        status, notebooks = self.page("/notebooks")
        self.assertEqual(status, 200)
        self.assertIn('href="/archive"', notebooks)

    def test_daemon_and_pipeline_ignore_archived(self):
        """ARC-AC10: демон і run/watch не беруть архівну незавершену задачу."""
        self.action("archive")
        self.db.update(self.job_id, status="new", video=None, video_id=None)

        daemon = Daemon(self.cfg, log=lambda _m: None)
        try:
            stats = daemon._cycle_body(dry_run=True, max_videos=None, sync=False)
            self.assertEqual(stats.planned, 0)
            self.assertIn("немає задач", stats.reason)
        finally:
            daemon._close()

        pipe = Pipeline(self.cfg, log=lambda _m: None)
        try:
            _process(pipe, transcribe=True, describe=True, render=True, upload=False)
        finally:
            pipe.db.close()
        job = self.db.get(self.job_id)
        self.assertEqual(job.status, "new")
        self.assertIsNone(job.error)

    def test_migration_adds_archived_at(self):
        """ARC-AC11: стара БД без jobs.archived_at отримує колонку, задачі активні."""
        path = self.tmp / "old.db"
        conn = sqlite3.connect(path)
        conn.executescript(OLD_JOBS_SCHEMA)
        conn.execute(
            "INSERT INTO jobs (audio, slug, status, created_at, updated_at) "
            "VALUES ('/tmp/a.mp3', 'a', 'uploaded', 'now', 'now')"
        )
        conn.commit()
        conn.close()

        db = Database(path)
        try:
            job = db.get(1)
            columns = {r["name"] for r in db.conn.execute("PRAGMA table_info(jobs)")}
        finally:
            db.close()

        self.assertIn("archived_at", columns)
        self.assertIsNotNone(job)
        self.assertIsNone(job.archived_at)

    def test_cli_sync_reports_archived(self):
        """ARC-AC3: `audiotube sync` друкує рядок і підсумок для архівного артефакту."""
        self.action("archive")
        out = io.StringIO()
        with mock.patch("audiotube.cli.build_adapter", return_value=self.adapter):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = main(["--root", str(self.tmp), "sync"])
        self.assertEqual(code, 0, out.getvalue())
        text = out.getvalue()
        self.assertIn("в архіві: 1", text)
        self.assertIn("запис в архіві", text)


if __name__ == "__main__":
    unittest.main()
