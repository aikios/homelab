"""media-transcoder tests (stdlib unittest; Discord and ssh are mocked).

    uv run --no-sync python -m unittest discover -s services/media-transcoder/tests
"""
import json
import os
import tempfile
import unittest
from unittest import mock

from media_transcoder import notify as fn


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        for d in ("queue", "claimed", "done", "failed"):
            os.makedirs(os.path.join(self.tmp.name, d))
        self.patches: list = [mock.patch.object(fn, "BASE", self.tmp.name),
                        mock.patch.object(fn, "STATE", os.path.join(self.tmp.name, "notified.json"))]
        for p in self.patches:
            p.start()
        self.sent = []
        self.send_ok = True

        def fake_send(text):
            self.sent.append(text)
            return self.send_ok
        self.patches.append(mock.patch.object(fn, "send", side_effect=fake_send))
        self.patches[-1].start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def file(self, state, jid, **job):
        job.setdefault("source", f"/media/Movies/{jid}.mkv")
        with open(os.path.join(self.tmp.name, state, jid + ".json"), "w") as f:
            json.dump(dict(job, id=jid), f)


class ResultsTest(Base):
    def test_first_run_seeds_without_replaying_backlog(self):
        self.file("done", "old1")
        self.file("failed", "old2")
        self.assertEqual(fn.notify_results(), 0)
        self.assertEqual(self.sent, [])
        self.file("done", "new1", source_bytes=9_100_000_000,
                  result={"status": "done", "detail": "ok via NVIDIA (533s)", "mode": "NVIDIA",
                          "out_bytes": 2_074_000_000, "secs": 533, "subs": 1, "replaced": True})
        self.assertEqual(fn.notify_results(), 1)
        self.assertEqual(len(self.sent), 1)
        msg = self.sent[0]
        self.assertTrue(msg.startswith("✅ Re-encoded and replaced:"))
        self.assertIn("**new1** — 9.1 GB → 2.1 GB mp4 · NVIDIA · 8m53s · 1 sub", msg)
        self.assertEqual(fn.notify_results(), 0)  # not reported twice

    def test_failures_and_skips_grouped(self):
        fn.notify_results()  # seed (empty)
        self.file("failed", "f1", result={"status": "failed", "error": "encode failed (both modes)"})
        self.file("failed", "f2", result={"status": "failed", "error": "HTTP 500",
                                          "replaced": True})
        self.file("done", "s1", result={"status": "done", "detail": "already-friendly"})
        self.file("done", "legacy")  # filed by an old worker: no result block
        fn.notify_results()
        text = "\n".join(self.sent)
        self.assertIn("**f1** — encode failed (both modes) (original untouched)", text)
        self.assertIn("**f2** — replaced, but a later step failed: HTTP 500", text)
        self.assertIn("ℹ️ Skipped:\n• **s1** — already direct-playable", text)
        self.assertIn("• **legacy**", text)

    def test_undelivered_reports_retry(self):
        fn.notify_results()
        self.file("done", "j1", result={"status": "done", "detail": "ok"})
        self.send_ok = False
        fn.notify_results()
        self.send_ok = True
        fn.notify_results()
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(fn.notify_results(), 0)

    def test_long_batches_truncate(self):
        fn.notify_results()
        for i in range(fn.MAX_LINES + 5):
            self.file("done", f"j{i:02d}", result={"status": "done", "detail": "ok"})
        fn.notify_results()
        self.assertIn("…and 5 more", self.sent[0])


class SubmitTest(Base):
    def test_submit_batches_one_dm(self):
        fn.notify_submitted([
            {"source": "/m/A (2001)/A (2001).mkv", "why": "mkv · hevc/eac3",
             "source_bytes": 4_200_000_000},
            {"source": "/m/B.avi"}])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0],
                         "🎞️ Queued 2 files for re-encoding:\n"
                         "• **A (2001)** — mkv · hevc/eac3 · 4.2 GB\n• **B**")

    def test_nothing_queued_sends_nothing(self):
        fn.notify_submitted([])
        self.assertEqual(self.sent, [])

    def test_send_swallows_errors(self):
        self.patches[-1].stop()
        self.patches.pop()
        with mock.patch("homelab_core.send_discord_dm", side_effect=SystemExit("no token")):
            self.assertFalse(fn.send("x"))


