"""Update the program from a ZIP uploaded in the web panel (no internet / SSH needed).

The ZIP is GitHub's "Download ZIP" of the repository. It is checked and unpacked into
/var/lib/promotv/update/src, then /usr/local/sbin/promotv-update takes over:
  - with the SD card protection on: turn it off, reboot, install, turn it on, reboot
  - otherwise: install and reboot
"""
import json
import logging
import os
import re
import shutil
import subprocess
import zipfile

from . import __version__, config

log = logging.getLogger(__name__)

UPDATE_DIR = os.path.join(config.DATA_DIR, "update")
SRC_DIR = os.path.join(UPDATE_DIR, "src")
ZIP_PATH = os.path.join(UPDATE_DIR, "upload.zip")
LOG_PATH = os.path.join(UPDATE_DIR, "update.log")
INFO_PATH = os.path.join(UPDATE_DIR, "ready.json")
MAX_ZIP = 50 * 1024 * 1024
_VERSION = re.compile(r'__version__\s*=\s*"([^"]+)"')


def _version_tuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def prepare(zip_path):
    """Validate and unpack the ZIP. Returns {"version", "current", "newer"}; raises ValueError."""
    if os.path.getsize(zip_path) > MAX_ZIP:
        raise ValueError("Файлът е твърде голям за обновяване на програмата.")
    try:
        zf = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile:
        raise ValueError("Това не е ZIP файл.")
    with zf:
        names = zf.namelist()
        for n in names:
            parts = n.replace("\\", "/").split("/")
            if n.startswith(("/", "\\")) or ".." in parts or ":" in parts[0]:
                raise ValueError("Файлът съдържа невалидни пътища.")
        installers = [n for n in names if n.replace("\\", "/").endswith("install.sh")
                      and n.replace("\\", "/").count("/") <= 1]
        if not installers:
            raise ValueError("Това не е архив на PromoTV (липсва install.sh).")
        root = installers[0][: -len("install.sh")]
        init = root + "promotv/__init__.py"
        if init not in names:
            raise ValueError("Това не е архив на PromoTV (липсва promotv/__init__.py).")
        m = _VERSION.search(zf.read(init).decode("utf-8", "replace"))
        if not m:
            raise ValueError("Не може да се прочете версията в архива.")
        version = m.group(1)
        shutil.rmtree(SRC_DIR, ignore_errors=True)
        os.makedirs(SRC_DIR)
        zf.extractall(SRC_DIR)
    info = {"version": version, "current": __version__,
            "newer": _version_tuple(version) > _version_tuple(__version__),
            "src": os.path.join(SRC_DIR, root.rstrip("/"))}
    config.atomic_write_json(INFO_PATH, info)
    return info


def ready():
    return config.read_json(INFO_PATH, None)


def start():
    """Hand over to the system updater (runs outside this service, survives its restart)."""
    info = ready()
    if not info or not os.path.isfile(os.path.join(info["src"], "install.sh")):
        raise ValueError("Първо качете ZIP с новата версия.")
    if config.DEV:
        log.info("[dev] would update to %s from %s", info["version"], info["src"])
        return
    if not shutil.which("promotv-update") and not os.path.exists("/usr/local/sbin/promotv-update"):
        raise ValueError("Липсва promotv-update на устройството – обновете веднъж ръчно.")
    subprocess.run(["systemd-run", "--unit=promotv-update-run", "--collect",
                    "/usr/local/sbin/promotv-update", "start", info["src"]],
                   check=True, capture_output=True, timeout=20)


def status():
    out = {"ready": ready(), "log": ""}
    try:
        with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
            out["log"] = "".join(f.readlines()[-15:])
    except OSError:
        pass
    try:
        with open(os.path.join(UPDATE_DIR, "result"), encoding="utf-8") as f:
            out["result"] = json.loads(f.read())
    except (OSError, ValueError):
        out["result"] = None
    return out
