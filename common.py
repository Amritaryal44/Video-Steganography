"""FFmpeg plumbing and the small Tk window base used by the GUI."""
import ctypes
import glob
import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import tkinter as tk
from fractions import Fraction
from tkinter import filedialog, messagebox, ttk

VIDEO_TYPES = [("Video files", "*.mp4 *.mkv *.mov *.avi *.webm *.m4v *.ts *.wmv"), ("All files", "*.*")]
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class StegoError(Exception):
    """A problem described in words the user can act on."""


class Cancelled(Exception):
    pass


# ---------------------------------------------------------------- ffmpeg

def find_tool(name):
    found = shutil.which(name)
    if found:
        return found
    # winget installs are missing from PATH until the next sign-in.
    pattern = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Packages",
                           "Gyan.FFmpeg*", "*", "bin", name + ".exe")
    hits = sorted(glob.glob(pattern))
    if hits:
        return hits[-1]
    raise StegoError("FFmpeg was not found on this computer. Install it with:\n\nwinget install Gyan.FFmpeg")


class VideoInfo:
    def __init__(self, path):
        if not os.path.isfile(path):
            raise StegoError("Video not found:\n" + path)
        run = subprocess.run([find_tool("ffprobe"), "-v", "error", "-show_streams", "-show_format",
                              "-of", "json", path], capture_output=True, creationflags=NO_WINDOW)
        data = json.loads(run.stdout or b"{}")
        streams = data.get("streams", [])
        video = next((s for s in streams if s.get("codec_type") == "video"
                      and not s.get("disposition", {}).get("attached_pic")), None)
        if run.returncode or not video or not video.get("width"):
            raise StegoError("This file is not a video that FFmpeg can read:\n" + path)
        self.path = path
        self.index = video["index"]
        self.codec = video.get("codec_name", "")
        self.pix_fmt = video.get("pix_fmt", "")
        self.width, self.height = video["width"], video["height"]
        rotation = next((d["rotation"] for d in video.get("side_data_list", []) if "rotation" in d), 0)
        if round(abs(float(rotation))) % 180 == 90:  # FFmpeg turns phone videos upright on decode
            self.width, self.height = self.height, self.width
        self.fps = Fraction(25)
        for key in ("avg_frame_rate", "r_frame_rate"):
            num, _, den = video.get(key, "0/0").partition("/")
            if int(num) > 0 and int(den or 1) > 0:
                self.fps = Fraction(int(num), int(den or 1))
                break
        self.duration = float(video.get("duration") or data.get("format", {}).get("duration") or 0)
        self.frames = round(self.duration * self.fps)
        self.sar = video.get("sample_aspect_ratio", "1:1")
        self.colour = []
        for key, flag in (("color_range", "-color_range"), ("color_space", "-colorspace"),
                          ("color_primaries", "-color_primaries"), ("color_transfer", "-color_trc")):
            if video.get(key) not in (None, "unknown", "reserved", "gbr"):
                self.colour += [flag, video[key]]
        audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
        self.audio_codec = audio.get("codec_name") if audio else None
        self.sample_rate = int(audio["sample_rate"]) if audio else 0
        self.channels = int(audio["channels"]) if audio else 0


class Pipe:
    """An ffmpeg process that feeds us raw frames (mode 'r') or takes them from us (mode 'w')."""

    def __init__(self, args, mode):
        self.mode = mode
        self.err = tempfile.TemporaryFile()
        self.proc = subprocess.Popen(
            [find_tool("ffmpeg"), "-hide_banner", "-v", "error", "-nostdin", "-y"] + args,
            stdin=subprocess.PIPE if mode == "w" else subprocess.DEVNULL,
            stdout=subprocess.PIPE if mode == "r" else subprocess.DEVNULL,
            stderr=self.err, creationflags=NO_WINDOW)

    def __enter__(self):
        return self

    def __exit__(self, kind, *_):
        if kind and self.proc.poll() is None:
            self.proc.kill()
        for stream in (self.proc.stdin, self.proc.stdout):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass
        self.proc.wait()
        self.err.close()

    def _fail(self):
        self.proc.wait()
        self.err.seek(0)
        text = self.err.read().decode("utf-8", "replace").strip()
        raise StegoError("FFmpeg stopped with an error:\n" + (text[-600:] or "no details given"))

    def read(self, size):
        """One whole frame, or None at the end of the video."""
        data = self.proc.stdout.read(size)
        if len(data) == size:
            return data
        if data or self.proc.wait():
            self._fail()
        return None

    def write(self, data):
        try:
            self.proc.stdin.write(data)
        except OSError:
            self._fail()

    def finish(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        if self.proc.wait():
            self._fail()


def run_ffmpeg(args, cancel):
    """Run ffmpeg to completion, stopping it promptly if the user cancels."""
    with Pipe(args, "") as pipe:
        while pipe.proc.poll() is None:
            if cancel.wait(0.1):
                raise Cancelled
        if pipe.proc.returncode:
            pipe._fail()


def check_output(output, *inputs):
    """Refuse to overwrite a source file, and give a temporary name beside the output."""
    for path in inputs:
        if os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(output)):
            raise StegoError("The output must be a different file from the original.")
    folder = os.path.dirname(os.path.abspath(output))
    if not os.path.isdir(folder):
        raise StegoError("The output folder does not exist:\n" + folder)
    stem, ext = os.path.splitext(os.path.abspath(output))
    return f"{stem}.part{os.getpid()}{ext}"


def remove_quietly(path):
    try:
        os.remove(path)
    except OSError:
        pass


