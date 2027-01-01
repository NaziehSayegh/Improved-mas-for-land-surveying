#!/usr/bin/env bash
# Builds the file to download to the phone:  bash phone/make-zip.sh /where/to/put
set -e
cd "$(dirname "$0")/.."
out="$(mkdir -p "${1:-dist-phone}" && cd "${1:-dist-phone}" && pwd)"
npm run build:web
stage="$(mktemp -d)"
mkdir -p "$stage/parcel-tools/backend"
# An explicit list of what is shipped, so no key, user data or test file can slip in
for f in app app_version assistant_faq atomic_io email_rules firebase_config firebase_service license_manager \
         rest_firestore user_auth web_files web_mode; do
  cp "backend/$f.py" "$stage/parcel-tools/backend/"
done
cp backend/disposable_domains.txt backend/firebase_web_config.json "$stage/parcel-tools/backend/"
cp -r dist "$stage/parcel-tools/dist"
cp phone/setup.sh phone/start.sh phone/requirements-phone.txt "$stage/parcel-tools/"
rm -f "$out/parcel-tools-phone.zip"
(cd "$stage" && python3 -m zipfile -c "$out/parcel-tools-phone.zip" parcel-tools)
rm -rf "${stage:?}"
echo "$out/parcel-tools-phone.zip"