class WorkerFilingTest(unittest.TestCase):
    def test_file_job_records_result_then_moves(self):
        with mock.patch.dict(os.environ, {"MEDIA_TRANSCODER_STAGE": tempfile.mkdtemp()}):
            from media_transcoder import worker as w
        job = {"id": "j", "source": "/m/x.mkv",
               "result_info": {"mode": "NVIDIA", "out_bytes": 5, "replaced": True}}
        with mock.patch.object(w.subprocess, "run") as run, \
                mock.patch.object(w, "move") as move:
            run.return_value = mock.Mock(returncode=0)
            w.file_job("j.json", job, "done", {"status": "done", "detail": "ok via NVIDIA"})
        written = json.loads(run.call_args.kwargs["input"])
        self.assertNotIn("result_info", written)
        r = written["result"]
        self.assertEqual((r["status"], r["mode"], r["replaced"], r["detail"]),
                         ("done", "NVIDIA", True, "ok via NVIDIA"))
        self.assertIn("claimed/j.json", run.call_args.args[0][-1])
        move.assert_called_once_with("j.json", "done")


class WaitForJobTest(unittest.TestCase):
    """The wait script runs for real in sh, against a temp $HOME."""
    def setUp(self):
        with mock.patch.dict(os.environ, {"MEDIA_TRANSCODER_STAGE": tempfile.mkdtemp()}):
            from media_transcoder import worker as w
        self.w = w
        self.home = tempfile.TemporaryDirectory()
        self.queue = os.path.join(self.home.name, w.QUEUE_DIR, "queue")
        os.makedirs(self.queue)

    def tearDown(self):
        self.home.cleanup()

    def sh(self, limit):
        import subprocess
        return subprocess.run(["sh", "-c", self.w.wait_script(poll=1, limit=limit)],
                              env={"HOME": self.home.name, "PATH": os.environ["PATH"]},
                              capture_output=True, text=True, timeout=10, check=False).stdout.strip()

    def test_queued_job_answers_at_once(self):
        open(os.path.join(self.queue, "a.json"), "w").close()
        self.assertEqual(self.sh(limit=5), "job")

    def test_empty_queue_times_out_idle(self):
        self.assertEqual(self.sh(limit=1), "idle")

    def test_other_files_are_not_jobs(self):
        open(os.path.join(self.queue, "a.json.tmp"), "w").close()
        self.assertEqual(self.sh(limit=1), "idle")

    def test_one_ssh_session_with_keepalive(self):
        run = mock.Mock(return_value=mock.Mock(returncode=0, stdout="job\n"))
        self.assertEqual(self.w.wait_for_job(run=run), "job")
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[0], "ssh")
        self.assertIn("ServerAliveInterval=30", cmd)
        self.assertEqual(cmd[-2], self.w.core.HOST)

    def test_failures_return_none(self):
        bad = mock.Mock(return_value=mock.Mock(returncode=255, stdout=""))
        self.assertIsNone(self.w.wait_for_job(run=bad))
        import subprocess
        hung = mock.Mock(side_effect=subprocess.TimeoutExpired("ssh", 1))
        self.assertIsNone(self.w.wait_for_job(run=hung))


class AlreadyHandledTest(unittest.TestCase):
    def setUp(self):
        from media_transcoder import submit as sub
        self.sub = sub
        self.tmp = tempfile.TemporaryDirectory()
        self.video = os.path.join(self.tmp.name, "m.mkv")
        with open(self.video, "w") as f:
            f.write("x")
        os.utime(self.video, (1000, 1000))

    def tearDown(self):
        self.tmp.cleanup()

    def test_inflight_is_skipped(self):
        self.assertTrue(self.sub.already_handled(self.video, {self.video}, {}))

    def test_never_seen_is_queued(self):
        self.assertFalse(self.sub.already_handled(self.video, set(), {}))

    def test_unchanged_since_filed_is_skipped(self):
        self.assertTrue(self.sub.already_handled(self.video, set(), {self.video: 2000.0}))

    def test_rewritten_after_filing_is_queued_again(self):
        os.utime(self.video, (3000, 3000))
        self.assertFalse(self.sub.already_handled(self.video, set(), {self.video: 2000.0}))

    def test_repeated_failures_stop_requeueing_until_the_file_changes(self):
        fails = {self.video: [2000.0] * self.sub.MAX_FAILS}
        self.assertTrue(self.sub.already_handled(self.video, set(), {}, fails))
        self.assertFalse(self.sub.already_handled(self.video, set(), {}, {self.video: [2000.0]}))
        os.utime(self.video, (3000, 3000))  # rewritten after the failures: try again
        self.assertFalse(self.sub.already_handled(self.video, set(), {}, fails))

    def test_missing_file_is_skipped(self):
        gone = os.path.join(self.tmp.name, "gone.mkv")
        self.assertTrue(self.sub.already_handled(gone, set(), {gone: 2000.0}))


