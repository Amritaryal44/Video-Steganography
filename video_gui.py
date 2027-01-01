"""Simple window for hiding one video inside another."""
import os
import tkinter as tk
from tkinter import ttk

import video_core as core
from common import StegoError, StegoWindow, VideoInfo, size_text


class App(StegoWindow):
    def __init__(self):
        super().__init__("Video in Video")
        self.cover, self.secret, self.output = tk.StringVar(), tk.StringVar(), tk.StringVar()
        self.carrier, self.revealed = tk.StringVar(), tk.StringVar()
        self.password, self.password2 = tk.StringVar(), tk.StringVar()
        tab = self.add_tab("  Hide  ")
        self.path_row(tab, 0, "Cover video", self.cover, lambda: self.pick_video(self.cover, self.chosen))
        self.hint(tab, 1, text="The video people will see. It must be at least as long as the secret one.")
        self.path_row(tab, 2, "Secret video", self.secret, lambda: self.pick_video(self.secret, self.chosen))
        self.about = self.hint(tab, 3, text="The video to hide. It comes back with slightly rougher colour and sound.")
        self.password_row(tab, 4, self.password, "optional; if set, it is needed to reveal the video")
        self.path_row(tab, 5, "Save new video as", self.output,
                      lambda: self.pick_save(self.output, [("MKV video", "*.mkv")]))
        self.hint(tab, 6, text="The new video is lossless, so it is very large. Play it in VLC. Send it as a file: "
                               "converting it or uploading it to YouTube, WhatsApp etc. destroys the hidden video.")
        self.hide_button = self.go_button(tab, 7, "Hide the secret video", self.do_hide)

        tab = self.add_tab("  Reveal  ")
        self.path_row(tab, 0, "Video", self.carrier, lambda: self.pick_video(self.carrier, self.carrier_chosen))
        self.hint(tab, 1, text="A video made on the Hide tab.")
        self.password_row(tab, 2, self.password2, "only if one was used")
        self.path_row(tab, 3, "Save secret video as", self.revealed,
                      lambda: self.pick_save(self.revealed, [("MP4 video", "*.mp4")]))
        self.reveal_button = self.go_button(tab, 4, "Reveal the secret video", self.do_reveal)
        self.play = ttk.Button(tab, text="Play revealed video", state="disabled",
                               command=lambda: os.startfile(self.last))
        self.play.grid(row=5, column=0, columnspan=3, sticky="w", pady=(10, 0))

    def chosen(self, _path):
        if self.cover.get():
            self.output.set(os.path.splitext(self.cover.get())[0] + "_hidden.mkv")
        if not (self.cover.get() and self.secret.get()):
            return
        try:
            cover, secret = VideoInfo(self.cover.get()), VideoInfo(self.secret.get())
            core.check_pair(cover, secret)
        except StegoError as error:
            self.say_error(str(error))
            return
        self.about["text"] = (f"Cover {cover.duration:.0f} s, secret {secret.duration:.0f} s. The new video will be "
                              f"{secret.duration:.0f} s long and up to about "
                              f"{size_text(core.estimate_size(cover, secret))}.")

    def carrier_chosen(self, path):
        self.revealed.set(os.path.splitext(path)[0] + "_revealed.mp4")

    def do_hide(self):
        password = self.password.get()
        cover, secret, output = (v.get().strip() for v in (self.cover, self.secret, self.output))
        if not (cover and secret and output):
            return self.say_error("Choose both videos and where to save the new one.")
        self.start("Hiding…", lambda progress, cancel: core.hide(cover, secret, output, password, progress, cancel),
                   lambda path: self.status.set(f"Done, and checked that it reads back. Saved {path} "
                                                f"({size_text(os.path.getsize(path))})."))

    def do_reveal(self):
        password = self.password2.get()
        source, output = self.carrier.get().strip(), self.revealed.get().strip()
        if not (source and output):
            return self.say_error("Choose the video and where to save the secret one.")
        self.play["state"] = "disabled"
        self.start("Revealing…", lambda progress, cancel: core.reveal(source, output, password, progress, cancel), self.done)

    def done(self, path):
        self.last = path
        self.play["state"] = "normal"
        self.status.set(f"Hidden video saved as {path}")


if __name__ == "__main__":
    App().mainloop()
