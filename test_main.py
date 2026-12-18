import unittest
from pathlib import Path

from main import (
    build_choices,
    codec_name,
    download_output_template,
    explain_download_error,
    format_duration,
    format_size,
    is_newer_version,
    make_youtube_options,
    plural,
    predict_auto_pick,
    progress_bar,
    restore_geometry,
    short_error_label,
)

FORMATS = [
    {"format_id": "sb0", "ext": "mhtml", "vcodec": "none", "acodec": "none"},
    {"format_id": "140", "ext": "m4a", "vcodec": "none", "acodec": "mp4a.40.2", "abr": 129, "filesize": 1000},
    {"format_id": "251", "ext": "webm", "vcodec": "none", "acodec": "opus", "abr": 137, "filesize": 1100},
    {"format_id": "18", "ext": "mp4", "height": 360, "width": 640, "fps": 25,
     "vcodec": "avc1.42001E", "acodec": "mp4a.40.2", "tbr": 246, "protocol": "https"},
    {"format_id": "137", "ext": "mp4", "height": 1080, "width": 1920, "fps": 25,
     "vcodec": "avc1.640028", "acodec": "none", "tbr": 1592, "filesize": 4000, "protocol": "https"},
    {"format_id": "248", "ext": "webm", "height": 1080, "width": 1920, "fps": 25,
     "vcodec": "vp9", "acodec": "none", "tbr": 773, "protocol": "https"},
    {"format_id": "270", "ext": "mp4", "height": 1080, "width": 1920, "fps": 25,
     "vcodec": "avc1.640028", "acodec": "none", "tbr": 4761, "protocol": "m3u8_native"},
]


class HelperTests(unittest.TestCase):
    def test_format_size_formats_bytes(self) -> None:
        self.assertEqual(format_size(1536), "1.5 Ko")

    def test_format_size_handles_unknown_size(self) -> None:
        self.assertEqual(format_size(None), "Inconnue")

    def test_format_duration(self) -> None:
        self.assertEqual(format_duration(75), "1:15")
        self.assertEqual(format_duration(3725), "1:02:05")

    def test_codec_names(self) -> None:
        self.assertEqual(codec_name("avc1.640028"), "H.264")
        self.assertEqual(codec_name("vp09.00.40.08"), "VP9")
        self.assertEqual(codec_name("av01.0.08M.08"), "AV1")

    def test_browser_session_is_opt_in(self) -> None:
        self.assertNotIn("cookiesfrombrowser", make_youtube_options("Aucune"))
        self.assertEqual(make_youtube_options("Edge")["cookiesfrombrowser"], ("edge",))

    def test_js_runtime_is_passed_to_yt_dlp(self) -> None:
        runtimes = {"node": {"path": "node.exe"}}
        self.assertEqual(make_youtube_options("Aucune", runtimes)["js_runtimes"], runtimes)
        self.assertNotIn("js_runtimes", make_youtube_options("Aucune", {}))

    def test_video_download_filename_includes_format_identifier(self) -> None:
        template = download_output_template(Path("downloads"), {"kind": "video"})
        self.assertIn("%(height)sp", template)
        self.assertIn("%(format_id)s", template)

    def test_audio_download_filename_includes_format_identifier(self) -> None:
        template = download_output_template(Path("downloads"), {"kind": "audio"})
        self.assertNotIn("%(height)sp", template)
        self.assertIn("%(format_id)s", template)


class ChoiceTests(unittest.TestCase):
    def test_curated_list_has_one_row_per_height_preferring_h264_direct(self) -> None:
        choices = build_choices(FORMATS, has_ffmpeg=True)
        kinds = [c["kind"] for c in choices]
        self.assertEqual(kinds, ["auto", "video", "video", "audio"])
        self.assertEqual(choices[1]["format_id"], "137")
        self.assertEqual(choices[1]["quality"], "1080p")
        self.assertEqual(choices[2]["format_id"], "18")
        self.assertEqual(choices[2]["audio"], "Inclus")

    def test_video_only_format_is_merged_with_audio(self) -> None:
        choice = build_choices(FORMATS, has_ffmpeg=True)[1]
        self.assertTrue(choice["selector"].startswith("137+ba[ext=m4a]"))
        self.assertEqual(choice["merge"], "mp4/mkv")
        self.assertEqual(choice["size"], format_size(5000))

    def test_missing_ffmpeg_is_flagged(self) -> None:
        choice = build_choices(FORMATS, has_ffmpeg=False)[1]
        self.assertIn("FFmpeg", choice["audio"])

    def test_show_all_lists_every_video_format_without_storyboards(self) -> None:
        ids = {c.get("format_id") for c in build_choices(FORMATS, True, show_all=True)}
        self.assertTrue({"18", "137", "248", "270"} <= ids)
        self.assertNotIn("sb0", ids)


