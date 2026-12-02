#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
echo "Installing dependencies (needs sudo once)..."
sudo apt update
sudo apt install -y python3 python3-tk libnotify-bin pulseaudio-utils
python3 remindme.py install
echo
echo "Done! Launching RemindMe..."
nohup python3 remindme.py gui >/dev/null 2>&1 &
