#!/bin/sh
# The studio app container: web UI (with engine and scheduler), the TikTok browser worker, and the virtual
# screen its browser runs on. The owner watches and uses that browser through noVNC on port 6080.
set -e
export DISPLAY=:99
rm -f /tmp/.X99-lock /tmp/.X11-unix/X99  # left behind when the container restarts
Xvfb :99 -screen 0 "$(echo "${TIKTOK_SCREEN_SIZE:-1440,900}" | tr , x)x24" -nolisten tcp >/dev/null 2>&1 &
until [ -e /tmp/.X11-unix/X99 ]; do sleep 0.2; done
x11vnc -display :99 -forever -shared -nopw -localhost -rfbport 5900 -quiet >/dev/null 2>&1 &
websockify --web /usr/share/novnc 0.0.0.0:6080 localhost:5900 >/dev/null 2>&1 &
(while true; do
  python -u scripts/tiktok_browser.py serve || true
  echo 'Worker TikTok berhenti; mulai ulang dalam 5 detik' >&2
  sleep 5
done) &
exec python -u scripts/web_ui.py --host 0.0.0.0 --port 8765