class ExtractSubsTest(unittest.TestCase):
    """extract_subs with ssh + ffmpeg faked: the fake ffmpeg writes each mapped
    track's file with the cue count we say that track has."""

    def setUp(self):
        self.stage = tempfile.TemporaryDirectory()
        with mock.patch.dict(os.environ, {"MEDIA_TRANSCODER_STAGE": self.stage.name}):
            from media_transcoder import core
        self.core = core
        self.p = mock.patch.object(core, "STAGE", self.stage.name)
        self.p.start()

    def tearDown(self):
        self.p.stop()
        self.stage.cleanup()

    def run_extract(self, streams, cues, existing=""):
        def fake_pipe(args, _source, seek=False):
            outs = [args[i + 4] for i, a in enumerate(args) if a == "-map"]
            idxs = [int(args[i + 1].split(":")[1]) for i, a in enumerate(args) if a == "-map"]
            for idx, out in zip(idxs, outs):
                with open(out, "w") as f:
                    f.write("".join(f"{n}\n00:00:01,000 --> 00:00:02,000\nline {n}\n\n"
                                    for n in range(cues[idx])))
            return mock.Mock(returncode=0, stderr="")
        with mock.patch.object(self.core, "pipe_ffmpeg", side_effect=fake_pipe), \
                mock.patch.object(self.core, "ssh", return_value=mock.Mock(stdout=existing)), \
                mock.patch.object(self.core, "log"):
            return self.core.extract_subs("/m/x.mkv", streams, "x", "/m")

    @staticmethod
    def st(index, lang, title="", forced=False, codec="subrip"):
        return {"index": index, "codec_type": "subtitle", "codec_name": codec,
                "tags": {"language": lang, "title": title},
                "disposition": {"forced": int(forced)}}

    def test_one_primary_per_language(self):
        streams = [self.st(2, "eng", "Forced", forced=True), self.st(3, "eng", "English"),
                   self.st(4, "eng", "English SDH"), self.st(5, "spa", "Spanish")]
        got = self.run_extract(streams, {2: 6, 3: 900, 4: 900, 5: 700})
        names = sorted(r for _, r in got)
        self.assertEqual(names, ["x.en.srt", "x.es.srt"])
        local_en = next(lp for lp, r in got if r == "x.en.srt")
        self.assertTrue(local_en.endswith(".s3.srt"))  # full beats SDH on a tie
        left = sorted(os.listdir(self.stage.name))
        self.assertEqual(left, ["x.s3.srt", "x.s5.srt"])  # losers cleaned up

    def test_existing_language_sidecar_is_left_alone(self):
        streams = [self.st(3, "eng", "English"), self.st(5, "spa")]
        got = self.run_extract(streams, {3: 900, 5: 700},
                               existing="x.en.default.ass\nx.mkv\nother.en.srt\n")
        self.assertEqual([r for _, r in got], ["x.es.srt"])

    def test_concierge_styled_track_keeps_default_role(self):
        streams = [self.st(2, "eng", "English (styled)", codec="ass")]
        got = self.run_extract(streams, {2: 800})
        self.assertEqual([r for _, r in got], ["x.en.default.ass"])


class OverwriteGuardTest(unittest.TestCase):
    def test_refuses_to_overwrite_a_different_mp4(self):
        from media_transcoder import core
        with (mock.patch.object(core, "ssh", return_value=mock.Mock(returncode=0)),
              mock.patch.object(core, "ffprobe_remote") as probe,
              self.assertRaisesRegex(RuntimeError, "not overwriting")):
            core.process_job({"source": "/media/M/M.mkv"})
        probe.assert_not_called()

    def test_mp4_source_is_not_its_own_conflict(self):
        from media_transcoder import core
        with (mock.patch.object(core, "ssh") as ssh,
              mock.patch.object(core, "ffprobe_remote", return_value={}),
              mock.patch.object(core, "is_friendly", return_value=True)):
            self.assertEqual(core.process_job({"source": "/media/M/M.mp4"}), "already-friendly")
        ssh.assert_not_called()


