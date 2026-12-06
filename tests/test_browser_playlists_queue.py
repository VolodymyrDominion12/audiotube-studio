"""Spec 023: плейлисти та відкладена браузерна черга завантаження (без Chrome і мережі)."""

import json
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from audiotube.browser_publish import (
    BrowserAuthError,
    BrowserPublisher,
    PlaywrightStudio,
    PublishOutcome,
    build_plan,
)
from audiotube.config import load_config
from audiotube.db import Database
from audiotube.metadata import VideoMeta
from audiotube.pipeline import Pipeline
from audiotube.webui import Busy, WebApp, make_server


class FakePlaylistDriver:
    """Фейковий драйвер для тестів плейлистів і браузерної черги."""

    def __init__(self, playlists=None, video_id="dQw4w9WgXcQ", fail_with=None):
        self.playlists = list(playlists or [])
        self.video_id = video_id
        self.fail_with = fail_with
        self.calls = []
        self.closed = False

    def sign_in(self, *, interactive: bool = True) -> str:
        self.calls.append({"op": "sign_in", "interactive": interactive})
        return "Тестовий канал"

    def list_playlists(self) -> list[dict]:
        self.calls.append({"op": "list_playlists"})
        return list(self.playlists)

    def ensure_playlist(self, title: str, privacy: str = "private") -> dict:
        self.calls.append({"op": "ensure_playlist", "title": title, "privacy": privacy})
        for p in self.playlists:
            if p["title"].strip().lower() == title.strip().lower():
                return p
        created = {
            "id": f"PL_{len(self.playlists) + 1}",
            "title": title.strip(),
            "privacy": privacy,
            "video_count": 0,
        }
        self.playlists.append(created)
        return created

    def publish(
        self,
        video,
        meta,
        *,
        thumbnail,
        captions,
        review,
        dry_run,
        playlist=None,
        playlist_privacy="private",
    ):
        self.calls.append({
            "op": "publish",
            "video": Path(video),
            "meta": meta,
            "thumbnail": thumbnail,
            "captions": captions,
            "review": review,
            "dry_run": dry_run,
            "playlist": playlist,
            "playlist_privacy": playlist_privacy,
        })
        if self.fail_with is not None:
            raise self.fail_with
        pl_id = None
        if playlist:
            pl = self.ensure_playlist(playlist, privacy=playlist_privacy)
            pl_id = pl["id"]
        return PublishOutcome(
            video_id=None if dry_run else self.video_id,
            published=not dry_run,
            thumbnail=bool(thumbnail),
            captions=bool(captions),
            playlist=bool(playlist),
            playlist_id=pl_id,
        )

    def finish(self, video_id, meta, *, thumbnail, captions, playlist=None, playlist_privacy="private"):
        self.calls.append({
            "op": "finish",
            "video_id": video_id,
            "meta": meta,
            "playlist": playlist,
            "playlist_privacy": playlist_privacy,
        })
        pl_id = None
        if playlist:
            pl = self.ensure_playlist(playlist, privacy=playlist_privacy)
            pl_id = pl["id"]
        return PublishOutcome(
            video_id=video_id,
            published=True,
            thumbnail=bool(thumbnail),
            captions=bool(captions),
            playlist=bool(playlist),
            playlist_id=pl_id,
        )

    def close(self) -> None:
        self.closed = True
        self.calls.append({"op": "close"})


class BrowserPlaylistsQueueBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "config.yaml").write_text(
            "plan:\n"
            "  known_playlists:\n"
            "    - 'Архітектура'\n"
            "    - 'Docker'\n"
            "youtube:\n"
            "  default_privacy: private\n"
            "  browser:\n"
            "    profile_dir: data/browser/youtube\n",
            encoding="utf-8",
        )
        self.cfg = load_config(root=self.tmp)
        self.cfg.ensure_dirs()
        self.jobs = []
        db = Database(self.cfg.db_path)
        for idx in (1, 2, 3):
            audio = self.cfg.inbox / f"Тема {idx}.mp3"
            audio.write_bytes(b"audio")
            audio.with_suffix(".yaml").write_text(f'title: "Тема {idx}"\n', encoding="utf-8")
            video = self.cfg.output / f"tema-{idx}.mp4"
            video.write_bytes(b"video")
            job = db.add_job(audio, f"tema-{idx}", title=f"Тема {idx}")
            job = db.update(job.id, status="rendered", video=video)
            self.jobs.append(job)
        db.close()

        self.app = WebApp(self.cfg, "127.0.0.1", 0)
        self.server = make_server(self.app)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.app.shutdown()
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
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            try:
                return e.code, e.read()
            finally:
                e.close()


