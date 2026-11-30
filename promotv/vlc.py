"""VLC player for the Raspberry Pi 3.

On a Pi 3B+ mpv either drops ~65 % of the frames of a 1080p30 H.264 video (hardware
decoding with copy-back) or shows no picture at all (zero-copy). The Raspberry Pi build of
VLC (drm_avcodec + drm_vout) plays the same video with 0 lost frames at ~16 % CPU.

VLC owns the screen all the time. Full-screen messages and the "nothing to play" screen are
rendered to pictures and shown by VLC too. The on-screen menu (which needs mpv) is not
available in this mode; everything is controlled from the web panel.
"""
import logging
import os
import shutil
import signal
import socket
import subprocess
import threading
import time
from urllib.parse import unquote, urlparse

from . import config, system
from .media import media_type
from .player import OVERLAY_ANNOUNCE, BasePlayer

log = logging.getLogger(__name__)

VLC_USER = os.environ.get("PROMOTV_VLC_USER", "promotv")
VLC_PORT = 4212
VLC_CONF = os.environ.get("PROMOTV_VLC_CONF", "/etc/promotv/vlc.conf")   # extra arguments, one per line


class VlcProcess:
    """One cvlc process controlled over its "rc" TCP interface."""

    def __init__(self):
        self.proc = None
        self._sock = None
        self._lock = threading.Lock()
        self.current = None      # file name being played
        self.position = 0.0      # seconds into the current file
        self.state = None        # playing | paused | stopped

    @staticmethod
    def available():
        return shutil.which("cvlc") is not None

    def running(self):
        return self.proc is not None and self.proc.poll() is None

    # ---------- process ----------
    def start(self, paths, loop_one, image_duration, volume, start_time=0.0, paused=False):
        self.stop()
        m3u = os.path.join(config.RUN_DIR, "vlc-playlist.m3u")
        with open(m3u, "w", encoding="utf-8") as f:
            f.write("#EXTM3U\n")
            for i, p in enumerate(paths):
                if i == 0 and start_time > 1:
                    f.write(f"#EXTVLCOPT:start-time={start_time:.1f}\n")
                f.write(p + "\n")
        os.chmod(m3u, 0o644)
        args = [
            "cvlc", "-I", "dummy", "--extraintf=rc", f"--rc-host=127.0.0.1:{VLC_PORT}",
            "--fullscreen", "--no-osd", "--no-video-title-show", "--no-snapshot-preview",
            "--no-spu", "--quiet",
            f"--image-duration={-1 if loop_one else int(image_duration)}", "--image-fps=2",
            "--aout=alsa", "--alsa-audio-device=sysdefault:CARD=vc4hdmi",
            "--repeat" if loop_one else "--loop",
        ]
        if paused:
            args.append("--start-paused")
        try:
            with open(VLC_CONF, encoding="utf-8") as f:
                args += [ln.strip() for ln in f if ln.strip() and not ln.lstrip().startswith("#")]
        except OSError:
            pass
        args.append(m3u)
        if os.geteuid() == 0:
            # VLC refuses to run as root
            home = os.path.join(config.RUN_DIR, "vlc-home")
            os.makedirs(home, exist_ok=True)
            shutil.chown(home, VLC_USER, VLC_USER)
            args = ["runuser", "-u", VLC_USER, "--", "env", f"HOME={home}", "XDG_RUNTIME_DIR=" + home] + args
        log.info("Starting VLC (%d files, from %s at %.0f s)", len(paths),
                 os.path.basename(paths[0]) if paths else "-", start_time)
        self.proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
        self.current, self.position, self.state = (os.path.basename(paths[0]) if paths else None), start_time, None
        for _ in range(50):
            if not self.running():
                log.error("VLC exited right after start (code %s)", self.proc.returncode)
                return False
            try:
                self._connect()
                break
            except OSError:
                time.sleep(0.2)
        else:
            log.error("Cannot connect to VLC control port")
            return False
        self.command(f"volume {int(volume * 256 / 100)}")
        return True

    def stop(self):
        with self._lock:
            if self._sock:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None
        if self.running():
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()
            log.info("VLC stopped")
        self.proc = None
        self.state = None

    # ---------- control ----------
    def _connect(self):
        s = socket.create_connection(("127.0.0.1", VLC_PORT), timeout=3)
        self._sock = s
        self._read_until_prompt()

    def _read_until_prompt(self):
        buf = b""
        end = time.time() + 3
        while time.time() < end:
            try:
                chunk = self._sock.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                raise OSError("VLC closed the control connection")
            buf += chunk
            if buf.rstrip().endswith(b">"):
                break
        return buf.decode("utf-8", "replace").replace("\r", "")

    def command(self, text):
        with self._lock:
            if not self.running():
                return ""
            try:
                if self._sock is None:
                    self._connect()
                self._sock.sendall(text.encode() + b"\n")
                return self._read_until_prompt()
            except OSError as e:
                log.debug("VLC command %r failed: %s", text, e)
                self._sock = None
                return ""

    def refresh(self):
        """Update current file / position / state from VLC."""
        out = self.command("status")
        for line in out.splitlines():
            line = line.strip("() >").strip()
            if line.startswith("new input:"):
                uri = line.split(":", 1)[1].strip()
                self.current = os.path.basename(unquote(urlparse(uri).path)) or self.current
            elif line.startswith("state "):
                self.state = line.split()[1]
        t = self.command("get_time").strip("> \n").splitlines()
        if t and t[0].strip().isdigit():
            self.position = float(t[0].strip())


