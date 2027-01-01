"""Hide one video inside another, and get it back.

Same picture method as encrypt.py / decrypt.py: every cover frame is stored twice, and the
lowest 2 bits of the pair carry the top 4 bits of each secret pixel. Changes from the originals:
any file names, videos without sound, different frame rates, and a save command that current
FFmpeg accepts. Sound now keeps the top 8 bits of the cover and of the secret sample; the
original kept 4 bits of each byte, which put loud noise on the cover. Files made by the original
encrypt.py (PNG video) are recognised and decoded its way.

With a password, the hidden bits of picture and sound are encrypted with AES-256-CTR. The marker,
scrypt salt and password check sit in the low bits of the first 160 samples of the first frame,
so about 53 pixels of the secret video's first picture are lost.
"""
import hashlib
import hmac
import os
import shutil
import tempfile

import numpy as np
from Crypto.Cipher import AES

from common import Cancelled, Pipe, StegoError, VideoInfo, check_output, remove_quietly, run_ffmpeg, size_text

NOTHING = ("No hidden video was found in this file.\n\nEither nothing was hidden in it with this app, or it has been "
           "converted or re-uploaded since (YouTube, WhatsApp and so on), which destroys the hidden video.")

MAGIC = b"VIVLOCK1"
LOCK_SAMPLES = 160  # 40 bytes, 2 bits per sample


class Lock:
    """Password protection: a marker block for the first frame, and keystreams for picture and sound."""

    def __init__(self, password, salt=None):
        salt = salt or os.urandom(16)
        secret = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2 ** 15, r=8, p=1,
                                maxmem=64 * 1024 * 1024, dklen=48)
        self.block = MAGIC + salt + secret[32:]
        self._picture = AES.new(secret[:32], AES.MODE_CTR, nonce=b"picture0")
        self._sound = AES.new(secret[:32], AES.MODE_CTR, nonce=b"sound000")

    @staticmethod
    def _stream(cipher, count):
        return np.frombuffer(cipher.encrypt(bytes(count)), np.uint8)

    def frame(self, low, high):
        """Encrypt or decrypt the two 2-bit halves of one picture."""
        stream = self._stream(self._picture, low.size)
        return low ^ stream & 3, high ^ stream >> 2 & 3

    def sound(self, samples):
        return samples ^ self._stream(self._sound, samples.size)

    def block_bits(self):
        data = np.frombuffer(self.block, np.uint8)
        return (data[:, None] >> np.array([6, 4, 2, 0], np.uint8) & 3).ravel()


def _unlock(info, password, size):
    """The Lock for a protected video, or None if it has no password."""
    with _frames(info) as source:
        first = source.read(size)
        source.proc.kill()
    if first is None or size < LOCK_SAMPLES:
        return None
    bits = np.frombuffer(first, np.uint8)[:LOCK_SAMPLES].reshape(-1, 4) & 3
    block = (bits << np.array([6, 4, 2, 0], np.uint8)).sum(axis=1).astype(np.uint8).tobytes()
    if not block.startswith(MAGIC):
        return None
    if not password:
        raise StegoError("This hidden video is protected. Enter the password and try again.")
    lock = Lock(password, block[8:24])
    if not hmac.compare_digest(lock.block, block):
        raise StegoError("Wrong password.")
    return lock


def cover_size(cover):
    """Cover size in square pixels."""
    num, _, den = cover.sar.partition(":")
    if num.isdigit() and den.isdigit() and int(num) and int(den):
        return round(cover.width * int(num) / int(den)), cover.height
    return cover.width, cover.height


def estimate_size(cover, secret):
    """Rough size of the result: the hidden bits look random, so they hardly compress."""
    width, height = cover_size(cover)
    return int(width * height * 3 * 2 * secret.duration * float(cover.fps) * 0.45)


def check_pair(cover, secret):
    if cover.duration and secret.duration > cover.duration + 0.5:
        raise StegoError(f"The secret video ({secret.duration:.0f} s) is longer than the cover video "
                         f"({cover.duration:.0f} s). Choose a longer cover.")


def _samples(path, rate, channels, folder, name, cancel, seconds=None):
    target = os.path.join(folder, name)
    limit = ["-t", str(seconds)] if seconds else []
    run_ffmpeg(["-i", path, "-map", "0:a:0"] + limit +
               ["-ar", str(rate), "-ac", str(channels), "-f", "s16le", target], cancel)
    return np.fromfile(target, "<u2")


