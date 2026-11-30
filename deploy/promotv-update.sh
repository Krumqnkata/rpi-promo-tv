#!/bin/bash
# PromoTV updater (installed as /usr/local/sbin/promotv-update).
#   promotv-update start <src-dir>   - started from the web panel
#   promotv-update resume            - run at boot by promotv-update.service
# With the SD card protection on, it is turned off first (needs a reboot), then the new
# version is installed and the protection is turned on again.
set -u
DIR=/var/lib/promotv/update
LOG=$DIR/update.log
mkdir -p "$DIR"

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" | tee -a "$LOG"; }
overlay_active() { [ "$(findmnt -n -o FSTYPE /)" = "overlay" ]; }
result() { printf '{"ok": %s, "message": "%s", "time": "%s"}\n' "$1" "$2" "$(date '+%Y-%m-%d %H:%M')" >"$DIR/result"; }

case "${1:-}" in
  start)
    src="${2:?missing source dir}"
    [ -f "$src/install.sh" ] || { log "Няма install.sh в $src"; exit 1; }
    : >"$LOG"
    rm -f "$DIR/result"
    echo "$src" >"$DIR/pending"
    if overlay_active; then
      echo 1 >"$DIR/protect"
      log "Изключване на защитата на картата и рестарт…"
      raspi-config nonint do_overlayfs 1 >>"$LOG" 2>&1
      raspi-config nonint disable_bootro >>"$LOG" 2>&1 || true
      systemctl reboot
      exit 0
    fi
    if grep -q "overlayroot=" /boot/firmware/cmdline.txt /boot/cmdline.txt 2>/dev/null; then
      echo 1 >"$DIR/protect"
    else
      echo 0 >"$DIR/protect"
    fi
    exec "$0" resume
    ;;
  resume)
    [ -f "$DIR/pending" ] || exit 0
    src="$(cat "$DIR/pending")"
    if overlay_active; then
      log "Защитата още е включена – обновяването е прекратено."
      result false "Защитата на картата не се изключи."
      rm -f "$DIR/pending"
      exit 1
    fi
    protect="$(cat "$DIR/protect" 2>/dev/null || echo 1)"
    offline=1
    ping -c1 -W3 deb.debian.org >/dev/null 2>&1 && offline=0
    log "Инсталиране от $src (защита: $protect, без интернет: $offline)…"
    if PROTECT="$protect" OFFLINE="$offline" bash "$src/install.sh" >>"$LOG" 2>&1; then
      log "Обновяването завърши успешно. Рестарт…"
      result true "Обновено успешно."
    else
      log "ГРЕШКА при инсталирането – вижте лога. Рестарт със старата защита изключена."
      result false "Грешка при инсталирането."
    fi
    rm -f "$DIR/pending"
    systemctl reboot
    ;;
  *)
    echo "Използване: promotv-update start <dir> | resume" >&2
    exit 1
    ;;
esac