class BrowserPlaylistsAndQueueTests(BrowserPlaylistsQueueBase):
    def test_get_playlists_merges_db_and_config(self):
        """BPL-AC1: GET /api/playlists повертає плейлисти з БД без дублікатів із конфігом."""
        with Database(self.cfg.db_path) as db:
            db.upsert_playlist(
                youtube_id="PL_DOC",
                title="Docker",
                privacy="private",
                video_count=4,
                synced=True,
            )
            db.upsert_playlist(
                youtube_id="PL_PY",
                title="Python",
                privacy="unlisted",
                video_count=2,
                synced=True,
            )

        status, body = self.request("/api/playlists")
        self.assertEqual(status, 200)
        data = json.loads(body)
        titles = [p["title"] for p in data["playlists"]]
        self.assertIn("Python", titles)
        self.assertIn("Docker", titles)
        self.assertIn("Архітектура", titles)
        self.assertEqual(titles.count("Docker"), 1)
        docker = next(p for p in data["playlists"] if p["title"] == "Docker")
        self.assertEqual(docker["youtube_id"], "PL_DOC")
        self.assertEqual(docker["video_count"], 4)

    def test_sync_playlists_stores_in_db_and_busy_409(self):
        """BPL-AC2: POST /api/playlists/sync зберігає плейлисти в БД; повторний браузерний запуск → 409."""
        started = threading.Event()
        release = threading.Event()

        class BlockingPublisher:
            def __init__(self, pipe, log=None, driver=None):
                self.pipe = pipe
                self.log = log or (lambda *_: None)

            def list_playlists(self):
                started.set()
                release.wait(10)
                return [
                    {"id": "PL111", "title": "Rust", "privacy": "private", "video_count": 3},
                    {"id": "PL222", "title": "Go", "privacy": "public", "video_count": 5},
                ]

            def close(self):
                pass

        with mock.patch("audiotube.browser_publish.BrowserPublisher", BlockingPublisher):
            status, body = self.request("/api/playlists/sync", method="POST", data={})
            self.assertEqual(status, 202)
            self.assertTrue(started.wait(5))

            status2, body2 = self.request("/api/playlists/sync", method="POST", data={})
            self.assertEqual(status2, 409)
            self.assertIn("браузер уже працює", json.loads(body2)["message"])

            release.set()
            self.app.browser_thread.join(timeout=10)

        status, body = self.request("/api/playlists")
        data = json.loads(body)
        by_title = {p["title"]: p for p in data["playlists"]}
        self.assertEqual(by_title["Rust"]["youtube_id"], "PL111")
        self.assertEqual(by_title["Rust"]["privacy"], "private")
        self.assertEqual(by_title["Go"]["youtube_id"], "PL222")
        self.assertEqual(by_title["Go"]["video_count"], 5)

    def test_create_playlist_via_browser(self):
        """BPL-AC3: POST /api/playlists створює плейлист через браузер із privacy=private і зберігає в SQLite."""
        driver = FakePlaylistDriver(playlists=[
            {"id": "PL_OLD", "title": "Існуючий", "privacy": "public", "video_count": 1},
        ])

        class StubPublisher(BrowserPublisher):
            def __init__(self, pipe, log=None, driver=None):
                super().__init__(pipe, log=log, driver=driver or FakePlaylistDriver())

        def make_pub(pipe, log=None):
            return StubPublisher(pipe, log=log, driver=driver)

        with mock.patch("audiotube.browser_publish.BrowserPublisher", make_pub):
            status, body = self.request(
                "/api/playlists",
                method="POST",
                data={"title": "Новий курс", "privacy": "private"},
            )
            self.assertEqual(status, 202)
            self.app.browser_thread.join(timeout=10)

        ensure_calls = [c for c in driver.calls if c["op"] == "ensure_playlist"]
        self.assertEqual(len(ensure_calls), 1)
        self.assertEqual(ensure_calls[0]["title"], "Новий курс")
        self.assertEqual(ensure_calls[0]["privacy"], "private")

        with Database(self.cfg.db_path) as db:
            rows = {r["title"]: dict(r) for r in db.list_playlists()}
        self.assertIn("Новий курс", rows)
        self.assertEqual(rows["Новий курс"]["privacy"], "private")
        self.assertTrue(rows["Новий курс"]["youtube_id"].startswith("PL_"))

    def test_browser_publisher_passes_playlist_and_privacy(self):
        """BPL-AC4: BrowserPublisher.publish передає playlist/playlist_privacy та privacy, зберігає playlist_id."""
        pipe = Pipeline(self.cfg, log=lambda *_: None)
        self.addCleanup(pipe.db.close)
        driver = FakePlaylistDriver(video_id="VID12345678")
        pub = BrowserPublisher(pipe, driver=driver, log=lambda *_: None)

        job = pipe.db.get(self.jobs[0].id)
        updated = pub.publish(
            job,
            playlist="Мій приватний курс",
            playlist_privacy="private",
            privacy="private",
        )

        self.assertEqual(updated.status, "done")
        self.assertEqual(updated.video_id, "VID12345678")
        self.assertTrue(updated.playlist_id)
        call = [c for c in driver.calls if c["op"] == "publish"][0]
        self.assertEqual(call["playlist"], "Мій приватний курс")
        self.assertEqual(call["playlist_privacy"], "private")
        self.assertEqual(call["meta"].privacy, "private")

    def test_enqueue_videos_and_validation(self):
        """BPL-AC5: POST /api/browser-queue створює записи, фільтрує дублікати і невалідні задачі."""
        with Database(self.cfg.db_path) as db:
            db.update(self.jobs[2].id, status="done", video_id="done1234567")

        status, body = self.request(
            "/api/browser-queue",
            method="POST",
            data={
                "job_ids": [self.jobs[0].id, self.jobs[1].id, self.jobs[0].id],
                "playlist_title": "Черга AI",
                "playlist_privacy": "private",
                "video_privacy": "private",
                "interval_minutes": 30,
                "start": False,
            },
        )
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(len(data["added"]), 2)
        self.assertEqual(data["queue"]["interval_minutes"], 30)
        self.assertFalse(data["queue"]["enabled"])
        self.assertEqual(len(data["queue"]["items"]), 2)
        self.assertEqual(data["queue"]["items"][0]["video_privacy"], "private")
        self.assertEqual(data["queue"]["items"][0]["playlist_privacy"], "private")

        # повторне додавання тих самих активних задач не створює дублікатів
        status2, body2 = self.request(
            "/api/browser-queue",
            method="POST",
            data={
                "job_ids": [self.jobs[0].id],
                "playlist_title": "Черга AI",
                "start": False,
            },
        )
        self.assertEqual(status2, 200)
        self.assertEqual(len(json.loads(body2)["added"]), 0)

        # задача в статусі done відхиляється, якщо лише вона передана
        status3, body3 = self.request(
            "/api/browser-queue",
            method="POST",
            data={
                "job_ids": [self.jobs[2].id],
                "playlist_title": "Черга AI",
                "start": False,
            },
        )
        self.assertEqual(status3, 400)

    def test_scheduler_uploads_with_interval_and_run_next(self):
        """BPL-AC6: планувальник завантажує 1-ше відео, виставляє next_run_at (~30 хв), а run-next запускає 2-ге."""
        first_done = threading.Event()
        second_done = threading.Event()
        uploaded_jobs = []

        class QueueFakePublisher:
            def __init__(self, pipe, log=None, driver=None):
                self.pipe = pipe
                self.log = log or (lambda *_: None)

            def publish(self, job, review=False, dry_run=False, playlist=None, playlist_privacy="private", privacy=None):
                uploaded_jobs.append((job.id, playlist, playlist_privacy, privacy))
                vid = f"VID0000000{job.id}"
                res = self.pipe.db.update(
                    job.id,
                    video_id=vid,
                    playlist_id=f"PL_{playlist}",
                    status="done",
                    error=None,
                )
                if len(uploaded_jobs) == 1:
                    first_done.set()
                elif len(uploaded_jobs) == 2:
                    second_done.set()
                return res

            def close(self):
                pass

        with mock.patch("audiotube.browser_publish.BrowserPublisher", QueueFakePublisher):
            status, _ = self.request(
                "/api/browser-queue",
                method="POST",
                data={
                    "job_ids": [self.jobs[0].id, self.jobs[1].id],
                    "playlist_title": "Серія тестів",
                    "playlist_privacy": "private",
                    "video_privacy": "private",
                    "interval_minutes": 30,
                    "start": True,
                },
            )
            self.assertEqual(status, 200)
            self.assertTrue(first_done.wait(5), "перше відео мало завантажитись одразу")

            # чекаємо поки воркер оновить БД після 1-го завантаження
            deadline = time.monotonic() + 5
            queue_state = None
            while time.monotonic() < deadline:
                _, body = self.request("/api/browser-queue")
                queue_state = json.loads(body)
                if queue_state["items"][0]["status"] == "done" and queue_state["next_run_at"]:
                    break
                time.sleep(0.05)

            self.assertEqual(queue_state["items"][0]["status"], "done")
            self.assertEqual(queue_state["items"][1]["status"], "pending")
            self.assertTrue(queue_state["enabled"])
            self.assertIsNotNone(queue_state["next_run_at"])
            next_dt = datetime.fromisoformat(queue_state["next_run_at"])
            self.assertGreater(next_dt, datetime.now(timezone.utc) + timedelta(minutes=25))
            self.assertEqual(len(uploaded_jobs), 1)

            # задача №1 одразу має статус done, посилання на YouTube і playlist=True, поки №2 ще pending
            _, jobs_body = self.request("/api/jobs")
            jobs_by_id = {j["id"]: j for j in json.loads(jobs_body)["jobs"]}
            self.assertEqual(jobs_by_id[self.jobs[0].id]["status"], "done")
            self.assertTrue(jobs_by_id[self.jobs[0].id]["url"].startswith("https://youtu.be/"))
            self.assertTrue(jobs_by_id[self.jobs[0].id]["playlist"])
            self.assertEqual(jobs_by_id[self.jobs[1].id]["status"], "rendered")

            # run-next примусово запускає 2-ге відео без очікування 30 хв
            status, _ = self.request("/api/browser-queue/run-next", method="POST", data={})
            self.assertEqual(status, 200)
            self.assertTrue(second_done.wait(5), "друге відео мало завантажитись після run-next")

        self.assertEqual(
            uploaded_jobs,
            [
                (self.jobs[0].id, "Серія тестів", "private", "private"),
                (self.jobs[1].id, "Серія тестів", "private", "private"),
            ],
        )

    def test_recover_interrupted_running_queue_item(self):
        """BPL-AC7: запис running після перезапуску відновлюється у pending (або done, якщо задача вже done)."""
        with Database(self.cfg.db_path) as db:
            items = db.enqueue_browser_items(
                [self.jobs[0].id, self.jobs[1].id],
                playlist_title="Відновлення",
                playlist_privacy="private",
                video_privacy="private",
            )
            db.update_browser_queue_item(items[0]["id"], status="running")
            db.update_browser_queue_item(items[1]["id"], status="running")
            db.update(self.jobs[1].id, status="done", video_id="already1234", playlist_id="PL_X")

        recovered_app = WebApp(self.cfg, "127.0.0.1", 0)
        self.addCleanup(recovered_app.shutdown)
        q = recovered_app.browser_queue_state()
        by_job = {item["job_id"]: item for item in q["items"]}
        self.assertEqual(by_job[self.jobs[0].id]["status"], "pending")
        self.assertEqual(by_job[self.jobs[1].id]["status"], "done")
        self.assertEqual(by_job[self.jobs[1].id]["video_id"], "already1234")

    def test_webui_contains_playlist_queue_controls(self):
        """BPL-AC8: головна сторінка містить елементи вибору/створення плейлиста, приватності, вибору відео та черги 30 хв."""
        status, body = self.request("/")
        html = body.decode("utf-8")
        self.assertEqual(status, 200)
        self.assertIn('id="pl-select"', html)
        self.assertIn('id="pl-name"', html)
        self.assertIn('id="pl-privacy"', html)
        self.assertIn('id="pl-video-privacy"', html)
        self.assertIn('id="pl-interval"', html)
        self.assertIn('id="pl-sync-btn"', html)
        self.assertIn('id="pl-create-btn"', html)
        self.assertIn('id="pl-enqueue-btn"', html)
        self.assertIn('id="browser-queue-list"', html)
        self.assertIn("/api/playlists", html)
        self.assertIn("/api/browser-queue", html)
        self.assertIn("job-pick", html)
        self.assertIn("queueProgressSig", html)
        self.assertIn("lastQueueProgressSig", html)
        self.assertIn("lastOverviewSig", html)

    def test_auth_error_pauses_scheduler(self):
        """BPL-R9: при BrowserAuthError планувальник ставить себе на паузу, щоб не спамити помилками."""
        done = threading.Event()

        class AuthFailPublisher:
            def __init__(self, pipe, log=None, driver=None):
                self.pipe = pipe

            def publish(self, *args, **kwargs):
                done.set()
                raise BrowserAuthError("немає входу в YouTube")

            def close(self):
                pass

        with mock.patch("audiotube.browser_publish.BrowserPublisher", AuthFailPublisher):
            status, _ = self.request(
                "/api/browser-queue",
                method="POST",
                data={
                    "job_ids": [self.jobs[0].id],
                    "playlist_title": "Тест",
                    "start": True,
                },
            )
            self.assertEqual(status, 200)
            self.assertTrue(done.wait(5))

            deadline = time.monotonic() + 5
            state = None
            while time.monotonic() < deadline:
                _, body = self.request("/api/browser-queue")
                state = json.loads(body)
                if not state["enabled"] and state["items"][0]["status"] == "error":
                    break
                time.sleep(0.05)

            self.assertFalse(state["enabled"])
            self.assertEqual(state["items"][0]["status"], "error")
            self.assertIn("немає входу", state["items"][0]["error"])

    def test_build_plan_playlist_defaults_to_private(self):
        """BPL-R5: build_plan підтримує playlist і playlist_privacy (типово private)."""
        meta = VideoMeta(title="Відео", playlist="З YAML")
        plan_default = build_plan(meta, self.cfg)
        self.assertIsNone(plan_default.playlist)
        self.assertEqual(plan_default.playlist_privacy, "private")

        plan_custom = build_plan(
            meta,
            self.cfg,
            playlist="Новий плейлист",
            playlist_privacy="unlisted",
            privacy="private",
        )
        self.assertEqual(plan_custom.playlist, "Новий плейлист")
        self.assertEqual(plan_custom.playlist_privacy, "unlisted")
        self.assertEqual(plan_custom.privacy, "private")

    def test_queue_pause_start_delete_clear(self):
        """BPL-R10: API pause, start, DELETE /api/browser-queue/<id> та clear керують чергою."""
        st, body = self.request(
            "/api/browser-queue",
            method="POST",
            data={
                "job_ids": [self.jobs[0].id, self.jobs[1].id],
                "playlist_title": "Керування чергою",
                "interval_minutes": 45,
                "start": False,
            },
        )
        self.assertEqual(st, 200)
        q = json.loads(body)["queue"]
        self.assertFalse(q["enabled"])
        self.assertEqual(q["interval_minutes"], 45)
        item0_id = q["items"][0]["id"]
        item1_id = q["items"][1]["id"]

        with Database(self.cfg.db_path) as db:
            db.update_browser_queue_item(item0_id, status="done", video_id="v1234567890")

        st, body = self.request(f"/api/browser-queue/{item1_id}", method="DELETE")
        self.assertEqual(st, 200)
        self.assertEqual([i["id"] for i in json.loads(body)["items"]], [item0_id])

        st, _ = self.request(f"/api/browser-queue/{item1_id}", method="DELETE")
        self.assertEqual(st, 404)

        st, body = self.request("/api/browser-queue/clear", method="POST", data={})
        self.assertEqual(st, 200)
        data = json.loads(body)
        self.assertEqual(data["removed"], 1)
        self.assertEqual(data["items"], [])

        st, body = self.request("/api/browser-queue/start", method="POST", data={"interval_minutes": 30})
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body)["enabled"])
        self.assertEqual(json.loads(body)["interval_minutes"], 30)

        st, body = self.request("/api/browser-queue/pause", method="POST", data={})
        self.assertEqual(st, 200)
        self.assertFalse(json.loads(body)["enabled"])