class VlcPlayer(BasePlayer):
    """Plays everything with VLC. Full-screen messages and the "nothing to play" screen are
    rendered to PNG pictures (same design as before, via ffmpeg + libass) and shown by VLC,
    so only one program ever drives the screen. There is no on-screen menu in this mode."""

    has_osd = False

    def __init__(self, library, state):
        super().__init__(library, state)
        self.vlc = VlcProcess()
        self._lock2 = threading.RLock()
        self._resume = None          # (file name, seconds) to continue from
        self._paused = False
        self._card = None            # ASS text of a message / idle screen being shown, or None
        self._announce = None        # ASS text of the full-screen message
        self._showing = None         # "playlist" | "card" | None

    # ---------- lifecycle ----------
    def start(self):
        threading.Thread(target=self.reload, name="vlc-first-load", daemon=True).start()
        threading.Thread(target=self._watch, name="vlc-watch", daemon=True).start()

    def _watch(self):
        """Keep the cached position fresh and restart VLC if it crashes."""
        while True:
            time.sleep(1)
            try:
                with self._lock2:
                    if not self.output_on or self._showing is None:
                        continue
                    if self.vlc.running():
                        if self._showing == "playlist":
                            self.vlc.refresh()
                            if self.vlc.current in self.files:
                                self._resume = (self.vlc.current, self.vlc.position)
                    else:
                        log.warning("VLC stopped unexpectedly - restarting")
                        self._show()
            except Exception:  # noqa: BLE001
                log.exception("VLC watch failed")

    def _remember(self):
        if self._showing == "playlist" and self.vlc.running():
            self.vlc.refresh()
            if self.vlc.current in self.files:
                self._resume = (self.vlc.current, self.vlc.position)

    def _show(self):
        """Start VLC with what should be on the screen right now."""
        self._remember()
        self.vlc.stop()
        self._showing = None
        if not self.output_on:
            return
        st = self.state.get()
        if self._announce or not self.files:
            card = self._announce or self.idle_text
            if not card:
                return
            png = render_card(card, os.path.join(config.RUN_DIR, "card.png"))
            if png and self.vlc.start([png], True, 1, st["volume"]):
                self._showing = "card"
            return
        files = list(self.files)
        start = 0.0
        if self._resume and self._resume[0] in files:
            i = files.index(self._resume[0])
            files = files[i:] + files[:i]
            if media_type(self._resume[0]) == "video":
                start = self._resume[1]
        if self.vlc.start([self.library.path(f) for f in files], self.loaded_mode == "single",
                          st["image_duration"], st["volume"], start, self._paused):
            self._showing = "playlist"

    # ---------- playlist ----------
    def reload(self):
        with self._lock2:
            mode, files = self.build_list()
            same = mode == self.loaded_mode and set(files) == set(self.files) and self._showing == "playlist" \
                and self.vlc.running() and (mode == "shuffle" or files == self.files)
            if same:
                return
            self._remember()
            if self._resume and self._resume[0] not in files:
                self._resume = None
            self.files, self.loaded_mode = files, mode
            if mode == "single" and files:
                self._resume = (files[0], 0.0)
            self._show()

    def current(self):
        if self._showing == "playlist" and self.vlc.running():
            return self.vlc.current
        return None

    def is_paused(self):
        return self._paused

    def set_pause(self, value):
        self._paused = bool(value)
        if self._showing == "playlist" and self.vlc.running():
            self.vlc.refresh()
            if (self.vlc.state == "paused") != self._paused:
                self.vlc.command("pause")

    def _step(self, delta):
        if self._showing == "playlist" and self.vlc.running():
            self.vlc.command("next" if delta > 0 else "prev")

    def next(self):
        self._step(1)

    def prev(self):
        self._step(-1)

    def jump_to(self, name):
        with self._lock2:
            if self.loaded_mode == "single":
                self.state.set(single_file=name)
                self.loaded_mode = None   # force a restart with the new file
                return self.reload()
            if name not in self.files:
                return
            self._remember()
            self._resume = (name, 0.0)
            self._paused = False
            self._showing = None
            self._show()

    def set_volume(self, vol):
        if self.vlc.running():
            self.vlc.command(f"volume {int(int(vol) * 256 / 100)}")

    def set_image_duration(self, sec):
        with self._lock2:   # VLC reads it only at start
            if self._showing == "playlist":
                self._show()

    def screenshot(self, path):
        if self._showing == "card":
            try:
                shutil.copyfile(os.path.join(config.RUN_DIR, "card.png"), path)
                return True
            except OSError:
                return False
        self._remember()
        name, pos = self._resume or (None, 0)
        if not name or self._showing != "playlist":
            return False
        seek = ["-ss", f"{pos:.1f}"] if media_type(name) == "video" else []
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", *seek, "-i", self.library.path(name),
                            "-frames:v", "1", "-q:v", "3", path], capture_output=True, timeout=30)
        return r.returncode == 0 and os.path.isfile(path)

    def set_output(self, on):
        on = bool(on)
        if on == self.output_on:
            return
        with self._lock2:
            if not on:
                self._remember()
                self.vlc.stop()
                self._showing = None
                self.output_on = False
                time.sleep(0.5)
                system.hdmi_power(False)
            else:
                system.hdmi_power(True)
                self.output_on = True
                self._show()

    # ---------- full-screen cards ----------
    def overlay(self, oid, ass_text, z=0):
        """Only the full-screen message matters here; menus, notices and fades need mpv."""
        if oid != OVERLAY_ANNOUNCE:
            return
        with self._lock2:
            if ass_text == self._announce:
                return
            self._announce = ass_text
            self._show()

    def set_idle_text(self, text):
        self.idle_text = text
        with self._lock2:
            if self._showing == "card" and not self._announce:
                self._show()

    def status(self):
        s = super().status()
        s["engine"] = "vlc"
        return s


_ASS_HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,DejaVu Sans,40,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def render_card(ass_events, out_path):
    """Render our ASS events (one per line) into a 1920x1080 PNG with ffmpeg/libass."""
    ass_path = out_path[:-4] + ".ass"
    with open(ass_path, "w", encoding="utf-8") as f:
        f.write(_ASS_HEADER)
        for i, ev in enumerate(ass_events.split("\n")):
            f.write(f"Dialogue: {i},0:00:00.00,0:10:00.00,Default,,0,0,0,,{ev}\n")
    esc = ass_path.replace("\\", "/").replace(":", "\\:")
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=1920x1080:d=1",
                        "-vf", f"ass={esc}", "-frames:v", "1", out_path], capture_output=True, timeout=60)
    if r.returncode != 0:
        log.error("Rendering the screen picture failed: %s", r.stderr.decode(errors="replace")[-300:])
        return None
    os.chmod(out_path, 0o644)
    return out_path