def _audio_args(cover, secret, folder, lock, cancel):
    """FFmpeg input and output options for the result's sound, and the samples to verify."""
    if not secret.audio_codec:
        if not cover.audio_codec:
            return [], ["-map", "0:v"], None
        # FLAC tells reveal() that no sound is hidden.
        return (["-t", str(secret.duration), "-i", cover.path],
                ["-map", "0:v", "-map", "1:a:0", "-c:a", "flac"], None)
    rate, channels = secret.sample_rate, min(secret.channels, 2)
    hidden = _samples(secret.path, rate, channels, folder, "secret.raw", cancel)
    mixed = np.zeros_like(hidden)
    if cover.audio_codec:
        sound = _samples(cover.path, rate, channels, folder, "cover.raw", cancel, secret.duration or None)
        count = min(sound.size, mixed.size)
        mixed[:count] = sound[:count]
    top = hidden >> 8
    mixed = mixed & 0xFF00 | (lock.sound(top) if lock else top)
    target = os.path.join(folder, "mixed.raw")
    mixed.astype("<u2").tofile(target)
    return (["-f", "s16le", "-ar", str(rate), "-ac", str(channels), "-i", target],
            ["-map", "0:v", "-map", "1:a", "-c:a", "pcm_s16le"], mixed)


def hide(cover_path, secret_path, output, password, progress, cancel):
    """Write a lossless video that looks like the cover and contains the secret."""
    if not output.lower().endswith(".mkv"):
        raise StegoError("The new video's name must end in .mkv.")
    part = check_output(output, cover_path, secret_path)
    cover, secret = VideoInfo(cover_path), VideoInfo(secret_path)
    check_pair(cover, secret)
    need, free = estimate_size(cover, secret), shutil.disk_usage(os.path.dirname(part)).free
    if need > free:
        raise StegoError(f"Not enough disk space: the new video needs about {size_text(need)} "
                         f"and {size_text(free)} is free.")
    width, height = cover_size(cover)
    size, total = width * height * 3, max(1, round(secret.duration * cover.fps))
    if password and size < LOCK_SAMPLES:
        raise StegoError("The cover video's picture is too small for a password.")
    lock = Lock(password) if password else None
    fit = (f"fps={cover.fps},scale=iw*max(sar\\,0.01):ih,setsar=1,"
           f"scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2")
    raw = ["-pix_fmt", "bgr24", "-f", "rawvideo"]
    folder = tempfile.mkdtemp(prefix="hide-video-")
    try:
        progress(0, "Preparing the sound…")
        audio_in, audio_out, mixed = _audio_args(cover, secret, folder, lock, cancel)
        progress(0, "Hiding…")
        sent, done, last = hashlib.blake2b(), 0, None
        with Pipe(["-i", cover_path, "-map", f"0:{cover.index}", "-vf",
                   f"fps={cover.fps},scale={width}:{height},setsar=1"] + raw + ["-"], "r") as covers, \
                Pipe(["-i", secret_path, "-map", f"0:{secret.index}", "-vf", fit] + raw + ["-"], "r") as secrets, \
                Pipe(["-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{width}x{height}", "-r", str(cover.fps * 2),
                      "-i", "-"] + audio_in + audio_out +
                     ["-c:v", "libx264rgb", "-preset", "ultrafast", "-qp", "0", part], "w") as sink:
            missing = 0
            while (hidden := secrets.read(size)) is not None:
                if cancel.is_set():
                    raise Cancelled
                frame = covers.read(size) if not missing else None
                if frame is None:  # allow the cover to end a moment early by holding its last picture
                    missing += 1
                    if last is None or missing > cover.fps:
                        raise StegoError("The cover video ended before the secret video. Choose a longer cover.")
                    frame = last
                last = frame
                base = np.frombuffer(frame, np.uint8) & 0xFC
                secret_pixels = np.frombuffer(hidden, np.uint8)
                low, high = secret_pixels >> 4 & 3, secret_pixels >> 6
                if lock:
                    low, high = lock.frame(low, high)
                    if not done:
                        low[:LOCK_SAMPLES] = lock.block_bits()
                for bits in (low, high):
                    data = (base | bits).tobytes()
                    sent.update(data)
                    sink.write(data)
                done += 1
                progress(0.7 * done / max(total, done))
            if not done:
                raise StegoError("The secret video has no pictures in it.")
            sink.finish()
        progress(0.7, "Checking that the hidden video can be read back…")
        back, count = hashlib.blake2b(), 0
        with _frames(VideoInfo(part)) as source:
            while (data := source.read(size)) is not None:
                if cancel.is_set():
                    raise Cancelled
                back.update(data)
                count += 1
                progress(0.7 + 0.3 * count / (2 * done))
        good = back.digest() == sent.digest()
        if good and mixed is not None:
            run_ffmpeg(["-i", part, "-map", "0:a", "-f", "s16le", os.path.join(folder, "check.raw")], cancel)
            good = np.array_equal(np.fromfile(os.path.join(folder, "check.raw"), "<u2"), mixed)
        if not good:
            raise StegoError("The check failed: the hidden video did not read back correctly, so nothing was saved.")
        os.replace(part, output)
    finally:
        remove_quietly(part)
        shutil.rmtree(folder, ignore_errors=True)
    return output


