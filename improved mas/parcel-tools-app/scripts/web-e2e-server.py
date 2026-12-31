"""Test server for scripts/web-e2e.cjs: the real backend in web mode, with a made-up owner account.
Never used in production (only the backend folder is shipped)."""
import os
import sys

os.environ['PARCEL_TOOLS_OFFLINE'] = '1'
os.environ['PARCEL_TOOLS_WEB'] = '1'
os.environ['PARCEL_TOOLS_OWNER_EMAIL'] = 'owner@parceltools.test'
os.environ['PARCEL_TOOLS_PUBLIC_HOST'] = 'localhost'
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'backend'))
import app as backend  # noqa: E402

backend._firebase_sign_in = lambda email, password: {'localId': 'e2e-owner'}
backend.email_policy.check = lambda email: None
backend.firebase_service._save_users_to_json({'e2e-owner': {
    'uid': 'e2e-owner', 'email': 'owner@parceltools.test', 'account_type': 'premium',
    'is_admin': True, 'is_active': True, 'created_at': '2025-01-01', 'license_key': 'E2E'}})
backend.app.run(host='127.0.0.1', port=int(sys.argv[1]), threaded=True)