class AutoChoiceTests(unittest.TestCase):
    def test_auto_row_shows_the_mp4_stream_really_picked(self) -> None:
        formats = FORMATS + [
            {"format_id": "313", "ext": "webm", "height": 2160, "width": 3840, "fps": 24,
             "vcodec": "vp9", "acodec": "none", "tbr": 9000, "protocol": "https"},
        ]
        auto = build_choices(formats, has_ffmpeg=True)[0]
        self.assertEqual(auto["kind"], "auto")
        self.assertIn("1080p", auto["quality"])
        self.assertEqual(auto["resolution"], "1920×1080")
        self.assertEqual(auto["container"], "MP4")
        self.assertEqual(auto["codec"], "H.264")

    def test_auto_prefers_av1_mp4_like_yt_dlp(self) -> None:
        formats = FORMATS + [
            {"format_id": "401", "ext": "mp4", "height": 2160, "width": 3840, "fps": 24,
             "vcodec": "av01.0.12M.08", "acodec": "none", "filesize": 9000, "protocol": "https"},
        ]
        video, audio = predict_auto_pick(formats, has_ffmpeg=True)
        self.assertEqual(video["format_id"], "401")
        self.assertEqual(audio["format_id"], "140")
        auto = build_choices(formats, has_ffmpeg=True)[0]
        self.assertEqual(auto["size"], "≈ " + format_size(10000))

    def test_auto_without_ffmpeg_uses_muxed_stream(self) -> None:
        video, audio = predict_auto_pick(FORMATS, has_ffmpeg=False)
        self.assertEqual(video["format_id"], "18")
        self.assertIsNone(audio)


class UiHelperTests(unittest.TestCase):
    def test_progress_bar(self) -> None:
        self.assertEqual(progress_bar(50, 4), "▰▰▱▱")
        self.assertEqual(progress_bar(150, 4), "▰▰▰▰")

    def test_version_comparison(self) -> None:
        self.assertTrue(is_newer_version("2026.12.14", "2026.10.26"))
        self.assertFalse(is_newer_version("2026.10.26", "2026.10.26"))
        self.assertFalse(is_newer_version(None, "2026.10.26"))

    def test_plural(self) -> None:
        self.assertEqual(plural(1, "échec"), "1 échec")
        self.assertEqual(plural(3, "échec"), "3 échecs")

    def test_restore_geometry_clamps_to_screen(self) -> None:
        self.assertEqual(restore_geometry("1000x700+1500+50", 1920, 1080), "1000x700+920+50")
        self.assertIsNone(restore_geometry("3000x700+0+0", 1920, 1080))
        self.assertIsNone(restore_geometry(None, 1920, 1080))


class ErrorTests(unittest.TestCase):
    def test_http_403_has_actionable_guidance(self) -> None:
        guidance = explain_download_error("HTTP Error 403: Forbidden")
        self.assertIn("actualisez les formats", guidance.lower())
        self.assertIn("Cookies navigateur", guidance)
        self.assertIn("yt-dlp", guidance)

    def test_short_error_labels(self) -> None:
        self.assertEqual(short_error_label("HTTP Error 403: Forbidden"), "Échec · accès refusé (403)")
        self.assertEqual(short_error_label("boom"), "Échec")

    def test_unavailable_video_is_explained(self) -> None:
        guidance = explain_download_error("This video is unavailable")
        self.assertIn("indisponible", guidance)
        self.assertIn("privée", guidance)


if __name__ == "__main__":
    unittest.main()
