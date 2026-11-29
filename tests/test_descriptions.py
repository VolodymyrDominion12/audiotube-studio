"""Spec 018: описи й таймкоди для готових відео — без мережі, LLM, Whisper і браузера."""

import contextlib
import io
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from audiotube.browser_publish import BrowserPublisher
from audiotube.cli import build_parser, main
from audiotube.config import load_config
from audiotube.db import Database, QuotaTracker
from audiotube.metadata import Chapter, VideoMeta, load_meta
from audiotube.pipeline import Pipeline
from audiotube.planner import ContentPlan
from audiotube.transcript import Segment, Transcript
from audiotube.youtube import Publisher

SYNC_SIDECAR = """\
title: Назва з sync
notebook: Тестовий ноутбук
notebook_id: nb-1
artifact_id: art-1
source: notebooklm
privacy: private
generated_at: '2026-05-18'
"""

COMPLETE_SIDECAR = """\
title: Готова назва
description: Готовий опис відео.
tags:
  - ручний
chapters:
  - "00:00 Вступ"
  - "01:00 Далі"
privacy: private
"""

DESCRIPTION_ONLY_SIDECAR = """\
title: Ручна назва
description: Ручний опис, який не можна втратити.
tags:
  - ручний
chapters: []
privacy: unlisted
"""


def fake_plan(transcript, cfg, fallback_title, known_playlists=None, client=None):
    return ContentPlan(
        title="Назва від LLM",
        description="Опис від LLM: про що відео і що глядач зрозуміє.",
        tags=["llm", "тест"],
        chapters=[{"time": "00:00", "title": "Вступ"}, {"time": "00:04", "title": "Далі"}],
        playlist="Тестовий плейлист",
        visual_keywords=["abstract", "test"],
    )


def run_cli(*args) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = main(list(args))
    return code, out.getvalue()


class FakeRequest:
    def __init__(self, payload):
        self.payload = payload

    def execute(self):
        return self.payload


class FakeVideos:
    def __init__(self, snippet):
        self.snippet = dict(snippet)
        self.calls = []

    def list(self, **kwargs):
        self.calls.append(("list", kwargs))
        return FakeRequest({"items": [{"id": kwargs["id"], "snippet": dict(self.snippet)}]})

    def update(self, **kwargs):
        self.calls.append(("update", kwargs))
        self.snippet = dict(kwargs["body"]["snippet"])
        return FakeRequest({"id": kwargs["body"]["id"]})


class FakeService:
    def __init__(self, description="", title="Стара назва на YouTube"):
        self.vid = FakeVideos({
            "title": title,
            "description": description,
            "tags": ["existing"],
            "categoryId": "27",
            "defaultLanguage": "uk",
            "defaultAudioLanguage": "uk",
        })

    def videos(self):
        return self.vid


class FakeDriver:
    def __init__(self):
        self.calls = []
        self.closed = False

    def sign_in(self, *, interactive=True):
        self.calls.append(("sign_in", interactive))
        return "Тестовий канал"

    def update_description(self, video_id, meta):
        self.calls.append(("update_description", video_id, meta))
        return True

    def close(self):
        self.closed = True
        self.calls.append(("close",))


class DescriptionsTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "config.yaml").write_text(
            "llm:\n  provider: openai\n  model: fake\n"
            "youtube:\n  daily_quota: 10000\n  category_id: '27'\n",
            encoding="utf-8",
        )
        self.cfg = load_config(root=self.tmp)
        self.cfg.ensure_dirs()
        self.db = Database(self.cfg.db_path)
        self.addCleanup(self.db.close)

    def add_job(self, name="Тема", *, status="new", sidecar=SYNC_SIDECAR, transcript=True,
                video_id=None):
        audio = self.cfg.inbox / f"{name}.mp3"
        audio.write_bytes(b"fake-audio")
        audio.with_suffix(".yaml").write_text(sidecar, encoding="utf-8")
        job = self.db.add_job(audio, name.lower(), title=load_meta(audio).title)
        fields = {"status": status}
        if transcript:
            path = self.cfg.workspace / job.slug / "transcript.json"
            Transcript(
                language="uk",
                duration=8.0,
                segments=[Segment(0, 4, "Перший сегмент."), Segment(4, 8, "Другий сегмент.")],
                backend="fake",
                model="fake-small",
            ).save(path)
            fields["transcript"] = path
        if video_id:
            fields["video_id"] = video_id
        return self.db.update(job.id, **fields)

    def pipeline(self) -> Pipeline:
        return Pipeline(self.cfg, db=self.db, log=lambda *_: None)


