"""The phone (Termux) install leaves out firebase-admin, which is very hard to build on Android."""
import os
import subprocess
import sys

BACKEND = os.path.dirname(os.path.abspath(__file__))


def test_starts_and_serves_without_firebase_admin(tmp_path):
    script = (
        "import sys; sys.modules['firebase_admin'] = None; sys.modules['google'] = None\n"
        "import app\n"
        "import firebase_service; q = firebase_service.FieldFilter('owner', '==', 'u'); assert (q.field_path, q.op_string, q.value) == ('owner', '==', 'u')\n"
        "print(app.app.test_client().get('/api/health', headers={'Host': 'localhost'}).status_code)\n"
    )
    env = {**os.environ, 'PARCEL_TOOLS_WEB': '1', 'PARCEL_TOOLS_OWNER_EMAIL': 'owner@parceltools.test',
           'PARCEL_TOOLS_PUBLIC_HOST': 'localhost', 'PARCEL_TOOLS_DATA': str(tmp_path)}
    env.pop('PARCEL_TOOLS_SERVICE_ACCOUNT', None)
    env.pop('GOOGLE_APPLICATION_CREDENTIALS', None)
    done = subprocess.run([sys.executable, '-c', script], cwd=BACKEND, env=env, capture_output=True, text=True, timeout=90)
    assert done.returncode == 0, done.stderr[-1500:]
    assert done.stdout.strip().splitlines()[-1] == '200'
