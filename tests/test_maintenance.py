"""Disposable regression fixtures. No native operations or physical drives."""
import io
import os
import re
import tempfile
import unittest
import uuid
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import Mock, patch

from lumaburn import media, server


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.enterContext(patch.multiple(server, LOCAL=self.root, FILES={}, RETIRED_UPLOADS={},
                                         CURRENT_JOB=None, DEVICES={}, QUEUE_REVISION=0))
        self.native = self.enterContext(patch.object(server, "native"))

    def admit(self, name="source.bin", size=3 * 1024 * 1024):
        source = self.root / name
        source.write_bytes(b"x" * size)
        with patch.object(media, "tool_path", return_value=None):
            public = server.add_file(source)
        self.assertNotIn("identity", public)
        return server.FILES[public["id"]]

    def job(self, files, **options):
        return server.Job(dict(preset="data-disc", output_dir=str(self.root), performance="full",
                               **options), files)

    def test_size_changes_block_native_handoff_and_publication(self):
        for new_size in (1024 * 1024, 4 * 1024 * 1024):
            with self.subTest(size=new_size):
                record = self.admit()
                job = self.job([record])
                with patch.object(media, "io_pause", side_effect=lambda *_, path=record["path"], n=new_size: os.truncate(path, n)):
                    job.run()
                self.assertEqual(job.data["state"], "failed")
                self.assertLess(job.data["progress"], 100)
                self.assertFalse(list((Path(job.data["output_dir"]) / "disc").iterdir()))
                self.native.assert_not_called()

    def test_replacement_same_size_and_timestamp(self):
        record = self.admit()
        replacement = self.root / "replacement"
        replacement.write_bytes(b"y" * record["size"])
        stamp = record["identity"][-1]
        os.utime(replacement, ns=(stamp, stamp))
        replacement.replace(record["path"])
        job = self.job([record])
        job.run()
        self.assertEqual(job.data["state"], "failed")
        self.native.assert_not_called()

    def test_cancel_preserves_only_verified_files(self):
        files = [self.admit("first.bin", 3), self.admit()]
        job = self.job(files)

        def cancel(*_):
            if job.data.get("completed_count"):
                job.cancel.set()

        with patch.object(media, "io_pause", side_effect=cancel):
            job.run()
        self.assertEqual(job.data["state"], "cancelled")
        disc = Path(job.data["output_dir"]) / "disc"
        self.assertEqual(list(disc.iterdir()), [disc / "01_first.bin"])
        self.assertEqual(job.data["completed_files"], ["01_first.bin"])
        self.assertEqual(Path(files[1]["path"]).stat().st_size, files[1]["size"])
        self.native.assert_not_called()

    def test_encoder_failure_does_not_publish(self):
        record = dict(self.admit(), audio=True, duration=2, audio_index=0)
        job = server.Job({"preset": "mp3"}, [record])

        def fail(args, *_):
            path = Path(args[-1])
            self.assertEqual(path.suffix, ".mp3")
            path.write_bytes(b"partial")
            raise media.Cancelled()

        with patch.object(media, "run_process", fail), self.assertRaises(media.Cancelled):
            media.encode_files(job.request, [record], {}, self.root, job)
        self.assertFalse(list((self.root / "media").iterdir()))

    def test_dvd_intermediates_inspected_without_hashing(self):
        record = dict(self.admit(size=1), audio=True, video=True, duration=2, audio_index=1, video_index=0)
        job = server.Job({"preset": "dvd-video"}, [record])

        def encode(args, *_, **kwargs):
            if "-x" in args:
                dvd = self.root / "disc" / "VIDEO_TS"
                dvd.mkdir(parents=True)
                for suffix in ("IFO", "BUP"):
                    (dvd / ("VIDEO_TS." + suffix)).touch()
            else:
                self.assertIn("-pass:v", args)
                self.assertIn("-passlogfile:v", args)
                self.assertNotIn("-pass", args)
                if args[-1].endswith(".mpg"):
                    Path(args[-1]).touch()

        with patch.object(media, "run_process", encode), patch.object(media, "sha256") as digest, \
                patch.object(media, "probe", return_value={"duration": 2}) as probe:
            media.encode_files(job.request, [record], {"video_bitrate": 1000000}, self.root, job)
        digest.assert_not_called()
        probe.assert_called_once()

    def test_usb_identity_and_fresh_preflight(self):
        root = PureWindowsPath("G:/")
        volume = {"letter": "G:", "volume_id": "first", "is_usb": True, "read_only": False,
                      "drive_type": 3, "filesystem": "exFAT", "label": "Movies"}
        server.DEVICES = {"volumes": [volume]}
        server.validate_usb(root, "first", server.DEVICES)
        with self.assertRaises(ValueError):
            server.validate_usb(root, "first", {"volumes": [dict(volume, volume_id="second")]})
        self.native.return_value = {"volumes": []}
        output = self.root / "absent"
        job = server.Job({"preset": "usb-original", "output_dir": str(output), "volume_id": "first"}, [self.admit()])
        job.run()
        self.native.assert_called_once()
        self.assertEqual(job.data["state"], "failed")
        self.assertFalse(output.exists())

    def test_plans_use_independent_budgets(self):
        file = {"size": 1_000_000_000, "duration": 0}
        request = {"preset": "data-disc", "recorder_id": "drive"}
        for capacity, blank, allowed in [(0, True, False), (700_000_000, True, False),
                                         (media.DVD_BYTES, False, False), (8_500_000_000, True, True)]:
            drives = [{"id": "drive", "capacity_bytes": capacity, "writable": True, "blank": blank}] if capacity else []
            plan = media.make_plan(request, [file], {"drives": drives})
            self.assertTrue(plan["image"]["can_start"])
            self.assertEqual(plan["image"]["capacity_bytes"], media.DVD_BYTES)
            self.assertEqual(plan["burn"]["can_start"], allowed)
            self.assertEqual(plan["burn"]["capacity_bytes"], capacity)

    def test_dvd_media_types_match_native_and_ui(self):
        for filename, pattern in [("app/app.js", r"dvdMediaTypes = new Set\(\[([\d, ]+)"),
                                  ("native/optical.ps1", r"\$mediaType -notin @\(([\d, ]+)")]:
            types = re.search(pattern, (media.ROOT / filename).read_text(encoding="utf-8"))[1]
            self.assertEqual(set(map(int, types.split(","))), media.DVD_MEDIA_TYPES)

    def test_binary_cache_invalidation_and_preset_requirements(self):
        binary = self.root / "encoder"
        binary.touch()
        file = {"video": True, "audio": True, "duration": 1, "size": 10}
        listing = SimpleNamespace(stdout="V libx264\nA aac\nA libmp3lame\nT scale\nT format")
        with patch.object(media, "tool_path", return_value=str(binary)), \
                patch.object(media.subprocess, "run", return_value=listing) as run:
            plan = media.make_plan({"preset": "usb-compatible"}, [file], {})
            self.assertIn("reset_sar", plan["errors"][0])
            self.assertTrue(media.make_plan({"preset": "mp3"}, [file], {})["can_start"])
            self.assertEqual(run.call_count, 3)
            binary.write_bytes(b"upgrade")
            listing.stdout += "\n reset_sar"
            self.assertTrue(media.make_plan({"preset": "usb-compatible"}, [file], {})["can_start"])
            self.assertEqual(run.call_count, 6)
            file["color_transfer"] = "smpte2084"
            self.assertIn("tonemap", media.make_plan({"preset": "usb-compatible"}, [file], {})["errors"][0])

    def test_long_suffix_and_environment_fallback(self):
        self.assertEqual(media.clean_name("a" * 151 + ".mp4"), "a" * 146 + ".mp4")
        self.assertEqual(media.clean_name("a" * 145 + "  abcde.mp4"), "a" * 145 + ".mp4")
        with patch.dict(os.environ, {}, clear=True), patch("shutil.which", return_value=None), \
                patch.object(Path, "is_file", lambda path: not path.is_absolute()):
            self.assertIsNone(media.tool_path("dvdauthor"))
            self.assertIsNone(media.tool_path("rar"))

    def test_summary_omits_stable_queue_and_retains_details(self):
        record = self.admit(size=5)
        server.CURRENT_JOB = self.job([record])
        server.CURRENT_JOB.update(verification={"files": [1, 2]})
        full = server.snapshot()
        self.assertEqual(len(full["files"]), 1)
        revision = str(full["queue_revision"])
        summary = server.snapshot(revision)
        self.assertNotIn("files", summary)
        self.assertNotIn("verification", summary["job"])
        self.assertEqual(server.snapshot(revision, True)["job"]["verification"]["files"], [1, 2])
        self.admit("second", 4)
        self.assertEqual(len(server.snapshot(revision)["files"]), 2)

    def test_response_loss_retry_and_idle_cleanup(self):
        handler = Mock(headers={"Content-Length": "3", "X-Upload-Id": str(uuid.uuid4()),
                                "X-File-Name": "movie.mp4"}, rfile=io.BytesIO(b"abc"))
        handler.json.side_effect = BrokenPipeError
        with patch.object(media, "tool_path", return_value=None), self.assertRaises(BrokenPipeError):
            server.Handler.upload(handler)
        handler.json.side_effect = None
        server.Handler.upload(handler)
        self.assertEqual(len(server.FILES), 1)
        record = next(iter(server.FILES.values()))
        staged = Path(record["path"])
        self.assertEqual(staged.read_bytes(), b"abc")
        original = self.admit(size=5)
        handler.path = "/api/files/" + record["id"]
        server.CURRENT_JOB = self.job([record])
        server.Handler.do_DELETE(handler)
        with self.assertRaises(ValueError):
            server.cleanup_uploads()
        server.CURRENT_JOB = None
        self.assertEqual(server.cleanup_uploads(), 1)
        self.assertFalse(staged.parent.exists())
        self.assertTrue(Path(original["path"]).exists())

    def test_cleanup_preserves_referenced_and_replaced_copies(self):
        handler = Mock(headers={"Content-Length": "3"}, rfile=io.BytesIO(b"abc"))
        with patch.object(media, "tool_path", return_value=None):
            server.Handler.upload(handler)
            record = next(iter(server.FILES.values()))
            staged = Path(record["path"])
            other = server.add_file(staged)
        handler.path = "/api/files/" + record["id"]
        server.Handler.do_DELETE(handler)
        self.assertEqual(server.cleanup_uploads(), 0)
        handler.path = "/api/files/" + other["id"]
        server.Handler.do_DELETE(handler)
        staged.write_bytes(b"new contents")
        self.assertEqual(server.cleanup_uploads(), 0)
        self.assertEqual(staged.read_bytes(), b"new contents")

    def test_monitor_stops_probing_after_ui_disconnects(self):
        stop = Mock()
        stop.is_set.return_value = False
        stop.wait.return_value = True
        with patch.object(server, "LAST_POLL", float("-inf")):
            server.monitor_devices(stop)
        self.native.assert_not_called()

    def test_failed_upload_removes_empty_directory(self):
        handler = Mock(headers={"Content-Length": "3"}, rfile=io.BytesIO(b"x"))
        with self.assertRaises(ValueError):
            server.Handler.upload(handler)
        self.assertEqual(list((self.root / "uploads").iterdir()), [])