class _FakeLocator:
    def __init__(self, items):
        self._items = items

    def count(self):
        return len(self._items)

    def nth(self, idx):
        return self._items[idx]

    @property
    def first(self):
        return self._items[0] if self._items else _FakeElement()


class _FakeElement:
    def __init__(self, text="", attrs=None, children=None, checked=False):
        self._text = text
        self._attrs = dict(attrs or {})
        self._children = dict(children or {})
        self._checked = checked
        self.clicks = 0

    def inner_text(self):
        return self._text

    def get_attribute(self, name):
        return self._attrs.get(name)

    def is_checked(self):
        return self._checked

    def scroll_into_view_if_needed(self, timeout=None):
        pass

    def click(self, timeout=None):
        self.clicks += 1

    def count(self):
        return 1

    def locator(self, selector):
        return _FakeLocator(self._children.get(selector, []))


class PlaywrightStudioPlaylistParsingTests(unittest.TestCase):
    def test_parse_privacy_text_ukrainian_and_english(self):
        """BPL-R4: «Не для всіх» не плутається з «Для всіх», підтримуються укр/англ підписи."""
        self.assertEqual(PlaywrightStudio._parse_privacy_text("Для всіх"), "public")
        self.assertEqual(PlaywrightStudio._parse_privacy_text("Не для всіх"), "unlisted")
        self.assertEqual(PlaywrightStudio._parse_privacy_text("За посиланням"), "unlisted")
        self.assertEqual(PlaywrightStudio._parse_privacy_text("Приватний"), "private")
        self.assertEqual(PlaywrightStudio._parse_privacy_text("Приватне"), "private")
        self.assertEqual(PlaywrightStudio._parse_privacy_text("Public"), "public")
        self.assertEqual(PlaywrightStudio._parse_privacy_text("Unlisted"), "unlisted")
        self.assertEqual(PlaywrightStudio._parse_privacy_text("Private"), "private")

    def test_collect_playlist_rows_skips_numeric_thumbnail_link(self):
        """BPL-R4: рядок із цифрою кількості відео на обкладинці бере реальну назву плейлиста."""
        thumb_link = _FakeElement("5", attrs={"href": "/playlist/PLUdEDPY1BRyk/edit"})
        title_link = _FakeElement("Дата майнінг — розбір", attrs={"href": "/playlist/PLUdEDPY1BRyk/edit"})
        row = _FakeElement(
            text="5\nДата майнінг — розбір\nОпис\nСписок відтворення\nДля всіх\n1 груд. 2026 р.\n5\n120",
            children={
                'a[href*="/playlist/"], a[href*="list="]': [thumb_link, title_link],
                'a[href*="/playlist/"]': [thumb_link, title_link],
            },
        )
        fake_page = mock.MagicMock()
        fake_page.locator.side_effect = lambda sel: _FakeLocator([row]) if sel == "ytcp-playlist-row" else _FakeLocator([])

        studio = object.__new__(PlaywrightStudio)
        studio.session = mock.MagicMock(page=fake_page)

        items = []
        seen = set()
        studio._collect_playlist_rows(items, seen)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], "PLUdEDPY1BRyk")
        self.assertEqual(items[0]["title"], "Дата майнінг — розбір")
        self.assertEqual(items[0]["privacy"], "public")
        self.assertEqual(items[0]["video_count"], 5)

    def test_check_playlist_item_uses_checkbox_group_labels_and_checked_attr(self):
        """_check_playlist_item бере текст із label.ytcp-checkbox-label і не знімає вже поставлену галочку."""
        checked_lit = _FakeElement("", attrs={"checked": ""})
        unchecked_lit = _FakeElement("", attrs={})
        already_checked_lbl = _FakeElement(
            "Мікросервіси — розбір",
            children={"ytcp-checkbox-lit": [checked_lit]},
        )
        unchecked_lbl = _FakeElement(
            "Новий плейлист",
            children={"ytcp-checkbox-lit": [unchecked_lit]},
        )
        picker = _FakeElement(
            children={
                "ytcp-checkbox-group label.ytcp-checkbox-label, ytcp-checkbox-group label": [
                    already_checked_lbl,
                    unchecked_lbl,
                ],
            },
        )
        studio = object.__new__(PlaywrightStudio)

        self.assertTrue(studio._check_playlist_item(picker, "Мікросервіси — розбір"))
        self.assertEqual(already_checked_lbl.clicks, 0)

        self.assertTrue(studio._check_playlist_item(picker, "Новий плейлист"))
        self.assertEqual(unchecked_lbl.clicks, 1)

        self.assertFalse(studio._check_playlist_item(picker, "Неіснуючий"))


if __name__ == "__main__":
    unittest.main()