def size_text(count):
    for unit in ("bytes", "KB", "MB", "GB"):
        if count < 1024 or unit == "GB":
            return f"{count:,.0f} {unit}" if unit == "bytes" else f"{count:,.1f} {unit}"
        count /= 1024


# ---------------------------------------------------------------- window

class StegoWindow(tk.Tk):
    """Window with tabs, a progress bar and one background job at a time."""

    def __init__(self, title):
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass
        super().__init__()
        self.title(title)
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.busy = False
        self.buttons = []
        style = ttk.Style(self)
        style.configure("Go.TButton", font=("Segoe UI", 11, "bold"), padding=8)
        style.configure("Hint.TLabel", foreground="#555555")
        self.tabs = ttk.Notebook(self)
        self.tabs.pack(fill="both", expand=True, padx=12, pady=(12, 6))
        bottom = ttk.Frame(self)
        bottom.pack(fill="x", padx=12, pady=(0, 12))
        self.bar = ttk.Progressbar(bottom, maximum=1.0)
        self.bar.pack(side="left", fill="x", expand=True)
        self.stop = ttk.Button(bottom, text="Cancel", command=self.cancel.set, state="disabled")
        self.stop.pack(side="left", padx=(8, 0))
        self.status = tk.StringVar(value="Ready.")
        ttk.Label(self, textvariable=self.status, wraplength=620, justify="left").pack(
            fill="x", padx=12, pady=(0, 12))
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.after(100, self.pump)

    def add_tab(self, title):
        tab = ttk.Frame(self.tabs, padding=14)
        tab.columnconfigure(1, weight=1)
        self.tabs.add(tab, text=title)
        return tab

    def path_row(self, tab, row, label, var, pick):
        ttk.Label(tab, text=label).grid(row=row, column=0, sticky="w", pady=5)
        ttk.Entry(tab, textvariable=var, width=56).grid(row=row, column=1, sticky="ew", padx=8)
        button = ttk.Button(tab, text="Browse…", command=pick)
        button.grid(row=row, column=2)
        return button

    def password_row(self, tab, row, var, note):
        ttk.Label(tab, text="Password").grid(row=row, column=0, sticky="w", pady=5)
        frame = ttk.Frame(tab)
        frame.grid(row=row, column=1, columnspan=2, sticky="w", padx=8)
        entry = ttk.Entry(frame, textvariable=var, show="•", width=26)
        entry.pack(side="left")
        shown = tk.BooleanVar(self, False)
        box = ttk.Checkbutton(frame, text="Show", variable=shown,
                              command=lambda: entry.configure(show="" if shown.get() else "•"))
        box.pack(side="left", padx=8)
        box.shown = shown
        ttk.Label(frame, text=note, style="Hint.TLabel").pack(side="left")

    def hint(self, tab, row, **options):
        label = ttk.Label(tab, style="Hint.TLabel", wraplength=600, justify="left", **options)
        label.grid(row=row, column=0, columnspan=3, sticky="w", pady=(2, 6))
        return label

    def go_button(self, tab, row, text, command):
        button = ttk.Button(tab, text=text, style="Go.TButton", command=command)
        button.grid(row=row, column=0, columnspan=3, sticky="ew", pady=(12, 0))
        self.buttons.append(button)
        return button

    def pick_video(self, var, then=None):
        path = filedialog.askopenfilename(parent=self, title="Choose a video", filetypes=VIDEO_TYPES)
        if path:
            var.set(os.path.normpath(path))
            if then:
                then(var.get())

    def pick_save(self, var, types):
        current = var.get()
        path = filedialog.asksaveasfilename(
            parent=self, title="Save as", filetypes=types, defaultextension=types[0][1].lstrip("*"),
            initialdir=os.path.dirname(current) or None, initialfile=os.path.basename(current))
        if path:
            var.set(os.path.normpath(path))

    def say_error(self, text):
        self.status.set(text.split("\n")[0])
        messagebox.showerror(self.title(), text, parent=self)

    def start(self, message, work, done):
        """Run work(progress, cancel) off the window thread, then done(result) on it."""
        if self.busy:
            return
        self.busy = True
        self.cancel.clear()
        self.bar["value"] = 0
        self.status.set(message)
        self.stop["state"] = "normal"
        for button in self.buttons:
            button["state"] = "disabled"

        def progress(fraction, text=None):
            self.events.put(("progress", (fraction, text)))

        def body():
            try:
                self.events.put(("done", (done, work(progress, self.cancel))))
            except Cancelled:
                self.events.put(("cancelled", None))
            except StegoError as error:
                self.events.put(("error", str(error)))
            except Exception as error:  # shown to the user: a silent dead thread would look like a hang
                self.events.put(("error", f"Unexpected problem: {type(error).__name__}: {error}"))

        self.worker = threading.Thread(target=body)
        self.worker.start()

    def pump(self):
        while True:
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "progress":
                self.bar["value"] = min(1.0, value[0])
                if value[1]:
                    self.status.set(value[1])
                continue
            self.busy = False
            self.stop["state"] = "disabled"
            for button in self.buttons:
                button["state"] = "normal"
            self.bar["value"] = 1.0 if kind == "done" else 0
            if kind == "done":
                value[0](value[1])
            elif kind == "cancelled":
                self.status.set("Cancelled. Nothing was saved.")
            else:
                self.say_error(value)
        self.after(100, self.pump)

    def close(self):
        if self.busy:
            if not messagebox.askyesno(self.title(), "A job is still running. Stop it and close?", parent=self):
                return
            self.cancel.set()
        self.destroy()
