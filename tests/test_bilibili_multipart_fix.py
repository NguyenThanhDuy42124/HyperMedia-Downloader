# -*- coding: utf-8 -*-
"""
tests/test_bilibili_multipart_fix.py
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Kiểm thử offline (100% Mock/Fixture trên thư mục tạm) cho các bản sửa Bilibili multi-part:
- noplaylist=True cho job/probe Bilibili (giữ nguyên non-Bilibili & quét playlist)
- Xác minh đầu ra cuối đúng lần thử (chặn playlist rỗng trả mã 0, retcode != 0, file 0 byte,
  thư mục .mp4, .part, track DASH .fXXX, file cũ trùng stem; xử lý remux, stop, skip_existing, fallback, 412 warning)
- Bảo toàn pNN theo URL qua Extension JS (qjs.exe), add_item, restore_session, prefix và cắt tên dài
- Phân loại mức log WARN/ERROR trong append_log
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr and hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from PySide6.QtWidgets import QApplication, QTextEdit

from download_worker import DownloadWorker
from logger import MyLogger
from main_window import YoutubeDownloaderApp
from models import VideoListModel
from site_utils import (
    extract_bilibili_identity,
    is_bilibili_single_video_url,
    normalize_bilibili_part_title,
)


LONG_BILI_TITLE = (
    "【113小时】超长删广合集玄武四象—之所以成立侠派，是为天地立心，为生民立命，"
    "为往圣继绝学，为万世开太平。 相信奇迹的人，本身就和奇迹一样了不起。—奇遇原始人"
)
BASE_BILI_URL = (
    "https://www.bilibili.com/video/BV13UyUY6EPW/"
    "?share_source=copy_web&vd_source=bcc5ae475680ebc49d3d81c6de84ccba"
    "&spm_id_from=333.788.videopod.episodes"
)


class _HookTextEdit(QTextEdit):
    """QTextEdit tối giản kiểm tra trực tiếp HTML do append_log sinh ra."""


def _make_cookies_file(path: str):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("# Netscape HTTP Cookie File\n")
        f.write(".bilibili.com\tTRUE\t/\tFALSE\t1999999999\tSESSDATA\tfake_sessdata_123456\n")
        f.write(".bilibili.com\tTRUE\t/\tFALSE\t1999999999\tbili_jct\tfake_jct_123456\n")


class TestBilibiliDownloadVerification(unittest.TestCase):
    """Kiểm tra luồng DownloadWorker.run() cho Bilibili trên thư mục tạm hoàn toàn offline."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="bili_dl_fix_")
        self.out_dir = os.path.join(self.tmpdir, "out")
        os.makedirs(self.out_dir, exist_ok=True)
        self.cookie_path = os.path.join(self.tmpdir, "cookies", "cookies.txt")
        self.url_p9 = f"{BASE_BILI_URL}&p=9"
        self.url_no_p = BASE_BILI_URL

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run_worker(self, url, options, fake_ydl_factory):
        w = DownloadWorker(url, {"output_path": self.out_dir, **options})
        w.cookies_file_path = self.cookie_path
        finished = []
        stopped = []
        errors = []
        statuses = []
        w.task_finished.connect(lambda: finished.append(True))
        w.task_stopped.connect(lambda: stopped.append(True))
        w.task_error.connect(lambda e: errors.append(e))
        w.status_update.connect(lambda s: statuses.append(s))

        with patch("download_worker.yt_dlp.YoutubeDL", side_effect=fake_ydl_factory):
            w.run()

        return w, finished, stopped, errors, statuses

    def test_empty_playlist_exit_zero_even_with_stale_file_must_not_finish(self):
        """Playlist rỗng trả mã 0 dù đã có file cũ trùng tên vẫn phải báo lỗi, chặn task_finished."""
        stale_title = "Existing Bilibili Video"
        stale_mp4 = os.path.join(self.out_dir, f"{stale_title} p09.mp4")
        with open(stale_mp4, "wb") as f:
            f.write(b"OLD_STALE_CONTENT" * 100)

        captured_opts = []

        def factory(opts):
            captured_opts.append(dict(opts))
            ydl = MagicMock()
            ydl.__enter__.return_value = ydl
            ydl.extract_info.return_value = {"_type": "playlist", "entries": []}
            ydl.download.return_value = 0  # Playlist rỗng trả mã 0 không tạo file mới
            return ydl

        _, finished, stopped, errors, _ = self._run_worker(
            self.url_p9,
            {"title": stale_title, "skip_existing": False, "allow_duplicates": False, "browser": "None"},
            factory,
        )

        self.assertEqual(finished, [], "Không được emit task_finished khi playlist rỗng không tạo file mới")
        self.assertEqual(stopped, [])
        self.assertEqual(len(errors), 1)
        self.assertTrue(captured_opts, "Phải gọi YoutubeDL")
        for o in captured_opts:
            self.assertTrue(o.get("noplaylist"), f"Bilibili download phải bật noplaylist=True: {o}")

    def test_nonzero_return_code_fails(self):
        """yt-dlp.download trả về mã khác 0 phải thất bại, không phát task_finished."""
        def factory(opts):
            ydl = MagicMock()
            ydl.__enter__.return_value = ydl
            def _dl(_urls):
                # Kể cả có tạo file hay không, retcode != 0 phải lỗi
                return 1
            ydl.download.side_effect = _dl
            return ydl

        _, finished, stopped, errors, _ = self._run_worker(
            self.url_p9,
            {"title": "RetCodeNonZero", "skip_existing": False, "browser": "None"},
            factory,
        )
        self.assertEqual(finished, [])
        self.assertEqual(stopped, [])
        self.assertEqual(len(errors), 1)
        self.assertIn("mã lỗi 1", errors[0])

    def test_remux_creates_final_file_succeeds(self):
        """Remux/Merge: progress_hook chỉ thấy .f30080/.f30280 nhưng postprocessor tạo file cuối -> PASS."""
        def factory(opts):
            ydl = MagicMock()
            ydl.__enter__.return_value = ydl

            def _dl(_urls):
                stem = os.path.join(self.out_dir, "Remux Test p09")
                v_track = f"{stem}.f30080.mp4"
                a_track = f"{stem}.f30280.m4a"
                final_mp4 = f"{stem}.mp4"
                with open(v_track, "wb") as fv:
                    fv.write(b"video_dash")
                with open(a_track, "wb") as fa:
                    fa.write(b"audio_dash")
                for h in opts.get("progress_hooks", []):
                    h({"status": "finished", "filename": v_track})
                    h({"status": "finished", "filename": a_track})
                # FFmpeg remux thành file đích cuối
                with open(final_mp4, "wb") as ff:
                    ff.write(b"FINAL_MUXED_MP4" * 200)
                os.remove(v_track)
                os.remove(a_track)
                for ph in opts.get("postprocessor_hooks", []):
                    ph({"status": "finished", "info_dict": {"filepath": final_mp4}})
                return 0

            ydl.download.side_effect = _dl
            return ydl

        _, finished, stopped, errors, _ = self._run_worker(
            self.url_p9,
            {"title": "Remux Test", "skip_existing": False, "browser": "None"},
            factory,
        )
        self.assertEqual(finished, [True])
        self.assertEqual(errors, [])
        self.assertEqual(stopped, [])

    def test_intermediate_dash_tracks_zero_byte_part_and_dir_rejected(self):
        """Chỉ có track DASH trung gian (.f30080.mp4), file 0 byte, .part, hoặc thư mục .mp4 đều không tính."""
        # 1. Chỉ có track trung gian DASH (.f30080.mp4 & .f30280.m4a)
        def factory_dash_only(opts):
            ydl = MagicMock()
            ydl.__enter__.return_value = ydl

            def _dl(_urls):
                stem = os.path.join(self.out_dir, "OnlyDash p09")
                t1 = f"{stem}.f30080.mp4"
                t2 = f"{stem}.f30280.m4a"
                with open(t1, "wb") as f:
                    f.write(b"track1" * 50)
                with open(t2, "wb") as f:
                    f.write(b"track2" * 50)
                for h in opts.get("progress_hooks", []):
                    h({"status": "finished", "filename": t1})
                return 0

            ydl.download.side_effect = _dl
            return ydl

        _, fin1, _, err1, _ = self._run_worker(
            self.url_p9, {"title": "OnlyDash", "browser": "None"}, factory_dash_only
        )
        self.assertEqual(fin1, [])
        self.assertEqual(len(err1), 1)

        # 2. File 0 byte
        def factory_zero_byte(opts):
            ydl = MagicMock()
            ydl.__enter__.return_value = ydl

            def _dl(_urls):
                fp = os.path.join(self.out_dir, "ZeroByte p09.mp4")
                open(fp, "wb").close()
                for ph in opts.get("postprocessor_hooks", []):
                    ph({"status": "finished", "info_dict": {"filepath": fp}})
                return 0

            ydl.download.side_effect = _dl
            return ydl

        _, fin2, _, err2, _ = self._run_worker(
            self.url_p9, {"title": "ZeroByte", "browser": "None"}, factory_zero_byte
        )
        self.assertEqual(fin2, [])
        self.assertEqual(len(err2), 1)

        # 3. Thư mục mang đuôi .mp4
        def factory_dir_mp4(opts):
            ydl = MagicMock()
            ydl.__enter__.return_value = ydl

            def _dl(_urls):
                os.makedirs(os.path.join(self.out_dir, "DirMp4 p09.mp4"), exist_ok=True)
                return 0

            ydl.download.side_effect = _dl
            return ydl

        _, fin3, _, err3, _ = self._run_worker(
            self.url_p9, {"title": "DirMp4", "browser": "None"}, factory_dir_mp4
        )
        self.assertEqual(fin3, [])
        self.assertEqual(len(err3), 1)

        # 4. Chỉ còn file .part
        def factory_part_only(opts):
            ydl = MagicMock()
            ydl.__enter__.return_value = ydl

            def _dl(_urls):
                with open(os.path.join(self.out_dir, "PartOnly p09.mp4.part"), "wb") as f:
                    f.write(b"partial" * 50)
                return 0

            ydl.download.side_effect = _dl
            return ydl

        _, fin4, _, err4, _ = self._run_worker(
            self.url_p9, {"title": "PartOnly", "browser": "None"}, factory_part_only
        )
        self.assertEqual(fin4, [])
        self.assertEqual(len(err4), 1)

    def test_stop_worker_even_when_ytdlp_returns_cleanly_emits_task_stopped(self):
        """Worker đã gọi stop() phải phát task_stopped kể cả khi ydl.download thoát êm trả mã 0."""
        w = DownloadWorker(self.url_p9, {"output_path": self.out_dir, "title": "StopTest", "browser": "None"})
        w.cookies_file_path = self.cookie_path
        finished, stopped, errors = [], [], []
        w.task_finished.connect(lambda: finished.append(True))
        w.task_stopped.connect(lambda: stopped.append(True))
        w.task_error.connect(lambda e: errors.append(e))

        def factory(opts):
            ydl = MagicMock()
            ydl.__enter__.return_value = ydl

            def _dl(_urls):
                with open(os.path.join(self.out_dir, "StopTest p09.mp4"), "wb") as f:
                    f.write(b"data")
                w.stop()  # Stop đúng lúc cuối, yt-dlp vẫn trả về 0 bình thường
                return 0

            ydl.download.side_effect = _dl
            return ydl

        with patch("download_worker.yt_dlp.YoutubeDL", side_effect=factory):
            w.run()

        self.assertEqual(stopped, [True])
        self.assertEqual(finished, [])
        self.assertEqual(errors, [])

    def test_skip_existing_checks_real_nonzero_file_only(self):
        """skip_existing=True chỉ skip khi file đích là file thật > 0 bytes; không skip với 0 byte / thư mục .mp4 / .part."""
        # Case A: File 0 byte -> KHÔNG được skip
        zero_file = os.path.join(self.out_dir, "SkipCheck p09.mp4")
        open(zero_file, "wb").close()
        dl_called = []

        def factory_create_real(opts):
            ydl = MagicMock()
            ydl.__enter__.return_value = ydl

            def _dl(_urls):
                dl_called.append(True)
                with open(zero_file, "wb") as f:
                    f.write(b"REAL_VIDEO_DATA" * 100)
                return 0

            ydl.download.side_effect = _dl
            return ydl

        _, fin_a, _, err_a, _ = self._run_worker(
            self.url_p9,
            {"title": "SkipCheck", "skip_existing": True, "allow_duplicates": False, "browser": "None"},
            factory_create_real,
        )
        self.assertEqual(dl_called, [True], "Không được skip khi file đích cũ có 0 byte")
        self.assertEqual(fin_a, [True])
        self.assertEqual(err_a, [])

        # Case B: Thư mục mang đuôi .mp4 -> KHÔNG được skip
        dir_title = "DirSkip"
        os.makedirs(os.path.join(self.out_dir, f"{dir_title} p09.mp4"), exist_ok=True)
        w_dir = DownloadWorker(self.url_p9, {"output_path": self.out_dir, "title": dir_title, "skip_existing": True})
        self.assertFalse(w_dir._file_exists(self.out_dir))

        # Case C: File đích hợp lệ > 0 bytes -> skip đúng không gọi YoutubeDL
        dl_called.clear()
        _, fin_c, _, err_c, statuses_c = self._run_worker(
            self.url_p9,
            {"title": "SkipCheck", "skip_existing": True, "allow_duplicates": False, "browser": "None"},
            factory_create_real,
        )
        self.assertEqual(dl_called, [], "File hoàn chỉnh > 0 bytes phải skip hợp lệ")
        self.assertEqual(fin_c, [True])
        self.assertIn("bỏ qua", statuses_c[-1])

    def test_fallback_paths_enforce_noplaylist_and_output_verification(self):
        """AV1 fallback và cookie fallback phải giữ noplaylist=True và xác minh bằng chứng đầu ra cuối."""
        _make_cookies_file(self.cookie_path)
        calls = []

        def factory(opts):
            calls.append(dict(opts))
            ydl = MagicMock()
            ydl.__enter__.return_value = ydl

            # 1. Cookie quality probe (extract_info) -> trả >= 1080p
            ydl.extract_info.return_value = {"formats": [{"height": 1080}, {"height": 720}]}

            def _dl(_urls):
                fmt = opts.get("format", "")
                if "av01" in fmt:
                    # Fallback AV1 thành công tạo file cuối
                    out_f = os.path.join(self.out_dir, "FallbackBili p09.mp4")
                    with open(out_f, "wb") as f:
                        f.write(b"AV1_MUXED" * 100)
                    for ph in opts.get("postprocessor_hooks", []):
                        ph({"status": "finished", "info_dict": {"filepath": out_f}})
                    return 0
                # Lần tải chính gặp 702450 kích hoạt AV1 fallback
                raise Exception("HTTP Error 702450")

            ydl.download.side_effect = _dl
            return ydl

        _, finished, _, errors, _ = self._run_worker(
            self.url_p9,
            {"title": "FallbackBili", "browser": "None"},
            factory,
        )
        self.assertEqual(finished, [True])
        self.assertEqual(errors, [])
        self.assertGreaterEqual(len(calls), 3)
        for o in calls:
            self.assertTrue(o.get("noplaylist"), "Cả probe, primary và AV1 fallback phải có noplaylist=True")

    def test_cookie_probe_below_1080p_and_unknown_messages(self):
        """Probe dưới 1080p ghi đúng 'phien cookie hien khong tra 1080p'; thiếu format ghi 'chua xac dinh duoc chat luong cookie'."""
        _make_cookies_file(self.cookie_path)

        # Case 1: Format chỉ có 720p
        def factory_720(opts):
            ydl = MagicMock()
            ydl.__enter__.return_value = ydl
            ydl.extract_info.return_value = {"formats": [{"height": 720}, {"height": 480}]}

            def _dl(_urls):
                out_f = os.path.join(self.out_dir, "Below1080 p09.mp4")
                with open(out_f, "wb") as f:
                    f.write(b"ANON_1080" * 50)
                return 0

            ydl.download.side_effect = _dl
            return ydl

        import io
        from contextlib import redirect_stdout
        buf1 = io.StringIO()
        with redirect_stdout(buf1):
            _, fin1, _, _, _ = self._run_worker(self.url_p9, {"title": "Below1080", "browser": "None"}, factory_720)
        log1 = buf1.getvalue()
        self.assertEqual(fin1, [True])
        self.assertIn("phien cookie hien khong tra 1080p", log1)
        self.assertNotIn("tai khoan free phat hien", log1)

        # Case 2: Probe không có format / playlist
        def factory_empty_fmt(opts):
            ydl = MagicMock()
            ydl.__enter__.return_value = ydl
            ydl.extract_info.return_value = {"_type": "playlist", "entries": []}

            def _dl(_urls):
                out_f = os.path.join(self.out_dir, "UnknownProbe p09.mp4")
                with open(out_f, "wb") as f:
                    f.write(b"ANON_OK" * 50)
                return 0

            ydl.download.side_effect = _dl
            return ydl

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            _, fin2, _, _, _ = self._run_worker(self.url_p9, {"title": "UnknownProbe", "browser": "None"}, factory_empty_fmt)
        log2 = buf2.getvalue()
        self.assertEqual(fin2, [True])
        self.assertIn("chua xac dinh duoc chat luong cookie", log2)
        self.assertNotIn("tai khoan free phat hien", log2)

    def test_warning_412_with_valid_progress_and_output_succeeds(self):
        """Cảnh báo HTTP Error 412 đi cùng tiến trình tải hợp lệ vẫn hoàn tất thành công."""
        def factory_412(opts):
            ydl = MagicMock()
            ydl.__enter__.return_value = ydl

            def _dl(_urls):
                logger = opts.get("logger") or MyLogger()
                logger.warning("[BiliBili] 113367071069800: Unable to download JSON metadata: HTTP Error 412: Precondition Failed")
                out_f = os.path.join(self.out_dir, "Warn412 p09.mp4")
                for h in opts.get("progress_hooks", []):
                    h({"status": "downloading", "downloaded_bytes": 1572864, "total_bytes": 10396758066, "speed": 300000})
                with open(out_f, "wb") as f:
                    f.write(b"VALID_BILI_MP4" * 200)
                for h in opts.get("progress_hooks", []):
                    h({"status": "finished", "filename": out_f})
                return 0

            ydl.download.side_effect = _dl
            return ydl

        _, finished, _, errors, statuses = self._run_worker(
            self.url_p9,
            {"title": "Warn412", "browser": "None"},
            factory_412,
        )
        self.assertEqual(finished, [True])
        self.assertEqual(errors, [])
        self.assertTrue(any("1.5 MB / 9.68 GB" in s for s in statuses))

    def test_youtube_keeps_playlist_setting_untouched(self):
        """Giới hạn thay đổi luồng tải ở Bilibili: YouTube get_base_opts không bị ép noplaylist=True."""
        yt_w = DownloadWorker("https://www.youtube.com/watch?v=dQw4w9WgXcQ", {"output_path": self.out_dir, "title": "YT"})
        yt_opts = yt_w.get_base_opts(self.out_dir)
        self.assertNotIn("noplaylist", yt_opts)

    def test_missing_p_urls_stay_part1_and_do_not_invent_part2(self):
        """Hai URL thiếu p đều dùng phần mặc định (không tự gán thành phần 2); allow_duplicates tách bằng Dup1_."""
        self.assertTrue(is_bilibili_single_video_url(self.url_no_p))
        self.assertEqual(extract_bilibili_identity(self.url_no_p), ("BV13UyUY6EPW", None))

        w1 = DownloadWorker(self.url_no_p, {
            "output_path": self.out_dir,
            "title": LONG_BILI_TITLE,
            "prefix_enabled": True,
            "prefix_mode": "Prefix Tên Film",
            "film_name": "",
            "allow_duplicates": True,
        })
        t1, _ = w1._resolve_filename(self.out_dir)
        self.assertNotIn("p02", t1.lower())
        with open(os.path.join(self.out_dir, f"{t1}.mp4"), "wb") as f:
            f.write(b"p1")

        w2 = DownloadWorker(self.url_no_p, {
            "output_path": self.out_dir,
            "title": LONG_BILI_TITLE,
            "prefix_enabled": True,
            "prefix_mode": "Prefix Tên Film",
            "film_name": "",
            "allow_duplicates": True,
        })
        t2, _ = w2._resolve_filename(self.out_dir)
        self.assertTrue(t2.startswith("Dup1_"), f"Bản trùng thiếu p phải tách bằng Dup1_, không phải p02: {t2}")
        self.assertNotIn("p02", t2.lower())