class EncodeModeTest(unittest.TestCase):
    """encode() tries a stream-copy remux first only for TV-playable h264."""

    @staticmethod
    def streams(codec, pix_fmt, audio="ac3"):
        return [{"index": 0, "codec_type": "video", "codec_name": codec, "pix_fmt": pix_fmt},
                {"index": 1, "codec_type": "audio", "codec_name": audio, "disposition": {"default": 1}}]

    def run_encode(self, streams, fail_first=False):
        from media_transcoder import core
        calls = []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        out = os.path.join(tmp.name, "x.mp4")

        def fake_pipe(args, _source, seek=False):
            calls.append(args)
            ok = not (fail_first and len(calls) == 1)
            if ok:
                with open(out, "wb") as f:
                    f.write(b"\0" * 1_000_001)
            return mock.Mock(returncode=0 if ok else 1, stderr="")
        with mock.patch.object(core, "pipe_ffmpeg", side_effect=fake_pipe), mock.patch.object(core, "log"):
            mode = core.encode("/m/x.mkv", streams, out)
        return mode, calls

    def test_h264_8bit_is_remuxed_with_audio_converted(self):
        mode, calls = self.run_encode(self.streams("h264", "yuv420p"))
        self.assertEqual(mode, "remux")
        self.assertEqual(len(calls), 1)
        a = calls[0]
        self.assertEqual(a[a.index("-c:v") + 1], "copy")
        self.assertEqual(a[a.index("-c:a:0") + 1], "aac")

    def test_every_audio_track_is_kept_default_first(self):
        streams = [{"index": 0, "codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p"},
                   {"index": 1, "codec_type": "audio", "codec_name": "aac"},
                   {"index": 2, "codec_type": "audio", "codec_name": "eac3", "disposition": {"default": 1}},
                   {"index": 3, "codec_type": "subtitle", "codec_name": "subrip"}]
        _mode, calls = self.run_encode(streams)
        a = calls[0]
        maps = [a[i + 1] for i, x in enumerate(a) if x == "-map"]
        self.assertEqual(maps, ["0:V:0", "0:2", "0:1"])
        self.assertEqual(a[a.index("-c:a:0") + 1], "aac")      # eac3 -> aac
        self.assertEqual(a[a.index("-c:a:1") + 1], "copy")     # already aac
        self.assertEqual(a[a.index("-disposition:a:0") + 1], "default")
        self.assertEqual(a[a.index("-disposition:a:1") + 1], "0")

    def test_failed_remux_falls_back_to_reencode(self):
        mode, calls = self.run_encode(self.streams("h264", "yuv420p"), fail_first=True)
        self.assertEqual(mode, "NVIDIA")
        self.assertEqual(calls[1][calls[1].index("-c:v") + 1], "h264_nvenc")

    def test_hevc_and_10bit_h264_are_reencoded(self):
        for codec, pix in (("hevc", "yuv420p"), ("h264", "yuv420p10le")):
            mode, calls = self.run_encode(self.streams(codec, pix))
            self.assertEqual(mode, "NVIDIA", (codec, pix))
            self.assertEqual(calls[0][calls[0].index("-c:v") + 1], "h264_nvenc")

    @staticmethod
    def hdr(codec, pix, trc="smpte2084"):
        s = EncodeModeTest.streams(codec, pix)
        s[0]["color_transfer"] = trc
        return s

    def test_hdr_is_tone_mapped_to_bt709(self):
        for trc in ("smpte2084", "arib-std-b67"):
            mode, calls = self.run_encode(self.hdr("hevc", "yuv420p10le", trc))
            self.assertEqual(mode, "NVIDIA-tonemap", trc)
            a = calls[0]
            self.assertIn("libplacebo=tonemapping", a[a.index("-vf") + 1])
            self.assertEqual(a[a.index("-color_trc") + 1], "bt709")

    def test_hdr_h264_is_not_remuxed(self):
        mode, _ = self.run_encode(self.hdr("h264", "yuv420p"))
        self.assertEqual(mode, "NVIDIA-tonemap")

    def test_hdr_falls_back_to_cpu_tonemap_never_plain_tiers(self):
        mode, calls = self.run_encode(self.hdr("hevc", "yuv420p10le"), fail_first=True)
        self.assertEqual(mode, "CPU-tonemap")
        self.assertIn("tonemap=tonemap=hable", calls[1][calls[1].index("-vf") + 1])