class MetadataMergeTests(DescriptionsTestBase):
    def test_sidecar_preserves_service_keys(self):
        """DESC-AC4: службові ключі YAML не губляться під час доповнення sidecar."""
        job = self.add_job()
        with mock.patch("audiotube.pipeline.generate_plan", side_effect=fake_plan):
            self.pipeline().describe(job)

        data = yaml.safe_load(job.audio.with_suffix(".yaml").read_text(encoding="utf-8"))
        self.assertEqual(data["notebook"], "Тестовий ноутбук")
        self.assertEqual(data["notebook_id"], "nb-1")
        self.assertEqual(data["artifact_id"], "art-1")
        self.assertEqual(data["source"], "notebooklm")
        self.assertEqual(data["generated_at"], "2026-05-18")

    def test_youtube_target_has_chapters_and_footer(self):
        """DESC-AC9: опис для YouTube містить текст, блок «Зміст:» з 00:00 і footer."""
        meta = VideoMeta(
            title="T",
            description="Про що відео.",
            chapters=[Chapter(time="01:00", title="Далі")],
        )
        text = meta.youtube_description("Футер каналу")
        self.assertIn("Про що відео.", text)
        self.assertIn("Зміст:\n00:00 Вступ\n01:00 Далі", text)
        self.assertTrue(text.endswith("Футер каналу"))
        self.assertEqual(meta.chapters_block(), "Зміст:\n00:00 Вступ\n01:00 Далі")


class DescribeTests(DescriptionsTestBase):
    def test_describe_fills_incomplete_sync_sidecar(self):
        """DESC-AC1: YAML від sync без опису/глав доповнюється без --force."""
        job = self.add_job()
        with mock.patch("audiotube.pipeline.generate_plan", side_effect=fake_plan) as plan:
            job = self.pipeline().describe(job)

        meta = load_meta(job.audio)
        self.assertEqual(plan.call_count, 1)
        self.assertEqual(meta.title, "Назва з sync")  # ручну/початкову назву збережено
        self.assertEqual(meta.description, "Опис від LLM: про що відео і що глядач зрозуміє.")
        self.assertEqual([c.title for c in meta.chapters], ["Вступ", "Далі"])
        self.assertEqual(meta.privacy, "private")
        self.assertEqual(job.status, "described")

    def test_describe_keeps_complete_sidecar(self):
        """DESC-AC2: повний sidecar без --force не перегенеровується."""
        job = self.add_job(status="rendered", sidecar=COMPLETE_SIDECAR)
        side = job.audio.with_suffix(".yaml")
        before = side.read_text(encoding="utf-8")

        with mock.patch("audiotube.pipeline.generate_plan", side_effect=fake_plan) as plan:
            job = self.pipeline().describe(job)

        self.assertEqual(plan.call_count, 0)
        self.assertEqual(side.read_text(encoding="utf-8"), before)
        self.assertEqual(job.status, "rendered")

    def test_describe_force_preserves_service_keys(self):
        """DESC-AC4: --force перегенеровує контент, але не губить службові ключі YAML."""
        job = self.add_job(status="rendered")
        with mock.patch("audiotube.pipeline.generate_plan", side_effect=fake_plan):
            self.pipeline().describe(job, force=True)

        data = yaml.safe_load(job.audio.with_suffix(".yaml").read_text(encoding="utf-8"))
        self.assertEqual(data["artifact_id"], "art-1")
        self.assertEqual(data["source"], "notebooklm")
        self.assertEqual(data["title"], "Назва від LLM")  # force перегенеровує назву

    def test_describe_fills_only_missing_fields(self):
        """DESC-AC3: наявний опис і ручні поля не перезаписуються, глави додаються."""
        job = self.add_job(status="rendered", sidecar=DESCRIPTION_ONLY_SIDECAR)
        with mock.patch("audiotube.pipeline.generate_plan", side_effect=fake_plan):
            self.pipeline().describe(job)

        meta = load_meta(job.audio)
        self.assertEqual(meta.title, "Ручна назва")
        self.assertEqual(meta.description, "Ручний опис, який не можна втратити.")
        self.assertEqual(meta.tags, ["ручний"])
        self.assertEqual(meta.privacy, "unlisted")
        self.assertEqual([c.title for c in meta.chapters], ["Вступ", "Далі"])


