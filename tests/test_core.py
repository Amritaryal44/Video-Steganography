"""Run from the project folder:  .venv\\Scripts\\python -m unittest discover tests"""
import os, subprocess, sys, tempfile, threading, unittest
import numpy as np
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import video_core as core
from common import Cancelled, StegoError, VideoInfo, find_tool

QUIET = lambda *_: None


def ff(*args):
    return subprocess.run([find_tool("ffmpeg"), "-v", "error", "-y", *args], check=True, capture_output=True).stdout


def pixels(path, *args):
    return np.frombuffer(ff("-i", path, *args, "-pix_fmt", "gray", "-f", "rawvideo", "-"), np.uint8).astype(int)


def sound(path):
    return np.frombuffer(ff("-i", path, "-map", "0:a", "-ac", "1", "-ar", "44100", "-f", "s16le", "-"), "<i2").astype(float)


class Core(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = os.path.join(cls.tmp.name, "space é")
        os.mkdir(cls.dir)
        x264 = ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
        cls.cover, cls.secret = cls.path("cover.mp4"), cls.path("secret.mp4")
        ff("-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=3", "-f", "lavfi", "-i", "sine=f=300:d=3", *x264, cls.cover)
        ff("-f", "lavfi", "-i", "smptebars=s=640x360:r=30:d=2", "-f", "lavfi", "-i", "sine=f=1000:d=2:r=48000", *x264, cls.secret)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    @classmethod
    def path(cls, name):
        return os.path.join(cls.dir, name)

    def hide(self, cover=None, secret=None, out="out.mkv", cancel=None, password=""):
        return core.hide(cover or self.cover, secret or self.secret, self.path(out), password, QUIET, cancel or threading.Event())

    def reveal(self, path, out="revealed.mp4", password=""):
        return core.reveal(path, self.path(out), password, QUIET, threading.Event())

    def test_round_trip_picture_sound_and_timing(self):
        hidden = self.hide()
        shown = self.reveal(hidden)
        info = VideoInfo(shown)
        self.assertEqual((info.width, info.height, info.fps), (320, 240, 25))
        self.assertAlmostEqual(info.duration, 2, delta=0.1)
        want = pixels(self.secret, "-vf", "fps=25,scale=320:180,pad=320:240:0:30")
        got = pixels(shown)
        count = min(want.size, got.size)
        self.assertLess(abs(want[:count] - got[:count]).mean(), 12)
        cover = pixels(self.cover, "-t", "2", "-r", "50")
        seen = pixels(hidden)
        count = min(cover.size, seen.size)
        self.assertLess(abs(cover[:count] - seen[:count]).mean(), 4)
        for path, tone in ((shown, 1000), (hidden, 300)):
            wave = sound(path)[10000:54100]
            self.assertAlmostEqual(np.argmax(abs(np.fft.rfft(wave))) * 44100 / wave.size, tone, delta=3)

    def test_password(self):
        plain = self.reveal(self.hide(out="plain.mkv"), "plain.mp4")
        locked = self.hide(out="locked.mkv", password="pä ss")
        for password, message in (("", "protected"), ("wrong", "Wrong password")):
            with self.assertRaisesRegex(StegoError, message):
                self.reveal(locked, "no.mp4", password)
        self.assertFalse(os.path.exists(self.path("no.mp4")))
        opened = self.reveal(locked, "opened.mp4", "pä ss")
        a, b = pixels(plain), pixels(opened)
        self.assertEqual(a.size, b.size)
        self.assertLess(abs(a - b).mean(), 0.5)
        self.assertLess(abs(sound(plain) - sound(opened)).max(), 50)
        # Ignoring the password must give noise, not the picture or the sound.
        raw = np.frombuffer(ff("-i", locked, "-map", "0:v", "-pix_fmt", "bgr24", "-f", "rawvideo", "-"), np.uint8) & 3
        for share in np.bincount(raw[320 * 240 * 3 * 2:]) / (raw.size - 320 * 240 * 6):
            self.assertAlmostEqual(share, 0.25, delta=0.01)
        low = np.frombuffer(ff("-i", locked, "-map", "0:a", "-f", "s16le", "-"), "<u2") & 0xFF
        tone = abs(np.fft.rfft(low - low.mean()))
        self.assertLess(tone.max() / tone.mean(), 10)

    def test_password_not_needed_is_ignored(self):
        self.assertTrue(self.reveal(self.hide(), password="anything"))

    def test_missing_sound(self):
        for name, source in (("c0.mp4", self.cover), ("s0.mp4", self.secret)):
            ff("-i", source, "-an", "-c", "copy", self.path(name))
        for cover, secret, heard in ((self.path("c0.mp4"), None, True), (None, self.path("s0.mp4"), False),
                                     (self.path("c0.mp4"), self.path("s0.mp4"), False)):
            with self.subTest(cover=cover, secret=secret):
                self.assertEqual(bool(VideoInfo(self.reveal(self.hide(cover, secret))).audio_codec), heard)

    def test_odd_size_and_stretched_pixels(self):
        ff("-i", self.cover, "-vf", "scale=321:241", "-c:v", "ffv1", "-pix_fmt", "yuv444p", self.path("odd.mkv"))
        ff("-i", self.cover, "-vf", "setsar=4/3", "-c:v", "libx264", self.path("sar.mp4"))
        for name, size in (("odd.mkv", (320, 240)), ("sar.mp4", (426, 240))):
            with self.subTest(name):
                info = VideoInfo(self.reveal(self.hide(self.path(name))))
                self.assertEqual((info.width, info.height), size)

    def test_cover_too_short(self):
        with self.assertRaisesRegex(StegoError, "longer than the cover"):
            self.hide(self.secret, self.cover, out="short.mkv")
        self.assertFalse([f for f in os.listdir(self.dir) if f.startswith("short")])

    def test_ordinary_and_reencoded_videos(self):
        hidden = self.hide()
        ff("-i", hidden, "-c:v", "libx264", "-crf", "23", "-pix_fmt", "yuv420p", self.path("re.mkv"))
        ff("-i", hidden, "-c:v", "libx264rgb", "-crf", "23", self.path("rgb.mkv"))
        for path in (self.cover, self.path("re.mkv"), self.path("rgb.mkv")):
            with self.subTest(path), self.assertRaisesRegex(StegoError, "No hidden video"):
                self.reveal(path, "none.mp4")
        self.assertFalse([f for f in os.listdir(self.dir) if f.startswith("none")])

    def test_cancel(self):
        stop = threading.Event()
        stop.set()
        with self.assertRaises(Cancelled):
            self.hide(out="stop.mkv", cancel=stop)
        self.assertFalse([f for f in os.listdir(self.dir) if f.startswith("stop")])


if __name__ == "__main__":
    unittest.main()