class VerifyOutputTest(unittest.TestCase):
    def verify(self, stream):
        from media_transcoder import core
        outs = [mock.Mock(stdout="5400.0\n"),
                mock.Mock(stdout=json.dumps({"streams": [stream]}))]
        with mock.patch.object(core, "run", side_effect=outs):
            core.verify_output("/x.mp4", 5400.0)

    def test_h264_with_leftover_hdr_side_data_passes(self):
        # ffprobe csv printed "h264,," for this and the job was failed
        self.verify({"codec_name": "h264", "color_transfer": "bt709",
                     "side_data_list": [{"side_data_type": "Mastering display metadata"},
                                        {"side_data_type": "Content light level metadata"}]})

    def test_wrong_codec_fails(self):
        with self.assertRaisesRegex(RuntimeError, "expected h264"):
            self.verify({"codec_name": "hevc"})

    def test_still_hdr_fails(self):
        with self.assertRaisesRegex(RuntimeError, "still HDR"):
            self.verify({"codec_name": "h264", "color_transfer": "smpte2084"})


class InstallTest(unittest.TestCase):
    """Fake media host: a dict of path -> bytes, driven by the ssh/scp commands."""

    def run_job(self, source, files):
        import shlex

        from media_transcoder import core
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        def fake_ssh(cmd):
            argv = shlex.split(cmd)
            rc = 0
            if argv[0] == "test":
                rc = 0 if argv[2] in files else 1
            elif argv[0] == "stat":
                return mock.Mock(returncode=0, stdout=str(len(files.get(argv[-1], b""))), stderr="")
            elif argv[0] == "mv":
                files[argv[-1]] = files.pop(argv[-2])
            elif argv[0] == "rm":
                files.pop(argv[-1], None)
            return mock.Mock(returncode=rc, stdout="", stderr="")

        def fake_run(cmd, **_):
            if cmd[0] == "scp":
                with open(cmd[-2], "rb") as f:
                    files[cmd[-1].split(":", 1)[1]] = f.read()
            return mock.Mock(returncode=0, stdout="", stderr="")

        def fake_encode(_src, _streams, local, seek=False):
            with open(local, "wb") as f:
                f.write(b"NEW")
            return "NVIDIA"
        with (mock.patch.object(core, "ssh", side_effect=fake_ssh),
              mock.patch.object(core, "run", side_effect=fake_run),
              mock.patch.object(core, "ffprobe_remote", return_value={
                  "format": {"format_name": "mov,mp4", "duration": "10"}, "streams": []}),
              mock.patch.object(core, "encode", side_effect=fake_encode),
              mock.patch.object(core, "verify_output"), mock.patch.object(core, "log"),
              mock.patch.object(core, "STAGE", tmp.name)):
            job = {"source": source, "extract_subs": False, "refresh": False}
            core.process_job(job)
        return job

    def test_mp4_source_is_replaced_in_place_not_deleted(self):
        files = {"/m/S/x.mp4": b"OLD"}
        job = self.run_job("/m/S/x.mp4", files)
        self.assertEqual(files, {"/m/S/x.mp4": b"NEW"})
        self.assertTrue(job["result_info"]["replaced"])

    def test_mkv_source_is_removed_after_the_mp4_lands(self):
        files = {"/m/S/x.mkv": b"OLD"}
        self.run_job("/m/S/x.mkv", files)
        self.assertEqual(files, {"/m/S/x.mp4": b"NEW"})


class SeekTest(unittest.TestCase):
    def test_mp4_and_mov_are_read_over_sftp(self):
        from media_transcoder import core
        self.assertTrue(core.needs_seek({"format_name": "mov,mp4,m4a,3gp,3g2,mj2"}))
        self.assertFalse(core.needs_seek({"format_name": "matroska,webm"}))

    def test_seek_replaces_the_pipe_with_an_sftp_url(self):
        from media_transcoder import core
        with mock.patch.object(core, "run") as run, mock.patch.object(core, "HOST", "u@h"):
            core.pipe_ffmpeg(["-i", "pipe:0", "out.mp4"], "/m/a b.mp4", seek=True)
        self.assertIn("sftp://u@h/m/a b.mp4", run.call_args[0][0])

    def test_ff_error_keeps_the_first_error(self):
        from media_transcoder import core
        err = "cause\nsecond\nmiddle\nmore\nFunction not implemented"
        self.assertEqual(core.ff_error(err), "cause | second | ... | Function not implemented")


if __name__ == "__main__":
    unittest.main()