class BackfillTests(DescriptionsTestBase):
    def test_backfill_fills_rendered_job(self):
        """DESC-AC5: backfill доповнює відрендерену задачу, не змінюючи статус."""
        job = self.add_job(status="rendered")
        with mock.patch("audiotube.pipeline.generate_plan", side_effect=fake_plan):
            code, out = run_cli("--root", str(self.tmp), "backfill")

        self.assertEqual(code, 0, out)
        meta = load_meta(job.audio)
        self.assertTrue(meta.description)
        self.assertEqual([c.title for c in meta.chapters], ["Вступ", "Далі"])
        self.assertEqual(self.db.get(job.id).status, "rendered")

    def test_backfill_dry_run_touches_nothing(self):
        """DESC-AC6: --dry-run не кличе LLM і не змінює YAML."""
        job = self.add_job(status="rendered")
        side = job.audio.with_suffix(".yaml")
        before = side.read_text(encoding="utf-8")

        with mock.patch("audiotube.pipeline.generate_plan", side_effect=fake_plan) as plan:
            code, out = run_cli("--root", str(self.tmp), "backfill", "--dry-run")

        self.assertEqual(code, 0, out)
        self.assertEqual(plan.call_count, 0)
        self.assertEqual(side.read_text(encoding="utf-8"), before)
        self.assertIn("dry-run", out)

    def test_backfill_limit(self):
        """DESC-AC7: --limit 2 обробляє лише дві задачі з трьох."""
        jobs = [self.add_job(f"Тема{i}", status="rendered") for i in range(3)]
        with mock.patch("audiotube.pipeline.generate_plan", side_effect=fake_plan) as plan:
            code, out = run_cli("--root", str(self.tmp), "backfill", "--limit", "2")

        self.assertEqual(code, 0, out)
        self.assertEqual(plan.call_count, 2)
        self.assertTrue(load_meta(jobs[0].audio).description)
        self.assertTrue(load_meta(jobs[1].audio).description)
        self.assertFalse(load_meta(jobs[2].audio).description)

    def test_backfill_skips_without_transcript(self):
        """DESC-AC8: без транскрипту задача пропускається, Whisper не запускається."""
        job = self.add_job(status="rendered", transcript=False)
        with mock.patch("audiotube.pipeline.generate_plan", side_effect=fake_plan) as plan, \
                mock.patch("audiotube.pipeline.transcribe_audio") as transcribe:
            code, out = run_cli("--root", str(self.tmp), "backfill")

        self.assertEqual(code, 1)
        self.assertEqual(plan.call_count, 0)
        transcribe.assert_not_called()
        self.assertIn("транскрипт", out)
        self.assertFalse(load_meta(job.audio).description)


class UpdateDescriptionApiTests(DescriptionsTestBase):
    def publisher(self, service, daily_quota=10000) -> Publisher:
        quota = QuotaTracker(self.db, daily_quota)
        return Publisher(service, self.cfg, quota, log=lambda *_: None)

    def target(self, description="Новий опис відео.", chapters=None) -> tuple[str, str]:
        meta = VideoMeta(
            title="T",
            description=description,
            chapters=chapters or [Chapter(time="00:00", title="Вступ"), Chapter(time="04:00", title="Далі")],
        )
        return meta.youtube_description("Футер"), meta.chapters_block()

    def test_api_update_preserves_snippet(self):
        """DESC-AC10: videos.update змінює лише опис, назва/теги/категорія збережені."""
        service = FakeService(description="Старий опис")
        pub = self.publisher(service)
        target, chapters = self.target()

        result = pub.update_description("vid1", target, chapters, force=True)

        self.assertEqual(result, "updated")
        update = [c for c in service.vid.calls if c[0] == "update"][0][1]
        snippet = update["body"]["snippet"]
        self.assertEqual(update["part"], "snippet")
        self.assertEqual(snippet["description"], target)
        self.assertEqual(snippet["title"], "Стара назва на YouTube")
        self.assertEqual(snippet["tags"], ["existing"])
        self.assertEqual(snippet["categoryId"], "27")
        self.assertEqual(snippet["defaultLanguage"], "uk")
        self.assertEqual(pub.quota.used(), 51)

    def test_api_skips_when_up_to_date(self):
        """DESC-AC11: якщо опис уже той самий — запису немає, лише читання."""
        target, chapters = self.target()
        service = FakeService(description=target)
        pub = self.publisher(service)

        result = pub.update_description("vid1", target, chapters)

        self.assertEqual(result, "unchanged")
        self.assertNotIn("update", [c[0] for c in service.vid.calls])
        self.assertEqual(pub.quota.used(), 1)

    def test_api_skips_when_current_has_chapters(self):
        """DESC-AC11: якщо на YouTube уже є таймкоди, без --force опис не чіпаємо."""
        service = FakeService(description="Старий опис\n\nЗміст:\n00:00 Старий вступ")
        pub = self.publisher(service)
        target, chapters = self.target()

        result = pub.update_description("vid1", target, chapters)

        self.assertEqual(result, "unchanged")
        self.assertNotIn("update", [c[0] for c in service.vid.calls])

    def test_api_appends_chapters_to_existing_text(self):
        """DESC-AC12: наявний опис без таймкодів зберігається, блок «Зміст:» додається."""
        service = FakeService(description="Ручний опис на YouTube")
        pub = self.publisher(service)
        target, chapters = self.target()

        result = pub.update_description("vid1", target, chapters)

        self.assertEqual(result, "updated")
        update = [c for c in service.vid.calls if c[0] == "update"][0][1]
        self.assertEqual(
            update["body"]["snippet"]["description"],
            "Ручний опис на YouTube\n\n" + chapters,
        )

    def test_api_force_replaces_description(self):
        """DESC-AC13: --force замінює опис повним локальним текстом."""
        service = FakeService(description="Ручний опис на YouTube")
        pub = self.publisher(service)
        target, chapters = self.target()

        pub.update_description("vid1", target, chapters, force=True)

        update = [c for c in service.vid.calls if c[0] == "update"][0][1]
        self.assertEqual(update["body"]["snippet"]["description"], target)

    def test_api_missing_video_is_an_error(self):
        """DESC-R13: якщо відео не знайдено, це помилка без запису."""
        service = FakeService()
        service.vid.list = lambda **kwargs: FakeRequest({"items": []})
        pub = self.publisher(service)
        target, chapters = self.target()
        with self.assertRaises(Exception):
            pub.update_description("gone", target, chapters)


