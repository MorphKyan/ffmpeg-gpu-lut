# SPDX-License-Identifier: LGPL-2.1-or-later
"""Policy tests (no GPU) and an optional real GPU integration through the installed CLI."""
import copy
import importlib.util
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

FILE = Path(__file__).resolve().parents[1] / "dovi-archive.py"
spec = importlib.util.spec_from_file_location("dovi_archive", FILE)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def source():
    dv = {"side_data_type": "DOVI configuration record", "dv_profile": 8,
          "dv_bl_signal_compatibility_id": 4, "bl_present_flag": 1,
          "el_present_flag": 0, "rpu_present_flag": 1}
    return {"format": {"tags": {"creation_time": "2026-01-02T03:04:05.000000Z",
                               "camera": "Example", "major_brand": "isom"}},
            "streams": [{"index": 0, "codec_type": "video", "codec_name": "hevc",
                         "width": 1280, "height": 720, "pix_fmt": "yuv420p10le",
                         "color_range": "tv", "color_space": "bt2020nc", "color_primaries": "bt2020",
                         "color_transfer": "arib-std-b67", "chroma_location": "left",
                         "side_data_list": [dv, {"side_data_type": "Display Matrix", "rotation": 90}]},
                        {"index": 1, "codec_type": "audio", "codec_name": "aac",
                         "disposition": {"default": 1}, "extradata_hash": "A",
                         "tags": {"language": "eng"}}]}


def destination(a):
    b = copy.deepcopy(a)
    b["format"]["tags"]["major_brand"] = "av01"
    b["streams"][0].update(codec_name="av1", codec_tag_string="av01", field_order="progressive",
                           sample_aspect_ratio="1:1")
    b["streams"][0]["side_data_list"][0]["dv_profile"] = 10
    return b


