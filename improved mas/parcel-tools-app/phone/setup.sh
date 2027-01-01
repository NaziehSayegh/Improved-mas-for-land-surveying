#!/usr/bin/env bash
# One-time install in Termux. Safe to run again, e.g. after unzipping a newer version.
set -e
cd "$(dirname "$0")"

echo "== Installing what the app needs (10-20 minutes, keep this screen open) =="
pkg update -y
pkg upgrade -y -o Dpkg::Options::=--force-confold
pkg install -y python python-pip python-numpy python-pillow clang ttf-dejavu
pip install -r requirements-phone.txt

SETTINGS="$HOME/.parcel-tools-phone"
if [ ! -f "$SETTINGS" ]; then
  printf '\nType the email of your Parcel Tools account, then press Enter:\n'
  read -r email
  printf 'PARCEL_TOOLS_OWNER_EMAIL=%q\n' "$email" > "$SETTINGS"
fi

# So that typing "parcel" starts the app
printf '#!%s\nexec bash %q\n' "$(command -v bash)" "$PWD/start.sh" > "$PREFIX/bin/parcel"
chmod +x "$PREFIX/bin/parcel"

printf '\n== Done. Type  parcel  and press Enter to start. ==\n'