class UpdateDescriptionCliTests(DescriptionsTestBase):
    def test_api_dry_run_no_calls(self):
        """DESC-AC14: --dry-run не кличе YouTube API і не витрачає квоту."""
        self.add_job(status="done", sidecar=COMPLETE_SIDECAR, video_id="vid1")
        with mock.patch("audiotube.youtube.build_service") as build:
            code, out = run_cli("--root", str(self.tmp), "youtube-descriptions", "--dry-run")

        self.assertEqual(code, 0, out)
        build.assert_not_called()
        self.assertEqual(QuotaTracker(self.db, 10000).used(), 0)
        self.assertIn("dry-run", out)

    def test_api_quota_stops_command(self):
        """DESC-AC15: нестача квоти — жодного videos.update, код 1."""
        (self.tmp / "config.yaml").write_text(
            "llm:\n  provider: openai\n  model: fake\n"
            "youtube:\n  daily_quota: 10\n  category_id: '27'\n",
            encoding="utf-8",
        )
        cfg = load_config(root=self.tmp)
        self.db.close()
        self.cfg = cfg
        self.db = Database(cfg.db_path)
        self.addCleanup(self.db.close)
        self.add_job(status="done", sidecar=COMPLETE_SIDECAR, video_id="vid1")
        service = FakeService(description="")

        with mock.patch("audiotube.youtube.build_service", return_value=service):
            code, out = run_cli("--root", str(self.tmp), "youtube-descriptions")

        self.assertEqual(code, 1)
        self.assertIn("квот", out.lower())
        self.assertNotIn("update", [c[0] for c in service.vid.calls])

    def test_missing_local_description_is_reported(self):
        """DESC-R8: без локального опису й глав команда підказує зробити backfill."""
        self.add_job(status="done", sidecar=SYNC_SIDECAR, video_id="vid1")
        with mock.patch("audiotube.youtube.build_service") as build:
            code, out = run_cli("--root", str(self.tmp), "youtube-descriptions")

        self.assertEqual(code, 1)
        self.assertIn("backfill", out)
        build.assert_not_called()


class BrowserDescriptionTests(DescriptionsTestBase):
    def test_browser_update_uses_driver(self):
        """DESC-AC16: браузерний режим передає video_id і метадані драйверу, без Data API."""
        job = self.add_job(status="done", sidecar=COMPLETE_SIDECAR, video_id="vid1")
        driver = FakeDriver()
        pub = BrowserPublisher(self.pipeline(), driver=driver)

        with mock.patch("audiotube.youtube.build_service") as build:
            ok = pub.update_description(job)

        self.assertTrue(ok)
        self.assertIn(("update_description", "vid1", load_meta(job.audio)), driver.calls)
        build.assert_not_called()

    def test_parser_accepts_descriptions_flags(self):
        """DESC-R5/R8: прапорці команд доступні у CLI."""
        args = build_parser().parse_args(
            ["youtube-descriptions", "--force", "--limit", "3", "--dry-run", "--browser"]
        )
        self.assertTrue(args.force)
        self.assertEqual(args.limit, 3)
        self.assertTrue(args.dry_run)
        self.assertTrue(args.browser)
        args = build_parser().parse_args(["backfill", "--limit", "2"])
        self.assertEqual(args.limit, 2)


if __name__ == "__main__":
    unittest.main()