def _frames(info):
    return Pipe(["-i", info.path, "-map", f"0:{info.index}", "-fps_mode", "passthrough",
                 "-pix_fmt", "bgr24", "-f", "rawvideo", "-"], "r")


def reveal(path, output, password, progress, cancel):
    """Save the hidden video as an ordinary MP4."""
    if not output.lower().endswith(".mp4"):
        raise StegoError("The revealed video's name must end in .mp4.")
    part = check_output(output, path)
    info = VideoInfo(path)
    if info.pix_fmt not in ("gbrp", "rgb24", "bgr24"):
        raise StegoError(NOTHING)
    size, total = info.width * info.height * 3, max(1, info.frames / 2)
    lock = _unlock(info, password, size)
    folder = tempfile.mkdtemp(prefix="reveal-video-")
    try:
        audio_in, audio_out = [], ["-map", "0:v"]
        if info.audio_codec == "pcm_s16le":
            progress(0, "Recovering the sound…")
            sound = _samples(path, info.sample_rate, info.channels, folder, "mixed.raw", cancel)
            if info.codec == "png":
                sound = (sound & 0x0F0F) << 4
            else:
                sound = (lock.sound(sound & 0xFF) if lock else sound & 0xFF) << 8
            target = os.path.join(folder, "secret.raw")
            sound.astype("<u2").tofile(target)
            audio_in = ["-f", "s16le", "-ar", str(info.sample_rate), "-ac", str(info.channels), "-i", target]
            audio_out += ["-map", "1:a", "-c:a", "aac", "-b:a", "192k"]
        progress(0, "Revealing…")
        with _frames(info) as source, \
                Pipe(["-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{info.width}x{info.height}",
                      "-r", str(info.fps / 2), "-i", "-"] + audio_in + audio_out +
                     ["-vf", "crop=trunc(iw/2)*2:trunc(ih/2)*2,scale=out_color_matrix=bt709:out_range=tv",
                      "-c:v", "libx264", "-crf", "16", "-preset", "fast", "-pix_fmt", "yuv420p",
                      "-colorspace", "bt709", "-color_range", "tv", "-movflags", "+faststart", part], "w") as sink:
            done = 0
            while (first := source.read(size)) is not None:
                if cancel.is_set():
                    raise Cancelled
                second = source.read(size)
                if second is None:
                    if not done:
                        raise StegoError(NOTHING)
                    break
                low, high = np.frombuffer(first, np.uint8), np.frombuffer(second, np.uint8)
                if ((low ^ high) & 0xFC).any():  # a pair always shares its top 6 bits
                    raise StegoError(NOTHING)
                low, high = low & 3, high & 3
                if lock:
                    low, high = lock.frame(low, high)
                    if not done:
                        low[:LOCK_SAMPLES] = high[:LOCK_SAMPLES] = 0
                sink.write((low << 4 | high << 6).tobytes())
                done += 1
                progress(done / max(total, done))
            if not done:
                raise StegoError(NOTHING)
            sink.finish()
        os.replace(part, output)
    finally:
        remove_quietly(part)
        shutil.rmtree(folder, ignore_errors=True)
    return output
