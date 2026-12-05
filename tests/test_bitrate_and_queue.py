from navigation_fixtures import clpi as make_clpi, mpls as make_mpls
import argparse
import contextlib
import base64
import io
import os
import subprocess
import json
import threading
import unittest
import zipfile
import zlib
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from bd2hevc_app import core as bd
from bd2hevc_app import bdj, bitrate, config, diagnostics, encoding, libbluray_record, muxing, navigation, output, presets, progress, queueing, repair, scan, tools, uhd, validation


class ModuleSplitTests(unittest.TestCase):
    def test_default_deinterlace_plan_filters_only_interlaced_reencoded_clips(self) -> None:
        parser = bd.build_parser()
        for command in ("auto", "start", "queue", "clips", "scan", "convert"):
            with self.subTest(command=command):
                args = parser.parse_args([command, "Disc"])
                self.assertEqual(args.deinterlace, "auto")
        clips = [
            {"file": "00001.m2ts", "action": "reencode", "video": {"field_order": "tt"}},
            {"file": "00002.m2ts", "action": "reencode", "video": {"field_order": "progressive"}},
            {"file": "00003.m2ts", "action": "copy", "video": {"field_order": "tt"}},
        ]
        report = bd.apply_deinterlace_plan(clips, parser.parse_args(["auto", "Disc"]))
        self.assertEqual(report["matched_count"], 1)
        self.assertTrue(clips[0]["video"]["postprocess"]["deinterlace"]["enabled"])
        self.assertNotIn("postprocess", clips[1]["video"])
        self.assertNotIn("postprocess", clips[2]["video"])

    def test_queued_deinterlace_modes_survive_command_round_trip(self) -> None:
        parser = bd.build_parser()
        for mode in ("auto", "off", "force"):
            with self.subTest(mode=mode):
                flags = [] if mode == "auto" else ["--deinterlace", mode]
                args = parser.parse_args(["start", "Disc", *flags])
                command = bd.auto_command_for_job(args, Path("out"), Path("report.json"))
                index = command.index("--deinterlace")
                self.assertEqual(command[index + 1], mode)
                replay = parser.parse_args(command[command.index("auto"):])
                self.assertEqual(replay.deinterlace, mode)

    def test_saved_deinterlace_modes_and_explicit_overrides(self) -> None:
        parser = bd.build_parser()
        with TemporaryDirectory() as temp, mock.patch.dict(os.environ, {presets.PRESET_DIR_ENV: temp}):
            for mode in ("auto", "off"):
                flags = [] if mode == "auto" else ["--deinterlace", mode]
                args = parser.parse_args(["preset", "save", mode, *flags])
                data = presets.preset_data_from_args(args)
                self.assertEqual(data["deinterlace"], mode)
                (Path(temp) / f"{mode}.json").write_text(json.dumps(data))
                loaded = parser.parse_args(["auto", "Disc", "--preset", mode])
                bd.apply_named_preset_to_args(loaded)
                self.assertEqual(loaded.deinterlace, mode)
                other = "off" if mode == "auto" else "auto"
                explicit = parser.parse_args(["auto", "Disc", "--preset", mode, "--deinterlace", other])
                bd.apply_named_preset_to_args(explicit)
                self.assertEqual(explicit.deinterlace, other)

    def test_queue_generated_names_preserve_source_case_and_allow_tags_off(self) -> None:
        parser = bd.build_parser()
        source = Path("Star Trek TNG - Season 1, Disc 1")

        tagged = parser.parse_args(["queue", str(source), "--output-dir", "converted"])
        untagged = parser.parse_args(
            ["queue", str(source), "--output-dir", "converted", "--no-output-tags"]
        )

        self.assertEqual(
            bd.queue_output_for(source, tagged).name,
            "Star Trek TNG - Season 1, Disc 1 (BD) (UHD converted)",
        )
        self.assertEqual(bd.queue_output_for(source, untagged).name, source.name)

    def test_cli_help_points_to_command_specific_examples(self) -> None:
        parser = bd.build_parser()
        help_text = parser.format_help()

        self.assertIn("Command help:", help_text)
        self.assertIn("py bd2hevc.py <command> --help", help_text)
        self.assertIn("py bd2hevc.py queue --help", help_text)
        self.assertIn('py bd2hevc.py clips "BD backups', help_text)
        self.assertIn("py bd2hevc.py preset list", help_text)

        with io.StringIO() as buffer, contextlib.redirect_stdout(buffer):
            with self.assertRaises(SystemExit) as raised:
                parser.parse_args(["queue", "--help"])
            queue_help = buffer.getvalue()

        self.assertEqual(raised.exception.code, 0)
        self.assertIn("Examples:", queue_help)
        self.assertIn('Examples:\n  py bd2hevc.py queue "BD backups', queue_help)
        self.assertIn('py bd2hevc.py queue "BD backups', queue_help)

        with io.StringIO() as buffer, contextlib.redirect_stdout(buffer):
            with self.assertRaises(SystemExit) as raised:
                parser.parse_args(["clips", "--help"])
            clips_help = buffer.getvalue()

        self.assertEqual(raised.exception.code, 0)
        self.assertIn("--quality", clips_help)
        self.assertIn("--preset", clips_help)
        self.assertIn("--preset-file", clips_help)
        self.assertIn("--top-n-quality", clips_help)
        self.assertIn("--clip-quality", clips_help)
        self.assertIn("--keep-source-padding", clips_help)
        self.assertIn("--deinterlace", clips_help)

        with io.StringIO() as buffer, contextlib.redirect_stdout(buffer):
            with self.assertRaises(SystemExit) as raised:
                parser.parse_args(["preset", "--help"])
            preset_help = buffer.getvalue()

        self.assertEqual(raised.exception.code, 0)
        self.assertIn("preset save", preset_help)

    def test_public_modules_import_core_helpers(self) -> None:
        self.assertEqual(config.VERSION, bd.VERSION)
        self.assertIs(bitrate.equivalent_hevc_bitrate, bd.equivalent_hevc_bitrate)
        self.assertIs(tools.discover_tools, bd.discover_tools)
        self.assertIs(scan.inspect_clip, bd.inspect_clip)
        self.assertIs(validation.validate_clip, bd.validate_clip)
        self.assertIs(output.copy_disc_tree_skipping_reencoded_streams, bd.copy_disc_tree_skipping_reencoded_streams)
        self.assertIs(progress.progress_event, bd.progress_event)
        self.assertIs(presets.apply_named_preset_to_args, bd.apply_named_preset_to_args)
        self.assertIs(queueing.job_paths, bd.job_paths)
        self.assertIs(queueing.cmd_status, bd.cmd_status)
        self.assertIs(bdj.patch_known_bdj_compatibility, bd.patch_known_bdj_compatibility)
        self.assertIs(bdj.patch_bluray_vlc_menu, bd.patch_bluray_vlc_menu)
        self.assertIs(encoding.encode_to_hevc_m2ts, bd.encode_to_hevc_m2ts)
        self.assertIs(muxing.author_m2ts_split, bd.author_m2ts_split)
        self.assertIs(muxing.write_tsmuxer_meta, bd.write_tsmuxer_meta)
        self.assertIs(navigation.patch_navigation_for_hevc, bd.patch_navigation_for_hevc)
        self.assertIs(navigation.restore_source_clpi, bd.restore_source_clpi)
        self.assertIs(repair.select_output_repair_clips, bd.select_output_repair_clips)
        self.assertIs(repair.reencode_replacement_clip, bd.reencode_replacement_clip)
        self.assertIs(uhd.ensure_uhd_backup_structure, bd.ensure_uhd_backup_structure)
        self.assertIs(progress.fit_terminal_line, bd.fit_terminal_line)
        self.assertIs(diagnostics.cmd_diagnose, bd.cmd_diagnose)
        self.assertIs(libbluray_record.create_libbluray_recording, bd.create_libbluray_recording)
        self.assertIs(libbluray_record.isolated_bdj_storage_env, bd.isolated_bdj_storage_env)
        self.assertIs(libbluray_record.libbluray_debug_env, bd.libbluray_debug_env)

    def test_diagnose_help_is_available(self) -> None:
        parser = bd.build_parser()
        with io.StringIO() as buffer, contextlib.redirect_stdout(buffer):
            with self.assertRaises(SystemExit) as raised:
                parser.parse_args(["diagnose", "--help"])
            diagnose_help = buffer.getvalue()

        self.assertEqual(raised.exception.code, 0)
        self.assertIn("Create a shareable diagnostic zip", diagnose_help)
        self.assertIn('py bd2hevc.py diagnose "Converted UHD-BD', diagnose_help)
        self.assertIn("Default 5000", diagnose_help)

    def test_repair_compact_audio_help_and_dry_run_are_public(self) -> None:
        parser = bd.build_parser()
        with io.StringIO() as buffer, contextlib.redirect_stdout(buffer):
            with self.assertRaises(SystemExit) as raised:
                parser.parse_args(["repair-compact-audio", "--help"])
            help_text = buffer.getvalue()

        self.assertEqual(raised.exception.code, 0)
        self.assertIn("original source backup is not required", help_text.lower())
        self.assertIn("--clips", help_text)
        self.assertIn("--dry-run", help_text)
        self.assertIn("--require-makemkv", help_text)

        with TemporaryDirectory() as temp:
            root = Path(temp)
            stream = root / "BDMV" / "STREAM"
            stream.mkdir(parents=True)
            clip_path = stream / "00004.m2ts"
            clip_path.write_bytes(b"test")
            clip = {
                "file": clip_path.name,
                "path": str(clip_path),
                "duration": 8.0,
                "video": {"codec_name": "h264"},
                "audio": [{"codec_name": "pcm_bluray", "channels": 2, "bit_rate": "2304000"}],
                "subtitles": [],
            }
            args = parser.parse_args(["repair-compact-audio", str(root), "--dry-run", "--json"])
            with mock.patch.object(bd, "discover_tools", return_value={"ffmpeg": "ffmpeg", "ffprobe": "ffprobe", "tsmuxer": "tsmuxer"}), mock.patch.object(
                bd, "scan_disc", return_value={"clips": [clip]}
            ), io.StringIO() as buffer, contextlib.redirect_stdout(buffer):
                result = args.func(args)
                payload = json.loads(buffer.getvalue())

        self.assertEqual(result, 0)
        self.assertEqual(payload["selected_count"], 1)
        self.assertEqual(payload["selected"][0]["file"], "00004.m2ts")
        self.assertIn("pcm_bluray", payload["selected"][0]["reasons"][0])

    def test_repair_compact_audio_clip_limit_probes_only_requested_files(self) -> None:
        parser = bd.build_parser()
        with TemporaryDirectory() as temp:
            root = Path(temp)
            stream = root / "BDMV" / "STREAM"
            stream.mkdir(parents=True)
            clip_path = stream / "00004.m2ts"
            clip_path.write_bytes(b"test")
            clip = {
                "file": clip_path.name,
                "path": str(clip_path),
                "duration": 8.0,
                "video": {"codec_name": "h264"},
                "audio": [{"codec_name": "pcm_bluray", "channels": 2, "bit_rate": "2304000"}],
                "subtitles": [],
            }
            args = parser.parse_args(["repair-compact-audio", str(root), "--clips", "00004", "--dry-run", "--json"])
            with mock.patch.object(bd, "discover_tools", return_value={"ffmpeg": "ffmpeg", "ffprobe": "ffprobe", "tsmuxer": "tsmuxer"}), mock.patch.object(
                bd, "inspect_clip", return_value=clip
            ) as inspect, mock.patch.object(bd, "scan_disc", side_effect=AssertionError("full scan should not run")), io.StringIO() as buffer, contextlib.redirect_stdout(buffer):
                result = args.func(args)
                payload = json.loads(buffer.getvalue())
            expected_clip_path = clip_path.resolve()

        self.assertEqual(result, 0)
        self.assertEqual(payload["scan_scope"], "requested-clips")
        self.assertEqual(payload["scanned_clips"], 1)
        inspect.assert_called_once_with(expected_clip_path, mock.ANY, accurate_video_bitrate=False)

    def test_record_libbluray_help_and_command_builder(self) -> None:
        parser = bd.build_parser()
        with io.StringIO() as buffer, contextlib.redirect_stdout(buffer):
            with self.assertRaises(SystemExit) as raised:
                parser.parse_args(["record-libbluray", "--help"])
            record_help = buffer.getvalue()

        self.assertEqual(raised.exception.code, 0)
        self.assertIn("Open VLC visibly", record_help)
        self.assertIn("--region", record_help)
        self.assertIn("--duration", record_help)
        self.assertIn("--isolated-bdj-storage", record_help)
        self.assertIn("--libbluray-debug-mask", record_help)

        with TemporaryDirectory() as temp:
            root = Path(temp) / "Movie" / "BDMV"
            root.mkdir(parents=True)
            log = Path(temp) / "vlc.log"
            cmd = libbluray_record.build_vlc_libbluray_record_command(
                vlc="vlc",
                root=root,
                log_path=log,
                region="a",
                verbose_level=3,
            )

        self.assertIn("--bluray-menu", cmd)
        self.assertIn("--file-logging", cmd)
        self.assertIn("--no-video-title-show", cmd)
        self.assertIn("--bluray-region=A", cmd)
        self.assertTrue(any(item.startswith("--logfile=") for item in cmd))
        self.assertTrue(cmd[-1].startswith("bluray:///"))

        parsed = parser.parse_args(["record-libbluray", "Disc", "--libbluray-debug-mask"])
        self.assertEqual(parsed.libbluray_debug_mask, "0x3e940")
        parsed = parser.parse_args(["record-libbluray", "Disc", "--libbluray-debug-mask", "0x2140"])
        self.assertEqual(parsed.libbluray_debug_mask, "0x2140")

    def test_isolated_bdj_storage_env(self) -> None:
        with TemporaryDirectory() as temp:
            base = Path(temp) / "storage"
            env = libbluray_record.isolated_bdj_storage_env(base, "Movie: Disc")

            self.assertIn("LIBBLURAY_CACHE_ROOT", env)
            self.assertIn("LIBBLURAY_PERSISTENT_ROOT", env)
            self.assertTrue(Path(env["LIBBLURAY_CACHE_ROOT"]).exists())
            self.assertTrue(Path(env["LIBBLURAY_PERSISTENT_ROOT"]).exists())
            self.assertIn("Movie_Disc", env["LIBBLURAY_CACHE_ROOT"])

            dry = libbluray_record.isolated_bdj_storage_env(base / "dry", "Dry Disc", create=False)
            self.assertFalse(Path(dry["LIBBLURAY_CACHE_ROOT"]).exists())

    def test_libbluray_debug_env(self) -> None:
        with TemporaryDirectory() as temp:
            log = Path(temp) / "bd.log"
            env = libbluray_record.libbluray_debug_env(log, "0x3e940")

        self.assertEqual(env["BD_DEBUG_FILE"], str(log.resolve()))
        self.assertEqual(env["BD_DEBUG_MASK"], "0x3e940")

    def test_clip_list_shows_source_and_planned_output_codec(self) -> None:
        clips = [
            {"file": "00001.m2ts", "action": "reencode", "duration": 60.0, "video": {"codec_name": "h264", "source_video_bitrate_mbps": 18.2, "target_hevc": {"mode": "balanced", "target_mbps": 9.8}}},
            {"file": "00002.m2ts", "action": "copy", "duration": 5.0, "video": {"codec_name": "mpeg2video", "source_video_bitrate_mbps": 4.0}},
        ]

        rows = bd.clip_list_rows(clips, sort="file")

        self.assertEqual(rows[0]["source_codec"], "h264")
        self.assertEqual(rows[0]["planned_codec"], "hevc")
        self.assertEqual(rows[1]["source_codec"], "mpeg2video")
        self.assertEqual(rows[1]["planned_codec"], "mpeg2video")

        with io.StringIO() as buffer, contextlib.redirect_stdout(buffer):
            bd.print_clip_list(rows)
            table = buffer.getvalue()

        self.assertIn("source", table)
        self.assertIn("output", table)
        self.assertIn("h264", table)
        self.assertIn("hevc", table)

    def test_watch_lines_are_truncated_to_terminal_width(self) -> None:
        line = "Log: " + ("x" * 120)
        fitted = progress.fit_terminal_line(line, 40)
        self.assertLessEqual(len(fitted), 40)
        self.assertTrue(fitted.endswith("..."))

    def test_progress_markers_after_carriage_returns_are_counted(self) -> None:
        with TemporaryDirectory() as temp:
            log = Path(temp) / "job.log"
            log.write_text(
                "frame= 100 time=00:00:04.00    \rBD2HEVC_PROGRESS validate-done 00000.m2ts\r\n"
                "frame= 200 time=00:00:08.00    \rBD2HEVC_PROGRESS validate-done 00001.m2ts\r\n",
                encoding="utf-8",
            )
            state = progress.latest_log_progress(log)
            self.assertEqual(state["done_files"], ["00000.m2ts", "00001.m2ts"])

    def test_ffmpeg_carriage_return_stats_update_current_encode_time(self) -> None:
        with TemporaryDirectory() as temp:
            log = Path(temp) / "job.log"
            log.write_text(
                "BD2HEVC_PROGRESS encode-start 00001.m2ts\r"
                "frame= 100 time=00:00:04.00 speed=8.0x\r"
                "frame= 200 time=00:00:08.00 speed=9.0x\r",
                encoding="utf-8",
            )

            state = progress.latest_log_progress(log)

        self.assertEqual(state["encode_file"], "00001.m2ts")
        self.assertEqual(state["encode_seconds"], 8.0)
        self.assertEqual(state["encode_speed"], "9.0x")

    def test_top_progress_tracks_encoding_not_active_mux(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            plan = root / "plan.json"
            log = root / "job.log"
            plan.write_text(
                json.dumps(
                    {
                        "reencode_clips": [
                            {"file": "00001.m2ts", "duration": 100.0},
                            {"file": "00002.m2ts", "duration": 100.0},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            log.write_text(
                "\n".join(
                    [
                        "BD2HEVC_PROGRESS encode-start 00001.m2ts",
                        "frame= 100 time=00:01:40.00 speed=4.0x",
                        "BD2HEVC_PROGRESS encode-done 00001.m2ts",
                        "BD2HEVC_PROGRESS mux-start 00001.m2ts",
                        "10.0% complete",
                        "BD2HEVC_PROGRESS encode-start 00002.m2ts",
                        "frame= 100 time=00:00:20.00 speed=3.0x",
                    ]
                ),
                encoding="utf-8",
            )
            args = argparse.Namespace(target=str(root / "out"), plan=str(plan), log=str(log), width=32, watch=0)

            lines = progress.progress_lines(args, inspect_outputs=False)

        self.assertIn("60.0% encoded", lines[0])
        self.assertIn("encoded clips: 1/2 complete", lines[1])
        self.assertTrue(any("muxing:" in line and "10.0%" in line for line in lines))

    def test_progress_reports_audio_as_parallel_side_work(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            plan = root / "plan.json"
            log = root / "job.log"
            plan.write_text(
                json.dumps({"reencode_clips": [{"file": "00001.m2ts", "duration": 120.0}, {"file": "00002.m2ts", "duration": 120.0}]}),
                encoding="utf-8",
            )
            log.write_text(
                "\n".join(
                    [
                        "BD2HEVC_PROGRESS encode-start 00001.m2ts",
                        "frame= 100 time=00:02:00.00 speed=4.0x",
                        "BD2HEVC_PROGRESS encode-done 00001.m2ts",
                        "BD2HEVC_PROGRESS audio-start 00001.m2ts",
                        "size= 1000KiB time=00:00:30.00 bitrate=256.0kbits/s speed=40.0x",
                        "BD2HEVC_PROGRESS encode-start 00002.m2ts",
                        "frame= 100 time=00:00:24.00 speed=3.0x",
                    ]
                ),
                encoding="utf-8",
            )
            args = argparse.Namespace(target=str(root / "out"), plan=str(plan), log=str(log), width=32, watch=0)

            lines = progress.progress_lines(args, inspect_outputs=False)

        self.assertIn("60.0% encoded", lines[0])
        self.assertIn("stage: audio + encoding", lines[0])
        self.assertTrue(any(line.startswith("audio:") and "25.0%" in line for line in lines))
        self.assertTrue(any(line.startswith("encoding:") and "20.0%" in line for line in lines))

    def test_progress_keeps_audio_speed_out_of_encode_speed(self) -> None:
        with TemporaryDirectory() as temp:
            log = Path(temp) / "job.log"
            log.write_text(
                "\n".join(
                    [
                        "BD2HEVC_PROGRESS encode-start 00001.m2ts",
                        "frame= 100 time=00:00:10.00 speed=3.0x",
                        "BD2HEVC_PROGRESS audio-start 00001.m2ts",
                        "size= 1000KiB time=00:01:00.00 bitrate=256.0kbits/s speed=50.0x",
                    ]
                ),
                encoding="utf-8",
            )

            state = progress.latest_log_progress(log)

        self.assertEqual(state["encode_speed"], "3.0x")
        self.assertEqual(state["audio_speed"], "50.0x")


class BDJCompatibilityPatchTests(unittest.TestCase):
    def _disc_root(self, temp: str) -> Path:
        root = Path(temp) / "Disc"
        (root / "BDMV").mkdir(parents=True)
        return root

    def test_known_bdj_auto_patch_selects_applicable_vlc_fixes(self) -> None:
        cases = [
            (True, False, ["music-jukebox-queued-state"]),
            (False, True, ["topmenu-mark-zero-on-return"]),
            (True, True, ["music-jukebox-queued-state", "topmenu-mark-zero-on-return"]),
        ]

        for music_match, topmenu_match, expected_fixes in cases:
            with self.subTest(expected_fixes=expected_fixes), TemporaryDirectory() as temp:
                root = self._disc_root(temp)
                patch_report = {"patch": "vlc-menu", "patched": True, "jars": []}
                with (
                    mock.patch.object(bdj, "should_apply_music_jukebox_vlc_patch", return_value=music_match),
                    mock.patch.object(bdj, "should_apply_hscene_menu_vlc_patch", return_value=topmenu_match),
                    mock.patch.object(bdj, "patch_bluray_vlc_menu", return_value=patch_report) as patcher,
                ):
                    report = bdj.patch_known_bdj_compatibility(root)

                patcher.assert_called_once_with(root.resolve(), fixes=expected_fixes, backup=True)
                self.assertEqual(report["patches"], [patch_report])
                self.assertTrue(report["patched"])

    def test_known_bdj_auto_patch_skips_when_no_vlc_fix_matches(self) -> None:
        with TemporaryDirectory() as temp:
            root = self._disc_root(temp)
            with (
                mock.patch.object(bdj, "should_apply_music_jukebox_vlc_patch", return_value=False),
                mock.patch.object(bdj, "should_apply_hscene_menu_vlc_patch", return_value=False),
                mock.patch.object(bdj, "patch_bluray_vlc_menu") as patcher,
            ):
                report = bdj.patch_known_bdj_compatibility(root)

        patcher.assert_not_called()
        self.assertEqual(report["patches"], [])
        self.assertFalse(report["patched"])

    def test_music_jukebox_signature_requires_all_playlist_persistence_patch_points(self) -> None:
        with TemporaryDirectory() as temp:
            jar = Path(temp) / "00000.jar"
            with zipfile.ZipFile(jar, "w") as zf:
                zf.writestr("com/wb/bdj/menu/MusicJukeboxButtonHelper.class", b"helper")
                zf.writestr("com/wb/bdj/menu/be.class", b"menu")
                zf.writestr("com/wb/bdj/menu/k.class", b"group")
                zf.writestr("com/wb/bdj/controller/MusicJukeboxState.class", b"state")
                zf.writestr("com/wb/bdj/controller/b.class", b"timer")
            with (
                mock.patch.object(bdj, "patch_music_jukebox_button_queues_state", return_value=(b"helper", {"matches": 1})),
                mock.patch.object(bdj, "patch_music_jukebox_button_keeps_playlist_group_separate", return_value=(b"menu", {"matches": 1})),
                mock.patch.object(bdj, "patch_music_jukebox_group_restores_authored_position", return_value=(b"group", {"matches": 1})),
                mock.patch.object(bdj, "patch_music_jukebox_state_restores_default_focus", return_value=(b"state", {"matches": 1})),
                mock.patch.object(bdj, "patch_music_jukebox_state_uses_current_menu_component", return_value=(b"state", {"matches": 1})),
                mock.patch.object(bdj, "patch_music_jukebox_state_resets_overlay_before_redraw", return_value=(b"state", {"matches": 1})),
                mock.patch.object(bdj, "patch_music_jukebox_state_schedules_entry_redraw", return_value=(b"state", {"matches": 1})),
                mock.patch.object(bdj, "patch_music_jukebox_idle_timer_keeps_playlist_visible", return_value=(b"timer", {"matches": 1})),
                mock.patch.object(bdj, "patch_music_jukebox_idle_timer_restores_graphics_lookup", return_value=(b"timer", {"matches": 1})),
                mock.patch.object(bdj, "patch_music_jukebox_idle_timer_draws_incoming_playlist", return_value=(b"timer", {"matches": 1})),
                mock.patch.object(bdj, "patch_music_jukebox_idle_timer_restores_group_geometry", return_value=(b"timer", {"matches": 1})),
                mock.patch.object(bdj, "patch_music_jukebox_idle_timer_repeats_playlist_redraw", return_value=(b"timer", {"matches": 1})),
            ):
                self.assertTrue(bdj.jar_has_music_jukebox_queued_state_signature(jar))

            with mock.patch.object(
                bdj,
                "patch_music_jukebox_button_queues_state",
                return_value=(b"helper", {"matches": 1}),
            ), mock.patch.object(
                bdj,
                "patch_music_jukebox_button_keeps_playlist_group_separate",
                return_value=(b"menu", {"matches": 1}),
            ), mock.patch.object(
                bdj,
                "patch_music_jukebox_group_restores_authored_position",
                return_value=(b"group", {"matches": 1}),
            ), mock.patch.object(
                bdj,
                "patch_music_jukebox_state_restores_default_focus",
                return_value=(b"state", {"matches": 0, "error": "missing state hook"}),
            ), mock.patch.object(
                bdj,
                "patch_music_jukebox_state_uses_current_menu_component",
                return_value=(b"state", {"matches": 1}),
            ), mock.patch.object(
                bdj,
                "patch_music_jukebox_state_resets_overlay_before_redraw",
                return_value=(b"state", {"matches": 1}),
            ), mock.patch.object(
                bdj,
                "patch_music_jukebox_state_schedules_entry_redraw",
                return_value=(b"state", {"matches": 1}),
            ), mock.patch.object(
                bdj,
                "patch_music_jukebox_idle_timer_keeps_playlist_visible",
                return_value=(b"timer", {"matches": 1}),
            ), mock.patch.object(
                bdj,
                "patch_music_jukebox_idle_timer_restores_graphics_lookup",
                return_value=(b"timer", {"matches": 1}),
            ), mock.patch.object(
                bdj,
                "patch_music_jukebox_idle_timer_draws_incoming_playlist",
                return_value=(b"timer", {"matches": 1}),
            ), mock.patch.object(
                bdj,
                "patch_music_jukebox_idle_timer_restores_group_geometry",
                return_value=(b"timer", {"matches": 1}),
            ), mock.patch.object(
                bdj,
                "patch_music_jukebox_idle_timer_repeats_playlist_redraw",
                return_value=(b"timer", {"matches": 1}),
            ):
                self.assertFalse(bdj.jar_has_music_jukebox_queued_state_signature(jar))

            missing_state = Path(temp) / "missing-state.jar"
            with zipfile.ZipFile(missing_state, "w") as zf:
                zf.writestr("com/wb/bdj/menu/MusicJukeboxButtonHelper.class", b"helper")
            self.assertFalse(bdj.jar_has_music_jukebox_queued_state_signature(missing_state))

            missing_timer = Path(temp) / "missing-timer.jar"
            with zipfile.ZipFile(missing_timer, "w") as zf:
                zf.writestr("com/wb/bdj/menu/MusicJukeboxButtonHelper.class", b"helper")
                zf.writestr("com/wb/bdj/menu/be.class", b"menu")
                zf.writestr("com/wb/bdj/controller/MusicJukeboxState.class", b"state")
            self.assertFalse(bdj.jar_has_music_jukebox_queued_state_signature(missing_timer))

    def test_music_jukebox_helper_queues_state_before_drawing_and_focus(self) -> None:
        data = b"synthetic-class"
        captured: dict[str, object] = {}

        def capture_replacement(class_data: bytes, **kwargs: object) -> tuple[bytes, dict[str, object]]:
            captured.update(kwargs)
            return class_data, {"matches": 1, "already_patched": False}

        with (
            mock.patch.object(bdj, "parse_constant_pool", return_value=([], 0)),
            mock.patch.object(bdj, "find_cp_methodref", side_effect=[1, 2]),
            mock.patch.object(bdj, "find_cp_fieldref", side_effect=[3, 4, 5]),
            mock.patch.object(bdj, "find_cp_class", return_value=6),
            mock.patch.object(bdj, "find_cp_interface_methodref", return_value=7),
            mock.patch.object(
                bdj,
                "add_cp_interface_methodref",
                side_effect=[(data, 8), (data, 9), (data, 10), (data, 11)],
            ),
            mock.patch.object(bdj, "add_cp_methodref", return_value=(data, 12)),
            mock.patch.object(bdj, "replace_in_method_code_resized", side_effect=capture_replacement),
        ):
            _, report = bdj.patch_music_jukebox_button_queues_state(data)

        replacement = captured["new"]
        self.assertIsInstance(replacement, bytes)
        add_menu_call = b"\xb9\x00\x07\x02\x00"
        focus_call = b"\xb9\x00\x09\x02\x00"
        queued_state_call = b"\xb9\x00\x08\x03\x00"
        self.assertLess(replacement.index(queued_state_call), replacement.index(add_menu_call))
        self.assertLess(replacement.index(add_menu_call), replacement.index(focus_call))
        self.assertEqual(report["matches"], 1)

    def test_music_jukebox_button_keeps_original_group_layer_separate(self) -> None:
        separate_constructor_tail = b"\xb5\x00\x02\xb1"
        data = b"prefix" + separate_constructor_tail + b"suffix"
        with (
            mock.patch.object(bdj, "parse_constant_pool", return_value=([], 0)),
            mock.patch.object(bdj, "find_cp_fieldref", side_effect=[1, 2]),
        ):
            patched, report = bdj.patch_music_jukebox_button_keeps_playlist_group_separate(data)

        self.assertEqual(patched, data)
        self.assertTrue(report["already_patched"])
        self.assertEqual(report["matches"], 0)

    def test_music_jukebox_idle_timer_keeps_playlist_visible(self) -> None:
        data = b"synthetic-timer-class"
        captured: dict[str, object] = {}

        def capture_replacement(class_data: bytes, **kwargs: object) -> tuple[bytes, dict[str, object]]:
            captured.update(kwargs)
            return class_data, {"matches": 1, "already_patched": False}

        with (
            mock.patch.object(bdj, "parse_constant_pool", return_value=([], 0)),
            mock.patch.object(bdj, "find_cp_class", return_value=1),
            mock.patch.object(bdj, "find_cp_methodref", side_effect=[2, 5, 3, 4]),
            mock.patch.object(bdj, "replace_in_method_code", side_effect=capture_replacement),
        ):
            _, report = bdj.patch_music_jukebox_idle_timer_keeps_playlist_visible(data)

        self.assertEqual(captured["method_name"], "run")
        self.assertEqual(captured["old"], b"\x2b\xc0\x00\x01\x03\xb6\x00\x02")
        self.assertEqual(captured["new"], b"\x2b\xc0\x00\x01\x04\xb6\x00\x02")
        self.assertEqual(report["matches"], 1)

    def test_music_jukebox_state_uses_current_menu_component(self) -> None:
        data = b"synthetic-timer-class"
        captured: dict[str, object] = {}

        def capture_replacement(class_data: bytes, **kwargs: object) -> tuple[bytes, dict[str, object]]:
            captured.update(kwargs)
            return class_data, {"matches": 1, "already_patched": False}

        with (
            mock.patch.object(bdj, "parse_constant_pool", return_value=([], 0)),
            mock.patch.object(bdj, "find_cp_methodref", side_effect=[13, 5, 7, 9, 11]),
            mock.patch.object(bdj, "find_cp_fieldref", side_effect=[1, 3, 1, 3]),
            mock.patch.object(bdj, "add_cp_methodref", return_value=(data, 13)),
            mock.patch.object(bdj, "replace_in_method_code_resized", side_effect=capture_replacement),
        ):
            _, report = bdj.patch_music_jukebox_state_uses_current_menu_component(data)

        self.assertEqual(captured["method_name"], "c")
        self.assertEqual(
            captured["old"],
            b"\x2a\xb4\x00\x03\xb6\x00\x05\xb6\x00\x0b\xc7\x00\x17"
            b"\x2a\xb4\x00\x03\xb6\x00\x05\xb6\x00\x09"
            b"\x2a\xb4\x00\x03\xb6\x00\x05\xb6\x00\x07"
            b"\x2a\xb4\x00\x03\xb6\x00\x05\xb0",
        )
        self.assertEqual(
            captured["new"],
            b"\xb8\x00\x0d\xb0",
        )
        self.assertEqual(report["matches"], 1)

    def test_music_jukebox_timer_uses_group_geometry_reset_hook(self) -> None:
        data = b"synthetic-timer-class"
        captured: dict[str, object] = {}

        def capture_replacement(class_data: bytes, **kwargs: object) -> tuple[bytes, dict[str, object]]:
            captured.update(kwargs)
            return class_data, {"matches": 1, "already_patched": False}

        with (
            mock.patch.object(bdj, "parse_constant_pool", return_value=([], 0)),
            mock.patch.object(bdj, "find_cp_class", side_effect=[3, 3]),
            mock.patch.object(bdj, "find_cp_methodref", side_effect=[5, 5, 7]),
            mock.patch.object(bdj, "add_cp_methodref", return_value=(data, 7)),
            mock.patch.object(bdj, "replace_in_method_code", side_effect=capture_replacement),
        ):
            _, report = bdj.patch_music_jukebox_idle_timer_restores_group_geometry(data)

        self.assertEqual(captured["old"], b"\x2b\xc0\x00\x03\x04\xb6\x00\x05")
        self.assertEqual(captured["new"], b"\x2b\xc0\x00\x03\x04\xb6\x00\x07")
        self.assertEqual(report["matches"], 1)

    def test_music_jukebox_group_reset_restores_authored_position_and_visibility(self) -> None:
        data = b"synthetic-group-class"
        captured: dict[str, object] = {}

        def capture_replacement(class_data: bytes, **kwargs: object) -> tuple[bytes, dict[str, object]]:
            captured.update(kwargs)
            return class_data, {"matches": 1, "already_patched": False}

        with (
            mock.patch.object(bdj, "parse_constant_pool", return_value=([], 0)),
            mock.patch.object(bdj, "find_cp_fieldref", side_effect=[3, 5, 3, 5, 7, 9]),
            mock.patch.object(bdj, "find_cp_methodref", return_value=11),
            mock.patch.object(bdj, "add_cp_fieldref", side_effect=[(data, 7), (data, 9)]),
            mock.patch.object(bdj, "replace_in_method_code_resized", side_effect=capture_replacement),
        ):
            _, report = bdj.patch_music_jukebox_group_restores_authored_position(data)

        self.assertEqual(captured["method_name"], "e")
        self.assertEqual(captured["old"], b"\xb1")
        self.assertEqual(
            captured["new"],
            b"\x2a\x2a\xb4\x00\x07\xb5\x00\x03"
            b"\x2a\x2a\xb4\x00\x09\xb5\x00\x05"
            b"\x2a\x1b\xb6\x00\x0b\xb1",
        )
        self.assertEqual(captured["min_max_stack"], 2)
        self.assertEqual(report["matches"], 1)

    def test_music_jukebox_state_resets_overlay_before_redraw(self) -> None:
        data = b"synthetic-state-class"
        captured: dict[str, object] = {}

        def capture_replacement(class_data: bytes, **kwargs: object) -> tuple[bytes, dict[str, object]]:
            if kwargs["old"] != b"\x2a\x1f\xb5\x00\x05\xb1":
                return class_data, {"matches": 0, "already_patched": False}
            captured.update(kwargs)
            return class_data, {"matches": 1, "already_patched": False}

        with (
            mock.patch.object(bdj, "parse_constant_pool", return_value=([], 0)),
            mock.patch.object(bdj, "find_cp_fieldref", side_effect=[5, 3, 5]),
            mock.patch.object(bdj, "find_cp_methodref", side_effect=[7, 13, 9, 11]),
            mock.patch.object(
                bdj,
                "add_cp_methodref",
                side_effect=[(data, 7), (data, 9), (data, 11)],
            ),
            mock.patch.object(bdj, "replace_in_method_code_resized", side_effect=capture_replacement),
        ):
            _, report = bdj.patch_music_jukebox_state_resets_overlay_before_redraw(data)

        self.assertEqual(captured["method_name"], "a")
        self.assertEqual(captured["descriptor"], "(Lcom/wb/bdj/controller/MusicJukeboxState;J)V")
        self.assertEqual(captured["old"], b"\x2a\x1f\xb5\x00\x05\xb1")
        self.assertEqual(
            captured["new"],
            b"\x1f\x07\x85\x94\x9a\x00\x0f"
            b"\xb8\x00\x07\xb6\x00\x09"
            b"\xb8\x00\x07\xb6\x00\x0b"
            b"\x2a\x1f\xb5\x00\x05\xb1",
        )
        self.assertEqual(captured["min_max_stack"], 4)
        self.assertEqual(report["matches"], 1)

    def test_music_jukebox_state_schedules_entry_redraw(self) -> None:
        data = b"synthetic-state-class"
        long_1000 = {"tag": 5, "raw": b"\x05" + (1000).to_bytes(8, "big", signed=True)}
        captured: dict[str, object] = {}

        def capture_insertion(class_data: bytes, **kwargs: object) -> tuple[bytes, dict[str, object]]:
            captured.update(kwargs)
            return class_data, {"matches": 1, "already_patched": False}

        with (
            mock.patch.object(bdj, "parse_constant_pool", return_value=([None, long_1000], 0)),
            mock.patch.object(bdj, "find_cp_class", return_value=2),
            mock.patch.object(bdj, "find_cp_methodref", side_effect=[3, 4, 5]),
            mock.patch.object(bdj, "find_cp_fieldref", side_effect=[6, 7]),
            mock.patch.object(bdj, "insert_in_method_code", side_effect=capture_insertion),
        ):
            _, report = bdj.patch_music_jukebox_state_schedules_entry_redraw(data)

        self.assertEqual(captured["method_name"], "a")
        self.assertEqual(captured["marker"], b"\xb8\x00\x05")
        self.assertIn(b"\xbb\x00\x02", captured["insertion"])
        self.assertIn(b"\xb6\x00\x04", captured["insertion"])
        self.assertEqual(report["matches"], 1)

    def test_music_jukebox_idle_timer_repeats_playlist_redraw(self) -> None:
        data = b"synthetic-timer-class"
        long_ten = {"tag": 5, "raw": b"\x05" + (10).to_bytes(8, "big", signed=True)}
        replacements: list[dict[str, object]] = []

        def capture_replacement(class_data: bytes, **kwargs: object) -> tuple[bytes, dict[str, object]]:
            replacements.append(kwargs)
            return class_data, {"matches": 1, "already_patched": False}

        with (
            mock.patch.object(bdj, "parse_constant_pool", return_value=([None, long_ten], 0)),
            mock.patch.object(bdj, "find_cp_methodref", side_effect=[2, 4]),
            mock.patch.object(bdj, "find_cp_fieldref", return_value=3),
            mock.patch.object(bdj, "replace_in_method_code", side_effect=capture_replacement),
        ):
            _, report = bdj.patch_music_jukebox_idle_timer_repeats_playlist_redraw(data)

        self.assertEqual(len(replacements), 3)
        self.assertEqual(replacements[0]["old"], b"\x14\x00\x01")
        self.assertEqual(replacements[0]["new"], b"\x07\x85\x00")
        self.assertEqual(report["matches"], 1)

    def test_music_jukebox_timer_draws_incoming_hidden_playlist(self) -> None:
        original = zlib.decompress(
            base64.b64decode(
                "eNqVVFtT00AU/tYCMSFIgQIqXvBK2lBW8QaWq0XRWvQBRgfekpCpoWnCpKn45K/whfEH+OwMxo4PDr744I9yPNuKt9SZNjPn2823355zNid7vn3/9BkAx9NuNB9FwpKEZQn3JOQlrEi4L+GBhEcSChIey+jCRRndmFCQwFkB5wScF3BJwBUFPUgrkHBBwXGMK5BxWUBGgQJNgYozAq6qmEFWxRy4gBsCbgq4JeC2gLsq5nFdwB0VC7imYhFTKlaRU/EQkyqK0FWsYYphREsXLb/C90xubu/wiu3VuFnJMQzTwo7x0uDGXshXA2P3hWNViU9o6WcN3GKY1P7ca/leGPiuawd8rVZ1rEKtbJv+q/XQCO1cusCw2IH8d+y8X9n1PdsLKfh8xx5cwyvx9TBwvFKus4TplNn25QWhX25f38yuFjou33AqdrBhVMuNmLoWq0c5F6/E9EpDPaHFjxkvqEtH79K2xIaeOcdzwgV6z/vbNkO67YwZUjHHRploZpCZZBa5twzPsl1KrE23DKOtleZ/V0oMg/FEWpBmhWHgX9JpwdFmRpn0luzw6PuSu/gfyDDUohBH7N/FJJcUnnl0V4Kah3G6/yq1CYakuKA0O0Y2g2liZmk2Rh1AMP2Zjzid0T+gT5frSL5v9BaGJ8j+FL6mHiKEQeYAfXX0p8DevMVmJsLYc0GxOgbEeIATEVJN0WCE4aL+FUv6F8j7mNUPIUc4uQ8uZokIo2JsaocinDpEbx0j75AU1CYFUYxfueAHBnZQzQ=="
            )
        )
        patched, visible_report = bdj.patch_music_jukebox_idle_timer_keeps_playlist_visible(original)
        self.assertEqual(visible_report["matches"], 1)
        patched, graphics_report = bdj.patch_music_jukebox_idle_timer_restores_graphics_lookup(patched)
        self.assertTrue(graphics_report["matches"] == 1 or graphics_report["already_patched"])
        patched, incoming_report = bdj.patch_music_jukebox_idle_timer_draws_incoming_playlist(patched)
        self.assertEqual(incoming_report["matches"], 1)
        patched, repeat_report = bdj.patch_music_jukebox_idle_timer_repeats_playlist_redraw(patched)
        self.assertEqual(repeat_report["matches"], 1)

        entries, _ = bdj.parse_constant_pool(patched)
        playlist_menu_class = bdj.find_cp_class(entries, "com/wb/bdj/menu/k")
        is_visible = bdj.find_cp_methodref(entries, "com/wb/bdj/menu/k", "n", "()Z")
        self.assertIn(
            b"\x2b\xc0" + playlist_menu_class.to_bytes(2, "big")
            + b"\xb6" + is_visible.to_bytes(2, "big")
            + b"\x57\x00\x00",
            patched,
        )

        second, second_report = bdj.patch_music_jukebox_idle_timer_draws_incoming_playlist(patched)
        self.assertEqual(second, patched)
        self.assertTrue(second_report["already_patched"])

    def test_music_jukebox_menu_layer_patch_keeps_authored_group_separate(self) -> None:
        with TemporaryDirectory() as temp:
            prop = Path(temp) / "menu_base.prop"
            prop.write_text(
                "\n".join(
                    [
                        "the_music_revisited.class=com.wb.bdj.menu.MusicJukeboxButtonHelper,,music_jukebox,,,rock_is_dead",
                        "the_music_revisited.jukeboxMenuId=music_jukebox_popup",
                        "the_music_revisited.playlistMenuId=jukebox_group",
                        "music_jukebox_popup.name=MusicJukeboxPopup",
                        "music_jukebox_popup.type=Menu",
                        "music_jukebox_popup.children=jukebox_header_text,jukebox_exit,jukebox_group",
                        "jukebox_group.name=MusicJukeboxGroup",
                        "jukebox_group.type=RadioGroup",
                        "jukebox_group.children=jukebox_song01,jukebox_song02",
                    ]
                )
                + "\n",
                encoding="ISO-8859-1",
            )

            report = bdj.patch_music_jukebox_menu_layer_properties(prop)
            second = bdj.patch_music_jukebox_menu_layer_properties(prop)
            text = prop.read_text(encoding="ISO-8859-1")
            backup_exists = Path(str(prop) + ".bak_before_codex_bdj_patch").exists()

        self.assertTrue(report["patched"])
        self.assertTrue(backup_exists)
        self.assertIn("music_jukebox_popup.children=jukebox_header_text,jukebox_exit", text)
        self.assertNotIn("music_jukebox_popup.children=jukebox_header_text,jukebox_exit,jukebox_group", text)
        self.assertNotIn("jukebox_clear_back", text)
        self.assertNotIn("zIndex", text)
        self.assertFalse(second["patched"])
        self.assertTrue(second["already_patched"])

    def test_music_jukebox_menu_layer_patch_skips_unmatched_menu(self) -> None:
        with TemporaryDirectory() as temp:
            prop = Path(temp) / "menu_base.prop"
            prop.write_text(
                "\n".join(
                    [
                        "regular_button.class=com.wb.bdj.menu.SpecialFeatureClipButtonHelper,,music_jukebox,,,rock_is_dead",
                        "regular_button.jukeboxMenuId=music_jukebox_popup",
                        "regular_button.playlistMenuId=jukebox_group",
                        "music_jukebox_popup.type=Menu",
                        "music_jukebox_popup.children=jukebox_header_text,jukebox_exit",
                        "jukebox_group.type=RadioGroup",
                        "jukebox_group.children=jukebox_song01",
                    ]
                )
                + "\n",
                encoding="ISO-8859-1",
            )

            report = bdj.patch_music_jukebox_menu_layer_properties(prop)
            lines = prop.read_text(encoding="ISO-8859-1").splitlines()

        self.assertFalse(report["patched"])
        self.assertTrue(report["skipped"])
        self.assertNotIn("jukebox_group", lines[4])


class BitratePresetTests(unittest.TestCase):
    def test_balanced_avc_curve_tracks_hevc_source_equivalent_target(self) -> None:
        plan = bd.equivalent_hevc_bitrate(
            video_bps=30_000_000,
            width=1920,
            height=1080,
            fps=23.976,
            duration_seconds=120 * 60,
            source_codec="h264",
            mode="balanced",
        )
        self.assertEqual(plan["rate_control"], "vbr")
        self.assertEqual(plan["factor"], 0.55)

    def test_transparent_keeps_extra_margin_over_balanced(self) -> None:
        balanced = bd.equivalent_hevc_bitrate(
            video_bps=30_000_000,
            width=1920,
            height=1080,
            fps=23.976,
            duration_seconds=120 * 60,
            source_codec="h264",
            mode="balanced",
        )
        transparent = bd.equivalent_hevc_bitrate(
            video_bps=30_000_000,
            width=1920,
            height=1080,
            fps=23.976,
            duration_seconds=120 * 60,
            source_codec="h264",
            mode="transparent",
        )
        self.assertGreater(transparent["target_bps"], balanced["target_bps"])

    def test_compact_cq_uses_cq_over_default_reencode_cutoff(self) -> None:
        plan = bd.equivalent_hevc_bitrate(
            video_bps=12_000_000,
            width=1920,
            height=1080,
            fps=23.976,
            duration_seconds=11,
            source_codec="h264",
            mode="compact-cq",
        )
        self.assertEqual(plan["rate_control"], "cq")
        self.assertEqual(plan["cq"], 18)
        self.assertNotIn("fallback_vbr", plan)

    def test_compact_cq_value_is_configurable(self) -> None:
        plan = bd.equivalent_hevc_bitrate(
            video_bps=12_000_000,
            width=1920,
            height=1080,
            fps=23.976,
            duration_seconds=11 * 60,
            source_codec="h264",
            mode="compact-cq",
            compact_cq_value=20,
        )
        self.assertEqual(plan["rate_control"], "cq")
        self.assertEqual(plan["cq"], 20)

    def test_compact_cq_uses_smaller_below_default_reencode_cutoff(self) -> None:
        plan = bd.equivalent_hevc_bitrate(
            video_bps=12_000_000,
            width=1920,
            height=1080,
            fps=23.976,
            duration_seconds=9,
            source_codec="h264",
            mode="compact-cq",
        )
        self.assertEqual(plan["rate_control"], "vbr")
        self.assertEqual(plan["fallback_bitrate_mode"], "smaller")

    def test_bitrate_preset_file_sets_mode_bounds_and_cq(self) -> None:
        with TemporaryDirectory() as temp:
            preset = Path(temp) / "preset.json"
            preset.write_text(
                json.dumps(
                    {
                        "mode": "compact-cq",
                        "compact_cq_value": 20,
                        "compact_cq_min_duration": "7m",
                        "max_video_bitrate": "70M",
                    }
                ),
                encoding="utf-8",
            )
            args = argparse.Namespace(
                bitrate_preset_file=str(preset),
                bitrate_mode="balanced",
                hevc_bitrate_factor=None,
                min_video_bitrate=2_000_000,
                max_video_bitrate=80_000_000,
                maxrate_multiplier=1.55,
                bufsize_multiplier=2.0,
                anime_cq_min_duration=config.DEFAULT_ANIME_CQ_MIN_DURATION,
                compact_cq_value=config.ANIME_CQ_VALUE,
            )
            options = bd.bitrate_options_from_args(args)

        self.assertEqual(options["mode"], "compact-cq")
        self.assertEqual(options["compact_cq_value"], 20)
        self.assertEqual(options["anime_cq_min_duration"], 7 * 60)
        self.assertEqual(options["max_bps"], 70_000_000)

    def test_codec_source_ratio_preset_and_cli_overrides_are_normalized(self) -> None:
        with TemporaryDirectory() as temp:
            preset = Path(temp) / "preset.json"
            preset.write_text(
                json.dumps(
                    {
                        "mode": "source-ratio",
                        "factor": 0.60,
                        "codec_source_ratios": {
                            "H.264": 0.56,
                            "mpeg2": "0.32",
                        },
                    }
                ),
                encoding="utf-8",
            )
            args = argparse.Namespace(
                bitrate_preset_file=str(preset),
                bitrate_mode="balanced",
                hevc_bitrate_factor=None,
                codec_source_ratio=["mpeg2video=0.30", "vc-1:0.45"],
                min_video_bitrate=2_000_000,
                max_video_bitrate=80_000_000,
                maxrate_multiplier=1.55,
                bufsize_multiplier=2.0,
                anime_cq_min_duration=config.DEFAULT_ANIME_CQ_MIN_DURATION,
                compact_cq_value=config.ANIME_CQ_VALUE,
            )
            options = bd.bitrate_options_from_args(args)

        self.assertEqual(options["mode"], "source-ratio")
        self.assertEqual(options["factor_override"], 0.60)
        self.assertEqual(options["codec_factor_overrides"], {"h264": 0.56, "mpeg2video": 0.30, "vc1": 0.45})

    def test_codec_source_ratio_overrides_general_source_ratio_by_codec(self) -> None:
        h264 = bd.equivalent_hevc_bitrate(
            video_bps=20_000_000,
            width=1920,
            height=1080,
            fps=23.976,
            duration_seconds=120.0,
            source_codec="h264",
            mode="source-ratio",
            factor_override=0.60,
            codec_factor_overrides={"mpeg2": 0.30},
        )
        mpeg2 = bd.equivalent_hevc_bitrate(
            video_bps=20_000_000,
            width=1920,
            height=1080,
            fps=23.976,
            duration_seconds=120.0,
            source_codec="mpeg2video",
            mode="source-ratio",
            factor_override=0.60,
            codec_factor_overrides={"mpeg2": 0.30},
        )

        self.assertEqual(h264["target_bps"], 12_000_000)
        self.assertEqual(h264["factor"], 0.6)
        self.assertEqual(mpeg2["target_bps"], 6_000_000)
        self.assertEqual(mpeg2["factor"], 0.3)
        self.assertIn("codec-specific", mpeg2["reason"])

    def test_codec_source_ratio_can_force_vbr_for_matching_compact_cq_clip(self) -> None:
        plan = bd.equivalent_hevc_bitrate(
            video_bps=12_000_000,
            width=1920,
            height=1080,
            fps=23.976,
            duration_seconds=20 * 60,
            source_codec="avc",
            mode="compact-cq",
            codec_factor_overrides={"h264": 0.50},
        )

        self.assertEqual(plan["rate_control"], "vbr")
        self.assertEqual(plan["target_bps"], 6_000_000)
        self.assertEqual(plan["factor"], 0.5)
        self.assertIn("explicit bitrate factor overrides compact-cq", plan["reason"])

    def test_named_preset_save_load_list_and_remove(self) -> None:
        with TemporaryDirectory() as temp, mock.patch.dict(os.environ, {presets.PRESET_DIR_ENV: temp}):
            parser = bd.build_parser()
            save_args = parser.parse_args(
                [
                    "preset",
                    "save",
                    "sarah",
                    "--description",
                    "compact stereo movie profile",
                    "--quality",
                    "source-ratio:0.60",
                    "--main-title-quality",
                    "cq:18",
                    "--codec-source-ratio",
                    "h264=0.55",
                    "--codec-source-ratio",
                    "mpeg2video=0.30",
                    "--deinterlace",
                    "auto",
                    "--audio-mode",
                    "compact-stereo",
                ]
            )
            with io.StringIO() as buffer, contextlib.redirect_stdout(buffer):
                self.assertEqual(save_args.func(save_args), 0)
                saved_output = buffer.getvalue()

            self.assertIn("Preset saved: sarah", saved_output)
            preset_path = Path(temp) / "sarah.json"
            self.assertTrue(preset_path.exists())
            saved = json.loads(preset_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["quality"], "source-ratio:0.60")
            self.assertEqual(saved["main_title_quality"], "cq:18")
            self.assertEqual(saved["codec_source_ratios"], {"h264": 0.55, "mpeg2video": 0.30})
            self.assertEqual(saved["deinterlace"], "auto")
            self.assertEqual(saved["audio_mode"], "compact-stereo")

            auto_args = parser.parse_args(["auto", "Disc", "--preset", "sarah", "--codec-source-ratio", "mpeg2video=0.28"])
            bd.apply_named_preset_to_args(auto_args)
            options = bd.bitrate_options_for_args(auto_args)

            self.assertEqual(auto_args.quality, "source-ratio:0.60")
            self.assertEqual(auto_args.main_title_quality, "cq:18")
            self.assertEqual(auto_args.deinterlace, "auto")
            self.assertEqual(auto_args.audio_mode, "compact-stereo")
            self.assertEqual(options["factor_override"], 0.60)
            self.assertEqual(options["codec_factor_overrides"], {"h264": 0.55, "mpeg2video": 0.28})

            list_args = parser.parse_args(["preset", "list", "--json"])
            with io.StringIO() as buffer, contextlib.redirect_stdout(buffer):
                self.assertEqual(list_args.func(list_args), 0)
                listing = buffer.getvalue()
            self.assertIn('"name": "sarah"', listing)

            remove_args = parser.parse_args(["preset", "remove", "sarah"])
            with io.StringIO() as buffer, contextlib.redirect_stdout(buffer):
                self.assertEqual(remove_args.func(remove_args), 0)
            self.assertFalse(preset_path.exists())


class CopyPlanningTests(unittest.TestCase):
    def test_fixed_cq_plan_does_not_need_accurate_source_bitrate(self) -> None:
        clips = [
            {
                "file": "00001.m2ts",
                "action": "reencode",
                "duration": 1500.0,
                "video": {
                    "codec_name": "h264",
                    "width": 1920,
                    "height": 1080,
                    "fps": 23.976,
                    "source_video_bitrate": 30_000_000,
                    "target_hevc": {"rate_control": "vbr"},
                },
            }
        ]
        args = argparse.Namespace(quality="cq:20", copy_clips=None)

        selected = bd.source_bitrate_files_for_effective_plan(clips, {"mode": "compact-cq", "compact_cq_value": 20}, args)

        self.assertEqual(selected, set())

    def test_mixed_plan_measures_only_final_vbr_clips(self) -> None:
        clips = [
            {
                "file": "00001.m2ts",
                "action": "reencode",
                "duration": 1500.0,
                "video": {"codec_name": "h264", "width": 1920, "height": 1080, "fps": 23.976, "source_video_bitrate": 30_000_000, "target_hevc": {"rate_control": "vbr"}},
            },
            {
                "file": "00002.m2ts",
                "action": "reencode",
                "duration": 7200.0,
                "video": {"codec_name": "h264", "width": 1920, "height": 1080, "fps": 23.976, "source_video_bitrate": 30_000_000, "target_hevc": {"rate_control": "vbr"}},
            },
        ]
        args = argparse.Namespace(quality=None, main_title_quality="cq:18", copy_clips=None)

        selected = bd.source_bitrate_files_for_effective_plan(clips, {"mode": "balanced"}, args)

        self.assertEqual(selected, {"00001.m2ts"})

    def test_cq_target_is_unchanged_after_accurate_bitrate_refinement(self) -> None:
        with TemporaryDirectory() as temp:
            path = Path(temp) / "00001.m2ts"
            path.write_bytes(b"x")
            options = {"mode": "compact-cq", "compact_cq_value": 20, "anime_cq_min_duration": 10.0}
            clip = {
                "file": path.name,
                "path": str(path),
                "duration": 1500.0,
                "warnings": [],
                "video": {
                    "codec_name": "h264",
                    "width": 1920,
                    "height": 1080,
                    "fps": 23.976,
                    "source_video_bitrate": 5_000_000,
                    "target_hevc": bitrate.equivalent_hevc_bitrate(
                        video_bps=5_000_000,
                        width=1920,
                        height=1080,
                        fps=23.976,
                        duration_seconds=1500.0,
                        source_codec="h264",
                        **options,
                    ),
                },
            }
            before = dict(clip["video"]["target_hevc"])
            with mock.patch.object(scan, "sum_video_packet_bytes", return_value=6_000_000_000), mock.patch.object(
                scan, "count_coded_padding_bytes", return_value={"padding_bytes": 1_000_000_000, "padding_units": 1, "padding_kind": "h264_filler_nal"}
            ):
                scan.refine_clip_accurate_video_bitrate(clip, {"ffprobe": "ffprobe"}, bitrate_options=options)

            self.assertEqual(clip["video"]["target_hevc"], before)

    def test_compact_audio_navigation_descriptors_are_patched_to_ac3(self) -> None:
        with TemporaryDirectory() as temp:
            clpi = Path(temp) / "00004.clpi"
            program = (
                b"\x00\x01"
                + b"\x00\x00\x00\x00\x01\x00\x01\x00"
                + b"\x11\x00\x05\x80\x31eng"
            )
            program_section = len(program).to_bytes(4, "big") + program
            program_start = 32
            cpi_start = program_start + len(program_section)
            header = bytearray(b"HDMV0200" + b"\x00" * 24)
            header[8:12] = (28).to_bytes(4, "big")
            header[12:16] = program_start.to_bytes(4, "big")
            header[16:20] = cpi_start.to_bytes(4, "big")
            header[20:24] = cpi_start.to_bytes(4, "big")
            clpi.write_bytes(bytes(header) + program_section)

            report = navigation.patch_clpi_for_output(clpi, patch_video_to_hevc=False, compact_audio=True)

            self.assertEqual(report["compact_audio_patches"], 1)
            self.assertIn(b"\x11\x00\x05\x81\x31eng", clpi.read_bytes())

    def test_compact_audio_mpls_patch_is_scoped_to_selected_clip(self) -> None:
        with TemporaryDirectory() as temp:
            mpls = Path(temp) / "00001.mpls"
            audio_descriptor = b"\x09\x01\x11\x00\x00\x00\x00\x00\x00\x00\x05\x80\x31eng"
            item_body = b"00004" + b"\x00" * 8 + audio_descriptor
            playlist = (200).to_bytes(4, "big") + b"\x00\x00" + (1).to_bytes(2, "big") + b"\x00\x00" + len(item_body).to_bytes(2, "big") + item_body
            mpls.write_bytes(b"MPLS0200" + (20).to_bytes(4, "big") + b"\x00" * 8 + playlist)

            report = navigation.patch_mpls_for_hevc(mpls, set(), compact_audio_clip_ids={"00004"})

            self.assertEqual(report["compact_audio_patches"], 1)
            self.assertIn(b"\x05\x81\x31eng", mpls.read_bytes())

    def test_uhd_structure_library_restores_bd_versions_and_mirrors_required_backups(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "BDMV" / "BDJO").mkdir(parents=True)
            (root / "BDMV" / "CLIPINF").mkdir(parents=True)
            (root / "BDMV" / "PLAYLIST").mkdir(parents=True)
            (root / "BDMV" / "index.bdmv").write_bytes(b"INDX0300payload")
            (root / "BDMV" / "MovieObject.bdmv").write_bytes(b"MOBJ0200payload")
            (root / "BDMV" / "BDJO" / "00000.bdjo").write_bytes(b"BDJO0300payload")
            (root / "BDMV" / "CLIPINF" / "00001.clpi").write_bytes(b"HDMV0300payload")
            (root / "BDMV" / "PLAYLIST" / "00001.mpls").write_bytes(b"MPLS0200payload")

            report = bd.ensure_uhd_backup_structure(root)

            self.assertEqual(report["version_header_target"], "bd")
            self.assertEqual((root / "BDMV" / "index.bdmv").read_bytes()[:8], b"INDX0200")
            self.assertEqual((root / "BDMV" / "MovieObject.bdmv").read_bytes()[:8], b"MOBJ0200")
            self.assertEqual((root / "BDMV" / "BDJO" / "00000.bdjo").read_bytes()[:8], b"BDJO0200")
            self.assertEqual((root / "BDMV" / "CLIPINF" / "00001.clpi").read_bytes()[:8], b"HDMV0200")
            self.assertEqual((root / "BDMV" / "PLAYLIST" / "00001.mpls").read_bytes()[:8], b"MPLS0200")
            self.assertTrue((root / "BDMV" / "BACKUP" / "index.bdmv").exists())
            self.assertTrue((root / "BDMV" / "BACKUP" / "MovieObject.bdmv").exists())
            self.assertTrue((root / "BDMV" / "BACKUP" / "CLIPINF" / "00001.clpi").exists())
            self.assertTrue((root / "BDMV" / "BACKUP" / "PLAYLIST" / "00001.mpls").exists())
            self.assertTrue((root / "CERTIFICATE" / "BACKUP").is_dir())
            self.assertFalse(report["certificate"]["id_bdmv_exists"])

    def test_uhd_structure_disc_profile_patches_versions(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "BDMV" / "BDJO").mkdir(parents=True)
            (root / "BDMV" / "CLIPINF").mkdir(parents=True)
            (root / "BDMV" / "PLAYLIST").mkdir(parents=True)
            (root / "BDMV" / "index.bdmv").write_bytes(b"INDX0200payload")
            (root / "BDMV" / "MovieObject.bdmv").write_bytes(b"MOBJ0200payload")
            (root / "BDMV" / "BDJO" / "00000.bdjo").write_bytes(b"BDJO0200payload")
            (root / "BDMV" / "CLIPINF" / "00001.clpi").write_bytes(b"HDMV0200payload")
            (root / "BDMV" / "PLAYLIST" / "00001.mpls").write_bytes(b"MPLS0200payload")

            report = bd.ensure_uhd_backup_structure(root, patch_version_headers=True)

            self.assertEqual(report["version_header_target"], "uhd")
            self.assertEqual((root / "BDMV" / "index.bdmv").read_bytes()[:8], b"INDX0300")
            self.assertEqual((root / "BDMV" / "MovieObject.bdmv").read_bytes()[:8], b"MOBJ0300")
            self.assertEqual((root / "BDMV" / "BDJO" / "00000.bdjo").read_bytes()[:8], b"BDJO0300")
            self.assertEqual((root / "BDMV" / "CLIPINF" / "00001.clpi").read_bytes()[:8], b"HDMV0300")
            self.assertEqual((root / "BDMV" / "PLAYLIST" / "00001.mpls").read_bytes()[:8], b"MPLS0300")

    def test_navigation_patch_keeps_bd_version_headers_by_default(self) -> None:
        with TemporaryDirectory() as temp:
            clip_ids = {"00001"}
            clpi = Path(temp) / "00001.clpi"
            mpls = Path(temp) / "00001.mpls"
            clpi.write_bytes(make_clpi())
            mpls.write_bytes(make_mpls())

            clpi_report = navigation.patch_clpi_for_hevc(clpi)
            mpls_report = navigation.patch_mpls_for_hevc(mpls, clip_ids)

            self.assertTrue(clpi_report["patched"])
            self.assertFalse(clpi_report["version_changed"])
            self.assertEqual(clpi.read_bytes()[:8], b"HDMV0200")
            self.assertFalse(mpls_report["version_changed"])
            self.assertEqual(mpls.read_bytes()[:8], b"MPLS0200")

    def test_navigation_patch_disc_profile_patches_version_headers(self) -> None:
        with TemporaryDirectory() as temp:
            clip_ids = {"00001"}
            clpi = Path(temp) / "00001.clpi"
            mpls = Path(temp) / "00001.mpls"
            clpi.write_bytes(make_clpi())
            mpls.write_bytes(make_mpls())

            clpi_report = navigation.patch_clpi_for_hevc(clpi, patch_version_headers=True)
            mpls_report = navigation.patch_mpls_for_hevc(mpls, clip_ids, patch_version_headers=True)

            self.assertTrue(clpi_report["version_changed"])
            self.assertEqual(clpi.read_bytes()[:8], b"HDMV0300")
            self.assertTrue(mpls_report["version_changed"])
            self.assertEqual(mpls.read_bytes()[:8], b"MPLS0300")

    def test_navigation_patch_handles_interlaced_avc_clpi_descriptor(self) -> None:
        with TemporaryDirectory() as temp:
            clpi = Path(temp) / "00024.clpi"
            clpi.write_bytes(make_clpi(format_rate=0x44))

            report = navigation.patch_clpi_for_hevc(clpi)

            self.assertTrue(report["patched"])
            self.assertEqual(report["primary_video_patches"], 1)
            self.assertIn(bytes.fromhex("00101115244430"), clpi.read_bytes())
            self.assertNotIn(bytes.fromhex("001011151b4430"), clpi.read_bytes())

    def test_short_repeated_playitem_clips_detects_menu_style_playlist(self) -> None:
        def item(clip_id: str, start: int, end: int) -> bytes:
            body = clip_id.encode("ascii") + b"M2TS" + b"\x00" * 3 + start.to_bytes(4, "big") + end.to_bytes(4, "big") + b"\x00" * 24
            return len(body).to_bytes(2, "big") + body

        with TemporaryDirectory() as temp:
            root = Path(temp)
            playlist_dir = root / "BDMV" / "PLAYLIST"
            playlist_dir.mkdir(parents=True)
            playitems = b"".join(item("00107", 45_000 * index, 45_000 * (index + 1)) for index in range(3))
            payload = (6 + len(playitems)).to_bytes(4, "big") + b"\x00\x00" + (3).to_bytes(2, "big") + b"\x00\x00" + playitems
            (playlist_dir / "01072.mpls").write_bytes(b"MPLS0200" + (20).to_bytes(4, "big") + b"\x00" * 8 + payload)
            single = item("00001", 0, 45_000)
            single_payload = (6 + len(single)).to_bytes(4, "big") + b"\x00\x00" + (1).to_bytes(2, "big") + b"\x00\x00" + single
            (playlist_dir / "00001.mpls").write_bytes(b"MPLS0200" + (20).to_bytes(4, "big") + b"\x00" * 8 + single_payload)

            candidates = navigation.short_repeated_playitem_clips(root, {"00107", "00001"})

            self.assertIn("00107", candidates)
            self.assertEqual(candidates["00107"][0]["playitem_count"], 3)
            self.assertNotIn("00001", candidates)

    def test_actual_keyframe_spn_entries_requires_close_keyframe_count(self) -> None:
        actual = [(0, 4095, 4), (1, 4271, 2423), (2, 4447, 4875)]
        keyframes = [{"spn": 4}, {"spn": 1159}, {"spn": 2551}, {"spn": 3000}]

        mapped = navigation.actual_keyframe_spn_entries(actual, keyframes)

        self.assertEqual(mapped, [(0, 4095, 4), (1, 4271, 1159), (2, 4447, 2551)])
        self.assertIsNone(navigation.actual_keyframe_spn_entries(actual, keyframes + [{"spn": 4000}]))

    def test_disc_size_fit_scales_vbr_targets(self) -> None:
        with TemporaryDirectory() as temp:
            source = Path(temp)
            stream = source / "BDMV" / "STREAM"
            stream.mkdir(parents=True)
            (stream / "00001.m2ts").write_bytes(b"x" * 2_000_000)
            (source / "BDMV" / "index.bdmv").write_bytes(b"INDX0200")
            clip = {
                "file": "00001.m2ts",
                "action": "reencode",
                "duration": 10.0,
                "video": {
                    "source_video_bitrate": 1_200_000,
                    "target_hevc": {
                        "target_bps": 800_000,
                        "target_mbps": 0.8,
                        "maxrate_multiplier": 1.55,
                        "bufsize_multiplier": 2.0,
                        "reason": "test",
                    },
                },
                "audio": [{"channels": 2}],
            }

            report = bd.fit_reencoded_clips_to_disc_size(source, [clip], target_size=1_200_000, margin=1.0)

            self.assertTrue(report["scaled"])
            self.assertLess(clip["video"]["target_hevc"]["target_bps"], 800_000)
            self.assertIn("disc-size fit", clip["video"]["target_hevc"]["reason"])

    def test_h264_annexb_filler_counter_counts_type_12_nals(self) -> None:
        stream = (
            b"\x00\x00\x00\x01\x67\x64\x00\x28"
            b"\x00\x00\x01\x0c" + (b"\xff" * 10)
            + b"\x00\x00\x00\x01\x65\x88\x84"
            + b"\x00\x00\x01\x0c" + (b"\x00" * 5)
        )

        filler_bytes, filler_nals = scan.count_h264_filler_bytes_in_annexb(stream)

        self.assertEqual(filler_nals, 2)
        self.assertEqual(filler_bytes, 14 + 9)

    def test_hevc_annexb_filler_counter_counts_type_38_nals(self) -> None:
        filler_header = bytes([(38 << 1), 0x01])
        stream = (
            b"\x00\x00\x00\x01" + bytes([(32 << 1), 0x01]) + b"\x01\x02"
            + b"\x00\x00\x01" + filler_header + (b"\xff" * 6)
            + b"\x00\x00\x00\x01" + bytes([(19 << 1), 0x01]) + b"\x88\x84"
        )

        filler_bytes, filler_nals = scan.count_hevc_filler_bytes_in_annexb(stream)

        self.assertEqual(filler_nals, 1)
        self.assertEqual(filler_bytes, 3 + 2 + 6)

    def test_vc1_annexb_stuffing_counter_counts_extra_zero_bytes_before_start_codes(self) -> None:
        stream = (
            b"\x00\x00\x01\x0f\xaa\xbb"
            + b"\x00\x00\x00\x00\x01\x0d\xcc"
            + b"\x00\x00\x00\x01\x0d\xdd"
            + b"\x00\x00\x01\x0e\xee"
        )

        stuffing_bytes, stuffing_runs = scan.count_vc1_stuffing_bytes_in_annexb(stream)

        self.assertEqual(stuffing_runs, 2)
        self.assertEqual(stuffing_bytes, 3)

    def test_disc_title_normalizer_preserves_acronyms_and_roman_numerals(self) -> None:
        self.assertEqual(output.disc_title_from_folder_name("BACK_TO_THE_FUTURE_PART_II"), "Back to the Future Part II")
        self.assertEqual(output.disc_title_from_folder_name("BBC_PRIDE_AND_PREJUDICE"), "BBC Pride and Prejudice")
        self.assertEqual(output.disc_title_from_folder_name("my_dvd_backup"), "My DVD Backup")
        self.assertEqual(output.disc_title_from_folder_name("IT"), "IT")
        self.assertEqual(output.disc_title_from_folder_name("It"), "It")
        self.assertEqual(output.disc_title_from_folder_name("PRIDE_PREJUDICE_2005_film"), "Pride Prejudice 2005 Film")

    def test_generated_output_name_preserves_source_spelling_and_optional_tags(self) -> None:
        source_name = "Star Trek TNG - Season 1, Disc 1, Episodes 1-4"

        self.assertEqual(
            output.generated_output_name(source_name),
            f"{source_name} (BD) (UHD converted)",
        )
        self.assertEqual(output.generated_output_name(source_name, add_tags=False), source_name)
        self.assertEqual(
            output.generated_output_name("MY_DISC (BD)"),
            "MY_DISC (BD) (UHD converted)",
        )
        self.assertEqual(
            output.generated_output_name("MY_DISC (BD) (UHD converted)"),
            "MY_DISC (BD) (UHD converted)",
        )

    def test_generated_output_avoids_tag_free_source_collision(self) -> None:
        with TemporaryDirectory() as temp:
            parent = Path(temp)
            source = parent / "Exact SOURCE Name"
            source.mkdir()

            self.assertEqual(
                output.generated_output_for(source, parent / "converted", add_tags=False).name,
                source.name,
            )
            self.assertEqual(
                output.generated_output_for(source, parent, add_tags=False).name,
                f"{source.name} HEVC",
            )

    def test_preservation_copy_skips_only_reencoded_streams(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "src"
            output = root / "out"
            stream = source / "BDMV" / "STREAM"
            playlist = source / "BDMV" / "PLAYLIST"
            stream.mkdir(parents=True)
            playlist.mkdir(parents=True)
            (stream / "00000.m2ts").write_bytes(b"replace")
            (stream / "00001.m2ts").write_bytes(b"copy")
            (playlist / "00000.mpls").write_bytes(b"playlist")

            report = bd.copy_disc_tree_skipping_reencoded_streams(source, output, {"00000.m2ts"})

            self.assertFalse((output / "BDMV" / "STREAM" / "00000.m2ts").exists())
            self.assertEqual((output / "BDMV" / "STREAM" / "00001.m2ts").read_bytes(), b"copy")
            self.assertEqual((output / "BDMV" / "PLAYLIST" / "00000.mpls").read_bytes(), b"playlist")
            self.assertEqual(report["skipped_reencode_stream_files"], 1)

    def test_missing_output_drive_is_reported_before_background_start(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "src"
            source.mkdir()
            missing = Path("Z:/bd2hevc_missing_drive_test")
            if missing.anchor and not Path(missing.anchor).exists():
                with self.assertRaisesRegex(bd.ToolError, "Output drive or root does not exist"):
                    bd.make_output_available(missing, source, force=False)

    def test_ffprobe_stream_query_preserves_field_order(self) -> None:
        class Result:
            stdout = '{"streams": []}'

        with mock.patch.object(scan, "run_cmd", return_value=Result()) as mocked:
            scan.ffprobe_streams(Path("clip.m2ts"), {"ffprobe": "ffprobe"})

        cmd = mocked.call_args.args[0]
        self.assertIn("field_order", cmd[cmd.index("-show_entries") + 1])


class CommandConstructionTests(unittest.TestCase):
    def test_compact_audio_repair_selects_only_nonmatching_playable_audio(self) -> None:
        pcm_clip = {"video": {"codec_name": "hevc"}, "audio": [{"codec_name": "pcm_bluray", "channels": 2, "bit_rate": "2304000"}]}
        compact_clip = {"video": {"codec_name": "hevc"}, "audio": [{"codec_name": "ac3", "channels": 2, "bit_rate": "256000"}]}
        surround_clip = {"video": {"codec_name": "hevc"}, "audio": [{"codec_name": "ac3", "channels": 6, "bit_rate": "640000"}]}

        pcm_reasons = bd.compact_audio_repair_reasons(pcm_clip, stereo_audio_bitrate=256_000, mono_audio_bitrate=128_000)
        compact_reasons = bd.compact_audio_repair_reasons(compact_clip, stereo_audio_bitrate=256_000, mono_audio_bitrate=128_000)
        surround_reasons = bd.compact_audio_repair_reasons(surround_clip, stereo_audio_bitrate=256_000, mono_audio_bitrate=128_000)

        self.assertEqual(len(pcm_reasons), 1)
        self.assertIn("pcm_bluray", pcm_reasons[0])
        self.assertEqual(compact_reasons, [])
        self.assertEqual(len(surround_reasons), 1)

    def test_compact_cq_nvenc_uses_lean_handbrake_like_cq(self) -> None:
        clip_info = {
            "video": {
                "fps": 23.976,
                "target_hevc": {
                    "mode": "compact-cq",
                    "rate_control": "cq",
                    "cq": 18,
                    "maxrate_bps": 80_000_000,
                    "bufsize_bps": 160_000_000,
                },
            }
        }
        cmd = bd.encode_to_hevc_m2ts(
            Path("in.m2ts"),
            Path("out.m2ts"),
            clip_info,
            {"ffmpeg": "ffmpeg"},
            dry_run=True,
        )
        self.assertIn("-cq", cmd)
        self.assertIn("18", cmd)
        self.assertNotIn("-spatial-aq", cmd)
        self.assertNotIn("-temporal-aq", cmd)
        self.assertNotIn("-maxrate:v:0", cmd)
        self.assertNotIn("-bufsize:v:0", cmd)
        self.assertNotIn("-bluray-compat", cmd)

    def test_vc1_sample_compares_presentation_time_and_pixels_without_duration_rounding(self) -> None:
        with mock.patch.object(encoding, "run_cmd", side_effect=[
            subprocess.CompletedProcess([], 0, "#tb 0: 1/90000\n0, 0, 0, 3753, 6, hash\n"),
            subprocess.CompletedProcess([], 0, "#tb 0: 1/90000\n0, 0, 0, 3754, 6, hash\n"),
        ]):
            cpu = encoding.vc1_decode_signatures("ffmpeg", Path("in.m2ts"), hardware=False)
            hardware = encoding.vc1_decode_signatures("ffmpeg", Path("in.m2ts"), hardware=True)
        self.assertEqual(cpu, [("0", "6", "hash")])
        self.assertEqual(cpu, hardware)

    def test_vc1_cuvid_requires_a_matching_sample_and_retries_on_failure(self) -> None:
        clip = {"video": {
            "codec_name": "vc1",
            "field_order": "progressive",
            "pix_fmt": "yuv420p",
            "target_hevc": {"mode": "compact-cq", "rate_control": "cq", "cq": 22},
        }}
        with TemporaryDirectory() as folder:
            args = (Path("in.m2ts"), Path(folder) / "out.hevc", clip, {"ffmpeg": "ffmpeg"})
            cpu = encoding.encode_to_hevc_m2ts(*args, video_only=True, hardware_decode="cpu", dry_run=True)
            with mock.patch.object(encoding.os, "name", "nt"), contextlib.redirect_stdout(io.StringIO()):
                with mock.patch.object(encoding, "vc1_decode_signatures", side_effect=[["frame"], ["frame"]]):
                    with mock.patch.object(encoding, "run_cmd", side_effect=[
                        subprocess.CompletedProcess([], 1), subprocess.CompletedProcess([], 0),
                    ]) as run:
                        used = encoding.encode_to_hevc_m2ts(*args, video_only=True, hardware_decode="auto")
                accelerated, fallback = [call.args[0] for call in run.call_args_list]
                self.assertLess(accelerated.index("vc1_cuvid"), accelerated.index("-i"))
                self.assertEqual(accelerated[accelerated.index("-pix_fmt") + 1], "cuda")
                self.assertEqual(fallback, cpu)
                self.assertEqual(used, cpu)
                with mock.patch.object(encoding, "vc1_decode_signatures", side_effect=[["frame"], ["different"]]):
                    with mock.patch.object(encoding, "run_cmd") as run:
                        used = encoding.encode_to_hevc_m2ts(*args, video_only=True, hardware_decode="auto")
                self.assertEqual(used, cpu)
                run.assert_called_once_with(cpu, check=True, capture=False, verbose=False)

    def test_deinterlace_postprocess_adds_same_rate_filter(self) -> None:
        clip_info = {
            "video": {
                "fps": 29.97,
                "postprocess": {"deinterlace": {"enabled": True}},
                "target_hevc": {
                    "mode": "balanced",
                    "rate_control": "vbr",
                    "target_bps": 5_000_000,
                    "maxrate_bps": 8_000_000,
                    "bufsize_bps": 16_000_000,
                },
            }
        }
        cmd = bd.encode_to_hevc_m2ts(
            Path("in.m2ts"),
            Path("out.m2ts"),
            clip_info,
            {"ffmpeg": "ffmpeg"},
            deinterlace_filter="bwdif",
            dry_run=True,
        )

        self.assertIn("-vf", cmd)
        vf_index = cmd.index("-vf")
        self.assertIn("bwdif=mode=send_frame:parity=auto:deint=all", cmd[vf_index + 1])

    def test_compact_stereo_audio_reencodes_audio_without_subtitles_in_temp_media(self) -> None:
        clip_info = {
            "video": {
                "fps": 23.976,
                "target_hevc": {
                    "mode": "compact-cq",
                    "rate_control": "cq",
                    "cq": 20,
                    "maxrate_bps": 80_000_000,
                    "bufsize_bps": 160_000_000,
                },
            },
            "audio": [
                {"codec_name": "truehd", "channels": 8, "language": "eng"},
                {"codec_name": "ac3", "channels": 1, "language": "jpn"},
            ],
        }
        cmd = bd.encode_to_hevc_m2ts(
            Path("in.m2ts"),
            Path("out.m2ts"),
            clip_info,
            {"ffmpeg": "ffmpeg"},
            audio_mode="compact-stereo",
            dry_run=True,
        )
        self.assertIn("-c:a", cmd)
        self.assertIn("ac3", cmd)
        self.assertIn("-ac:a:0", cmd)
        self.assertIn("2", cmd)
        self.assertIn("-ac:a:1", cmd)
        self.assertIn("1", cmd)
        self.assertIn("-b:a:0", cmd)
        self.assertIn("256k", cmd)
        self.assertIn("-b:a:1", cmd)
        self.assertIn("128k", cmd)
        self.assertNotIn("0:s?", cmd)
        self.assertIn("-f", cmd)
        self.assertIn("mpegts", cmd)

    def test_replacement_m2ts_meta_uses_stream_muxing_not_bluray_folder_mode(self) -> None:
        tracks = [
            {"track": "4113", "stream_id": "V_MPEG4/ISO/AVC"},
            {"track": "4352", "stream_id": "A_AC3", "stream_lang": "eng"},
            {"track": "4608", "stream_id": "S_HDMV/PGS", "stream_lang": "eng"},
        ]
        clip_info = {"video": {"fps": 23.976, "width": 1920, "height": 1080}}
        with TemporaryDirectory() as temp, mock.patch.object(muxing, "parse_tsmuxer_tracks", return_value=tracks):
            root = Path(temp)
            meta = root / "00001.meta"

            muxing.write_tsmuxer_m2ts_split_meta(
                root / "00001.hevc.tmp",
                root / "source.m2ts",
                meta,
                clip_info,
                {"tsmuxer": "tsmuxer"},
            )

            text = meta.read_text(encoding="utf-8")

        self.assertIn("MUXOPT --no-pcr-on-video-pid --vbr --new-audio-pes --vbv-len=500", text)
        self.assertNotIn("--blu-ray-v3", text)
        self.assertIn("V_MPEGH/ISO/HEVC", text)
        self.assertIn("A_AC3", text)
        self.assertIn("S_HDMV/PGS", text)

    def test_compact_audio_copy_remux_keeps_source_video_codec(self) -> None:
        tracks = [
            {"track": "4113", "stream_id": "V_MPEG4/ISO/AVC"},
            {"track": "4352", "stream_id": "A_LPCM", "stream_lang": "eng"},
        ]
        compact_audio = [{"path": "work/00004.audio00.ac3", "language": "eng"}]
        clip_info = {"video": {"fps": 23.976, "width": 1920, "height": 1080}}
        with TemporaryDirectory() as temp, mock.patch.object(muxing, "parse_tsmuxer_tracks", return_value=tracks):
            meta = Path(temp) / "00004.meta"

            muxing.write_tsmuxer_m2ts_split_meta(
                Path("source.m2ts"),
                Path("source.m2ts"),
                meta,
                clip_info,
                {"tsmuxer": "tsmuxer"},
                video_track_id="4113",
                video_stream_id="V_MPEG4/ISO/AVC",
                compact_audio_tracks=compact_audio,
            )

            text = meta.read_text(encoding="utf-8")

        self.assertIn("V_MPEG4/ISO/AVC", text)
        self.assertIn("A_AC3", text)
        self.assertNotIn("A_LPCM", text)

    def test_compact_audio_mux_restores_each_tracks_relative_start(self) -> None:
        clip = {"video": {"fps": 23.976}, "audio": [
            {"index": 1, "channels": 6, "start_time_seconds": 4200.002},
            {"index": 2, "channels": 6, "start_time_seconds": 4198.0},
            {"index": 3, "channels": 2, "start_time_seconds": 4197.968},
        ]}
        with TemporaryDirectory() as temp, mock.patch.object(muxing, "parse_tsmuxer_tracks", return_value=[]):
            root = Path(temp)
            source = root / "source.m2ts"
            audio, _ = encoding.transcode_compact_audio_tracks(
                source, root / "sample.ac3", clip, {"ffmpeg": "ffmpeg"}, dry_run=True,
            )
            meta = root / "sample.meta"
            muxing.write_tsmuxer_m2ts_split_meta(
                root / "video.hevc", source, meta, clip, {"tsmuxer": "tsmuxer"},
                compact_audio_tracks=audio, start_time_seconds=4198.0,
            )
            track_lines = [line for line in meta.read_text(encoding="utf-8").splitlines() if line.startswith("A_AC3,")]
        self.assertEqual(len(track_lines), 3)
        self.assertTrue(track_lines[0].endswith("timeshift=2002ms"))
        self.assertNotIn("timeshift", track_lines[1])
        self.assertTrue(track_lines[2].endswith("timeshift=-32ms"))

    def test_compact_audio_tracks_are_elementary_ac3_files(self) -> None:
        clip_info = {
            "audio": [
                {"index": 1, "codec_name": "truehd", "channels": 8, "language": "eng"},
                {"index": 2, "codec_name": "ac3", "channels": 1, "language": "jpn"},
            ],
        }
        outputs, cmd = bd.transcode_compact_audio_tracks(
            Path("in.m2ts"),
            Path("work/00001.compact-audio"),
            clip_info,
            {"ffmpeg": "ffmpeg"},
            dry_run=True,
        )
        self.assertEqual([Path(item["path"]).suffix for item in outputs], [".ac3", ".ac3"])
        self.assertEqual(outputs[0]["channels"], 2)
        self.assertEqual(outputs[1]["channels"], 1)
        self.assertIn("-map", cmd)
        self.assertIn("0:1", cmd)
        self.assertIn("0:2", cmd)
        self.assertNotIn("0:s?", cmd)

    def test_compact_audio_skips_unplayable_zero_channel_streams(self) -> None:
        clip_info = {
            "audio": [
                {"index": 1, "codec_name": "pcm_bluray", "channels": 2, "language": "eng"},
                {"index": 2, "codec_name": "pcm_bluray", "channels": 2, "language": "eng"},
                {"index": 3, "codec_name": "mp3", "channels": 0},
            ],
        }
        outputs, cmd = bd.transcode_compact_audio_tracks(
            Path("in.m2ts"),
            Path("work/00123.compact-audio"),
            clip_info,
            {"ffmpeg": "ffmpeg"},
            dry_run=True,
        )

        self.assertEqual(len(outputs), 2)
        self.assertIn("0:1", cmd)
        self.assertIn("0:2", cmd)
        self.assertNotIn("0:3", cmd)
        self.assertEqual([Path(item["path"]).name for item in outputs], ["00123.audio00.ac3", "00123.audio01.ac3"])

    def test_compact_audio_validation_ignores_zero_channel_probe_artifacts(self) -> None:
        with TemporaryDirectory() as temp:
            source = Path(temp) / "source.m2ts"
            output_path = Path(temp) / "output.m2ts"
            source.write_bytes(b"source")
            output_path.write_bytes(b"output")
            probe = {
                "ok": True,
                "duration": None,
                "format_start_time": 600.0,
                "video": None,
                "audio": [{"codec_name": "mp3", "channels": 0}],
            }
            with mock.patch.object(validation, "inspect_clip", side_effect=[probe, probe]):
                report = validation.validate_clip(
                    source,
                    output_path,
                    {"ffmpeg": "ffmpeg"},
                    require_hevc="never",
                    audio_mode="compact-stereo",
                )

        self.assertTrue(report["ok"])
        track_check = next(check for check in report["checks"] if check["name"] == "compact_audio_track_count_matches_source")
        self.assertEqual(track_check["source_count"], 0)
        self.assertEqual(track_check["output_count"], 0)

    def test_in_place_compact_audio_remux_preserves_video_file_on_success(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            output_path = root / "BDMV" / "STREAM" / "00001.m2ts"
            output_clpi = root / "BDMV" / "CLIPINF" / "00001.clpi"
            backup_clpi = root / "BDMV" / "BACKUP" / "CLIPINF" / "00001.clpi"
            output_path.parent.mkdir(parents=True)
            output_clpi.parent.mkdir(parents=True)
            backup_clpi.parent.mkdir(parents=True)
            output_path.write_bytes(b"old-video-and-pcm")
            output_clpi.write_bytes(b"old-clpi")
            backup_clpi.write_bytes(b"old-backup-clpi")
            clip = {
                "file": output_path.name,
                "path": str(output_path),
                "video": {"codec_name": "hevc"},
                "audio": [{"index": 1, "codec_name": "pcm_bluray", "channels": 2}],
            }
            ctx = bd.clone_clip_context(root, root, clip)
            args = argparse.Namespace(verbose=False, stereo_audio_bitrate=256_000, mono_audio_bitrate=128_000, decode_sample=1.0, uhd_profile="library")

            def write_remux(_video, _tracks, destination, *_args, **_kwargs):
                destination.write_bytes(b"same-video-with-ac3")

            validation_report = {
                "ok": True,
                "checks": [],
                "output_probe": {"video": {"codec_name": "hevc"}},
            }
            with mock.patch.object(bd, "parse_tsmuxer_tracks", return_value=[{"track": "4113", "stream_id": "V_MPEGH/ISO/HEVC"}]), mock.patch.object(
                bd, "transcode_compact_audio_tracks", return_value=([{"path": str(root / "audio.ac3")}], [])
            ), mock.patch.object(bd, "author_m2ts_split", side_effect=write_remux), mock.patch.object(
                bd, "validate_clip", return_value=validation_report
            ), mock.patch.object(bd, "patch_clpi_for_output", return_value={"patched": True}) as patch_clpi, mock.patch.object(
                bd, "scale_clpi_cpi_map_to_stream", return_value={"scaled": True}
            ):
                report = bd.remux_compact_audio_copy_context(ctx, {"tsmuxer": "tsmuxer"}, args)

            self.assertTrue(report["ok"])
            self.assertEqual(output_path.read_bytes(), b"same-video-with-ac3")
            self.assertFalse(output_path.with_name("00001.precompact.tmp.m2ts").exists())
            patch_clpi.assert_called_once()
            self.assertTrue(patch_clpi.call_args.kwargs["patch_video_to_hevc"])
            self.assertEqual(backup_clpi.read_bytes(), output_clpi.read_bytes())

    def test_main_title_cq_override_falls_back_to_longest_reencoded_clip(self) -> None:
        clips = [
            {"file": "00001.m2ts", "action": "reencode", "duration": 30.0, "video": {"target_hevc": {"rate_control": "cq", "cq": 20}}},
            {"file": "00002.m2ts", "action": "reencode", "duration": 7200.0, "video": {"target_hevc": {"rate_control": "cq", "cq": 20}}},
            {"file": "00003.m2ts", "action": "reencode", "duration": 8000.0, "video": {"target_hevc": {"rate_control": "vbr", "target_bps": 5_000_000}}},
        ]
        report = bd.apply_main_title_cq_override(clips, 18)
        self.assertEqual(report["selection"], "longest-physical-clip-fallback")
        self.assertEqual(report["matched_count"], 1)
        self.assertEqual(report["clips"][0]["file"], "00003.m2ts")
        self.assertEqual(clips[0]["video"]["target_hevc"]["cq"], 20)
        self.assertEqual(clips[1]["video"]["target_hevc"]["cq"], 20)
        self.assertEqual(clips[2]["video"]["target_hevc"]["cq"], 18)

    def test_main_title_quality_targets_all_seamless_feature_clips(self) -> None:
        clips = [
            {"file": f"{number:05d}.m2ts", "action": "reencode", "duration": float(number * 100), "video": {"target_hevc": {"rate_control": "cq", "cq": 20}}}
            for number in range(1, 6)
        ]
        feature = {
            "primary_playlist": "00801",
            "seamless_branching": True,
            "clip_ids": ["00001", "00002", "00004"],
            "playlists": [{"playlist": "00801"}, {"playlist": "00800"}],
        }

        report = bd.apply_main_title_quality_override(clips, "cq:18", {"mode": "compact-cq"}, feature)

        self.assertEqual(report["selection"], "playlist-feature")
        self.assertTrue(report["seamless_branching"])
        self.assertEqual(report["playlists"], ["00801", "00800"])
        self.assertEqual(report["matched_count"], 3)
        self.assertEqual({item["file"] for item in report["clips"]}, {"00001.m2ts", "00002.m2ts", "00004.m2ts"})
        self.assertEqual([clip["video"]["target_hevc"]["cq"] for clip in clips], [18, 18, 20, 18, 20])

    def test_main_feature_selection_groups_related_branching_playlists(self) -> None:
        catalog = [
            {"playlist": "00801", "duration": 5400.0, "item_count": 4, "unique_clip_count": 4, "clip_ids": ["00001", "00002", "00003", "00004"], "seconds_by_clip": {"00001": 1500.0, "00002": 1200.0, "00003": 1500.0, "00004": 1200.0}},
            {"playlist": "00800", "duration": 5100.0, "item_count": 4, "unique_clip_count": 4, "clip_ids": ["00001", "00012", "00003", "00014"], "seconds_by_clip": {"00001": 1500.0, "00012": 1050.0, "00003": 1500.0, "00014": 1050.0}},
            {"playlist": "00201", "duration": 8000.0, "item_count": 100, "unique_clip_count": 1, "clip_ids": ["00201"] * 100, "seconds_by_clip": {"00201": 8000.0}},
        ]
        with mock.patch.object(navigation, "playlist_catalog", return_value=catalog):
            selection = navigation.main_feature_selection(Path("disc"))

        self.assertEqual(selection["primary_playlist"], "00801")
        self.assertTrue(selection["seamless_branching"])
        self.assertEqual({row["playlist"] for row in selection["playlists"]}, {"00800", "00801"})
        self.assertEqual(set(selection["clip_ids"]), {"00001", "00002", "00003", "00004", "00012", "00014"})

    def test_top_n_cq_override_targets_longest_reencoded_clips(self) -> None:
        clips = [
            {"file": "00001.m2ts", "action": "reencode", "duration": 30.0, "video": {"target_hevc": {"rate_control": "cq", "cq": 20}}},
            {"file": "00002.m2ts", "action": "reencode", "duration": 7200.0, "video": {"target_hevc": {"rate_control": "cq", "cq": 20}}},
            {"file": "00003.m2ts", "action": "reencode", "duration": 3600.0, "video": {"target_hevc": {"rate_control": "cq", "cq": 20}}},
            {"file": "00004.m2ts", "action": "reencode", "duration": 8000.0, "video": {"target_hevc": {"rate_control": "vbr", "target_bps": 5_000_000}}},
            {"file": "00005.m2ts", "action": "copy", "duration": 9000.0, "video": {"target_hevc": {"rate_control": "cq", "cq": 20}}},
        ]

        report = bd.apply_top_n_cq_override(clips, [2, 18])

        self.assertEqual(report["matched_count"], 2)
        self.assertEqual([item["file"] for item in report["clips"]], ["00004.m2ts", "00002.m2ts"])
        self.assertEqual(clips[0]["video"]["target_hevc"]["cq"], 20)
        self.assertEqual(clips[1]["video"]["target_hevc"]["cq"], 18)
        self.assertEqual(clips[2]["video"]["target_hevc"]["cq"], 20)
        self.assertEqual(clips[3]["video"]["target_hevc"]["cq"], 18)

    def test_main_title_bitrate_mode_override_can_use_any_preset(self) -> None:
        clips = [
            {
                "file": "00001.m2ts",
                "action": "reencode",
                "duration": 100.0,
                "video": {
                    "codec_name": "h264",
                    "width": 1920,
                    "height": 1080,
                    "fps": 23.976,
                    "source_video_bitrate": 20_000_000,
                    "target_hevc": {"mode": "balanced", "rate_control": "vbr", "target_bps": 10_000_000},
                },
            },
            {
                "file": "00002.m2ts",
                "action": "reencode",
                "duration": 200.0,
                "video": {
                    "codec_name": "h264",
                    "width": 1920,
                    "height": 1080,
                    "fps": 23.976,
                    "source_video_bitrate": 20_000_000,
                    "target_hevc": {"mode": "balanced", "rate_control": "vbr", "target_bps": 10_000_000},
                },
            },
        ]

        report = bd.apply_main_title_bitrate_mode_override(clips, "transparent", {"mode": "balanced"})

        self.assertEqual(report["file"], "00002.m2ts")
        self.assertEqual(clips[1]["video"]["target_hevc"]["mode"], "transparent")
        self.assertGreater(clips[1]["video"]["target_hevc"]["target_bps"], clips[0]["video"]["target_hevc"]["target_bps"])

    def test_named_clip_quality_and_copy_overrides(self) -> None:
        clips = [
            {
                "file": "00001.m2ts",
                "action": "reencode",
                "duration": 100.0,
                "video": {
                    "codec_name": "h264",
                    "width": 1920,
                    "height": 1080,
                    "fps": 23.976,
                    "source_video_bitrate": 20_000_000,
                    "target_hevc": {"mode": "balanced", "rate_control": "vbr", "target_bps": 10_000_000},
                },
            },
            {
                "file": "00002.m2ts",
                "action": "reencode",
                "duration": 80.0,
                "video": {
                    "codec_name": "h264",
                    "width": 1920,
                    "height": 1080,
                    "fps": 23.976,
                    "source_video_bitrate": 20_000_000,
                    "target_hevc": {"mode": "balanced", "rate_control": "vbr", "target_bps": 10_000_000},
                },
            },
        ]

        quality = bd.apply_named_clip_quality_overrides(clips, {"mode": "balanced"}, clip_bitrate_mode=[["00001", "smaller"]])
        copied = bd.apply_clip_copy_overrides(clips, [["00002"]])

        self.assertEqual(quality["matched_count"], 1)
        self.assertEqual(clips[0]["video"]["target_hevc"]["mode"], "smaller")
        self.assertEqual(copied["matched_count"], 1)
        self.assertEqual(clips[1]["action"], "copy")

    def test_quality_spec_supports_cq_and_copy(self) -> None:
        cq = bd.parse_quality_spec("cq:20", option="--quality")
        copy_spec = bd.parse_quality_spec("no-reencode", option="--quality")

        self.assertEqual(cq["mode"], "compact-cq")
        self.assertEqual(cq["cq"], 20)
        self.assertEqual(copy_spec["action"], "copy")

    def test_quality_spec_supports_source_ratio_factor_and_legacy_presets(self) -> None:
        ratio = bd.parse_quality_spec("source-ratio:0.62", option="--quality")
        ratio_alias = bd.parse_quality_spec("0.55x", option="--quality")
        anime = bd.parse_quality_spec("anime-cq18", option="--quality")
        episode = bd.parse_quality_spec("episode-compact", option="--quality")

        self.assertEqual(ratio["mode"], "source-ratio")
        self.assertEqual(ratio["factor_override"], 0.62)
        self.assertEqual(ratio_alias["factor_override"], 0.55)
        self.assertEqual(anime["mode"], "compact-cq")
        self.assertEqual(anime["cq"], 18)
        self.assertEqual(episode["mode"], "compact-cq")

    def test_quality_source_ratio_factor_sets_target_multiplier(self) -> None:
        options = bd.quality_spec_bitrate_options({"mode": "balanced"}, bd.parse_quality_spec("ratio:0.62", option="--quality"))
        plan = bd.equivalent_hevc_bitrate(
            video_bps=20_000_000,
            width=1920,
            height=1080,
            fps=23.976,
            duration_seconds=120.0,
            source_codec="h264",
            **options,
        )

        self.assertEqual(options["mode"], "source-ratio")
        self.assertEqual(options["factor_override"], 0.62)
        self.assertEqual(plan["target_bps"], 12_400_000)

    def test_general_copy_with_top_n_cq_reencodes_only_longest(self) -> None:
        clips = [
            {
                "file": "00001.m2ts",
                "action": "reencode",
                "duration": 300.0,
                "video": {"codec_name": "h264", "width": 1920, "height": 1080, "fps": 23.976, "source_video_bitrate": 20_000_000, "target_hevc": {}},
            },
            {
                "file": "00002.m2ts",
                "action": "reencode",
                "duration": 120.0,
                "video": {"codec_name": "h264", "width": 1920, "height": 1080, "fps": 23.976, "source_video_bitrate": 20_000_000, "target_hevc": {}},
            },
        ]
        bd.remember_original_clip_actions(clips)
        args = argparse.Namespace(
            quality="copy",
            main_title_quality=None,
            main_title_cq=None,
            main_title_bitrate_mode=None,
            top_n_quality=[1, "cq:18"],
            top_n_cq=None,
            top_n_bitrate_mode=None,
            clip_quality=None,
            clip_bitrate_mode=None,
            clip_cq=None,
            copy_clips=None,
        )

        report = bd.apply_quality_overrides(clips, {"mode": "balanced"}, args)

        self.assertEqual(report["general"]["matched_count"], 2)
        self.assertEqual(report["top_n_quality"]["matched_count"], 1)
        self.assertEqual(clips[0]["action"], "reencode")
        self.assertEqual(clips[0]["video"]["target_hevc"]["cq"], 18)
        self.assertEqual(clips[1]["action"], "copy")

    def test_clip_quality_copy_uses_same_quality_system(self) -> None:
        clips = [{"file": "00001.m2ts", "action": "reencode", "duration": 30.0, "video": {"target_hevc": {}}}]
        bd.remember_original_clip_actions(clips)

        report = bd.apply_named_clip_quality_overrides(clips, {"mode": "balanced"}, clip_quality=[["00001", "copy"]])

        self.assertEqual(report["matched_count"], 1)
        self.assertEqual(clips[0]["action"], "copy")
        self.assertEqual(report["clips"][0]["quality"], "copy")

    def test_deinterlace_auto_selects_metadata_interlaced_reencode_clip(self) -> None:
        clips = [{"file": "00043.m2ts", "action": "reencode", "video": {"field_order": "tt"}}]
        args = argparse.Namespace(
            deinterlace="auto",
            deinterlace_filter="bwdif",
            deinterlace_clips=None,
            no_deinterlace_clips=None,
        )

        report = bd.apply_deinterlace_plan(clips, args)

        self.assertIsNotNone(report)
        self.assertEqual(report["matched_count"], 1)
        self.assertTrue(clips[0]["video"]["postprocess"]["deinterlace"]["enabled"])
        self.assertEqual(clips[0]["video"]["postprocess"]["deinterlace"]["filter"], "bwdif")

    def test_deinterlace_auto_ignores_progressive_metadata(self) -> None:
        clips = [{"file": "00001.m2ts", "action": "reencode", "video": {"field_order": "progressive"}}]
        args = argparse.Namespace(
            deinterlace="auto",
            deinterlace_filter="bwdif",
            deinterlace_clips=None,
            no_deinterlace_clips=None,
        )

        report = bd.apply_deinterlace_plan(clips, args)

        self.assertIsNotNone(report)
        self.assertEqual(report["matched_count"], 0)
        self.assertNotIn("postprocess", clips[0]["video"])

    def test_qsv_rejects_cq_quality_overrides(self) -> None:
        args = argparse.Namespace(
            encoder="hevc_qsv",
            bitrate_preset_file=None,
            bitrate_mode="balanced",
            hevc_bitrate_factor=None,
            quality=None,
            main_title_quality=None,
            main_title_cq=None,
            main_title_bitrate_mode=None,
            top_n_quality=[3, "cq:18"],
            top_n_cq=None,
            top_n_bitrate_mode=None,
            clip_quality=None,
            clip_bitrate_mode=None,
            clip_cq=None,
        )

        with self.assertRaisesRegex(bd.ToolError, "compact-cq.*hevc_qsv"):
            bd.validate_encoder_bitrate_compatibility(args)

    def test_uhd_disc_profile_requires_target_size(self) -> None:
        args = argparse.Namespace(
            encoder="hevc_nvenc",
            bitrate_preset_file=None,
            bitrate_mode="balanced",
            hevc_bitrate_factor=None,
            uhd_profile="disc",
            target_disc_size=None,
        )

        with self.assertRaisesRegex(bd.ToolError, "--uhd-profile disc requires --target-disc-size"):
            bd.validate_encoder_bitrate_compatibility(args)

    def test_uhd_disc_profile_rejects_cq_quality(self) -> None:
        args = argparse.Namespace(
            encoder="hevc_nvenc",
            bitrate_preset_file=None,
            bitrate_mode="balanced",
            hevc_bitrate_factor=None,
            quality="cq:20",
            main_title_quality=None,
            main_title_cq=None,
            main_title_bitrate_mode=None,
            top_n_quality=None,
            top_n_cq=None,
            top_n_bitrate_mode=None,
            clip_quality=None,
            clip_bitrate_mode=None,
            clip_cq=None,
            uhd_profile="disc",
            target_disc_size="bd25",
        )

        with self.assertRaisesRegex(bd.ToolError, "CQ/compact-cq is not allowed"):
            bd.validate_encoder_bitrate_compatibility(args)

    def test_uhd_disc_profile_accepts_vbr_target_size(self) -> None:
        args = argparse.Namespace(
            encoder="hevc_nvenc",
            bitrate_preset_file=None,
            bitrate_mode="balanced",
            hevc_bitrate_factor=None,
            quality="smaller",
            main_title_quality=None,
            main_title_cq=None,
            main_title_bitrate_mode=None,
            top_n_quality=[3, "balanced"],
            top_n_cq=None,
            top_n_bitrate_mode=None,
            clip_quality=None,
            clip_bitrate_mode=None,
            clip_cq=None,
            uhd_profile="disc",
            target_disc_size="bd25",
        )

        bd.validate_encoder_bitrate_compatibility(args)

    def test_legacy_uhd_profile_values_alias_library(self) -> None:
        self.assertEqual(bd.normalize_uhd_profile("auto"), "library")
        self.assertEqual(bd.normalize_uhd_profile("off"), "library")

    def test_clip_overrides_reject_unknown_clip(self) -> None:
        with self.assertRaisesRegex(bd.ToolError, "unknown clip"):
            bd.apply_clip_copy_overrides([{"file": "00001.m2ts", "action": "reencode"}], [["00002"]])

    def test_top_n_cq_rejects_main_title_cq_combination(self) -> None:
        args = argparse.Namespace(main_title_cq=18, top_n_cq=[3, 18])

        with self.assertRaisesRegex(bd.ToolError, "cannot be used"):
            bd.validate_cq_override_args(args)

    def test_compact_cq_rejects_qsv_with_helpful_fallbacks(self) -> None:
        args = argparse.Namespace(
            encoder="hevc_qsv",
            bitrate_preset_file=None,
            bitrate_mode="compact-cq",
            hevc_bitrate_factor=None,
        )

        with self.assertRaisesRegex(bd.ToolError, "compact-cq.*hevc_qsv") as raised:
            bd.validate_encoder_bitrate_compatibility(args)
        message = str(raised.exception)
        self.assertIn("--encoder libx265", message)
        self.assertIn("--bitrate-mode balanced --encoder hevc_qsv", message)

    def test_qsv_accepts_bitrate_modes(self) -> None:
        args = argparse.Namespace(
            encoder="hevc_qsv",
            bitrate_preset_file=None,
            bitrate_mode="balanced",
            hevc_bitrate_factor=None,
        )

        bd.validate_encoder_bitrate_compatibility(args)

    def test_background_command_carries_compact_cq_cutoff(self) -> None:
        args = argparse.Namespace(
            source="Disc",
            fast_bitrate=False,
            force_encode=False,
            force=False,
            makemkv=False,
            no_makemkv=False,
            require_makemkv=False,
            no_patch_navigation=False,
            no_bdj_compatibility_patches=False,
            no_encode_ahead=False,
            verbose=False,
            hevc_bit_depth=8,
            encoder="hevc_nvenc",
            encode_ahead_depth=3,
            bitrate_preset_file=None,
            bitrate_mode="compact-cq",
            hevc_bitrate_factor=None,
            min_video_bitrate=2_000_000,
            max_video_bitrate=80_000_000,
            maxrate_multiplier=1.55,
            bufsize_multiplier=2.0,
            compact_cq_value=20,
            anime_cq_min_duration=12 * 60.0,
            main_title_cq=18,
            top_n_cq=None,
            audio_mode="compact-stereo",
            stereo_audio_bitrate=256_000,
            mono_audio_bitrate=128_000,
            vlc_compat=bd.DEFAULT_VLC_COMPATIBILITY_MODE,
            vlc_fix=[],
            compat_patch_file=[],
            decode_sample=30.0,
        )
        cmd = bd.auto_command_for_job(args, Path("out"), Path("report.json"))
        self.assertIn("--bitrate-mode", cmd)
        self.assertIn("compact-cq", cmd)
        self.assertIn("--compact-cq-value", cmd)
        self.assertIn("20", cmd)
        self.assertIn("--compact-cq-min-duration", cmd)
        self.assertIn("720.0", cmd)
        self.assertIn("--main-title-cq", cmd)
        self.assertIn("18", cmd)
        self.assertIn("--audio-mode", cmd)
        self.assertIn("compact-stereo", cmd)

    def test_background_command_carries_top_n_cq(self) -> None:
        args = argparse.Namespace(
            source="Disc",
            fast_bitrate=False,
            force_encode=False,
            force=False,
            makemkv=False,
            no_makemkv=False,
            require_makemkv=False,
            no_patch_navigation=False,
            no_bdj_compatibility_patches=False,
            no_encode_ahead=False,
            verbose=False,
            hevc_bit_depth=8,
            encoder="hevc_nvenc",
            encode_ahead_depth=3,
            bitrate_preset_file=None,
            bitrate_mode="compact-cq",
            hevc_bitrate_factor=None,
            min_video_bitrate=2_000_000,
            max_video_bitrate=80_000_000,
            maxrate_multiplier=1.55,
            bufsize_multiplier=2.0,
            compact_cq_value=20,
            anime_cq_min_duration=config.DEFAULT_ANIME_CQ_MIN_DURATION,
            main_title_cq=None,
            top_n_cq=[3, 18],
            audio_mode="compact-stereo",
            stereo_audio_bitrate=256_000,
            mono_audio_bitrate=128_000,
            vlc_compat=bd.DEFAULT_VLC_COMPATIBILITY_MODE,
            vlc_fix=[],
            compat_patch_file=[],
            decode_sample=30.0,
        )
        cmd = bd.auto_command_for_job(args, Path("out"), Path("report.json"))
        self.assertIn("--top-n-cq", cmd)
        index = cmd.index("--top-n-cq")
        self.assertEqual(cmd[index + 1 : index + 3], ["3", "18"])

    def test_background_command_carries_quality_and_copy_exceptions(self) -> None:
        args = argparse.Namespace(
            source="Disc",
            fast_bitrate=False,
            force_encode=False,
            force=False,
            makemkv=False,
            no_makemkv=False,
            require_makemkv=False,
            no_patch_navigation=False,
            no_bdj_compatibility_patches=False,
            no_encode_ahead=False,
            verbose=False,
            hevc_bit_depth=8,
            encoder="hevc_nvenc",
            encode_ahead_depth=3,
            bitrate_preset_file=None,
            quality=None,
            bitrate_mode="balanced",
            hevc_bitrate_factor=None,
            codec_source_ratio=["h264=0.55", "mpeg2=0.30"],
            min_video_bitrate=2_000_000,
            max_video_bitrate=80_000_000,
            maxrate_multiplier=1.55,
            bufsize_multiplier=2.0,
            compact_cq_value=config.ANIME_CQ_VALUE,
            anime_cq_min_duration=config.DEFAULT_ANIME_CQ_MIN_DURATION,
            main_title_quality="transparent",
            main_title_bitrate_mode=None,
            main_title_cq=None,
            top_n_quality=None,
            top_n_bitrate_mode=None,
            top_n_cq=None,
            clip_quality=[["00012", "smaller"]],
            clip_bitrate_mode=None,
            clip_cq=[["00013", "20"]],
            copy_clips=[["00014", "00015.m2ts"]],
            deinterlace="auto",
            deinterlace_filter="yadif",
            deinterlace_clips=[["00016"]],
            no_deinterlace_clips=[["00017"]],
            audio_mode=config.DEFAULT_AUDIO_MODE,
            stereo_audio_bitrate=256_000,
            mono_audio_bitrate=128_000,
            vlc_compat=bd.DEFAULT_VLC_COMPATIBILITY_MODE,
            vlc_fix=[],
            compat_patch_file=[],
            decode_sample=30.0,
        )

        cmd = bd.auto_command_for_job(args, Path("out"), Path("report.json"))

        self.assertIn("--main-title-quality", cmd)
        self.assertIn("transparent", cmd)
        self.assertIn("--clip-quality", cmd)
        clip_mode_index = cmd.index("--clip-quality")
        self.assertEqual(cmd[clip_mode_index + 1 : clip_mode_index + 3], ["00012", "smaller"])
        self.assertIn("--clip-cq", cmd)
        clip_cq_index = cmd.index("--clip-cq")
        self.assertEqual(cmd[clip_cq_index + 1 : clip_cq_index + 3], ["00013", "20"])
        self.assertIn("--copy-clips", cmd)
        copy_index = cmd.index("--copy-clips")
        self.assertEqual(cmd[copy_index + 1 : copy_index + 3], ["00014", "00015.m2ts"])
        self.assertIn("--deinterlace", cmd)
        deinterlace_index = cmd.index("--deinterlace")
        self.assertEqual(cmd[deinterlace_index + 1], "auto")
        self.assertIn("--deinterlace-filter", cmd)
        filter_index = cmd.index("--deinterlace-filter")
        self.assertEqual(cmd[filter_index + 1], "yadif")
        self.assertIn("--deinterlace-clips", cmd)
        deinterlace_clips_index = cmd.index("--deinterlace-clips")
        self.assertEqual(cmd[deinterlace_clips_index + 1], "00016")
        self.assertIn("--no-deinterlace-clips", cmd)
        no_deinterlace_clips_index = cmd.index("--no-deinterlace-clips")
        self.assertEqual(cmd[no_deinterlace_clips_index + 1], "00017")
        first_ratio_index = cmd.index("--codec-source-ratio")
        self.assertEqual(cmd[first_ratio_index + 1], "h264=0.55")
        self.assertEqual(cmd[first_ratio_index + 3], "mpeg2=0.30")

    def test_compact_audio_pipeline_muxes_after_video_and_audio_are_ready(self) -> None:
        args = argparse.Namespace(encode_ahead_depth=2, audio_mode="compact-stereo")
        contexts = [
            {"file": "00001.m2ts", "clip": {"duration": 1.0}},
            {"file": "00002.m2ts", "clip": {"duration": 2.0}},
        ]
        events: list[tuple[str, str]] = []

        def fake_encode(ctx: dict, tools: dict, args: argparse.Namespace) -> dict:
            events.append(("encode", ctx["file"]))
            return ctx

        def fake_audio(ctx: dict, tools: dict, args: argparse.Namespace) -> dict:
            events.append(("audio", ctx["file"]))
            return ctx

        def fake_mux(ctx: dict, tools: dict, args: argparse.Namespace) -> dict:
            events.append(("mux", ctx["file"]))
            return {"file": ctx["file"]}

        with (
            mock.patch.object(bd, "encode_clone_clip_context", side_effect=fake_encode),
            mock.patch.object(bd, "transcode_compact_audio_context", side_effect=fake_audio),
            mock.patch.object(bd, "mux_validate_clone_clip_context", side_effect=fake_mux),
            mock.patch.object(bd, "emit_conversion_progress"),
            mock.patch.object(bd, "progress_event") as progress_event,
        ):
            validations, done_seconds = bd.run_queued_encode_audio_mux_pipeline(
                contexts,
                {},
                args,
                total_seconds=3.0,
                progress_enabled=False,
            )

        self.assertEqual([item["file"] for item in validations], ["00001.m2ts", "00002.m2ts"])
        self.assertEqual(done_seconds, 3.0)
        for clip_file in ("00001.m2ts", "00002.m2ts"):
            encode_index = events.index(("encode", clip_file))
            audio_index = events.index(("audio", clip_file))
            mux_index = events.index(("mux", clip_file))
            self.assertLess(encode_index, mux_index)
            self.assertLess(audio_index, mux_index)
        progress_event.assert_any_call("pipeline", "enabled", mode="video-audio-mux-queue", depth=2)

    def test_compact_audio_pipeline_can_overlap_audio_with_video(self) -> None:
        args = argparse.Namespace(encode_ahead_depth=2, audio_mode="compact-stereo")
        contexts = [{"file": "00001.m2ts", "clip": {"duration": 1.0}}]
        audio_started = threading.Event()
        events: list[tuple[str, str]] = []

        def fake_encode(ctx: dict, tools: dict, args: argparse.Namespace) -> dict:
            events.append(("encode-start", ctx["file"]))
            self.assertTrue(audio_started.wait(timeout=1.0))
            events.append(("encode-done", ctx["file"]))
            return ctx

        def fake_audio(ctx: dict, tools: dict, args: argparse.Namespace) -> dict:
            events.append(("audio-start", ctx["file"]))
            audio_started.set()
            events.append(("audio-done", ctx["file"]))
            return ctx

        def fake_mux(ctx: dict, tools: dict, args: argparse.Namespace) -> dict:
            events.append(("mux", ctx["file"]))
            return {"file": ctx["file"]}

        with (
            mock.patch.object(bd, "encode_clone_clip_context", side_effect=fake_encode),
            mock.patch.object(bd, "transcode_compact_audio_context", side_effect=fake_audio),
            mock.patch.object(bd, "mux_validate_clone_clip_context", side_effect=fake_mux),
            mock.patch.object(bd, "emit_conversion_progress"),
            mock.patch.object(bd, "progress_event"),
        ):
            bd.run_queued_encode_audio_mux_pipeline(
                contexts,
                {},
                args,
                total_seconds=1.0,
                progress_enabled=False,
            )

        self.assertLess(events.index(("audio-start", "00001.m2ts")), events.index(("encode-done", "00001.m2ts")))
        self.assertLess(events.index(("encode-done", "00001.m2ts")), events.index(("mux", "00001.m2ts")))
        self.assertLess(events.index(("audio-done", "00001.m2ts")), events.index(("mux", "00001.m2ts")))

    def test_job_loader_skips_transient_empty_job_files(self) -> None:
        with TemporaryDirectory() as temp:
            path = Path(temp) / "empty.job.json"
            path.write_text("", encoding="utf-8")

            self.assertIsNone(queueing.try_load_job(path, attempts=1))

    def test_save_job_writes_readable_json(self) -> None:
        with TemporaryDirectory() as temp:
            path = Path(temp) / "job.job.json"
            queueing.save_job(path, {"id": "job-1", "status": "queued"})

            self.assertEqual(queueing.load_job(path)["id"], "job-1")

    def test_save_job_retries_transient_windows_replace_denial(self) -> None:
        with TemporaryDirectory() as temp:
            path = Path(temp) / "job.job.json"
            attempts = {"count": 0}
            real_replace = queueing.os.replace

            def flaky_replace(source: Path, target: Path) -> None:
                attempts["count"] += 1
                if attempts["count"] == 1:
                    raise PermissionError("locked")
                real_replace(source, target)

            with mock.patch.object(queueing.os, "replace", side_effect=flaky_replace), mock.patch.object(queueing.time, "sleep"):
                queueing.save_job(path, {"id": "job-1", "status": "queued"})

            self.assertGreaterEqual(attempts["count"], 2)
            self.assertEqual(queueing.load_job(path)["id"], "job-1")

    def test_disk_full_failure_removes_new_partial_and_pauses_queue(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            output_path = root / "partial output"
            output_path.mkdir()
            (output_path / "partial.m2ts").write_bytes(b"partial")
            log_path = root / "job.log"
            log_path.write_text("OSError: [WinError 112] There is not enough space on the disk\n", encoding="utf-8")
            job = {
                "id": "disc-1",
                "source": str(root / "source"),
                "output": str(output_path),
                "output_existed_at_queue": False,
                "output_created_by_job": True,
            }
            with (
                mock.patch.object(queueing, "DEFAULT_JOB_DIR", root),
                mock.patch.object(queueing, "QUEUE_PAUSE_FILE", root / "queue.paused"),
            ):
                result = queueing.handle_disk_full_failure(job, log_path)

                self.assertFalse(output_path.exists())
                self.assertTrue(queueing.queue_is_paused())
                self.assertIn("Output disk full", queueing.queue_pause_reason() or "")

            self.assertEqual(result["failure_reason"], "output-disk-full")
            self.assertTrue(result["partial_output_removed"])
            self.assertTrue(result["queue_paused_on_failure"])

    def test_disk_full_failure_never_removes_preexisting_output(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            output_path = root / "existing output"
            output_path.mkdir()
            (output_path / "keep.txt").write_text("keep", encoding="utf-8")
            log_path = root / "job.log"
            log_path.write_text("No space left on device\n", encoding="utf-8")
            job = {
                "id": "disc-2",
                "source": str(root / "source"),
                "output": str(output_path),
                "output_existed_at_queue": True,
                "output_created_by_job": False,
            }
            with (
                mock.patch.object(queueing, "DEFAULT_JOB_DIR", root),
                mock.patch.object(queueing, "QUEUE_PAUSE_FILE", root / "queue.paused"),
            ):
                result = queueing.handle_disk_full_failure(job, log_path)

            self.assertTrue((output_path / "keep.txt").exists())
            self.assertFalse(result["partial_output_removed"])
            self.assertIn("existed before", result["partial_output_cleanup_error"])

    def test_status_handles_job_before_progress_plan_exists(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            job = {
                "id": "job-1",
                "status": "queued",
                "source": str(root / "SOURCE_DISC"),
                "output": str(root / "Output Disc (BD) (UHD converted)"),
                "plan": str(root / "missing.plan.json"),
                "log": str(root / "job.log"),
                "exitcode": str(root / "job.exitcode.txt"),
            }

            lines = queueing.job_status_lines(job, width=32)

        self.assertIn("planning scan has not finished yet", "\n".join(lines))
        self.assertIn("encoded clips: unknown", "\n".join(lines))

    def test_queued_status_shows_all_earlier_active_jobs(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with mock.patch.object(queueing, "DEFAULT_JOB_DIR", root), mock.patch.object(queueing, "pid_is_running", return_value=True):
                for index, status in ((1, "running"), (2, "queued"), (3, "queued")):
                    path = root / f"job-{index}.job.json"
                    queueing.save_job(
                        path,
                        {
                            "id": f"job-{index}",
                            "status": status,
                            "pid": 1000 + index,
                            "queue_order": float(index),
                            "job_file": str(path),
                            "source": str(root / f"source-{index}"),
                            "output": str(root / f"Output {index} (BD) (UHD converted)"),
                            "plan": str(root / f"job-{index}.plan.json"),
                            "log": str(root / f"job-{index}.log"),
                            "exitcode": str(root / f"job-{index}.exitcode.txt"),
                        },
                    )

                job = queueing.load_job(root / "job-3.job.json")
                lines = "\n".join(queueing.job_status_lines(job, width=80))

        self.assertIn("Queue: 2 jobs ahead", lines)
        self.assertIn("Next ahead: job-1", lines)
        self.assertIn("Also ahead: job-2", lines)

    def test_jobs_can_filter_failed_and_hide_superseded_failures(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with mock.patch.object(queueing, "DEFAULT_JOB_DIR", root):
                output_a = root / "Output A (BD) (UHD converted)"
                output_b = root / "Output B (BD) (UHD converted)"
                jobs = [
                    ("failed-old", 1.0, output_a, "1"),
                    ("completed-new", 2.0, output_a, "0"),
                    ("failed-current", 3.0, output_b, "1"),
                ]
                for job_id, order, output_path, exitcode in jobs:
                    paths = queueing.job_paths(job_id)
                    queueing.save_job(
                        paths["job"],
                        {
                            "id": job_id,
                            "status": "completed",
                            "queue_order": order,
                            "output": str(output_path),
                            "exitcode": str(paths["exitcode"]),
                        },
                    )
                    paths["exitcode"].write_text(exitcode, encoding="utf-8")
                args = argparse.Namespace(
                    limit=10,
                    active=False,
                    failed=True,
                    completed=False,
                    canceled=False,
                    hide_old_failed=True,
                )
                with io.StringIO() as buffer, contextlib.redirect_stdout(buffer):
                    queueing.cmd_jobs(args)
                    text = buffer.getvalue()

        self.assertIn("failed-current", text)
        self.assertNotIn("failed-old", text)
        self.assertNotIn("completed-new", text)

    def test_diagnostic_bundle_redacts_paths_and_omits_raw_disc_assets(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "Sample Disc (BD) (UHD converted)"
            stream_dir = target / "BDMV" / "STREAM"
            stream_dir.mkdir(parents=True)
            (stream_dir / "00001.m2ts").write_bytes(b"not real media")
            (target / "BDMV" / "index.bdmv").write_bytes(b"metadata")
            out = root / "diagnostic"
            with (
                mock.patch.object(diagnostics, "DEFAULT_REPORT_DIR", root / "reports"),
                mock.patch.object(diagnostics, "collect_tool_summary", return_value={"paths": {}, "versions": {}}),
            ):
                result = diagnostics.create_diagnostic_bundle(
                    target,
                    output=out,
                    run_validation=False,
                    zip_output=False,
                )

            diagnostic_path = Path(result["bundle"]) / "diagnostic.json"
            payload_text = diagnostic_path.read_text(encoding="utf-8")
            payload = json.loads(payload_text)

        self.assertTrue(result["ok"])
        self.assertNotIn(str(target), payload_text)
        self.assertEqual(payload["target"]["counts_by_suffix"][".m2ts"], 1)
        self.assertTrue(payload["target"]["files"][0]["raw_disc_file"] or payload["target"]["files"][1]["raw_disc_file"])
        self.assertFalse((Path(result["bundle"]) / "BDMV").exists())

    def test_diagnostic_log_highlights_extract_errors_from_full_log(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            log = root / "job.log"
            log.write_text(
                "\n".join(
                    [
                        "normal line",
                        "BD2HEVC_PROGRESS encode-done 00001.m2ts",
                        f"ffmpeg error: could not decode {root / 'Secret Disc' / 'BDMV' / 'STREAM' / '00001.m2ts'}",
                    ]
                ),
                encoding="utf-8",
            )
            out = root / "highlights.txt"
            mapping = diagnostics.redaction_map([root / "Secret Disc"])
            written = diagnostics.write_log_highlights(log, out, mapping)
            text = out.read_text(encoding="utf-8")

        self.assertTrue(written)
        self.assertIn("ffmpeg error", text)
        self.assertIn("<path-1>", text)
        self.assertNotIn("BD2HEVC_PROGRESS", text)

    def test_legacy_anime_cq18_alias_still_maps_to_compact_cq(self) -> None:
        plan = bd.equivalent_hevc_bitrate(
            video_bps=12_000_000,
            width=1920,
            height=1080,
            fps=23.976,
            duration_seconds=11 * 60,
            source_codec="h264",
            mode="anime-cq18",
        )
        self.assertEqual(plan["mode"], "compact-cq")
        self.assertEqual(plan["rate_control"], "cq")

    def test_legacy_episode_compact_alias_still_maps_to_compact_cq(self) -> None:
        plan = bd.equivalent_hevc_bitrate(
            video_bps=12_000_000,
            width=1920,
            height=1080,
            fps=23.976,
            duration_seconds=11 * 60,
            source_codec="h264",
            mode="episode-compact",
        )
        self.assertEqual(plan["mode"], "compact-cq")
        self.assertEqual(plan["rate_control"], "cq")

    def test_silent_menu_clip_gets_sparse_timing_detection(self) -> None:
        probe = {
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "codec_name": "mpeg2video",
                    "width": 1920,
                    "height": 1080,
                    "avg_frame_rate": "24000/1001",
                    "r_frame_rate": "24000/1001",
                    "start_time": "11.650667",
                    "duration": "65.106700",
                }
            ],
            "format": {"duration": "65.106700", "bit_rate": "896120"},
        }
        with (
            mock.patch.object(scan, "ffprobe_streams", return_value=probe),
            mock.patch.object(scan, "count_video_frames", return_value=14),
        ):
            info = scan.inspect_clip(Path("00491.m2ts"), {"ffprobe": "ffprobe"})

        self.assertTrue(info["video"]["sparse_timestamp_video"])
        self.assertEqual(info["video"]["decoded_frame_count"], 14)
        self.assertEqual(info["action"], "copy")

        with (
            mock.patch.object(scan, "ffprobe_streams", return_value=probe),
            mock.patch.object(scan, "count_video_frames", return_value=2),
        ):
            still = scan.inspect_clip(Path("00018.m2ts"), {"ffprobe": "ffprobe"})

        self.assertTrue(still["video"]["preserved_sparse_still"])
        self.assertEqual(still["action"], "copy")
        with mock.patch.object(validation, "inspect_clip", return_value=still):
            self.assertTrue(validation.validate_clip(None, Path("00018.m2ts"), {})["ok"])
            self.assertFalse(validation.validate_clip(None, Path("00018.m2ts"), {}, require_hevc="always")["ok"])

        with (
            mock.patch.object(scan, "ffprobe_streams", return_value=probe),
            mock.patch.object(scan, "count_video_frames", return_value=1560),
        ):
            normal = scan.inspect_clip(Path("00019.m2ts"), {"ffprobe": "ffprobe"})

        self.assertFalse(normal["video"]["sparse_timestamp_video"])
        self.assertEqual(normal["action"], "reencode")


class LinuxCompatibilityTests(unittest.TestCase):
    def test_runtime_encoder_probe_rejects_advertised_but_unusable_encoder(self) -> None:
        completed = subprocess.CompletedProcess(
            ["ffmpeg"],
            1,
            stdout="",
            stderr="DLL amfrt64.dll failed to open",
        )
        discovered = {"ffmpeg": "ffmpeg", "hevc_encoders": ["hevc_amf"]}

        with mock.patch.object(tools, "run_cmd", return_value=completed) as run:
            with self.assertRaisesRegex(tools.ToolError, "runtime probe failed"):
                tools.require_working_hevc_encoder(discovered, "hevc_amf")

        command = run.call_args.args[0]
        self.assertIn("hevc_amf", command)
        self.assertIn("1920x1080", " ".join(command))

    def test_runtime_encoder_probe_accepts_working_encoder(self) -> None:
        completed = subprocess.CompletedProcess(["ffmpeg"], 0, stdout="", stderr="")
        discovered = {"ffmpeg": "ffmpeg", "hevc_encoders": ["hevc_nvenc"]}

        with mock.patch.object(tools, "run_cmd", return_value=completed):
            tools.require_working_hevc_encoder(discovered, "hevc_nvenc")

    def test_posix_tool_discovery_ignores_windows_executables(self) -> None:
        def fake_which(name: str, *, path: str | None = None) -> str | None:
            native = {
                "ffmpeg": "/usr/bin/ffmpeg",
                "ffprobe": "/usr/bin/ffprobe",
                "makemkvcon": "/usr/bin/makemkvcon",
                "tsmuxer": "/usr/local/bin/tsmuxer",
                "vlc": "/usr/bin/vlc",
            }
            if name in native:
                return native[name]
            if name.lower().endswith(".exe"):
                return f"/mnt/c/WindowsApps/{name}"
            return None

        encoders = " V..... hevc_nvenc NVIDIA NVENC hevc encoder\n V..... libx265 libx265 H.265 / HEVC\n"
        completed = subprocess.CompletedProcess(["ffmpeg"], 0, stdout=encoders, stderr="")
        with (
            mock.patch.object(tools.os, "name", "posix"),
            mock.patch.object(tools, "LOCAL_TSMUXERS", []),
            mock.patch.object(tools, "MAKEMKV_DIRS", []),
            mock.patch.object(tools, "VLC_DIRS", []),
            mock.patch.object(tools, "shutil_which", side_effect=fake_which),
            mock.patch.object(tools, "run_cmd", return_value=completed),
        ):
            found = tools.discover_tools()

        self.assertEqual(found["ffmpeg"], "/usr/bin/ffmpeg")
        self.assertEqual(found["ffprobe"], "/usr/bin/ffprobe")
        self.assertEqual(found["makemkvcon"], "/usr/bin/makemkvcon")
        self.assertEqual(found["tsmuxer"], "/usr/local/bin/tsmuxer")
        self.assertEqual(found["vlc"], "/usr/bin/vlc")
        self.assertFalse(str(found["ffmpeg"]).lower().endswith(".exe"))
        self.assertIn("hevc_nvenc", found["hevc_encoders"])

    def test_posix_background_process_uses_new_session_not_creationflags(self) -> None:
        with mock.patch.object(queueing.os, "name", "posix"):
            self.assertEqual(queueing.process_creationflags(detached=True, new_group=True), 0)
            self.assertEqual(queueing.process_kwargs(detached=True, new_group=True), {"start_new_session": True})
            self.assertEqual(queueing.process_kwargs(), {})


if __name__ == "__main__":
    unittest.main()

