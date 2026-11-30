"""Hybrid player: VLC plays the videos and pictures, mpv draws menus/messages.

Why: on a Raspberry Pi 3B+ mpv either drops ~65 % of the frames of a 1080p30 H.264 video
(hardware decoding with copy-back) or shows no picture at all (zero-copy), while the
Raspberry Pi build of VLC (drm_avcodec + drm_vout) plays it with 0 lost frames at ~18 % CPU.

Only one program can own the screen (DRM master). Normally VLC owns it and mpv sits idle
without a window. When the on-screen menu, a full-screen message or the "nothing to play"
screen is needed, VLC is stopped (its position remembered) and mpv takes the screen; when
that is over, VLC starts again where it stopped.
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

from . import config
from .media import media_type
from .player import OVERLAY_ANNOUNCE, OVERLAY_FADE, OVERLAY_MENU, OVERLAY_TOAST, MpvPlayer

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
        if self.running() and log.isEnabledFor(logging.INFO):
            import traceback
            log.info("VLC stop requested by: %s", " <- ".join(
                f"{f.name}:{f.lineno}" for f in reversed(traceback.extract_stack()[-6:-1])))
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


class HybridPlayer(MpvPlayer):
    def __init__(self, library, state):
        super().__init__(library, state)
        self.vlc = VlcProcess()
        self._holds = set()          # reasons mpv must own the screen: "menu", "announce"
        self._resume = None          # (file name, seconds) where VLC should continue
        self._paused = False
        self._screen = None          # "vlc" | "mpv"
        self._switch = threading.RLock()
        self._ready = False          # vlc engine: the first reload has decided who owns the screen
        threading.Thread(target=self._watch_vlc, name="vlc-watch", daemon=True).start()

    # ---------- engine ----------
    def engine(self):
        return "vlc" if self.state.get("engine") == "vlc" and VlcProcess.available() else "mpv"

    def _fade_enabled(self):
        return self.engine() == "mpv" and super()._fade_enabled()

    def start(self):
        super().start()   # mpv supervisor: starts mpv only when _mpv_should_run()
        threading.Thread(target=self.reload, name="vlc-first-load", daemon=True).start()

    # ---------- screen ownership ----------
    def _need_mpv(self):
        return bool(self._holds) or not self.files

    def _mpv_should_run(self):
        """mpv runs only when it has to own the screen (menu, message, nothing to play)
        or when mpv is the chosen engine. Only one program can drive the HDMI output."""
        if not self.output_on:
            return False
        if self.engine() == "mpv" or self._screen == "mpv-fallback":
            return True
        return self._ready and self._screen == "mpv"

    def _wait_mpv(self, timeout=8):
        end = time.time() + timeout
        while self.sock is None and time.time() < end:
            time.sleep(0.1)
        return self.sock is not None

    def _apply_screen(self):
        with self._switch:
            if not self.output_on:
                return
            if self._need_mpv():
                if self.vlc.running():
                    self.vlc.refresh()
                    if self.vlc.current in self.files:
                        self._resume = (self.vlc.current, self.vlc.position)
                    self.vlc.stop()
                self._screen = "mpv"
                self._output_event.set()           # let the supervisor start mpv
                if not self._wait_mpv():
                    log.error("mpv did not start")
                    return
                if "menu" in self._holds and self._resume and "announce" not in self._holds:
                    # frozen frame of the current file behind the menu
                    name, pos = self._resume
                    self.cmd("loadfile", self.library.path(name), "replace", -1, f"start={pos:.1f},pause=yes")
                else:
                    self.cmd("stop")
                self._update_idle()
            elif self._screen != "vlc" or not self.vlc.running():
                self._screen = "switching"
                self._stop_mpv()                   # free the screen for VLC
                for _ in range(30):
                    if self.sock is None:
                        break
                    time.sleep(0.1)
                time.sleep(0.3)
                self._start_vlc()

    def _start_vlc(self):
        files = list(self.files)
        start = 0.0
        if self._resume and self._resume[0] in files:
            i = files.index(self._resume[0])
            files = files[i:] + files[:i]
            if media_type(self._resume[0]) == "video":
                start = self._resume[1]
        st = self.state.get()
        ok = self.vlc.start([self.library.path(f) for f in files], self.loaded_mode == "single",
                            st["image_duration"], st["volume"], start, self._paused)
        if ok:
            self._screen = "vlc"
        else:
            log.error("VLC failed - falling back to mpv for now")
            self._screen = "mpv-fallback"
            self._output_event.set()

    def _watch_vlc(self):
        """Keep the cached position fresh and restart VLC if it crashes."""
        while True:
            time.sleep(1)
            try:
                if self._screen == "vlc":
                    if self.proc and self.proc.poll() is None:
                        log.info("mpv still running while VLC owns the screen - stopping it")
                        self._stop_mpv()
                    if self.vlc.running():
                        self.vlc.refresh()
                        if self.vlc.current in self.files:
                            self._resume = (self.vlc.current, self.vlc.position)
                    elif self.output_on and not self._holds:
                        log.warning("VLC stopped unexpectedly - restarting")
                        with self._switch:
                            self._start_vlc()
            except Exception:  # noqa: BLE001
                log.exception("VLC watch failed")

    # ---------- playlist ----------
    def reload(self):
        if self.engine() == "mpv":
            with self._switch:
                if self.vlc.running():
                    self.vlc.stop()
                self._screen = "mpv"
                self._output_event.set()
            return super().reload()
        with self._switch:
            if self._screen == "mpv-fallback":
                return super().reload()
            mode, files = self.build_list()
            self._ready = True
            # Nothing to do if the same files are playing (for shuffle the order does not matter).
            same = mode == self.loaded_mode and set(files) == set(self.files) and self._screen == "vlc" \
                and self.vlc.running() and (mode == "shuffle" or files == self.files)
            if same:
                return
            cur = self.current()
            if self.vlc.running():
                self.vlc.refresh()
                cur = self.vlc.current
                self._resume = (cur, self.vlc.position) if cur in files else None
                self.vlc.stop()
                self._screen = None
            elif self._resume and self._resume[0] not in files:
                self._resume = None
            self.files, self.loaded_mode = files, mode
            if mode == "single" and files:
                self._resume = (files[0], 0.0)
            if self._screen == "vlc" or self._need_mpv():
                self._apply_screen()
            elif self._screen != "mpv":
                self._apply_screen()

    def current(self):
        if self.engine() == "mpv":
            return super().current()
        if self._screen == "vlc" and self.vlc.running():
            return self.vlc.current
        return self._resume[0] if self._resume else None

    def is_paused(self):
        return super().is_paused() if self.engine() == "mpv" else self._paused

    def set_pause(self, value):
        if self.engine() == "mpv":
            return super().set_pause(value)
        self._paused = bool(value)
        if self.vlc.running():
            self.vlc.refresh()
            if (self.vlc.state == "paused") != self._paused:
                self.vlc.command("pause")

    def _step(self, delta):
        if not self.files:
            return
        if self._screen == "vlc" and self.vlc.running():
            self.vlc.command("next" if delta > 0 else "prev")
            return
        cur = self._resume[0] if self._resume and self._resume[0] in self.files else self.files[0]
        self._resume = (self.files[(self.files.index(cur) + delta) % len(self.files)], 0.0)
        if self._screen == "mpv" and "menu" in self._holds:
            self._apply_screen()   # update the frozen frame

    def next(self):
        return super().next() if self.engine() == "mpv" else self._step(1)

    def prev(self):
        return super().prev() if self.engine() == "mpv" else self._step(-1)

    def jump_to(self, name):
        if self.engine() == "mpv" or self.loaded_mode == "single":
            return super().jump_to(name)
        if name not in self.files:
            return
        with self._switch:
            self._resume = (name, 0.0)
            self._paused = False
            if self.vlc.running():
                self.vlc.stop()
                self._screen = None
            self._apply_screen()

    def set_volume(self, vol):
        super().set_volume(vol)
        if self.vlc.running():
            self.vlc.command(f"volume {int(int(vol) * 256 / 100)}")

    def set_image_duration(self, sec):
        super().set_image_duration(sec)
        if self.engine() == "vlc" and self.vlc.running():
            with self._switch:   # VLC reads it only at start
                self.vlc.refresh()
                self._resume = (self.vlc.current, self.vlc.position)
                self.vlc.stop()
                self._screen = None
                self._apply_screen()

    def screenshot(self, path):
        if self.engine() == "mpv" or self._screen != "vlc":
            return super().screenshot(path)
        name, pos = self._resume or (None, 0)
        if not name:
            return False
        seek = ["-ss", f"{pos:.1f}"] if media_type(name) == "video" else []
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", *seek, "-i", self.library.path(name),
                            "-frames:v", "1", "-q:v", "3", path], capture_output=True, timeout=30)
        return r.returncode == 0 and os.path.isfile(path)

    def set_output(self, on):
        if self.engine() == "mpv":
            return super().set_output(on)
        if not on:
            with self._switch:
                if self.vlc.running():
                    self.vlc.refresh()
                    self._resume = (self.vlc.current, self.vlc.position)
                    self.vlc.stop()
                self._screen = None
            super().set_output(False)
            self._resume_file = None   # the hybrid player resumes by itself
        else:
            super().set_output(True)
            threading.Thread(target=self._apply_screen, daemon=True).start()

    def _on_mpv_connect(self):
        if self.engine() == "mpv" or self._screen == "mpv-fallback":
            super()._on_mpv_connect()
        # vlc engine: keep the playlist state, mpv is only the screen for menus/messages

    def status(self):
        s = super().status()
        s["engine"] = self.engine()
        return s

    # ---------- OSD ----------
    def overlay(self, oid, ass_text, z=0):
        if self.engine() == "mpv":
            return super().overlay(oid, ass_text, z)
        if oid in (OVERLAY_TOAST, OVERLAY_FADE) and self._screen == "vlc":
            return   # short notices are not worth interrupting the video
        super().overlay(oid, ass_text, z)
        hold = {OVERLAY_MENU: "menu", OVERLAY_ANNOUNCE: "announce"}.get(oid)
        if hold and (hold in self._holds) != bool(ass_text):
            if ass_text:
                self._holds.add(hold)
            else:
                self._holds.discard(hold)
            threading.Thread(target=self._apply_screen, daemon=True).start()
