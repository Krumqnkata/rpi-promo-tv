#!/usr/bin/env bash
# PromoTV demo on an ordinary Linux computer or virtual machine (Debian / Ubuntu with a desktop).
#
# Runs as your normal user, in a window instead of on HDMI, with the keyboard instead of
# the TV remote. Wi-Fi access point, HDMI-CEC and the SD card protection are Raspberry Pi
# only and are skipped. Nothing is installed system-wide except a few apt packages.
#
#   bash demo/run-demo.sh          (stop with Ctrl+C)
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(dirname "$HERE")"
DATA="${PROMOTV_DATA:-$HOME/promotv-demo}"
PORT="${PROMOTV_PORT:-8080}"
FONT=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf

need=()
for p in mpv ffmpeg python3 python3-flask python3-qrcode fonts-dejavu-core; do
  dpkg -s "$p" >/dev/null 2>&1 || need+=("$p")
done
if ((${#need[@]})); then
  echo "==> Инсталиране на: ${need[*]}"
  sudo apt-get update
  sudo apt-get install -y "${need[@]}"
fi

mkdir -p "$DATA/media" "$DATA/run"

# Sample content the first time, so there is something on the screen right away.
if [ -z "$(ls -A "$DATA/media")" ]; then
  echo "==> Създаване на примерни файлове (около минута)…"
  dt() { echo "drawtext=fontfile=$FONT:text='$1':fontsize=$2:fontcolor=white:box=1:boxcolor=black@0.55:boxborderw=30:x=(w-tw)/2:y=$3"; }
  ffmpeg -v error -y -f lavfi -i "testsrc2=s=1920x1080:r=30:d=12" \
    -vf "$(dt 'Добре дошли в училище' 110 '(h-th)/2')" \
    -c:v libx264 -preset veryfast -pix_fmt yuv420p -an "$DATA/media/Добре дошли.mp4"
  ffmpeg -v error -y -f lavfi -i "color=c=0x1b2433:s=1920x1080:d=1" -frames:v 1 \
    -vf "$(dt 'Родителска среща' 120 '(h/2)-160'),$(dt 'четвъртък от 18.00 ч.' 90 '(h/2)+40')" \
    "$DATA/media/Родителска среща.png"
  ffmpeg -v error -y -f lavfi -i "testsrc2=s=1920x1080:r=60:d=8" \
    -vf "$(dt 'Видео с 60 кадъра в секунда' 90 '(h-th)/2')" \
    -c:v libx264 -preset veryfast -pix_fmt yuv420p -an "$DATA/media/Видео 60 кадъра.mp4"
fi

# Player settings for a desktop window instead of the Pi's HDMI output.
cat >"$DATA/mpv.conf" <<EOF
hwdec=no
input-vo-keyboard=yes
input-conf=$HERE/input.conf
EOF

export PROMOTV_DATA="$DATA"
export PROMOTV_RUN="$DATA/run"
export PROMOTV_PORT="$PORT"
export PROMOTV_MPV_CONF="$DATA/mpv.conf"
export PYTHONUNBUFFERED=1

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
cat <<EOF

=====================================================================
 PromoTV демо
   Уеб панел:  http://${IP:-localhost}:$PORT   (отворете го и от лаптопа)
   "Телевизорът" е прозорецът на mpv.

   Клавиатура в прозореца (вместо дистанционното):
     Enter / ↑ / ↓  меню       ← →  предишен / следващ файл
     Esc            назад      Space  пауза      F  цял екран

   Спиране: Ctrl+C в този терминал.
=====================================================================

EOF
cd "$REPO"
exec python3 -m promotv
