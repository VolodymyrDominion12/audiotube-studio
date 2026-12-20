"""Локальне перейменування відео (spec 025): без мережі, FFmpeg і LLM."""

import json
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from audiotube.config import load_config
from audiotube.db import Database
from audiotube.metadata import load_meta
from audiotube.webui import WebApp, make_server


class TitleEditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "config.yaml").write_text(
            "youtube:\n  default_privacy: private\n", encoding="utf-8"
        )
        self.cfg = load_config(root=self.tmp)
        self.cfg.ensure_dirs()

        self.audio = self.cfg.inbox / "Тема.mp3"
        self.audio.write_bytes(b"audio")
        self.sidecar = self.audio.with_suffix(".yaml")
        self.sidecar_text = (
            "# Метадані для: Тема.mp3\n"
            "# ручний коментар\n"
            'title: "Стара назва"\n'
            "description: |-\n"
            "  Опис відео.\n"
            "tags:\n"
            "  - docker\n"
            "chapters:\n"
            '  - "00:00 Вступ"\n'
            "privacy: public\n"
            "publish_at: 2026-12-25T18:00:00+03:00\n"
            'notebook: "Docker"\n'
            'artifact_id: "a1"\n'
        )
        self.sidecar.write_text(self.sidecar_text, encoding="utf-8")

        self.video = self.cfg.output / "tema.mp4"
        self.video.write_bytes(b"video")
        db = Database(self.cfg.db_path)
        job = db.add_job(self.audio, "tema", title="Стара назва")
        db.update(
            job.id,
            status="uploaded",
            video=self.video,
            video_id="VID1",
            error="стара помилка",
        )
        db.record_upload(job.id, "VID1")
        db.close()
        self.job_id = job.id

        self.app = WebApp(self.cfg, "127.0.0.1", 0)
        self.server = make_server(self.app)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def request(self, path, method="GET", data=None):
        body = json.dumps(data).encode("utf-8") if data is not None else None
        req = urllib.request.Request(
            self.base + path,
            data=body,
            method=method,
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

    def page(self, path="/"):
        with urllib.request.urlopen(self.base + path, timeout=15) as resp:
            return resp.status, resp.read().decode("utf-8")

    def db_job(self):
        db = Database(self.cfg.db_path)
        try:
            return db.get(self.job_id)
        finally:
            db.close()

    def test_rename_updates_db_and_only_title_in_sidecar(self):
        """TITLE-AC1: змінюються jobs.title і лише title у YAML."""
        before = self.db_job()
        status, body = self.request(
            f"/api/jobs/{self.job_id}/title",
            "PUT",
            {"title": "  Нова назва  "},
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["job"]["title"], "Нова назва")

        expected = self.sidecar_text.replace(
            'title: "Стара назва"', 'title: "Нова назва"'
        )
        self.assertEqual(self.sidecar.read_text(encoding="utf-8"), expected)
        meta = load_meta(self.audio)
        self.assertEqual(meta.title, "Нова назва")
        self.assertEqual(meta.description, "Опис відео.")
        self.assertEqual(meta.tags, ["docker"])
        self.assertEqual(meta.privacy, "public")
        self.assertEqual(meta.model_extra["artifact_id"], "a1")

        after = self.db_job()
        self.assertEqual(after.title, "Нова назва")
        self.assertEqual(after.slug, before.slug)
        self.assertEqual(after.status, before.status)
        self.assertEqual(after.video_id, before.video_id)
        self.assertEqual(after.error, before.error)
        self.assertEqual(after.video, before.video)

    def test_rejects_empty_title(self):
        """TITLE-AC2: порожня назва — 400, БД і YAML без змін."""
        for value in ("", "   ", "\t\n"):
            status, body = self.request(
                f"/api/jobs/{self.job_id}/title", "PUT", {"title": value}
            )
            self.assertEqual(status, 400, body)
        self.assertEqual(self.db_job().title, "Стара назва")
        self.assertEqual(self.sidecar.read_text(encoding="utf-8"), self.sidecar_text)

    def test_rejects_invalid_sidecar(self):
        """TITLE-AC3: невалідний YAML — 400, БД і файл без змін."""
        broken = "title: [\n"
        self.sidecar.write_text(broken, encoding="utf-8")
        status, body = self.request(
            f"/api/jobs/{self.job_id}/title", "PUT", {"title": "Нова назва"}
        )
        self.assertEqual(status, 400, body)
        self.assertEqual(self.db_job().title, "Стара назва")
        self.assertEqual(self.sidecar.read_text(encoding="utf-8"), broken)

    def test_creates_missing_sidecar(self):
        """TITLE-AC4: без sidecar його створено з новою назвою."""
        self.sidecar.unlink()
        status, body = self.request(
            f"/api/jobs/{self.job_id}/title", "PUT", {"title": "Нова назва"}
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(self.sidecar.exists())
        self.assertEqual(load_meta(self.audio).title, "Нова назва")
        self.assertEqual(self.db_job().title, "Нова назва")

    def test_does_not_touch_youtube_or_other_job_fields(self):
        """TITLE-AC5: жодних зовнішніх викликів і змін публікації/квоти."""
        before = self.db_job()
        with mock.patch("audiotube.youtube.build_service") as build, \
                mock.patch("audiotube.youtube.Publisher") as publisher, \
                mock.patch("audiotube.pipeline.render_video") as render_video:
            status, body = self.request(
                f"/api/jobs/{self.job_id}/title", "PUT", {"title": "Нова назва"}
            )
        self.assertEqual(status, 200, body)
        build.assert_not_called()
        publisher.assert_not_called()
        render_video.assert_not_called()

        self.assertEqual(self.app.state()["quota"]["used"], 0)
        after = self.db_job()
        self.assertEqual(after.status, before.status)
        self.assertEqual(after.error, before.error)
        self.assertEqual(after.video_id, before.video_id)
        self.assertEqual(after.url, before.url)
        self.assertEqual(after.video, before.video)
        self.assertTrue(self.video.exists())

        db = Database(self.cfg.db_path)
        try:
            uploads = db.conn.execute("SELECT COUNT(*) FROM uploads").fetchone()[0]
        finally:
            db.close()
        self.assertEqual(uploads, 1)

    def test_all_read_apis_show_new_title(self):
        """TITLE-AC6: state, групи, пошук, деталі й архів бачать нову назву."""
        status, body = self.request(
            f"/api/jobs/{self.job_id}/title", "PUT", {"title": "Нова назва"}
        )
        self.assertEqual(status, 200, body)

        status, state = self.request("/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(state["jobs"][0]["title"], "Нова назва")

        status, group = self.request("/api/groups/__none__/jobs")
        self.assertEqual(status, 200)
        self.assertEqual(group["jobs"][0]["title"], "Нова назва")

        status, found = self.request("/api/jobs?q=%D0%9D%D0%BE%D0%B2%D0%B0")
        self.assertEqual(status, 200)
        self.assertEqual(found["total"], 1)
        self.assertEqual(found["jobs"][0]["title"], "Нова назва")

        status, details = self.request(f"/api/jobs/{self.job_id}/details")
        self.assertEqual(status, 200)
        self.assertEqual(details["job"]["title"], "Нова назва")
        self.assertEqual(details["description"]["title"], "Нова назва")

        db = Database(self.cfg.db_path)
        try:
            db.set_archived(self.job_id, archived=True)
        finally:
            db.close()
        status, archive = self.request("/api/archive")
        self.assertEqual(status, 200)
        self.assertEqual(archive["items"][0]["title"], "Нова назва")

    def test_roundtrip_special_title_and_idempotent(self):
        """TITLE-AC7: лапки, двокрапка й українська назва зберігаються; повтор — ок."""
        title = 'Назва: "Docker" — тест & ще'
        for _ in range(2):
            status, body = self.request(
                f"/api/jobs/{self.job_id}/title", "PUT", {"title": title}
            )
            self.assertEqual(status, 200, body)
            self.assertEqual(body["job"]["title"], title)
            self.assertEqual(load_meta(self.audio).title, title)
            self.assertEqual(self.db_job().title, title)
        # решта sidecar лишилась на місці
        text = self.sidecar.read_text(encoding="utf-8")
        self.assertIn("# ручний коментар", text)
        self.assertIn('artifact_id: "a1"', text)
        self.assertIn("description: |-", text)

    def test_page_has_rename_action(self):
        """TITLE-AC8: на сторінці є дія перейменування й JS-функція."""
        status, html = self.page("/")
        self.assertEqual(status, 200)
        self.assertIn("renameJob", html)
        self.assertIn("Перейменувати відео", html)

    def test_unknown_job_returns_404(self):
        """TITLE-AC9: неіснуюча задача — 404."""
        status, body = self.request(
            "/api/jobs/999999/title", "PUT", {"title": "Нова назва"}
        )
        self.assertEqual(status, 404, body)


if __name__ == "__main__":
    unittest.main()
