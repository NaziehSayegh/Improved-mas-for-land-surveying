#!/usr/bin/env bash
# Starts the app on this phone only and opens it in the browser.
set -e
cd "$(dirname "$0")/backend"
. "$HOME/.parcel-tools-phone"
URL=http://localhost:8080
open_app() { command -v termux-open-url >/dev/null && termux-open-url "$URL" || echo "Open $URL in Chrome"; }

if curl -fs -m 3 "$URL/api/health" >/dev/null 2>&1; then open_app; exit 0; fi

export PARCEL_TOOLS_WEB=1 PARCEL_TOOLS_OWNER_EMAIL PARCEL_TOOLS_PUBLIC_HOST=localhost
export PARCEL_TOOLS_DATA="$HOME/parcel-tools-data"   # your projects; updating the app leaves this alone
termux-wake-lock 2>/dev/null || true   # stop Android pausing the app; never block the start
(for _ in $(seq 60); do sleep 1; curl -fs -m 3 "$URL/api/health" >/dev/null 2>&1 && break; done; open_app) &
echo "Parcel Tools is starting. Leave Termux open in the background."
# 127.0.0.1: nothing else on the network can reach it
exec gunicorn -w 1 --threads 8 --timeout 180 -b 127.0.0.1:8080 app:app