class TestBilibiliPartNamingMetadataAndLogs(unittest.TestCase):
    """Kiểm tra giữ pNN qua add_item, restore_session, prefix, cắt tên dài, log badge và extension JS."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="bili_meta_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_resolve_filename_p9_p10_long_title_wrong_tag_and_prefix_ten_film_empty(self):
        """p=9 và p=10 với tiêu đề dài, nhãn phần sai/trùng và Prefix Tên Film rỗng phải ra stem tách biệt <=140 ký tự."""
        opts_base = {
            "output_path": self.tmpdir,
            "prefix_enabled": True,
            "prefix_mode": "Prefix Tên Film",
            "film_name": "",
            "allow_duplicates": True,
        }
        w9 = DownloadWorker(f"{BASE_BILI_URL}&p=9", {**opts_base, "title": f"{LONG_BILI_TITLE} p01 p01"})
        w10 = DownloadWorker(f"{BASE_BILI_URL}&p=10", {**opts_base, "title": f"{LONG_BILI_TITLE} p09"})

        t9, _ = w9._resolve_filename(self.tmpdir)
        t10, _ = w10._resolve_filename(self.tmpdir)

        self.assertLessEqual(len(t9), 140)
        self.assertLessEqual(len(t10), 140)
        self.assertTrue(t9.startswith("Phim - ("))
        self.assertTrue(t9.endswith(" p09)"), f"Thiếu p09 sau cắt tên dài: {t9}")
        self.assertTrue(t10.endswith(" p10)"), f"Thiếu p10 sau cắt tên dài: {t10}")
        self.assertNotIn("p01", t9)
        self.assertNotIn("p09", t10)
        self.assertEqual(t9.count("p09"), 1)
        self.assertNotEqual(w9.exact_file_stem, w10.exact_file_stem)

    def test_normalize_keeps_single_p09_across_other_prefixes(self):
        """Giữ đúng 1 lần p09 với mọi chế độ Prefix (Số Đầu, 01, Tập 1, [Phim], Custom)."""
        for mode, extra in [
            ("Prefix Số Đầu", {"item_index": 3}),
            ("01 ( Tên phim )", {"item_index": 3}),
            ("Prefix Tập + số", {"item_index": 3}),
            ("[Phim] Tên phim", {"item_index": 3}),
            ("EP_{0index}_{title}", {"item_index": 3}),
        ]:
            w = DownloadWorker(f"{BASE_BILI_URL}&p=9", {
                "output_path": self.tmpdir,
                "title": f"{LONG_BILI_TITLE} p09 p09",
                "prefix_enabled": True,
                "prefix_mode": mode,
                "allow_duplicates": False,
                **extra,
            })
            stem, _ = w._resolve_filename(self.tmpdir)
            self.assertEqual(stem.lower().count("p09"), 1, f"Mode {mode} làm mất/lặp p09: {stem}")

    def test_add_item_and_restore_session_preserve_p9_to_p13_without_corrupting_missing_p(self):
        """Fixture giống session thật: 2 URL thiếu p + 5 URL p=9..13 cùng title; test add_item và restore_session."""
        fake_win = YoutubeDownloaderApp.__new__(YoutubeDownloaderApp)
        fake_win.model = VideoListModel()
        fake_win.thumb_pool = MagicMock()
        fake_win._custom_metadata = {
            BASE_BILI_URL: {"title": LONG_BILI_TITLE, "thumb": "t1"},
            f"{BASE_BILI_URL}&p=9": {"title": LONG_BILI_TITLE, "thumb": "t9"},
        }
        fake_win.update_count_label = MagicMock()

        # 1. Test add_item: ScanWorker trả về title có p09; _custom_metadata KHÔNG được ghi đè mất p09,
        # và URL thiếu p KHÔNG được substring-match đè lên p=10..13
        uid_p9 = fake_win.add_item(f"{LONG_BILI_TITLE} p09 十一季111-223", f"{BASE_BILI_URL}&p=9", "", [1080])
        uid_p10 = fake_win.add_item(f"{LONG_BILI_TITLE} p10 十二季", f"{BASE_BILI_URL}&p=10", "", [1080])
        uid_p11_wrong = fake_win.add_item(f"{LONG_BILI_TITLE} p02 Sai", f"{BASE_BILI_URL}&p=11", "", [1080])

        self.assertIn("p09", fake_win.model.get(uid_p9)["title"])
        self.assertIn("十一季", fake_win.model.get(uid_p9)["title"])
        self.assertIn("p10", fake_win.model.get(uid_p10)["title"])
        self.assertIn("p11", fake_win.model.get(uid_p11_wrong)["title"])
        self.assertNotIn("p02", fake_win.model.get(uid_p11_wrong)["title"])

        # 2. Test restore_session với bản sao session thật trong tempfile (tuyệt đối không chạm %APPDATA%)
        fake_session_items = [
            {"title": LONG_BILI_TITLE, "url": BASE_BILI_URL, "exact_file_stem": "stale_stem"},
            {"title": LONG_BILI_TITLE, "url": BASE_BILI_URL},
            {"title": LONG_BILI_TITLE, "url": f"{BASE_BILI_URL}&p=9", "exact_file_stem": "stale_p9_wrong"},
            {"title": LONG_BILI_TITLE, "url": f"{BASE_BILI_URL}&p=10"},
            {"title": LONG_BILI_TITLE, "url": f"{BASE_BILI_URL}&p=11"},
            {"title": LONG_BILI_TITLE, "url": f"{BASE_BILI_URL}&p=12"},
            {"title": LONG_BILI_TITLE, "url": f"{BASE_BILI_URL}&p=13"},
        ]
        sess_file = os.path.join(self.tmpdir, "session.json")
        with open(sess_file, "w", encoding="utf-8") as sf:
            json.dump(fake_session_items, sf, ensure_ascii=False)

        fake_win.model.clear()
        with patch("session_store._session_path", return_value=sess_file):
            fake_win.restore_session()

        restored = fake_win.model.items()
        self.assertEqual(len(restored), 7)
        # 2 URL thiếu p KHÔNG tự gán thành p02
        self.assertEqual(restored[0]["title"], LONG_BILI_TITLE)
        self.assertEqual(restored[1]["title"], LONG_BILI_TITLE)
        self.assertNotIn("exact_file_stem", restored[0])
        self.assertNotIn("exact_file_stem", restored[2])
        # p=9..13 có p09..p13 tương ứng
        for idx, pnum in enumerate(range(9, 14), start=2):
            self.assertIn(f"p{pnum:02d}", restored[idx]["title"])

    def test_append_log_explicit_warn_vs_error_priority(self):
        """Live Terminal append_log: [WARNING] ... HTTP Error 412 hiện WARN; [ERROR] thật hiện ERROR."""
        fake_win = YoutubeDownloaderApp.__new__(YoutubeDownloaderApp)
        fake_win.log_edit = _HookTextEdit()

        fake_win.append_log(
            "[WARNING] [BiliBili] 113367071069800: Unable to download JSON metadata: HTTP Error 412: Precondition Failed"
        )
        fake_win.append_log("[ERROR] Lỗi tải video v3: HTTP Error 412")

        html_out = fake_win.log_edit.toHtml()
        lines = fake_win.log_edit.toPlainText().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn(">WARN<", html_out)
        self.assertIn(">ERROR<", html_out)

        # Kiểm tra từng dòng tách riêng để chắc chắn dòng WARNING không ra badge ERROR
        edit_warn = _HookTextEdit()
        fake_win.log_edit = edit_warn
        fake_win.append_log(
            "[WARNING] [BiliBili] 113367071069800: Unable to download JSON metadata: HTTP Error 412: Precondition Failed"
        )
        warn_html = edit_warn.toHtml()
        self.assertIn(">WARN<", warn_html)
        self.assertNotIn(">ERROR<", warn_html)

    def test_extension_content_js_relative_and_absolute_bilibili_links(self):
        """Thực thi trực tiếp extension/content.js qua qjs.exe để kiểm tra 2 link tương đối cùng BV & guard BV."""
        qjs_bin = os.path.join(REPO_ROOT, "qjs.exe")
        if not os.path.exists(qjs_bin):
            self.skipTest("Không tìm thấy qjs.exe trong repo")

        content_js_path = os.path.join(REPO_ROOT, "extension", "content.js").replace("\\", "/")
        driver_script = f"""
        const fs_stub = null;
        globalThis.__HM_TEST__ = {{}};
        globalThis.chrome = {{
          runtime: {{ getURL: (x) => x, onMessage: {{ addListener: () => {{}} }}, sendMessage: () => Promise.resolve({{}}) }},
          storage: {{ local: {{ get: (_, cb) => cb({{showFloatingBar: false}}), set: () => {{}} }} }}
        }};
        function makeEl(href, title) {{
          return {{
            tagName: 'A',
            href: href,
            innerText: title,
            getAttribute: (k) => k === 'href' ? href : (k === 'title' ? title : null),
            querySelector: () => null,
            querySelectorAll: () => [],
            closest: () => null,
          }};
        }}
        const pageBili = 'https://www.bilibili.com/video/BV13UyUY6EPW/?p=1';
        const cards = [
          makeEl('/video/BV13UyUY6EPW/?p=9&spm_id_from=333.788', 'Tap 9'),
          makeEl('/video/BV13UyUY6EPW/?p=10', 'Tap 10'),
          makeEl('?p=11', 'Tap 11'),
          makeEl('?spm_id_from=333.788', 'Khong phai part'),
          makeEl('/video/BVOther999/', 'Video khac'),
        ];
        globalThis.window = {{
          location: {{ href: pageBili, hostname: 'www.bilibili.com', pathname: '/video/BV13UyUY6EPW/' }},
          addEventListener: () => {{}},
          scrollBy: () => {{}}
        }};
        globalThis.document = {{
          readyState: 'complete',
          head: {{ appendChild: () => {{}} }},
          documentElement: {{ appendChild: () => {{}} }},
          body: {{ appendChild: () => {{}} }},
          title: 'Series Chinh',
          getElementById: (id) => (id === 'hm-floating-container' || id === 'hm-interceptor-script') ? null : ({{ addEventListener: () => {{}}, style: {{}} }}),
          querySelector: () => null,
          querySelectorAll: () => cards,
          addEventListener: () => {{}},
          createElement: () => ({{ id: '', style: {{}}, innerHTML: '', appendChild: () => {{}}, addEventListener: () => {{}} }}),
        }};
        globalThis.setInterval = () => 1;
        globalThis.setTimeout = () => 1;
        """

        with open(os.path.join(REPO_ROOT, "extension", "content.js"), "r", encoding="utf-8") as f:
            content_src = f.read()

        eval_footer = """
        const itemMap = new Map();
        globalThis.__HM_TEST__.collectCurrentItems(itemMap);
        const resolveFn = globalThis.__HM_TEST__.resolveCollectedMediaUrl;
        const dyRel = resolveFn('/video/7412345678901234567', 'https://www.douyin.com/user/MS4w');
        const out = {
          collected: Array.from(itemMap.entries()),
          dyRel: dyRel,
          invalidZeroP: resolveFn('?p=0', 'https://www.bilibili.com/video/BV13UyUY6EPW/?p=1'),
          biliWithVidParam: resolveFn('/video/BV13UyUY6EPW/?vid=999&p=12', 'https://www.bilibili.com/video/BV13UyUY6EPW/'),
        };
        console.log(JSON.stringify(out));
        """

        test_js = os.path.join(self.tmpdir, "test_ext.js")
        with open(test_js, "w", encoding="utf-8") as f:
            f.write(driver_script + "\n" + content_src + "\n" + eval_footer)

        proc = subprocess.run([qjs_bin, test_js], capture_output=True, text=True, encoding="utf-8", check=True)
        res = json.loads(proc.stdout.strip().splitlines()[-1])

        collected = dict(res["collected"])
        self.assertIn("bili:BV13UyUY6EPW#p9", collected)
        self.assertIn("bili:BV13UyUY6EPW#p10", collected)
        self.assertIn("bili:BV13UyUY6EPW#p11", collected)
        self.assertIn("bili:BVOther999", collected)
        self.assertEqual(collected["bili:BV13UyUY6EPW#p9"]["url"], "https://www.bilibili.com/video/BV13UyUY6EPW?p=9")
        self.assertEqual(collected["bili:BV13UyUY6EPW#p10"]["url"], "https://www.bilibili.com/video/BV13UyUY6EPW?p=10")
        self.assertEqual(collected["bili:BV13UyUY6EPW#p11"]["url"], "https://www.bilibili.com/video/BV13UyUY6EPW?p=11")
        self.assertEqual(collected["bili:BVOther999"]["url"], "https://www.bilibili.com/video/BVOther999")
        # Link '?spm_id_from=...' không có p hợp lệ KHÔNG được thêm vào itemMap
        self.assertEqual(len(collected), 4)
        self.assertIsNone(res["invalidZeroP"])
        # Link Bilibili chứa vid= KHÔNG được nhảy sang Douyin
        self.assertEqual(res["biliWithVidParam"]["platform"], "bilibili")
        self.assertEqual(res["biliWithVidParam"]["canonicalUrl"], "https://www.bilibili.com/video/BV13UyUY6EPW?p=12")
        # Link tương đối trên trang Douyin vẫn bắt đúng Douyin
        self.assertEqual(res["dyRel"]["platform"], "douyin")
        self.assertEqual(res["dyRel"]["canonicalUrl"], "https://www.douyin.com/video/7412345678901234567")

    def test_bilibili_patch_fallback_defaults_to_p01_when_noplaylist(self):
        """Nhánh HTML fallback trong bilibili_patch khi thiếu p và noplaylist=True phải chọn phần 1 (p01)."""
        import bilibili_patch

        fake_detail = {
            "data": {
                "View": {
                    "bvid": "BV13UyUY6EPW",
                    "aid": 123,
                    "title": "Series Bilibili",
                    "pic": "https://img/p.jpg",
                    "desc": "d",
                    "duration": 100,
                    "cid": 111,
                    "pages": [
                        {"page": 1, "cid": 111, "part": "Tap Dau"},
                        {"page": 2, "cid": 222, "part": "Tap Hai"},
                    ],
                },
                "Card": {"card": {"name": "UP", "mid": 99}},
            }
        }

        def _boom_initial(self_ie, u):
            raise Exception("Unable to extract initial state")

        base_ie = type("FakeBiliIE", (), {"_real_extract": _boom_initial})
        with patch("yt_dlp.extractor.bilibili.BiliBiliIE", base_ie):
            bilibili_patch.patch_bilibili_anti_throttling()
            fake_inst = base_ie()
            fake_inst._yes_playlist = lambda *a: False
            fake_inst.geo_verification_headers = lambda: {}
            fake_inst._sign_wbi = lambda q, _vid: q
            fake_inst._match_valid_url = lambda u: MagicMock(group=lambda *k: ("13UyUY6EPW", "BV"))
            fake_inst.extract_formats = lambda _p: [{"url": "https://upos-sz-mirrorcos.bilivideo.com/test.m4s", "height": 1080}]
            fake_inst._get_subtitles = lambda *a: {}
            fake_inst._download_playinfo = lambda bvid, cid, headers=None: {"dash": {}}
            fake_inst._download_json = lambda *a, **kw: fake_detail
            res_info = fake_inst._real_extract(BASE_BILI_URL)
        self.assertEqual(res_info["title"], "Series Bilibili p01 Tap Dau")

    def test_bilibili_patch_preserves_generator_entries(self):
        """patch_bilibili_anti_throttling khong duoc lam can kiet generator entries khi quet anthology."""
        import bilibili_patch

        def _playlist_extract(self_ie, u):
            def _gen():
                yield {
                    "id": "BV13UyUY6EPW_p1",
                    "url": "https://www.bilibili.com/video/BV13UyUY6EPW?p=1",
                    "formats": [{"url": "https://cn-gdgz-ct-01-01.mcdn.bilivideo.cn/a.m4s", "height": 1080}],
                }
                yield {
                    "id": "BV13UyUY6EPW_p2",
                    "url": "https://www.bilibili.com/video/BV13UyUY6EPW?p=2",
                    "formats": [{"url": "https://upos-sz-mirrorcos.bilivideo.com/b.m4s", "height": 1080}],
                }
            return {"_type": "playlist", "id": "BV13UyUY6EPW", "entries": _gen()}

        base_ie = type("FakeBiliGenIE", (), {"_real_extract": _playlist_extract})
        with patch("yt_dlp.extractor.bilibili.BiliBiliIE", base_ie):
            bilibili_patch.patch_bilibili_anti_throttling()
            fake_inst = base_ie()
            res_info = fake_inst._real_extract(BASE_BILI_URL)
            entries = list(res_info["entries"])
        self.assertEqual(len(entries), 2)
        self.assertTrue(entries[0]["formats"][0]["url"].startswith("https://upos-sz-mirrorcos.bilivideo.com/"))

    def test_scan_worker_bilibili_anthology_mode2_preserves_parts_and_titles(self):
        """ScanWorker mode=2 voi entry flat Bilibili khong co title van giu dung pNN va thumbnail."""
        from scan_worker import ScanWorker

        flat_info = {
            "_type": "playlist",
            "id": "BV13UyUY6EPW",
            "title": LONG_BILI_TITLE,
            "thumbnail": "https://img/bili_cover.jpg",
            "entries": [
                {"ie_key": "BiliBili", "_type": "url", "url": "https://www.bilibili.com/video/BV13UyUY6EPW?p=1"},
                {"ie_key": "BiliBili", "_type": "url", "url": "https://www.bilibili.com/video/BV13UyUY6EPW?p=2"},
            ],
        }
        sw = ScanWorker(BASE_BILI_URL, mode=2, limit=15, browser="None")
        sw._get_cookie_sources = lambda: []
        items = []
        done = []
        sw.found_item.connect(lambda t, u, th, h, f: items.append((t, u, th)))
        sw.finished.connect(lambda m: done.append(m))

        with patch("scan_worker.yt_dlp.YoutubeDL") as mock_ydl_cls:
            ydl = mock_ydl_cls.return_value.__enter__.return_value
            ydl.extract_info.return_value = flat_info
            sw.run()

        self.assertEqual(len(items), 2)
        self.assertNotEqual(items[0][0], "Unknown")
        self.assertIn("p01", items[0][0].lower())
        self.assertIn("p02", items[1][0].lower())
        self.assertEqual(items[0][1], "https://www.bilibili.com/video/BV13UyUY6EPW?p=1")
        self.assertEqual(items[1][1], "https://www.bilibili.com/video/BV13UyUY6EPW?p=2")
        self.assertEqual(items[0][2], "https://img/bili_cover.jpg")
        self.assertEqual(done, ["Quét xong!"])


if __name__ == "__main__":
    unittest.main()