class ArchiveTests(unittest.TestCase):
    def test_sources(self):
        for key, bad in (("pix_fmt", "yuv420p"), ("codec_name", "h264"), ("chroma_location", "center"),
                         ("color_transfer", "smpte2084"), ("field_order", "bb")):
            a = source()
            a["streams"][0][key] = bad
            with self.subTest(key=key), self.assertRaises(m.NeedsCheck):
                m.source_video(a)
        for key, bad in (("dv_profile", 7), ("dv_bl_signal_compatibility_id", 1),
                         ("el_present_flag", 1), ("rpu_present_flag", 0)):
            a = source()
            a["streams"][0]["side_data_list"][0][key] = bad
            with self.subTest(key=key), self.assertRaises(m.NeedsCheck):
                m.source_video(a)
        self.assertEqual(m.source_video(source()), 0)

    def test_command(self):
        a = source()
        args = m.parser().parse_args(["src.mp4", "out.mp4", "--cq", "20", "--preset", "p5", "--gop", "90"])
        c = m.encode_command("some-ffmpeg", Path("src.mp4"), Path("out.mp4"), a, 0, args)
        for opt, value in (("-map", "0"), ("-c", "copy"), ("-c:0", "av1_nvenc"), ("-cq:0", "20"),
                           ("-preset:0", "p5"), ("-g:0", "90"), ("-dolbyvision:0", "1"),
                           ("-fps_mode:0", "passthrough"), ("-enc_time_base:0", "demux"),
                           ("-chroma_sample_location:0", "left"), ("-disposition:1", "default")):
            self.assertEqual(c[c.index(opt) + 1], value)
        self.assertIn("-noautorotate", c)
        self.assertNotIn("-vf", c)
        self.assertTrue(c[c.index("-mdta_exclude") + 1].endswith(",creation_time"))
        self.assertEqual(m.parser().parse_args(["src", "dst"]).cq, 23)

    def test_unusual_time_is_not_silently_truncated(self):
        a = source()
        a["format"]["tags"]["creation_time"] = "2026-01-02T03:04:05.123456Z"
        args = m.parser().parse_args(["in", "out"])
        c = m.encode_command("test", args.input, args.output, a, 0, args)
        self.assertNotIn("creation_time", c[c.index("-mdta_exclude") + 1])

    def test_manifest(self):
        a = source()
        b = destination(a)
        m.validate_manifest(a, b, 0)
        cases = [
            lambda x: x["format"]["tags"].pop("camera"),
            lambda x: x["streams"].pop(),
            lambda x: x["streams"][1]["tags"].update(language="fra"),
            lambda x: x["streams"][1]["disposition"].update(default=0),
            lambda x: x["streams"][1].update(extradata_hash="B"),
            lambda x: x["streams"][0]["side_data_list"].pop(),
            lambda x: x["streams"][0].update(chroma_location="topleft"),
            lambda x: x["streams"][0].update(sample_aspect_ratio="2:1"),
            lambda x: x["streams"][0].update(width=640),
        ]
        for fn in cases:
            changed = copy.deepcopy(b)
            fn(changed)
            with self.assertRaises(m.NeedsCheck):
                m.validate_manifest(a, changed, 0)

    def test_bounded_actionable_failure_reason(self):
        command = [sys.executable, "-c", "import sys; sys.stderr.write('x'*80000+'\\n'); "
                   "sys.stderr.write('DV verification failed: source at PTS 250: unsupported "
                   "frame side data in /private/media/private.mp4\\n'); sys.exit(9)"]
        with self.assertRaises(m.NeedsCheck) as seen:
            m.checked_child(command, "Dolby verification", [("/private/media/private.mp4", "<input>")])
        message = str(seen.exception)
        self.assertIn("source at PTS 250: unsupported frame side data in <input>", message)
        self.assertNotIn("/private/", message)
        self.assertNotIn(sys.executable, message)
        self.assertLess(len(message), 600)

    def test_no_clobber(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "mine.mp4"
            p.write_bytes(b"keep")
            for other in (p, Path(d) / "symlink.mp4"):
                if other != p:
                    other.symlink_to(p)
                args = m.parser().parse_args([str(p), str(other)])
                with self.assertRaisesRegex(m.NeedsCheck, "already exists"):
                    m.run(args)
            self.assertEqual(p.read_bytes(), b"keep")


def race_worker(ready, temp, dest, review, good):
    ready.wait(timeout=10)
    try:
        m.publish(temp, dest, review, verified=good)
    except m.NeedsCheck:
        raise SystemExit(3)


class PublicationTests(unittest.TestCase):
    def test_competing_accepted_and_quarantined_results_are_exclusive(self):
        # Separate processes, same instant, no mocks. Exercise both logical
        # routes; a link failing to clobber *within* its own route is insufficient.
        ctx = multiprocessing.get_context("fork")
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            a, b = root / "A", root / "B"
            a.write_bytes(b"pass")
            b.write_bytes(b"review")
            for i in range(8):
                good, bad = root / f"{i}.mp4", root / "need_check" / f"{i}.mp4"
                ready = ctx.Barrier(2)
                procs = [ctx.Process(target=race_worker, args=(ready, file, good, bad, ok))
                         for file, ok in ((a, True), (b, False))]
                for p in procs:
                    p.start()
                try:
                    for p in procs:
                        p.join(10)
                    self.assertEqual(sorted(p.exitcode for p in procs), [0, 3])
                    self.assertNotEqual(good.exists(), bad.exists())
                    self.assertEqual((good if good.exists() else bad).read_bytes(),
                                     b"pass" if good.exists() else b"review")
                finally:
                    for p in procs:
                        if p.is_alive():
                            p.kill()
                        p.join()

    def test_existing_opposite_route_and_retry(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            temp, good, bad = root / "candidate", root / "clip.mp4", root / "need_check" / "clip.mp4"
            temp.write_bytes(b"new")
            bad.parent.mkdir()
            bad.write_bytes(b"old review")
            with self.assertRaises(m.NeedsCheck):
                m.publish(temp, good, bad, verified=True)
            self.assertFalse(good.exists())
            self.assertEqual(bad.read_bytes(), b"old review")
            bad.unlink()
            m.publish(temp, good, bad, verified=True)
            with self.assertRaises(m.NeedsCheck):
                m.publish(temp, good, bad, verified=False)
            self.assertFalse(bad.exists())
            self.assertEqual(good.read_bytes(), b"new")

    def test_lock_owner_death_leaves_no_stale_lock(self):
        ctx = multiprocessing.get_context("fork")
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            ready, wait = ctx.Event(), ctx.Event()
            def hold_lock():
                with m.directory_fd(root) as fd:
                    m.fcntl.flock(fd, m.fcntl.LOCK_EX)
                    ready.set()
                    wait.wait(10)
            p = ctx.Process(target=hold_lock)
            p.start()
            try:
                self.assertTrue(ready.wait(5))
            finally:
                p.kill()
                p.join(5)
            temp, good = root / "temp", root / "clip.mp4"
            temp.write_bytes(b"source")
            m.publish(temp, good, root / "need_check" / good.name, verified=True)
            self.assertEqual({path.name for path in root.iterdir()}, {"clip.mp4", "temp"})


@unittest.skipUnless(os.environ.get("DOVI_TEST_ORIGINAL") and os.environ.get("DOVI_TEST_CLI"),
                     "supply a local DV 8.4 sample and the installed production CLI for the GPU test")
class EndToEndTest(unittest.TestCase):
    def test_real_encode_rotation_audio_subtitles_and_fallback(self):
        # No persistent media files: all fixtures are copies/remuxes in a new directory.
        sample = Path(os.environ["DOVI_TEST_ORIGINAL"]).resolve()
        cli = str(Path(os.environ["DOVI_TEST_CLI"]).absolute())
        ff = os.environ.get("DOVI_TEST_FIXTURE_FFMPEG", "ffmpeg")
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            sub = d / "one.srt"
            sub.write_text("1\n00:00:00,150 --> 00:00:01,600\nSubtitle one\n", encoding="utf-8")
            fixture = d / "rotated.mp4"
            subprocess.run([ff, "-v", "error", "-nostdin", "-noautorotate", "-display_rotation:v:0", "90",
                            "-i", str(sample), "-i", str(sub), "-map", "0:v:0", "-map", "0:a:0",
                            "-map", "0:a:0", "-map", "1:s:0", "-c", "copy", "-c:s", "mov_text",
                            "-metadata:s:a:1", "language=eng", "-metadata:s:s:0", "language=zho",
                            "-metadata", "test_tag=rotation", "-movflags", "+use_metadata_tags",
                            "-strict", "unofficial", "-n", str(fixture)], check=True)
            out = d / "archive.mp4"
            subprocess.run([cli, str(fixture), str(out)], check=True)
            before = out.read_bytes()
            self.assertTrue(before)
            self.assertEqual(subprocess.run([cli, str(fixture), str(out)]).returncode, 3)
            self.assertEqual(out.read_bytes(), before)
            # Wrong metadata comparator must quarantine candidate, never publish or copy source.
            failed = d / "not-published.mp4"
            subprocess_result = subprocess.run([cli, str(fixture), str(failed), "--compare", "/bin/false"])
            self.assertEqual(subprocess_result.returncode, 3)
            self.assertFalse(failed.exists())
            self.assertEqual([x.name for x in (d / "need_check").iterdir()], [failed.name])


if __name__ == "__main__":
    unittest.main()
