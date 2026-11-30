"""Spec 019: транскрипт для наявних відео й автотранскрипція в describe."""

import contextlib
import io
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from audiotube.cli import main
from audiotube.config import load_config
from audiotube.db import Database
from audiotube.metadata import load_meta
from audiotube.pipeline import Pipeline
from audiotube.planner import ContentPlan
from audiotube.transcribe import TranscriptionResult
from audiotube.transcript import Segment, Transcript, write_srt

SYNC_SIDECAR = """\
title: Назва з sync
privacy: private
notebook: test
"""

COMPLETE_SIDECAR = """\
title: Готова назва
description: Готовий опис.
chapters:
  - "00:00 Вступ"
privacy: private
"""


def run_cli(*args) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = main(list(args))
    return code, out.getvalue()


def fake_transcribe(audio, workdir, cfg, force=False, log=print):
    transcript = Transcript(
        language="uk",
        duration=8.0,
        segments=[Segment(0, 4, "Перший сегмент."), Segment(4, 8, "Другий сегмент.")],
        backend="fake",
        model="fake-small",
    )
    workdir.mkdir(parents=True, exist_ok=True)
    json_path = transcript.save(workdir / "transcript.json")
    srt_path = write_srt(transcript, workdir / "subtitles.srt")
    return TranscriptionResult(transcript, json_path, srt_path)


def fake_plan(transcript, cfg, fallback_title, known_playlists=None, client=None):
    return ContentPlan(
        title="Назва від LLM",
        description="Опис від LLM.",
        tags=["тег"],
        chapters=[{"time": "00:00", "title": "Вступ"}, {"time": "00:04", "title": "Далі"}],
    )


class TranscriptBackfillTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "config.yaml").write_text(
            "llm:\n  provider: none\n"
            "transcribe:\n  backend: none\n",
            encoding="utf-8",
        )
        self.cfg = load_config(root=self.tmp)
        self.cfg.ensure_dirs()
        self.db = Database(self.cfg.db_path)
        self.addCleanup(self.db.close)

    def add_job(self, name: str, status: str = "new", *, transcript: bool = False,
                audio: bool = True, sidecar: str = SYNC_SIDECAR):
        path = self.cfg.inbox / f"{name}.mp3"
        if audio:
            path.write_bytes(b"fake-audio")
        path.with_suffix(".yaml").write_text(sidecar, encoding="utf-8")
        job = self.db.add_job(path, name.lower(), title=load_meta(path).title)
        fields = {"status": status}
        if transcript:
            tr = Transcript(
                language="uk", duration=8.0,
                segments=[Segment(0, 4, "Перший сегмент."), Segment(4, 8, "Другий сегмент.")],
                backend="fake", model="fake-small",
            )
            fields["transcript"] = tr.save(self.cfg.workspace / job.slug / "transcript.json")
        return self.db.update(job.id, **fields)

    def pipeline(self) -> Pipeline:
        return Pipeline(self.cfg, db=self.db, log=lambda *_: None)

    def test_missing_transcribes_all_statuses(self):
        """TR-AC1: --missing бере new/done/uploaded без транскрипту, наявний пропускає."""
        new_job = self.add_job("Нова", "new")
        done_job = self.add_job("Готова", "done")
        uploaded_job = self.add_job("На ютубі", "uploaded")
        with_transcript = self.add_job("З текстом", "rendered", transcript=True)

        with mock.patch("audiotube.pipeline.transcribe_audio", side_effect=fake_transcribe) as transcribe:
            code, out = run_cli("--root", str(self.tmp), "transcribe", "--missing")

        self.assertEqual(code, 0, out)
        self.assertEqual(transcribe.call_count, 3)
        for job in (new_job, done_job, uploaded_job):
            updated = self.db.get(job.id)
            self.assertTrue(updated.transcript.exists(), job.slug)
        self.assertEqual(self.db.get(new_job.id).status, "transcribed")
        self.assertEqual(self.db.get(done_job.id).status, "done")
        self.assertEqual(self.db.get(uploaded_job.id).status, "uploaded")
        self.assertEqual(self.db.get(with_transcript.id).transcript, with_transcript.transcript)

    def test_missing_dry_run_touches_nothing(self):
        """TR-AC2: --dry-run не запускає Whisper і не змінює БД."""
        job = self.add_job("Без тексту", "done")
        with mock.patch("audiotube.pipeline.transcribe_audio", side_effect=fake_transcribe) as transcribe:
            code, out = run_cli("--root", str(self.tmp), "transcribe", "--missing", "--dry-run")

        self.assertEqual(code, 0, out)
        transcribe.assert_not_called()
        self.assertEqual(self.db.get(job.id).status, "done")
        self.assertIsNone(self.db.get(job.id).transcript)
        self.assertIn("dry-run", out)

    def test_missing_limit(self):
        """TR-AC3: --limit 2 обробляє лише дві задачі з трьох."""
        jobs = [self.add_job(f"Тема{i}", "done") for i in range(3)]
        with mock.patch("audiotube.pipeline.transcribe_audio", side_effect=fake_transcribe) as transcribe:
            code, out = run_cli(
                "--root", str(self.tmp), "transcribe", "--missing", "--limit", "2"
            )

        self.assertEqual(code, 0, out)
        self.assertEqual(transcribe.call_count, 2)
        self.assertTrue(self.db.get(jobs[0].id).transcript)
        self.assertTrue(self.db.get(jobs[1].id).transcript)
        self.assertIsNone(self.db.get(jobs[2].id).transcript)

    def test_missing_skips_without_audio(self):
        """TR-AC4: задачу без аудіо пропущено з поясненням, Whisper не кликали."""
        job = self.add_job("Без аудіо", "done", audio=False)
        with mock.patch("audiotube.pipeline.transcribe_audio", side_effect=fake_transcribe) as transcribe:
            code, out = run_cli("--root", str(self.tmp), "transcribe", "--missing")

        self.assertEqual(code, 0, out)
        transcribe.assert_not_called()
        self.assertIn("аудіо", out)
        self.assertIsNone(self.db.get(job.id).transcript)

    def test_describe_transcribes_rendered_job(self):
        """TR-AC5: describe для rendered без транскрипту сам транскрибує й генерує опис."""
        job = self.add_job("Рендер", "rendered")
        with mock.patch("audiotube.pipeline.transcribe_audio", side_effect=fake_transcribe) as transcribe, \
                mock.patch("audiotube.pipeline.generate_plan", side_effect=fake_plan):
            job = self.pipeline().describe(job)

        self.assertEqual(transcribe.call_count, 1)
        self.assertEqual(job.status, "rendered")
        meta = load_meta(job.audio)
        self.assertEqual(meta.description, "Опис від LLM.")
        self.assertEqual([c.title for c in meta.chapters], ["Вступ", "Далі"])

    def test_describe_complete_sidecar_does_not_transcribe(self):
        """TR-AC6: повний sidecar без транскрипту не запускає транскрипцію."""
        job = self.add_job("Готове", "done", sidecar=COMPLETE_SIDECAR)
        side = job.audio.with_suffix(".yaml")
        before = side.read_text(encoding="utf-8")

        with mock.patch("audiotube.pipeline.transcribe_audio", side_effect=fake_transcribe) as transcribe, \
                mock.patch("audiotube.pipeline.generate_plan", side_effect=fake_plan) as plan:
            job = self.pipeline().describe(job)

        transcribe.assert_not_called()
        plan.assert_not_called()
        self.assertEqual(side.read_text(encoding="utf-8"), before)
        self.assertEqual(job.status, "done")


if __name__ == "__main__":
    unittest.main()
