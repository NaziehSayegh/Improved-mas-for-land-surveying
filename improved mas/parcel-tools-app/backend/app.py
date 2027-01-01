"""
Flask Backend API for Parcel Tools Desktop App
Provides endpoints for area calculations, point management, and data operations
"""

from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS
import json
import ntpath
import os
import math
from datetime import datetime
import re
import builtins
import sys
import zipfile
import threading
import io
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

# Global thread pool for handling simultaneous pressure and file compression tasks
MAX_CONCURRENT_WORKERS = min(32, (os.cpu_count() or 4) * 2 + 4)
compression_executor = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_WORKERS, thread_name_prefix="CompressWorker")
_file_io_lock = threading.RLock()

# Add current directory to path for imports
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from atomic_io import atomic_write_text as _atomic_write_text
from license_manager import LicenseManager
from firebase_service import FirebaseService, utc_now_iso
from email_rules import is_disposable_email, EmailPolicy, start_background_refresh
from firebase_config import is_firebase_available

# Some environments (like packaged Windows apps) don't have a writable console.
# Printing in those cases raises "OSError: [Errno 22] Invalid argument" and can
# crash API requests. Wrap print so logging never interrupts request handling.
_original_print = builtins.print


# Reconfigure stdout/stderr to use UTF-8 (fixes Windows charmap errors)
if sys.platform == 'win32':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except Exception:
        pass

def safe_print(*args, **kwargs):
    try:
        _original_print(*args, **kwargs)
    except UnicodeEncodeError:
        # Fallback: try to print with replacement characters
        try:
            encoding = sys.stdout.encoding or 'utf-8'
            clean_args = [str(arg).encode(encoding, 'replace').decode(encoding) for arg in args]
            _original_print(*clean_args, **kwargs)
        except Exception:
            pass
    except OSError:
        # Ignore console write failures (no console attached)
        pass


builtins.print = safe_print
print = safe_print  # noqa: A001

import web_mode
web_mode.configure()

app = Flask(__name__)
import web_files
app.register_blueprint(web_files.blueprint)

# Only the app's own renderer may call the API: packaged Electron loads from file:// (Origin "null"),
# dev mode from the Vite server. Extra origins (e.g. for testing) via PARCEL_TOOLS_EXTRA_ORIGINS.
ALLOWED_ORIGINS = ['null', 'http://localhost:5173', 'http://127.0.0.1:5173'] + [
    o.strip() for o in os.environ.get('PARCEL_TOOLS_EXTRA_ORIGINS', '').split(',') if o.strip()
]
CORS(app, origins=ALLOWED_ORIGINS, allow_headers=['Content-Type', 'X-Session-Token', 'X-User-ID'])

# Endpoints reachable without a session token (everything else under /api requires one).
PUBLIC_ENDPOINTS = {
    '/api/health',
    '/api/auth/login',
    '/api/auth/signup',
    '/api/auth/forgot-password',
    '/api/auth/resend-verification',
    '/api/auth/verify',          # validates the token itself
    '/api/license/status',       # read-only status; also polled by the Electron main process at startup
    '/api/app/version-status',   # lets an outdated app show the "update required" screen
}
_ALWAYS_ALLOWED = {'/api/health', '/api/license/status', '/api/app/version-status'}
_ALLOWED_HOSTS = {'127.0.0.1', 'localhost'}


@app.before_request
def _guard_api_requests():
    """Block DNS-rebinding (foreign Host header) and unauthenticated access to the API."""
    host = (request.host or '').rsplit(':', 1)[0].strip('[]').lower()
    web = web_mode.enabled()
    if (host not in _ALLOWED_HOSTS and not (web and host == web_mode.public_host())
            and not (web and request.path == '/api/health')):  # hosting health checks; reveals nothing
        return jsonify({'error': 'Invalid host'}), 421
    if request.method == 'OPTIONS' or not request.path.startswith('/api/'):
        return None
    path = request.path.rstrip('/')
    if web:
        refused = _guard_web_request(path)
        if refused:
            return refused
    if path not in _ALWAYS_ALLOWED:
        st = version_policy.status()
        if st['updateRequired']:
            return jsonify({'error': st['message'], 'code': 'UPDATE_REQUIRED', 'minimumVersion': st['minimumVersion'],
                            'currentVersion': st['currentVersion'], 'downloadUrl': st['downloadUrl']}), 426
    if path in PUBLIC_ENDPOINTS:
        return None
    token = request.headers.get('X-Session-Token', '')
    if not token:
        return jsonify({'error': 'Authentication required', 'code': 'NO_TOKEN'}), 401
    try:
        uid, _ = license_manager.verify_session_token(token, license_manager.get_machine_id_hash())
    except ValueError as e:
        return jsonify({'error': str(e), 'code': 'INVALID_TOKEN'}), 401
    if _account_deleted(uid):
        return jsonify({'error': 'This account no longer exists.', 'code': 'ACCOUNT_DELETED'}), 401
    if web:
        web_files.confine_request_paths()  # only signed-in requests reach this line
    return None


@app.errorhandler(PermissionError)
def _outside_workspace(error):
    if not web_mode.enabled():
        return jsonify({'error': str(error)}), 500
    return jsonify({'error': 'That file is outside your Parcel Tools folder.', 'code': 'OUTSIDE_WORKSPACE'}), 403


def _visitor_address():
    # The host's HTTPS proxy appends the real client address last
    forwarded = request.headers.get('X-Forwarded-For', '')
    return forwarded.split(',')[-1].strip() or request.remote_addr or 'unknown'


def _guard_web_request(path):
    """Extra rules when the app is reachable from the internet: one owner, no sign-up, no debug pages."""
    if path.startswith('/api/debug'):
        return jsonify({'error': 'Not found'}), 404
    if path == '/api/auth/signup':
        return jsonify({'error': 'Sign-up is turned off on this site.', 'code': 'WEB_SIGNUP_OFF'}), 403
    if path not in ('/api/auth/login', '/api/auth/resend-verification', '/api/auth/forgot-password'):
        return None
    data = request.get_json(silent=True)
    email = data.get('email') if isinstance(data, dict) else None
    if not isinstance(email, str) or not web_mode.is_owner(email):
        if path == '/api/auth/forgot-password':  # same answer as for the owner, but nothing is sent
            return jsonify({'success': True,
                            'message': 'If an account exists for that email, a password reset link has been sent.'})
        return jsonify({'error': 'This site is private.', 'code': 'NOT_OWNER'}), 403
    if path != '/api/auth/forgot-password' and web_mode.login_blocked(_visitor_address()):
        return jsonify({'error': 'Too many failed attempts. Try again in 15 minutes.', 'code': 'TOO_MANY_ATTEMPTS'}), 429
    return None


@app.after_request
def _count_failed_sign_ins(response):
    if (web_mode.enabled() and response.status_code in (400, 401)
            and request.path.rstrip('/') in ('/api/auth/login', '/api/auth/resend-verification')):
        web_mode.record_login_failure(_visitor_address())
    return response


@app.route('/', defaults={'page': 'index.html'})
@app.route('/<path:page>')
def web_app(page):
    """In web mode this server also hands out the built screens."""
    if not web_mode.enabled() or page.startswith('api/'):
        return jsonify({'error': 'Not found'}), 404
    dist = os.environ.get('PARCEL_TOOLS_DIST') or os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'dist')
    return send_from_directory(dist, page)


_ACCOUNT_CHECK_TTL = 60  # seconds; keeps the Firestore lookups to about one per minute per user
_account_check_cache = {}


def _account_deleted(uid):
    """True only when Firestore confirms the account is gone (a deleted account must not keep working on a
    session token that was issued earlier, or on a stale local copy of the user list)."""
    import time
    now = time.time()
    hit = _account_check_cache.get(uid)
    if hit and now - hit[0] < _ACCOUNT_CHECK_TTL:
        return hit[1]
    gone = firebase_service.user_exists_online(uid) is False
    _account_check_cache[uid] = (now, gone)
    if gone:
        try:  # drop the stale local copy so it cannot be used as a fallback
            users = firebase_service._load_users_from_json()
            if users.pop(uid, None) is not None:
                firebase_service._save_users_to_json(users)
        except Exception:
            pass
    return gone


# ----------------------------------------------------------------------------
# DEBUG LOGGING SETUP
# ----------------------------------------------------------------------------
log_file = os.path.join(os.path.expanduser('~'), 'parcel_tools_backend_debug.log')
try:
    # Open log file in append mode
    log_f = open(log_file, 'a', encoding='utf-8', buffering=1)
    
    def log_message(*args, **kwargs):
        # Extract print formatting options
        sep = kwargs.get('sep', ' ')
        msg = sep.join(str(arg) for arg in args)
        
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        formatted = f"[{timestamp}] {msg}\n"
        try:
            log_f.write(formatted)
            log_f.flush()
        except:
            pass
        # Also print to original stdout/stderr for dev console
        # Exclude keyword arguments that are not supported by original_print if needed,
        # but original_print supports all standard kwargs.
        try:
            _original_print(*args, **kwargs)
        except:
            pass

    # Redirect print
    builtins.print = log_message
    
    # Redirect stderr
    class LoggerWriter:
        def __init__(self, writer):
            self.writer = writer
        def write(self, message):
            if message.strip():
                log_message(f"[STDERR] {message.strip()}")
        def flush(self):
            pass
            
    sys.stderr = LoggerWriter(sys.stderr)
    
    print("========== BACKEND STARTING ==========")
    print(f"Executable: {sys.executable}")
    print(f"CWD: {os.getcwd()}")
    print(f"Python Version: {sys.version}")
    
except Exception as e:
    _original_print(f"Failed to setup file logging: {e}")

# ----------------------------------------------------------------------------


# Data storage paths
# In packaged app, use user's AppData folder instead of app directory (which might be read-only)
if os.environ.get('PORTABLE_EXECUTABLE_DIR'):
    # Running from packaged Electron app
    import sys
    if sys.platform == 'win32':
        APP_DATA = os.environ.get('LOCALAPPDATA', os.path.expanduser('~'))
        DATA_DIR = os.path.join(APP_DATA, 'ParcelTools', 'data')
    else:
        DATA_DIR = os.path.join(os.path.expanduser('~'), '.parceltools', 'data')
else:
    # Development mode - use backend/data
    DATA_DIR = os.path.join(os.path.dirname(__file__), 'data')

PROJECTS_FILE = os.path.join(DATA_DIR, 'projects.json')
POINTS_DIR = os.path.join(DATA_DIR, 'points')
AI_CONFIG_FILE = os.path.join(DATA_DIR, 'ai_config.json')
RECENT_FILES_FILE = os.path.join(DATA_DIR, 'recent_files.json')

# Initialize License Manager
license_manager = LicenseManager(DATA_DIR)

# Initialize Firebase Service
firebase_service = FirebaseService(DATA_DIR)

# Version of the running app (the Electron shell passes the real one; the fallback is bumped with each release).
APP_VERSION = os.environ.get('PARCEL_TOOLS_VERSION') or '2.0.26'
from app_version import VersionPolicy, parse_version
firebase_service.app_version = APP_VERSION
version_policy = VersionPolicy(firebase_service, DATA_DIR, APP_VERSION)
email_policy = EmailPolicy(firebase_service, DATA_DIR)
print(f'[Backend] Firebase available: {is_firebase_available()}')

# Ensure data directories exist
print(f'[Backend] Data directory: {DATA_DIR}')
try:
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(POINTS_DIR, exist_ok=True)
    print(f'[Backend] Data directories created successfully')
except Exception as e:
    print(f'[Backend ERROR] Failed to create data directories: {e}')
    # Fall back to temp directory if we can't create in AppData
    import tempfile
    DATA_DIR = os.path.join(tempfile.gettempdir(), 'ParcelTools', 'data')
    PROJECTS_FILE = os.path.join(DATA_DIR, 'projects.json')
    POINTS_DIR = os.path.join(DATA_DIR, 'points')
    AI_CONFIG_FILE = os.path.join(DATA_DIR, 'ai_config.json')
    RECENT_FILES_FILE = os.path.join(DATA_DIR, 'recent_files.json')
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(POINTS_DIR, exist_ok=True)
    print(f'[Backend] Using fallback temp directory: {DATA_DIR}')


_BLOCKED_WRITE_EXTENSIONS = {
    '.exe', '.bat', '.cmd', '.com', '.scr', '.msi', '.dll', '.ps1', '.psm1', '.vbs', '.vbe', '.js', '.jse',
    '.wsf', '.wsh', '.hta', '.jar', '.lnk', '.reg', '.cpl', '.py', '.pyw', '.sh', '.url', '.pif', '.gadget',
}


def _is_blocked_write_path(path):
    """True if writing here could plant something executable (startup scripts, shortcuts, ...)."""
    return os.path.splitext(str(path))[1].lower() in _BLOCKED_WRITE_EXTENSIONS


def _safe_archive_name(name):
    """Normalise a zip entry name: no drive letters, no absolute paths, no '..' segments."""
    name = str(name).replace('\\', '/')
    name = re.sub(r'^[A-Za-z]:', '', name)
    parts = [p for p in name.split('/') if p not in ('', '.', '..')]
    return '/'.join(parts) or 'file'


web_files.is_blocked_write_path = _is_blocked_write_path

_recent_files_lock = threading.RLock()


def load_projects():
    """Load projects from JSON file"""
    if os.path.exists(PROJECTS_FILE):
        with open(PROJECTS_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    return []


def save_projects(projects):
    """Save projects to JSON file"""
    _atomic_write_text(PROJECTS_FILE, json.dumps(projects, indent=2, ensure_ascii=False))


def load_ai_config():
    if os.path.exists(AI_CONFIG_FILE):
        try:
            with open(AI_CONFIG_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_ai_config(cfg):
    try:
        _atomic_write_text(AI_CONFIG_FILE, json.dumps(cfg, indent=2))
        return True
    except Exception:
        return False


def load_recent_files():
    """Load recent files history"""
    if os.path.exists(RECENT_FILES_FILE):
        try:
            with open(RECENT_FILES_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return {'projects': [], 'points': []}
    return {'projects': [], 'points': []}


def save_recent_files(recent_files):
    """Save recent files history"""
    try:
        # Ensure directory exists
        recent_dir = os.path.dirname(RECENT_FILES_FILE)
        if recent_dir and not os.path.exists(recent_dir):
            os.makedirs(recent_dir, exist_ok=True)
        
        _atomic_write_text(RECENT_FILES_FILE, json.dumps(recent_files, indent=2, ensure_ascii=False))
        return True
    except Exception as e:
        print(f'[Recent Files ERROR] Failed to save: {e}')
        return False


def add_to_recent_files(file_type, file_path, file_name, metadata=None):
    """Add a file to recent files history"""
    with _recent_files_lock:
        return _add_to_recent_files_locked(file_type, file_path, file_name, metadata)


def _add_to_recent_files_locked(file_type, file_path, file_name, metadata=None):
    print(f'[Recent Files] Adding {file_type}: {file_path}')
    recent = load_recent_files()
    print(f'[Recent Files] Current {file_type} count: {len(recent.get(file_type, []))}')
    file_list = recent.get(file_type, [])
    
    # Remove if already exists
    file_list = [f for f in file_list if f.get('path') != file_path]
    
    # Add to beginning
    file_entry = {
        'path': file_path,
        'name': file_name,
        'lastAccessed': datetime.now().isoformat(),
        'metadata': metadata or {}
    }
    file_list.insert(0, file_entry)
    
    # Keep only last 50 entries per type
    file_list = file_list[:50]
    
    recent[file_type] = file_list
    save_result = save_recent_files(recent)
    print(f'[Recent Files] Save result: {save_result}, New {file_type} count: {len(file_list)}')
    return recent



@app.route('/api/debug/paths', methods=['GET'])
def debug_paths():
    """Debug endpoint to check paths"""
    return jsonify({
        'data_dir': DATA_DIR,
        'license_file': license_manager.license_file,
        'exists': os.path.exists(license_manager.license_file),
        'app_data_env': os.environ.get('LOCALAPPDATA'),
        'portable_env': os.environ.get('PORTABLE_EXECUTABLE_DIR'),
        'is_packaged': bool(os.environ.get('PORTABLE_EXECUTABLE_DIR'))
    })


@app.route('/api/health', methods=['GET'])
def health_check():
    """Health check endpoint"""
    return jsonify({'status': 'ok', 'message': 'Parcel Tools API is running'})


# ============================================================================
# AUTH HELPERS
# ============================================================================

# Accounts created before this timestamp predate email verification and may sign in unverified.
EMAIL_VERIFICATION_START = '2026-10-23'


def _firebase_rest(endpoint: str, payload: dict):
    """POST to the Firebase Identity Toolkit REST API. Returns parsed JSON, raises Exception(message) on error."""
    import urllib.request, urllib.error, json as _json
    from firebase_config import get_firebase_api_key
    api_key = get_firebase_api_key()
    if not api_key:
        raise Exception('Firebase API key not configured')
    url = f'https://identitytoolkit.googleapis.com/v1/accounts:{endpoint}?key={api_key}'
    req = urllib.request.Request(url, data=_json.dumps(payload).encode(),
                                 headers={'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return _json.loads(resp.read())
    except urllib.error.HTTPError as e:
        err_body = _json.loads(e.read().decode())
        raise Exception(err_body.get('error', {}).get('message', 'Authentication failed'))


def _firebase_sign_in(email: str, password: str):
    """Sign in via Firebase REST API. Returns the full response (localId, idToken, ...)."""
    try:
        result = _firebase_rest('signInWithPassword',
                                {'email': email, 'password': password, 'returnSecureToken': True})
        firebase_service.remember_login(result)     # customer mode: Firestore is reached as this user
        return result
    except Exception as e:
        if 'API key not configured' in str(e):
            raise Exception('Firebase API key not configured — cannot verify password')
        raise


def _verify_firebase_password(email: str, password: str):
    """
    Verify password via Firebase REST API (sign-in-with-password).
    Returns uid on success, raises Exception on failure.
    Firebase Admin SDK cannot verify passwords — we must use the REST API.
    """
    return _firebase_sign_in(email, password)['localId']


def _firebase_email_verified(id_token: str) -> bool:
    """True if Firebase reports the account's email address as verified."""
    info = _firebase_rest('lookup', {'idToken': id_token})
    users = info.get('users') or []
    return bool(users and users[0].get('emailVerified'))


def _send_verification_email(id_token: str):
    _firebase_rest('sendOobCode', {'requestType': 'VERIFY_EMAIL', 'idToken': id_token})


def _email_verification_enforced() -> bool:
    """Verification only applies when Firebase is online and the web API key is configured."""
    from firebase_config import get_firebase_api_key
    return firebase_service._is_online() and bool(get_firebase_api_key())


def _record_app_version(user_data, uid):
    """Remember which app version this user runs (so the admin can see who has not updated)."""
    try:
        if user_data is not None and user_data.get('app_version') != APP_VERSION:
            firebase_service.update_user_fields(uid, {'app_version': APP_VERSION})
            user_data['app_version'] = APP_VERSION
    except Exception as e:
        print(f'[Version] Could not record the app version: {e}')


def require_auth(f):
    """
    Decorator — validates X-Session-Token header on every protected endpoint.
    Injects `g.uid` and `g.machine_id_hash` into the Flask request context.
    Checks if user account is disabled.
    """
    from functools import wraps
    from flask import g
    @wraps(f)
    def decorated(*args, **kwargs):
        token = request.headers.get('X-Session-Token', '')
        if not token:
            return jsonify({'error': 'Authentication required', 'code': 'NO_TOKEN'}), 401
        machine_hash = license_manager.get_machine_id_hash()
        try:
            uid, _ = license_manager.verify_session_token(token, machine_hash)
            user_data = firebase_service.get_user(uid)
            if user_data and user_data.get('is_active') is False:
                return jsonify({
                    'error': 'Your account has been disabled. Please contact support.',
                    'code': 'ACCOUNT_DISABLED'
                }), 403
            g.uid = uid
            g.machine_id_hash = machine_hash
        except ValueError as e:
            return jsonify({'error': str(e), 'code': 'INVALID_TOKEN'}), 401
        return f(*args, **kwargs)
    return decorated


# ============================================================================
# AUTHENTICATION ENDPOINTS
# ============================================================================

@app.route('/api/auth/signup', methods=['POST'])
def auth_signup():
    """
    Create a new user account.
    Demo:    { "email": "...", "password": "...", "accountType": "demo" }
    Premium: { "email": "...", "password": "...", "accountType": "premium", "licenseKey": "XXXX-..." }
    """
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({'error': 'A JSON object body is required'}), 400
        email = data.get('email', '')
        password = data.get('password', '')
        account_type = data.get('accountType', 'premium')   # 'demo' | 'premium'
        license_key = data.get('licenseKey', '')
        if not all(isinstance(v, str) for v in (email, password, account_type, license_key)):
            return jsonify({'error': 'Invalid request data'}), 400
        email = email.strip().lower()
        license_key = license_key.strip()
        if account_type not in ('demo', 'premium'):
            return jsonify({'error': 'Invalid account type'}), 400
        if email and not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', email):
            return jsonify({'error': 'Please enter a valid email address'}), 400

        blocked = email_policy.check(email)
        if blocked:
            return jsonify({'error': blocked[1], 'code': blocked[0]}), 400

        print(f'[Auth] Signup attempt: {email}, type={account_type}')

        if not email or not password:
            return jsonify({'error': 'Email and password are required'}), 400
        if len(password) < 8:
            return jsonify({'error': 'Password must be at least 8 characters'}), 400

        # If no license key is provided during signup, default to free trial (demo mode)
        if not license_key:
            account_type = 'demo'
        elif account_type == 'premium':
            # Validate the license
            gumroad_ok = license_manager.verify_gumroad_key(license_key)
            if not gumroad_ok.get('valid'):
                return jsonify({'error': 'Invalid license key. Please check your Gumroad email.'}), 400

        # Collect machine binding info
        machine_id_hash = license_manager.get_machine_id_hash()

        # Get trial start from Registry (already set on first app launch)
        trial_info = license_manager._check_demo_trial_status() if account_type == 'demo' \
                     else license_manager._check_trial_status()
        trial_start = trial_info.get('trial_start') or datetime.now().isoformat()

        # Create Firebase user
        result = firebase_service.create_user(
            email, password, license_key,
            account_type=account_type,
            machine_id_hash=machine_id_hash,
            trial_start=trial_start
        )

        if not result['success']:
            return jsonify({'error': result.get('error', 'Failed to create account')}), 400

        uid = result['user_id']

        # Real-email check: send a verification email and withhold the session until it is confirmed.
        verification_required = False
        if _email_verification_enforced():
            try:
                _send_verification_email(_firebase_sign_in(email, password)['idToken'])
                verification_required = True
            except Exception as ver_err:
                print(f'[Auth] Could not send verification email to {email}: {ver_err}')
                firebase_service.rollback_new_user(uid)
                return jsonify({'error': 'Could not send a verification email. Please check the address and try again.'}), 400

        # Save license for premium accounts
        if account_type == 'premium' and license_key:
            firebase_service.save_license(uid, {
                'key': license_key, 'email': email,
                'activated_date': datetime.now().isoformat(), 'type': 'paid'
            })

        # Auto-activate license key locally if premium signup
        if account_type == 'premium' and license_key:
            try:
                license_manager.activate_license(license_key, email)
                print(f'[Auth] Auto-activated license key locally on signup for {email}')
            except Exception as lic_err:
                print(f'[Auth] Warning: Could not auto-activate license on signup: {lic_err}')

        if verification_required:
            print(f'[Auth] Account created, awaiting email verification: {email} ({account_type})')
            return jsonify({
                'success': True,
                'verificationRequired': True,
                'message': 'Account created. Check your email to verify your address, then sign in.',
                'email': email,
            })

        # Issue session token (machine-bound)
        session_token = license_manager.generate_session_token(uid, machine_id_hash)

        # Track PC device on signup
        import socket, getpass, platform
        try:
            computer_name = socket.gethostname()
            os_username = getpass.getuser()
            os_platform = f"{platform.system()} {platform.release()}"
            device_name = f"{computer_name} ({os_username}) [{os_platform}]"
        except Exception:
            computer_name = None
            os_username = None
            os_platform = None
            device_name = "Windows PC"
        firebase_service.add_device(
            uid, machine_id_hash, device_name,
            computer_name=computer_name,
            os_user=os_username,
            os_platform=os_platform
        )

        print(f'[Auth] Account created: {email} ({account_type})')
        return jsonify({
            'success': True,
            'message': 'Account created successfully',
            'userId': uid,
            'email': email,
            'accountType': account_type,
            'sessionToken': session_token,
        })

    except Exception as e:
        print(f'[Auth ERROR] Signup failed: {e}')
        return jsonify({'error': str(e)}), 500


def _ensure_premium_license_activated(uid, user_data, email_val):
    if not user_data or user_data.get('account_type') != 'premium':
        return
    try:
        lic_key = user_data.get('license_key')
        if lic_key and email_val:
            license_manager.activate_license(lic_key, email_val)
            print(f'[Auth] Auto-activated license key locally for {email_val}')
    except Exception as e:
        print(f'[Auth] Warning in _ensure_premium_license_activated: {e}')


@app.route('/api/auth/login', methods=['POST'])
def auth_login():
    """
    Login — verifies password via Firebase REST API, checks machine binding,
    issues a signed HMAC session token.
    Expected JSON: { "email": "...", "password": "..." }
    """
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({'error': 'A JSON object body is required'}), 400
        email = data.get('email', '')
        password = data.get('password', '')
        if not isinstance(email, str) or not isinstance(password, str):
            return jsonify({'error': 'Invalid request data'}), 400
        email = email.strip().lower()

        print(f'[Auth] Login attempt for: {email}')

        if not email or not password:
            return jsonify({'error': 'Email and password are required'}), 400

        blocked = email_policy.check(email)
        if blocked:
            return jsonify({'error': blocked[1] + ' Contact support if this is your real email.', 'code': blocked[0]}), 403

        # ── 1. Verify password via Firebase REST API ──────────────────────────
        id_token = None
        try:
            sign_in = _firebase_sign_in(email, password)
            uid = sign_in['localId']
            id_token = sign_in.get('idToken')
        except Exception as pw_err:
            err_msg = str(pw_err)
            print(f'[Auth] Password verification failed for {email}: {err_msg}')
            # Always reject — password was not verified (wrong password, missing key, network error, etc.)
            return jsonify({'error': 'Incorrect email or password'}), 401

        # ── 2. Get user profile from Firestore ────────────────────────────────
        user_data = firebase_service.get_user(uid)
        if not user_data:
            return jsonify({'error': 'User profile not found'}), 404

        # ── 2.5 Require a verified email address (accounts created before this rule are grandfathered) ──
        if id_token and str(user_data.get('created_at', '9999')) >= EMAIL_VERIFICATION_START:
            try:
                verified = _firebase_email_verified(id_token)
            except Exception as ver_err:
                print(f'[Auth] Email verification lookup failed for {email}: {ver_err}')
                return jsonify({'error': 'Could not check email verification. Please try again.'}), 503
            if not verified:
                return jsonify({
                    'error': 'Please verify your email address before signing in. Check your inbox for the verification link.',
                    'code': 'EMAIL_NOT_VERIFIED'
                }), 403

        # ── 3. Check if account is active ────────────────────────────────────
        if user_data.get('is_active') is False:
            return jsonify({
                'error': 'Your account has been disabled. Please contact support.',
                'code': 'ACCOUNT_DISABLED'
            }), 403

        _record_app_version(user_data, uid)

        # ── 3.5 Check trial expiration if demo ───────────────────────────────
        if user_data.get('account_type') == 'demo':
            trial_start = user_data.get('trial_start')
            if trial_start:
                trial_res = license_manager._compute_trial_response(
                    trial_start,
                    'Trial Expired',
                    'Demo Trial'
                )
                if trial_res.get('status') == 'expired':
                    return jsonify({
                        'error': 'Your 30-day demo trial has expired. Please upgrade your account to continue.',
                        'code': 'TRIAL_EXPIRED'
                    }), 403

        # ── 4. & 5. Track device and check 2-device limit (maximum 2 devices) ──
        machine_id_hash = license_manager.get_machine_id_hash()
        stored_hash = user_data.get('machine_id_hash', '')

        import socket
        import getpass
        import platform
        try:
            computer_name = socket.gethostname()
            os_username = getpass.getuser()
            os_platform = f"{platform.system()} {platform.release()}"
            device_name = f"{computer_name} ({os_username}) [{os_platform}]"
        except Exception:
            computer_name = None
            os_username = None
            os_platform = None
            device_name = "Windows PC"

        device_result = firebase_service.add_device(
            uid, machine_id_hash, device_name,
            computer_name=computer_name,
            os_user=os_username,
            os_platform=os_platform
        )

        if not device_result.get('success'):
            print(f"[Auth] Login rejected for {email}: {device_result.get('error')}")
            return jsonify({
                'error': device_result.get('error', 'Device limit reached. Maximum 2 devices allowed. Please sign out from another device first.'),
                'code': 'DEVICE_LIMIT_REACHED',
                'deviceCount': device_result.get('device_count', 2)
            }), 403

        # If no primary machine binding yet, bind now for backward compatibility
        if not stored_hash:
            if firebase_service._is_online():
                firebase_service.db.collection('users').document(uid).update(
                    {'machine_id_hash': machine_id_hash}
                )
            else:
                users_json = firebase_service._load_users_from_json()
                if uid in users_json:
                    users_json[uid]['machine_id_hash'] = machine_id_hash
                    firebase_service._save_users_to_json(users_json)

        # ── 6. Update last_login ──────────────────────────────────────────────
        if firebase_service._is_online():
            firebase_service.db.collection('users').document(uid).update(
                {'last_login': utc_now_iso()}
            )

        # ── 7. Auto-activate license key locally if present or premium ────────
        _ensure_premium_license_activated(uid, user_data, email)

        # ── 8. Issue session token ────────────────────────────────────────────
        session_token = license_manager.generate_session_token(uid, machine_id_hash)

        now_ts = int(datetime.now().timestamp())
        print(f'[Auth] Login successful: {email} (type={user_data.get("account_type","?")})')
        return jsonify({
            'success': True,
            'message': 'Login successful',
            'userId': uid,
            'email': email,
            'accountType': user_data.get('account_type', 'premium'),
            'isAdmin': user_data.get('is_admin', False),
            'licenseKey': user_data.get('license_key'),
            'sessionToken': session_token,
            'loginTimestamp': now_ts,
        })

    except Exception as e:
        print(f'[Auth ERROR] Login failed: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/auth/forgot-password', methods=['POST'])
def auth_forgot_password():
    """Send a Firebase password-reset email. Always answers the same way so emails can't be enumerated."""
    data = request.get_json(silent=True)
    email = data.get('email', '') if isinstance(data, dict) else ''
    if not isinstance(email, str) or not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', email.strip()):
        return jsonify({'error': 'Please enter a valid email address'}), 400
    email = email.strip().lower()
    if not _email_verification_enforced():
        return jsonify({'error': 'Password reset is unavailable while offline. Please connect to the internet and try again.'}), 503
    try:
        _firebase_rest('sendOobCode', {'requestType': 'PASSWORD_RESET', 'email': email})
    except Exception as e:
        print(f'[Auth] Password reset request for {email}: {e}')
    return jsonify({'success': True,
                    'message': 'If an account exists for that email, a password reset link has been sent.'})


@app.route('/api/auth/resend-verification', methods=['POST'])
def auth_resend_verification():
    """Re-send the verification email. Requires the account's email and password."""
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    email, password = data.get('email', ''), data.get('password', '')
    if not isinstance(email, str) or not isinstance(password, str) or not email or not password:
        return jsonify({'error': 'Email and password are required'}), 400
    try:
        sign_in = _firebase_sign_in(email.strip().lower(), password)
        _send_verification_email(sign_in['idToken'])
    except Exception as e:
        print(f'[Auth] Resend verification failed: {e}')
        return jsonify({'error': 'Could not send verification email. Check your email and password.'}), 400
    return jsonify({'success': True, 'message': 'Verification email sent. Check your inbox.'})


@app.route('/api/auth/verify', methods=['POST'])
def auth_verify():
    """
    Verify session token validity.
    Expected JSON: { "sessionToken": "...", "userId": "..." } (userId kept for backward-compat)
    """
    try:
        data = request.get_json(silent=True)
        data = data if isinstance(data, dict) else {}
        session_token = data.get('sessionToken') or request.headers.get('X-Session-Token')
        machine_hash = license_manager.get_machine_id_hash()
        now_ts = int(datetime.now().timestamp())

        if session_token:
            try:
                uid, _ = license_manager.verify_session_token(session_token, machine_hash)
                if _account_deleted(uid):
                    return jsonify({'valid': False, 'error': 'This account no longer exists.', 'code': 'ACCOUNT_DELETED'}), 401
                if firebase_service.needs_new_sign_in():
                    return jsonify({'valid': False, 'error': 'Please sign in again to finish the update.',
                                    'code': 'REAUTH_REQUIRED'}), 401
                user_data = firebase_service.get_user(uid)
                if user_data and user_data.get('is_active') is False:
                    return jsonify({'valid': False, 'error': 'Account disabled'}), 403
                _record_app_version(user_data, uid)
                
                device_res = firebase_service.add_device(uid, machine_hash, "Windows PC")
                if not device_res.get('success'):
                    return jsonify({'valid': False, 'error': device_res.get('error', 'Device limit reached. Maximum 2 devices allowed.'), 'code': 'DEVICE_LIMIT_REACHED'}), 403

                email_val = user_data.get('email') if user_data else ''
                account_type_val = user_data.get('account_type', 'premium') if user_data else 'premium'
                is_admin_val = user_data.get('is_admin', False) or (email_val.lower() in ['nsayegh2003@yahoo.com', 'nsayegh2003@gmail.com']) if user_data else False
                _ensure_premium_license_activated(uid, user_data, email_val)
                return jsonify({
                    'valid': True,
                    'email': email_val,
                    'accountType': account_type_val,
                    'isAdmin': is_admin_val,
                    'licenseKey': user_data.get('license_key') if user_data else None,
                    'loginTimestamp': now_ts,
                })
            except ValueError:
                return jsonify({'valid': False, 'error': 'Invalid or expired session'}), 401

        # A bare userId is NOT proof of identity: never issue a token without a valid one.
        return jsonify({'valid': False, 'error': 'Invalid or expired session'}), 401

    except Exception as e:
        print(f'[Auth ERROR] Verification failed: {e}')
        return jsonify({'valid': False, 'error': 'Verification failed'}), 500


@app.route('/api/auth/logout', methods=['POST'])
def auth_logout():
    """Logout and release this device's slot. Identity comes from the session token only."""
    try:
        token = request.headers.get('X-Session-Token', '')
        machine_id_hash = license_manager.get_machine_id_hash()
        try:
            user_id, _ = license_manager.verify_session_token(token, machine_id_hash)
        except ValueError:
            return jsonify({'error': 'Authentication required', 'code': 'INVALID_TOKEN'}), 401
        print(f'[Auth] Logout request for user: {user_id}')
        firebase_service.remove_device(user_id, machine_id_hash)
        firebase_service.forget_login()
        return jsonify({'success': True, 'message': 'Logged out successfully'})
    except Exception as e:
        print(f'[Auth ERROR] Logout failed: {e}')
        return jsonify({'error': 'Logout failed'}), 500


# ============================================================================
# ADMIN ENDPOINTS  (require_auth + is_admin check)
# ============================================================================

def _require_admin(f):
    """Decorator that requires both a valid session token AND is_admin=True."""
    from functools import wraps
    from flask import g
    @wraps(f)
    @require_auth
    def decorated(*args, **kwargs):
        user_data = firebase_service.get_user(g.uid)
        is_admin = False
        if user_data:
            is_admin = user_data.get('is_admin', False) or user_data.get('email', '').lower() in ['nsayegh2003@yahoo.com', 'nsayegh2003@gmail.com']
        if not is_admin:
            return jsonify({'error': 'Admin access required'}), 403
        return f(*args, **kwargs)
    return decorated


@app.route('/api/admin/users', methods=['GET'])
@_require_admin
def admin_list_users():
    """Admin: list all registered users."""
    try:
        users = firebase_service.get_all_users()
        # Compute trial days_left and trial_expires_at for display
        from datetime import datetime as _dt, timedelta as _td
        for u in users:
            ts = u.get('trial_start')
            if ts:
                try:
                    start = _dt.fromisoformat(ts)
                    expires = start + _td(days=30)
                    left = (expires - _dt.now()).days + 1
                    u['trial_days_left'] = max(0, left)
                    u['trial_expires_at'] = expires.isoformat()
                except Exception:
                    u['trial_days_left'] = None
                    u['trial_expires_at'] = None
        verified = firebase_service.get_email_verified_map([u['uid'] for u in users if u.get('uid')])
        for u in users:
            u['email_verified'] = verified.get(u.get('uid'))  # None = unknown (offline)
            rule = email_policy.check(u.get('email', ''))
            u['disposable_email'] = bool(rule)
            u['email_rule_code'] = rule[0] if rule else None
        return jsonify({'success': True, 'users': users})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/admin/users/<uid>/extend-trial', methods=['POST'])
@_require_admin
def admin_extend_trial(uid):
    """Admin: extend a user's trial by resetting trial_start to today."""
    try:
        new_start = datetime.now().isoformat()
        result = firebase_service.extend_user_trial(uid, new_start)
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/admin/users/<uid>/toggle-active', methods=['POST'])
@_require_admin
def admin_toggle_active(uid):
    """Admin: enable or disable a user account."""
    try:
        data = request.get_json()
        is_active = bool(data.get('isActive', True))
        result = firebase_service.set_user_active(uid, is_active)
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/admin/users/<uid>/reset-machine', methods=['POST'])
@_require_admin
def admin_reset_machine(uid):
    """Admin: clear machine binding — allows user to log in from a new PC."""
    try:
        result = firebase_service.reset_user_machine(uid)
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/admin/users/<uid>/set-device-limit', methods=['POST'])
@_require_admin
def admin_set_device_limit(uid):
    """Admin: set how many PCs a user may use."""
    try:
        data = request.get_json() or {}
        return jsonify(firebase_service.set_user_max_devices(uid, data.get('maxDevices')))
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/admin/users/<uid>/delete', methods=['POST'])
@_require_admin
def admin_delete_user(uid):
    """Admin: permanently delete a user account (not just suspend)."""
    from flask import g
    try:
        if uid == g.uid:
            return jsonify({'success': False, 'error': 'You cannot delete your own account'}), 400
        return jsonify(firebase_service.delete_user_account(uid))
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/app/version-status', methods=['GET'])
def app_version_status():
    """Public: is this copy of the app still allowed to run?"""
    return jsonify(version_policy.status())


@app.route('/api/admin/app-version', methods=['GET'])
@_require_admin
def admin_get_app_version():
    return jsonify({'success': True, **version_policy.status()})


@app.route('/api/admin/app-version', methods=['POST'])
@_require_admin
def admin_set_app_version():
    """Admin: set the minimum app version. Older copies stop working and are told to update."""
    try:
        data = request.get_json(silent=True) or {}
        minimum = str(data.get('minVersion', '')).strip()
        if minimum and parse_version(minimum) is None:
            return jsonify({'success': False, 'error': 'Version must look like 2.0.26'}), 400
        from app_version import is_older
        if minimum and is_older(APP_VERSION, minimum):
            return jsonify({'success': False, 'error': f'You are running {APP_VERSION}. Update this copy first, otherwise you would lock yourself out.'}), 400
        url = str(data.get('downloadUrl', '')).strip()
        if url and not url.lower().startswith('https://'):
            return jsonify({'success': False, 'error': 'The download link must start with https://'}), 400
        version_policy.set(minimum, url, str(data.get('message', '')).strip()[:300])
        return jsonify({'success': True, **version_policy.status()})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/admin/email-policy', methods=['GET'])
@_require_admin
def admin_get_email_policy():
    p = email_policy.get()
    return jsonify({'success': True, 'strict': bool(p.get('strict')), 'blockedDomains': p.get('blocked_domains') or [],
                    'allowedDomains': p.get('allowed_domains') or []})


@app.route('/api/admin/email-policy', methods=['POST'])
@_require_admin
def admin_set_email_policy():
    """Admin: strict mode (only well-known providers + approved domains) and extra blocked / approved domains."""
    try:
        d = request.get_json(silent=True) or {}
        lists = [d.get('blockedDomains') or [], d.get('allowedDomains') or []]
        if not all(isinstance(x, list) and len(x) <= 2000 for x in lists):
            return jsonify({'success': False, 'error': 'Domains must be sent as lists'}), 400
        policy = email_policy.set(d.get('strict'), *lists)
        return jsonify({'success': True, 'strict': policy['strict'], 'blockedDomains': policy['blocked_domains'],
                        'allowedDomains': policy['allowed_domains']})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


def _outdated_candidates(min_version, my_uid):
    """Users who have not been seen on `min_version` or newer: never reported a version (all old builds) or an older one."""
    from app_version import is_older
    out = []
    for u in firebase_service.get_all_users():
        uid = u.get('uid')
        email = (u.get('email') or '').lower()
        if not uid or uid == my_uid or u.get('is_admin') or email in ('nsayegh2003@yahoo.com', 'nsayegh2003@gmail.com'):
            continue
        if u.get('is_active') is False:
            continue                                   # already blocked for some other reason: leave as is
        seen = u.get('app_version')
        if not seen or is_older(seen, min_version):
            out.append({'uid': uid, 'email': u.get('email', ''), 'appVersion': seen or None,
                        'accountType': u.get('account_type', '')})
    return out


@app.route('/api/admin/restore-updated', methods=['POST'])
@_require_admin
def admin_restore_updated():
    """Admin: switch back on the accounts that were blocked as 'update required' and have since been seen on a
    new enough version (the app already lets them in; this only tidies the stored flag)."""
    from app_version import is_older
    restored = 0
    for u in firebase_service.get_all_users():
        if (u.get('is_active') is False and u.get('suspended_reason') == 'update_required' and u.get('app_version')
                and not is_older(u['app_version'], u.get('suspended_below', ''))):
            res = firebase_service.update_user_fields(u['uid'], {'is_active': True, 'suspended_reason': '', 'suspended_below': ''})
            restored += 1 if res.get('success') else 0
    return jsonify({'success': True, 'restored': restored})


@app.route('/api/admin/outdated-users', methods=['GET'])
@_require_admin
def admin_outdated_users():
    """Admin: preview who 'block outdated versions' would switch off."""
    from flask import g
    minimum = (request.args.get('minVersion') or '').strip()
    if parse_version(minimum) is None:
        return jsonify({'success': False, 'error': 'Enter a version like 2.0.26'}), 400
    users = _outdated_candidates(minimum, g.uid)
    return jsonify({'success': True, 'count': len(users), 'users': users[:200]})


@app.route('/api/admin/block-outdated', methods=['POST'])
@_require_admin
def admin_block_outdated():
    """Admin: switch off accounts not seen on `minVersion`+. Old app versions cannot be forced to update, but they
    all obey the account's active flag. Accounts come back on automatically when the user runs a new enough version."""
    from flask import g
    from app_version import is_older
    try:
        minimum = str((request.get_json(silent=True) or {}).get('minVersion', '')).strip()
        if parse_version(minimum) is None:
            return jsonify({'success': False, 'error': 'Enter a version like 2.0.26'}), 400
        if is_older(APP_VERSION, minimum):
            return jsonify({'success': False, 'error': f'You are running {APP_VERSION}. Update this copy first.'}), 400
        blocked = 0
        for u in _outdated_candidates(minimum, g.uid):
            res = firebase_service.update_user_fields(u['uid'], {'is_active': False, 'suspended_reason': 'update_required',
                                                                  'suspended_below': minimum})
            blocked += 1 if res.get('success') else 0
        return jsonify({'success': True, 'blocked': blocked})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/admin/users/bulk-delete', methods=['POST'])
@_require_admin
def admin_bulk_delete_users():
    """Admin: permanently delete several accounts at once (never admins, never yourself)."""
    from flask import g
    try:
        uids = (request.get_json(silent=True) or {}).get('uids')
        if not isinstance(uids, list) or not uids or not all(isinstance(u, str) for u in uids):
            return jsonify({'success': False, 'error': 'A list of user ids is required'}), 400
        deleted, skipped = [], []
        for uid in dict.fromkeys(uids):
            u = firebase_service.get_user(uid) or {}
            is_admin = u.get('is_admin', False) or u.get('email', '').lower() in ['nsayegh2003@yahoo.com', 'nsayegh2003@gmail.com']
            if uid == g.uid or is_admin:
                skipped.append(uid)
                continue
            res = firebase_service.delete_user_account(uid)
            (deleted if res.get('success') else skipped).append(uid)
        return jsonify({'success': True, 'deleted': deleted, 'skipped': skipped})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/admin/users/<uid>/upgrade-premium', methods=['POST'])
@_require_admin
def admin_upgrade_premium(uid):
    """Admin: upgrade a demo account to premium."""
    try:
        result = firebase_service.upgrade_user_to_premium(uid)
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/admin/users/<uid>/deactivate-license', methods=['POST'])
@_require_admin
def admin_deactivate_license(uid):
    """Admin: deactivate a user's license key, reverting them to demo status."""
    try:
        result = firebase_service.deactivate_user_license(uid)
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/calculate-area', methods=['POST'])
def calculate_area():
    """
    Calculate parcel area using shoelace formula
    Expected JSON: { "points": [{"x": 0, "y": 0}, ...], "curves": [...] (optional) }
    """
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({'error': 'A JSON object body is required'}), 400
        raw_points = data.get('points', [])
        curves = data.get('curves', [])
        if not isinstance(raw_points, list):
            return jsonify({'error': 'points must be a list'}), 400
        if curves is None:
            curves = []
        if not isinstance(curves, list):
            return jsonify({'error': 'curves must be a list'}), 400

        # Sanitize and parse point coordinates
        points = []
        for p in raw_points:
            if isinstance(p, dict):
                x, y = _num(p.get('x', 0)), _num(p.get('y', 0))
                if x is not None and y is not None:
                    points.append({'x': x, 'y': y})

        if len(points) < 3:
            return jsonify({'error': 'At least 3 valid coordinate points are required'}), 400

        # If last point is identical to first point (closed traverse notation), trim it
        if len(points) > 3 and abs(points[0]['x'] - points[-1]['x']) < 1e-6 and abs(points[0]['y'] - points[-1]['y']) < 1e-6:
            points = points[:-1]

        # Shoelace formula for polygon area
        base_area = 0.0
        n = len(points)
        for i in range(n):
            j = (i + 1) % n
            base_area += points[i]['x'] * points[j]['y']
            base_area -= points[j]['x'] * points[i]['y']
        
        base_area = abs(base_area) / 2.0
        
        # Calculate perimeter
        perimeter = 0.0
        for i in range(n):
            j = (i + 1) % n
            dx = points[j]['x'] - points[i]['x']
            dy = points[j]['y'] - points[i]['y']
            perimeter += math.sqrt(dx * dx + dy * dy)
        
        # Calculate centroid
        cx = sum(p['x'] for p in points) / n
        cy = sum(p['y'] for p in points) / n

        
        # Apply curve adjustments
        curve_adjustments = []
        total_curve_adjustment = 0
        
        if curves:
            for curve in curves:
                if not isinstance(curve, dict):
                    return jsonify({'error': 'Each curve must be an object'}), 400
                M = _num(curve.get('M', 0))
                sign = _num(curve.get('sign', 1))
                from_idx = curve.get('fromIndex', 0)
                to_idx = curve.get('toIndex', 1)
                if M is None or sign is None or not isinstance(from_idx, int) or not isinstance(to_idx, int) \
                        or isinstance(from_idx, bool) or isinstance(to_idx, bool):
                    return jsonify({'error': 'Curve values must be finite numbers and integer point indexes'}), 400

                if M > 0 and 0 <= from_idx < len(points) and 0 <= to_idx < len(points):
                    # Calculate chord length
                    from_pt = points[from_idx]
                    to_pt = points[to_idx]
                    dx = to_pt['x'] - from_pt['x']
                    dy = to_pt['y'] - from_pt['y']
                    C = math.sqrt(dx * dx + dy * dy)
                    
                    if C > 0:
                        # Calculate radius and segment area
                        R = (C * C) / (8.0 * M) + (M / 2.0)
                        theta = 2.0 * math.asin(min(1.0, C / (2.0 * R)))
                        if M > R:
                            theta = 2.0 * math.pi - theta  # arc longer than a half circle
                        seg_area = 0.5 * R * R * (theta - math.sin(theta))
                        
                        adjustment = seg_area * sign
                        total_curve_adjustment += adjustment
                        
                        curve_adjustments.append({
                            'C': C,
                            'R': R,
                            'F': M,
                            'segmentArea': seg_area,
                            'adjustment': adjustment
                        })
        
        final_area = base_area + total_curve_adjustment

        if not all(math.isfinite(v) for v in (base_area, perimeter, final_area, cx, cy)):
            return jsonify({'error': 'Coordinates are too large or invalid to calculate an area'}), 400

        warnings = []
        if _polygon_self_intersects(points):
            warnings.append('Boundary crosses itself - the calculated area is not valid. Check the point order.')

        return jsonify({
            'warnings': warnings,
            'baseArea': round(base_area, 4),
            'curveAdjustment': round(total_curve_adjustment, 4),
            'area': round(final_area, 4),
            'perimeter': round(perimeter, 4),
            'centroid': {'x': round(cx, 4), 'y': round(cy, 4)},
            'point_count': n,
            'curveDetails': curve_adjustments
        })
    
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/calculate-area-error', methods=['POST'])
def calculate_area_error():
    """
    Calculate error statistics for parcel area
    Error propagation based on coordinate precision
    Expected JSON: { 
        "points": [{"x": 0, "y": 0, "errorX": 0.01, "errorY": 0.01}, ...], 
        "area": 1000.0,
        "coordinateError": 0.01 (optional, default if not in points)
    }
    """
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({'error': 'A JSON object body is required'}), 400
        raw = data.get('points', [])
        area = _num(data.get('area', 0))
        default_coord_error = _num(data.get('coordinateError', 0.01))
        if not isinstance(raw, list) or area is None or default_coord_error is None:
            return jsonify({'error': 'points must be a list; area and coordinateError must be numbers'}), 400

        points = []
        for p in raw:
            if not isinstance(p, dict):
                return jsonify({'error': 'Each point must be an object with x and y'}), 400
            x, y = _num(p.get('x')), _num(p.get('y'))
            ex = _num(p.get('errorX', default_coord_error))
            ey = _num(p.get('errorY', default_coord_error))
            if None in (x, y, ex, ey):
                return jsonify({'error': 'Point coordinates and errors must be finite numbers'}), 400
            points.append({'x': x, 'y': y, 'errorX': ex, 'errorY': ey})

        if len(points) < 3:
            return jsonify({'error': 'At least 3 points required'}), 400
        
        n = len(points)
        
        # Error propagation for shoelace formula
        # Area A = 0.5 * |Σ(xi*yi+1 - xi+1*yi)|
        # Partial derivatives: ∂A/∂xi = 0.5 * (yi-1 - yi+1)
        #                      ∂A/∂yi = 0.5 * (xi+1 - xi-1)
        
        variance_sum = 0.0
        
        for i in range(n):
            # Get coordinate errors (use default if not provided)
            error_x = points[i].get('errorX', default_coord_error)
            error_y = points[i].get('errorY', default_coord_error)
            
            # Previous and next indices (circular)
            prev_idx = (i - 1) % n
            next_idx = (i + 1) % n
            
            # Partial derivatives
            dA_dxi = 0.5 * (points[prev_idx]['y'] - points[next_idx]['y'])
            dA_dyi = 0.5 * (points[next_idx]['x'] - points[prev_idx]['x'])
            
            # Variance contribution: (∂A/∂xi)²σx² + (∂A/∂yi)²σy²
            variance_sum += (dA_dxi ** 2) * (error_x ** 2) + (dA_dyi ** 2) * (error_y ** 2)
        
        # Standard error of area
        standard_error = math.sqrt(variance_sum)
        
        # Relative error (percentage)
        relative_error = (standard_error / area * 100) if area > 0 else 0
        
        # Confidence intervals (assuming normal distribution)
        # 68% confidence (1σ), 95% confidence (2σ), 99.7% confidence (3σ)
        ci_68_lower = area - standard_error
        ci_68_upper = area + standard_error
        ci_95_lower = area - 2 * standard_error
        ci_95_upper = area + 2 * standard_error
        ci_99_lower = area - 3 * standard_error
        ci_99_upper = area + 3 * standard_error
        
        # Error ellipse parameters (simplified)
        # Maximum error contribution
        max_error_contribution = max([
            math.sqrt((0.5 * (points[(i-1)%n]['y'] - points[(i+1)%n]['y']))**2 * 
                     (points[i].get('errorX', default_coord_error)**2) +
                     (0.5 * (points[(i+1)%n]['x'] - points[(i-1)%n]['x']))**2 * 
                     (points[i].get('errorY', default_coord_error)**2))
            for i in range(n)
        ])
        
        return jsonify({
            'area': round(area, 4),
            'standardError': round(standard_error, 6),
            'relativeError': round(relative_error, 4),
            'variance': round(variance_sum, 8),
            'confidenceIntervals': {
                '68': {
                    'lower': round(ci_68_lower, 4),
                    'upper': round(ci_68_upper, 4),
                    'range': round(2 * standard_error, 4)
                },
                '95': {
                    'lower': round(ci_95_lower, 4),
                    'upper': round(ci_95_upper, 4),
                    'range': round(4 * standard_error, 4)
                },
                '99': {
                    'lower': round(ci_99_lower, 4),
                    'upper': round(ci_99_upper, 4),
                    'range': round(6 * standard_error, 4)
                }
            },
            'maxErrorContribution': round(max_error_contribution, 6),
            'pointCount': n
        })
    
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def _num(value):
    """float(value) or None when it is not a finite number."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _segments_intersect(p1, p2, p3, p4):
    """Proper (crossing) intersection of segments p1p2 and p3p4."""
    def orient(a, b, c):
        v = (b['x'] - a['x']) * (c['y'] - a['y']) - (b['y'] - a['y']) * (c['x'] - a['x'])
        return (v > 0) - (v < 0)
    o1, o2 = orient(p1, p2, p3), orient(p1, p2, p4)
    o3, o4 = orient(p3, p4, p1), orient(p3, p4, p2)
    return o1 * o2 < 0 and o3 * o4 < 0


def _polygon_self_intersects(points, limit=1500):
    """True if any two non-adjacent edges cross (area would be meaningless). Skipped for huge polygons."""
    n = len(points)
    if n < 4 or n > limit:
        return False
    for i in range(n):
        a1, a2 = points[i], points[(i + 1) % n]
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue
            if _segments_intersect(a1, a2, points[j], points[(j + 1) % n]):
                return True
    return False


def _read_text_file(path):
    """Read a text file trying the encodings surveying tools produce (UTF-8 with/without BOM, Arabic cp1256, cp1252)."""
    raw = open(path, 'rb').read()
    for enc in ('utf-8-sig', 'cp1256', 'cp1252'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode('latin-1')


def parse_points_content(text_data):
    """Parse raw points file content into a list of points dicts"""
    points = []
    for line in text_data.strip().split('\n'):
        line = line.strip()
        if not line or line.startswith('#') or line.startswith('//'):
            continue
        
        # Replace semicolons with commas
        line = line.replace(';', ',')
        
        # Split by comma or whitespace
        parts = [p.strip() for p in (line.split(',') if ',' in line else line.split()) if p.strip()]
        
        if len(parts) >= 3:
            try:
                point_id = parts[0]
                x = float(parts[1])
                y = float(parts[2])
                points.append({'id': point_id, 'x': x, 'y': y})
            except ValueError:
                continue
    return points


def _missing_point_ids(parcel, points_map):
    """IDs a parcel refers to that have no usable coordinates in points_map."""
    missing = []
    for pid in parcel.get('ids', []) or []:
        pt = points_map.get(str(pid)) if isinstance(points_map, dict) else None
        if not (isinstance(pt, dict) and _num(pt.get('x')) is not None and _num(pt.get('y')) is not None):
            missing.append(str(pid))
    return missing


def calculate_single_parcel_metrics(parcel, points_map):
    """Calculate area and perimeter for a single parcel using a points map"""
    point_ids = parcel.get('ids', [])
    curves = parcel.get('curves', [])
    
    # Prepare points for this parcel
    parcel_points = []
    for pid in point_ids:
        pid_str = str(pid)
        if pid_str in points_map:
            parcel_points.append(points_map[pid_str])
        else:
            # Point not found, use default or skip
            parcel_points.append({'x': 0, 'y': 0})
    
    area = 0.0
    perimeter = 0.0
    
    if len(parcel_points) >= 3:
        # If the last point is duplicate of the first point, slice it off to avoid duplicate calculation
        pts = parcel_points
        if len(pts) > 3 and pts[0]['x'] == pts[-1]['x'] and pts[0]['y'] == pts[-1]['y']:
            pts = pts[:-1]
        
        n = len(pts)
        sum1 = 0.0
        sum2 = 0.0
        for i in range(n):
            j = (i + 1) % n
            sum1 += pts[i]['x'] * pts[j]['y']
            sum2 += pts[j]['x'] * pts[i]['y']
        area = 0.5 * abs(sum1 - sum2)
        
        # Perimeter
        for i in range(n):
            j = (i + 1) % n
            dx = pts[j]['x'] - pts[i]['x']
            dy = pts[j]['y'] - pts[i]['y']
            perimeter += math.sqrt(dx*dx + dy*dy)
    
    # Apply curves
    for curve in curves:
        try:
            m = float(curve.get('M', 0))
            sign = 1 if curve.get('sign', 1) == 1 else -1
            from_id = str(curve.get('from'))
            to_id = str(curve.get('to'))
            
            if from_id in points_map and to_id in points_map:
                p1 = points_map[from_id]
                p2 = points_map[to_id]
                
                dx = p2['x'] - p1['x']
                dy = p2['y'] - p1['y']
                chord = math.sqrt(dx*dx + dy*dy)
                
                if m > 0 and chord > 0:
                    R = (chord**2)/(8*m) + (m/2)
                    theta = 2 * math.asin(min(1.0, chord/(2*R)))
                    if m > R:
                        theta = 2 * math.pi - theta  # arc longer than a half circle
                    segment_area = 0.5 * R**2 * (theta - math.sin(theta))
                    area += sign * segment_area
        except Exception:
            pass # Ignore curve errors in batch
            
    return area, perimeter


@app.route('/api/calculate-batch-areas', methods=['POST'])
def calculate_batch_areas():
    """
    Calculate area for multiple parcels in one request.
    Expected JSON: {
        "parcels": [{ "id": "uuid", "ids": ["1", "2", "3", "1"], "curves": [...] }],
        "points": { "1": {"x": 0, "y": 0}, ... }
    }
    """
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({'error': 'A JSON object body is required'}), 400
        parcels = data.get('parcels', [])
        points_map = data.get('points', {})
        if not isinstance(parcels, list) or not isinstance(points_map, dict):
            return jsonify({'error': 'parcels must be a list and points an object'}), 400

        results = []
        skipped = []
        for parcel in parcels:
            if not isinstance(parcel, dict):
                continue
            # A parcel that refers to unknown points must NOT get an area computed from (0,0):
            # leave it out so the caller keeps the previously stored values, and report why.
            missing = _missing_point_ids(parcel, points_map)
            if missing:
                skipped.append({'id': parcel.get('id'), 'missingPoints': missing})
                continue
            area, perimeter = calculate_single_parcel_metrics(parcel, points_map)
            if not (math.isfinite(area) and math.isfinite(perimeter)):
                skipped.append({'id': parcel.get('id'), 'missingPoints': []})
                continue
            results.append({
                'id': parcel.get('id'),
                'area': area,
                'perimeter': perimeter
            })

        return jsonify({'results': results, 'skipped': skipped})

    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/project/save', methods=['POST'])
def save_project_file():
    """Save complete project state to file - REQUIRES user-selected filePath"""
    try:
        data = request.get_json()
        project_name = data.get('projectName', 'untitled')
        project_data = data.get('projectData', {})
        custom_filepath = data.get('filePath')  # REQUIRED: user must select a path
        
        print(f'[Save] ========== START SAVE REQUEST ==========')
        print(f'[Save] Project name: {project_name}')
        print(f'[Save] Raw file path from frontend: {repr(custom_filepath)}')
        print(f'[Save] Path type: {type(custom_filepath)}')
        print(f'[Save] Path length: {len(custom_filepath) if custom_filepath else 0}')
        
        # REQUIRE user-selected path - never save to app data directory
        if not custom_filepath:
            return jsonify({'error': 'File path is required. User must select a save location.'}), 400
        
        # Clean and normalize the path
        filepath = custom_filepath.strip()
        print(f'[Save] After strip: {repr(filepath)}')
        
        # Check for path separators
        has_forward_slash = '/' in filepath
        has_back_slash = '\\' in filepath
        print(f'[Save] Has forward slash: {has_forward_slash}, Has backslash: {has_back_slash}')
        
        # Normalize path separators to Windows style (only on Windows: elsewhere '\\' is not a separator)
        if os.name == 'nt':
            filepath = filepath.replace('/', '\\')
        print(f'[Save] After normalizing separators: {repr(filepath)}')
        
        # Split into directory and filename
        file_dir = os.path.dirname(filepath)
        file_name = os.path.basename(filepath)
        print(f'[Save] Directory part: {repr(file_dir)}')
        print(f'[Save] Filename part: {repr(file_name)}')
        
        # Fix common Windows path issues
        # Remove trailing dots or spaces from filename (Windows doesn't allow these)
        original_filename = file_name
        file_name = file_name.rstrip('. ')
        if file_name != original_filename:
            print(f'[Save] Cleaned filename from {repr(original_filename)} to {repr(file_name)}')
        
        if not file_name:
            return jsonify({'error': 'Invalid filename - filename is empty after cleaning'}), 400
        
        # Check for reserved Windows filenames
        reserved_names = ['CON', 'PRN', 'AUX', 'NUL', 'COM1', 'COM2', 'COM3', 'COM4', 
                         'COM5', 'COM6', 'COM7', 'COM8', 'COM9', 'LPT1', 'LPT2', 
                         'LPT3', 'LPT4', 'LPT5', 'LPT6', 'LPT7', 'LPT8', 'LPT9']
        name_without_ext = os.path.splitext(file_name)[0].upper()
        if name_without_ext in reserved_names:
            print(f'[Save ERROR] Reserved Windows filename: {file_name}')
            return jsonify({'error': f'"{file_name}" is a reserved Windows filename. Please choose a different name.'}), 400
        
        # Remove any invalid characters from filename (excluding drive letter colon)
        invalid_chars = '<>"|?*'
        filename_part = file_name
        for char in invalid_chars:
            if char in filename_part:
                print(f'[Save ERROR] Invalid character found in filename: {repr(char)}')
                return jsonify({'error': f'Invalid character in filename: {char}. Please remove it and try again.'}), 400
        
        # Check for colons in the filename itself (not drive letter)
        if ':' in filename_part:
            print(f'[Save ERROR] Colon found in filename: {filename_part}')
            return jsonify({'error': 'Filename cannot contain colons (:). Please use a different name.'}), 400
        
        # Rebuild filepath with cleaned filename
        filepath = os.path.join(file_dir, file_name) if file_dir else file_name
        print(f'[Save] After rejoining dir and filename: {repr(filepath)}')
        
        # Ensure .prcl extension
        if not filepath.lower().endswith('.prcl'):
            filepath += '.prcl'
            print(f'[Save] Added .prcl extension: {repr(filepath)}')
        
        # Convert to absolute path if relative
        if not os.path.isabs(filepath):
            filepath = os.path.abspath(filepath)
            print(f'[Save] Converted to absolute path: {repr(filepath)}')
        
        # Check path length (Windows limit is 260 characters unless long path support enabled)
        if len(filepath) > 250:  # Leave some buffer
            print(f'[Save ERROR] Path too long ({len(filepath)} characters): {filepath}')
            return jsonify({'error': f'File path is too long ({len(filepath)} characters). Please choose a shorter path or filename.'}), 400
        
        # Ensure directory exists (for the user-selected path)
        file_dir = os.path.dirname(filepath)
        print(f'[Save] Final directory to check/create: {repr(file_dir)}')
        
        if file_dir:
            print(f'[Save] Checking if directory exists: {os.path.exists(file_dir)}')
            print(f'[Save] Checking if directory is dir: {os.path.isdir(file_dir) if os.path.exists(file_dir) else "N/A"}')
            
            try:
                if not os.path.exists(file_dir):
                    print(f'[Save] Creating directory: {file_dir}')
                    os.makedirs(file_dir, exist_ok=True)
                    print(f'[Save] Directory created successfully')
                else:
                    print(f'[Save] Directory already exists')
            except OSError as dir_error:
                print(f'[Save ERROR] Failed to create directory: {dir_error}')
                print(f'[Save ERROR] Error type: {type(dir_error).__name__}')
                print(f'[Save ERROR] Error errno: {getattr(dir_error, "errno", "N/A")}')
                return jsonify({'error': f'Cannot create directory: {str(dir_error)}'}), 400
        
        # Validate we can write to this location
        if file_dir and not os.path.exists(file_dir):
            print(f'[Save ERROR] Directory does not exist after creation attempt: {file_dir}')
            return jsonify({'error': 'Directory path is invalid or cannot be created'}), 400
        
        # Check if we have write permission
        if file_dir:
            try:
                # Try to access the directory
                test_path = os.path.join(file_dir, '.parcel_tools_test')
                print(f'[Save] Testing write permission with test file: {test_path}')
                with open(test_path, 'w') as test_file:
                    test_file.write('test')
                os.remove(test_path)
                print(f'[Save] Write permission test passed')
            except Exception as perm_error:
                print(f'[Save ERROR] No write permission: {perm_error}')
                return jsonify({'error': f'No write permission in directory: {file_dir}'}), 400
        
        # Final validation before write
        print(f'[Save] ==== FINAL PRE-WRITE VALIDATION ====')
        print(f'[Save] Final filepath: {repr(filepath)}')
        print(f'[Save] File exists check: {os.path.exists(filepath)}')
        print(f'[Save] Directory exists check: {os.path.exists(file_dir)}')
        print(f'[Save] Is absolute path: {os.path.isabs(filepath)}')
        print(f'[Save] Data size: {len(str(project_data))} chars')
        
        # Check for any non-ASCII characters in path that might cause issues
        try:
            filepath_ascii = filepath.encode('ascii')
            print(f'[Save] Path is pure ASCII')
        except UnicodeEncodeError:
            print(f'[Save] WARNING: Path contains non-ASCII characters')
            # Try to normalize the path
            try:
                import unicodedata
                filepath_normalized = unicodedata.normalize('NFKD', filepath)
                print(f'[Save] Normalized path: {repr(filepath_normalized)}')
            except:
                print(f'[Save] Could not normalize path')
        
        # Strip large transient data before saving — CAD entities are reloaded from the
        # original DXF/DWG file and do NOT need to be persisted in the .prcl file.
        # This is the main reason files were 40MB+ — we strip it here.
        save_data = dict(project_data)
        save_data.pop('cadEntities', None)   # Can be 40MB+ of geometry data
        save_data.pop('rawPoints', None)      # Raw CAD points, redundant with loadedPoints
        
        # Use a more explicit open mode
        _atomic_write_text(filepath, json.dumps(save_data, indent=2, ensure_ascii=False))
        print(f'[Save] SUCCESS: File written successfully! Size: ~{len(json.dumps(save_data))//1024}KB (stripped cadEntities)')
        # Verify file was written
        if os.path.exists(filepath):
            file_size = os.path.getsize(filepath)
            print(f'[Save] SUCCESS: File verified - Size: {file_size} bytes')
        else:
            print(f'[Save ERROR] File was written but cannot be found!')
            return jsonify({'error': 'File written but verification failed'}), 500
        
        # Add to recent files (don't let this fail the save operation)
        try:
            metadata = {
                'projectName': project_name,
                'parcelCount': len(project_data.get('savedParcels', [])),
                'pointsCount': len(project_data.get('loadedPoints', {}))
            }
            print(f'[Save] Adding to recent files: {filepath}')
            add_to_recent_files('projects', filepath, os.path.basename(filepath), metadata)
            print(f'[Save] Recent files updated successfully')
        except Exception as recent_error:
            print(f'[Save WARNING] Failed to update recent files: {recent_error}')
            # Don't fail the save operation just because recent files failed
        
        print(f'[Save] ========== SAVE COMPLETE ==========')
        
        return jsonify({
            'success': True,
            'message': 'Project saved successfully',
            'filePath': filepath,
            'fileName': os.path.basename(filepath)
        })
    
    except Exception as e:
        print(f'[Save ERROR] ========== UNEXPECTED EXCEPTION ==========')
        print(f'[Save ERROR] {e}')
        print(f'[Save ERROR] Error type: {type(e).__name__}')
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/project/load', methods=['POST'])
def load_project_file():
    """Load project from file content or file path with robust fallback"""
    try:
        data = request.get_json() or {}
        print(f'[Load Project] Received request data keys: {list(data.keys())}')
        
        file_content = data.get('fileContent', '')
        file_path = data.get('filePath', '')
        file_name = data.get('fileName', '')
        
        loaded_file_path = None
        project_data = None
        
        # Auto-recover path if missing or corrupted
        target_name = file_name or (os.path.basename(file_path) if file_path else '')
        if file_path and not os.path.exists(file_path) and target_name:
            print(f'[Load Project] Path does not exist on disk: {file_path}. Searching for {target_name}...')
            search_roots = [
                os.path.join(os.path.expanduser('~'), 'OneDrive', 'share', 'dwg'),
                os.path.join(os.path.expanduser('~'), 'OneDrive'),
                os.path.join(os.path.expanduser('~'), 'Documents'),
                os.path.join(os.path.expanduser('~'), 'Desktop'),
                os.path.join(os.path.expanduser('~'), 'Downloads'),
                DATA_DIR
            ]
            for root_dir in search_roots:
                if os.path.exists(root_dir):
                    for root, dirs, files in os.walk(root_dir):
                        if target_name in files:
                            file_path = os.path.join(root, target_name)
                            print(f'[Load Project] Recovered real file path: {file_path}')
                            break
                    if os.path.exists(file_path):
                        break

        # 1. Try loading from file path if it exists on server/local disk
        if file_path and os.path.exists(file_path):
            loaded_file_path = file_path
            print(f'[Load Project] Loading directly from disk path: {file_path}')
            for enc in ['utf-8', 'utf-8-sig', 'cp1256', 'cp1252', 'latin1']:
                try:
                    with open(file_path, 'r', encoding=enc) as f:
                        content_read = f.read().strip().lstrip('\ufeff')
                        project_data = json.loads(content_read)
                    print(f'[Load Project] Successfully read using encoding: {enc}')
                    break
                except Exception as e:
                    project_data = None
        
        # 2. Try loading from DATA_DIR if filename was given (the website keeps projects in the workspace only)
        if not project_data and file_name and not web_mode.enabled():
            cand_path = os.path.join(DATA_DIR, file_name)
            if os.path.exists(cand_path):
                loaded_file_path = cand_path
                print(f'[Load Project] Loading from data directory: {cand_path}')
                for enc in ['utf-8', 'utf-8-sig', 'cp1256', 'cp1252', 'latin1']:
                    try:
                        with open(cand_path, 'r', encoding=enc) as f:
                            content_read = f.read().strip().lstrip('\ufeff')
                            project_data = json.loads(content_read)
                        break
                    except Exception:
                        project_data = None
                        
        # 2b. If still not loaded, scan search roots for target_name
        if not project_data and target_name:
            search_roots = [
                os.path.join(os.path.expanduser('~'), 'OneDrive', 'share', 'dwg'),
                os.path.join(os.path.expanduser('~'), 'OneDrive'),
                os.path.join(os.path.expanduser('~'), 'Documents'),
                os.path.join(os.path.expanduser('~'), 'Desktop'),
                os.path.join(os.path.expanduser('~'), 'Downloads')
            ]
            for root_dir in search_roots:
                if os.path.exists(root_dir):
                    for root, dirs, files in os.walk(root_dir):
                        if target_name in files:
                            found = os.path.join(root, target_name)
                            for enc in ['utf-8', 'utf-8-sig', 'cp1256', 'cp1252', 'latin1']:
                                try:
                                    with open(found, 'r', encoding=enc) as f:
                                        project_data = json.loads(f.read().strip().lstrip('\ufeff'))
                                    loaded_file_path = found
                                    print(f'[Load Project] Successfully recovered and loaded from: {found}')
                                    break
                                except Exception:
                                    pass
                            if project_data:
                                break
                    if project_data:
                        break
                    
        # 3. Fall back to parsing file_content sent from client
        if not project_data and file_content:
            print(f'[Load Project] Parsing JSON from transmitted file_content (length: {len(file_content)})')
            try:
                clean_content = file_content.strip().lstrip('\ufeff')
                project_data = json.loads(clean_content)
                if file_path:
                    loaded_file_path = file_path
            except Exception as parse_err:
                print(f'[Load Project ERROR] JSON parse error: {parse_err}')
                return jsonify({'error': f'Invalid JSON in project file: {str(parse_err)}'}), 400
                
        if not project_data:
            return jsonify({'error': 'Could not read project data from file or content'}), 400
            
        if not isinstance(project_data, dict):
            return jsonify({'error': 'Invalid project format: root must be a JSON object'}), 400

        # Normalize loadedPoints format
        if 'loadedPoints' not in project_data:
            if 'points' in project_data:
                project_data['loadedPoints'] = project_data['points']
            elif 'points_by_id' in project_data:
                project_data['loadedPoints'] = project_data['points_by_id']
            else:
                project_data['loadedPoints'] = {}
                
        def _coerce_point(x, y):
            # One damaged point (non-numeric, NaN, null) must not make the whole project unreadable.
            try:
                fx, fy = float(x), float(y)
            except (TypeError, ValueError):
                return None
            return {'x': fx, 'y': fy} if math.isfinite(fx) and math.isfinite(fy) else None

        raw_points = project_data.get('loadedPoints')
        pts_dict = {}
        if isinstance(raw_points, list):
            for p in raw_points:
                if isinstance(p, dict) and 'id' in p:
                    pt = _coerce_point(p.get('x', 0), p.get('y', 0))
                    if pt:
                        pts_dict[str(p['id'])] = pt
        elif isinstance(raw_points, dict):
            for k, v in raw_points.items():
                pt = None
                if isinstance(v, dict):
                    pt = _coerce_point(v.get('x', 0), v.get('y', 0))
                elif isinstance(v, (list, tuple)) and len(v) >= 2:
                    pt = _coerce_point(v[0], v[1])
                if pt:
                    pts_dict[str(k)] = pt
        project_data['loadedPoints'] = pts_dict

        # Normalize savedParcels and individual parcel keys
        saved_parcels = project_data.get('savedParcels') or project_data.get('parcels') or []
        normalized_parcels = []
        for p in saved_parcels:
            if not isinstance(p, dict):
                continue
            # 'number' is what the editor writes, so it is the most current value; parcelNumber /
            # parcel_number are aliases that older saves kept and that can be stale after an edit.
            p_num = str(p.get('number') or p.get('parcelNumber') or p.get('parcel_number') or '')
            p_ids = [str(x) for x in (p.get('ids') or p.get('enteredIds') or p.get('entered_ids') or [])]
            p_curves = p.get('curves') or []
            # Start from everything the parcel already holds (id, source, pointCount, ...) so no saved
            # field is lost on reload, then overlay the normalized core fields.
            normalized_parcels.append({
                **p,
                'number': p_num,
                'parcelNumber': p_num,
                'parcel_number': p_num,
                'ids': p_ids,
                'enteredIds': p_ids,
                'curves': p_curves,
                'area': p.get('area'),
                'perimeter': p.get('perimeter'),
                'fileHeading': p.get('fileHeading') or project_data.get('fileHeading') or {}
            })
        project_data['savedParcels'] = normalized_parcels

        # Standardize currentParcel
        if 'currentParcel' not in project_data or not project_data['currentParcel']:
            c_num = str(project_data.get('parcel_number') or '')
            c_ids = [str(x) for x in (project_data.get('entered_ids') or [])]
            c_curves = project_data.get('curves') or []
            project_data['currentParcel'] = {
                'parcelNumber': c_num,
                'enteredIds': c_ids,
                'curves': c_curves
            }

        if 'projectName' not in project_data:
            if loaded_file_path:
                project_data['projectName'] = os.path.splitext(os.path.basename(loaded_file_path))[0]
            elif file_name:
                project_data['projectName'] = os.path.splitext(file_name)[0]
            else:
                project_data['projectName'] = 'Loaded Project'
        
        # Smart Points File Resolution (Handles files transferred from other computers)
        points_file_path = project_data.get('pointsFilePath') or project_data.get('points_file')
        points_file_name = project_data.get('pointsFileName') or (os.path.basename(points_file_path) if points_file_path else '')
        if web_mode.enabled():
            points_file_name = ntpath.basename(str(points_file_name))
        
        candidates = []
        if points_file_path and os.path.exists(points_file_path) and web_mode.allowed(points_file_path):
            candidates.append(points_file_path)
            
        # Check in the same directory as the project file
        if loaded_file_path:
            local_dir = os.path.dirname(loaded_file_path)
            if points_file_name:
                cand1 = os.path.join(local_dir, points_file_name)
                if os.path.exists(cand1) and cand1 not in candidates:
                    candidates.append(cand1)
            
            # Check for any .pnt / .txt file in the same directory with matching base name
            proj_base = os.path.splitext(os.path.basename(loaded_file_path))[0]
            for ext in ['.pnt', '.txt', '.csv', '.top']:
                cand = os.path.join(local_dir, proj_base + ext)
                if os.path.exists(cand) and cand not in candidates:
                    candidates.append(cand)
                    
        if web_mode.enabled():
            # A project made on the PC names files that are now uploaded somewhere in the workspace
            if not candidates and points_file_name:
                found = web_mode.find_in_workspace(points_file_name)
                if found:
                    candidates.append(found)
            candidates = [c for c in candidates if web_mode.allowed(c)]
            if candidates:
                project_data['pointsFilePath'] = candidates[0]
            cad_path = project_data.get('cadFilePath')
            if cad_path:
                project_data['cadFilePath'] = (web_mode.find_in_workspace(ntpath.basename(str(cad_path)))
                                               or ('' if not web_mode.allowed(str(cad_path)) else cad_path))
        actual_points_file = candidates[0] if candidates else None
        if actual_points_file:
            print(f'[Load Project] Found associated points file: {actual_points_file}')
            try:
                pnt_content = None
                for enc in ['utf-8', 'utf-8-sig', 'cp1256', 'cp1252', 'latin1']:
                    try:
                        with open(actual_points_file, 'r', encoding=enc) as pf:
                            pnt_content = pf.read()
                        break
                    except Exception:
                        continue
                
                if pnt_content:
                    imported_points = parse_points_content(pnt_content)
                    if imported_points:
                        points_map = {str(p['id']): {'x': p['x'], 'y': p['y']} for p in imported_points}
                        project_data['loadedPoints'] = points_map
                        project_data['pointsFilePath'] = actual_points_file
                        project_data['pointsFileName'] = os.path.basename(actual_points_file)
                        print(f'[Load Project] Synchronized {len(points_map)} points from {actual_points_file}.')
            except Exception as sync_err:
                print(f'[Load Project WARNING] Failed to sync points file: {sync_err}')

        # Re-calculate metrics with available points
        if project_data.get('loadedPoints'):
            pts_map = project_data['loadedPoints']
            for parcel in project_data.get('savedParcels', []):
                if _missing_point_ids(parcel, pts_map):
                    continue   # keep the stored values instead of computing from (0,0)
                area, perimeter = calculate_single_parcel_metrics(parcel, pts_map)
                if math.isfinite(area):
                    parcel['area'] = area
                if math.isfinite(perimeter):
                    parcel['perimeter'] = perimeter
        
        # Add to recent files if we have a valid path
        if loaded_file_path:
            try:
                metadata = {
                    'projectName': project_data.get('projectName', ''),
                    'parcelCount': len(project_data.get('savedParcels', [])),
                    'pointsCount': len(project_data.get('loadedPoints', {}))
                }
                print(f'[Load Project] Adding to recent files: {loaded_file_path}')
                add_to_recent_files('projects', loaded_file_path, os.path.basename(loaded_file_path), metadata)
            except Exception as recent_err:
                print(f'[Load Project WARNING] Failed to add to recent files: {str(recent_err)}')
        
        print(f'[Load Project] Success! Returning project data')
        return jsonify({
            'success': True,
            'projectData': project_data,
            'filePath': loaded_file_path  # Return the file path for auto-save
        })
    
    except json.JSONDecodeError as e:
        error_msg = f'Invalid JSON: {str(e)}'
        print(f'[Load Project ERROR] {error_msg}')
        return jsonify({'error': error_msg}), 400
    except Exception as e:
        error_msg = str(e)
        print(f'[Load Project ERROR] Unexpected exception: {error_msg}')
        import traceback
        traceback.print_exc()  # Print full stack trace to console
        return jsonify({'error': error_msg}), 500


@app.route('/api/projects', methods=['GET'])
def list_project_files():
    """List all saved project files (from DATA_DIR, recent files, and common user directories)"""
    try:
        print('[List Projects] ========== START LIST PROJECTS ==========')
        projects = []
        project_paths_seen = set()  # Track paths to avoid duplicates
        scan_full = request.args.get('scan') == 'full'  # Optional: scan common directories
        print(f'[List Projects] Scan full: {scan_full}')
        
        # First, get projects from DATA_DIR
        if os.path.exists(DATA_DIR):
            for filename in os.listdir(DATA_DIR):
                if filename.endswith('.prcl'):
                    filepath = os.path.join(DATA_DIR, filename)
                    try:
                        if os.path.exists(filepath):
                            with open(filepath, 'r', encoding='utf-8') as f:
                                data = json.load(f)
                            
                            projects.append({
                                'fileName': filename,
                                'filePath': filepath,
                                'projectName': data.get('projectName', filename.replace('.prcl', '')),
                                'savedParcels': len(data.get('savedParcels', [])),
                                'pointsFile': data.get('pointsFileName', 'N/A'),
                                'lastModified': os.path.getmtime(filepath)
                            })
                            project_paths_seen.add(filepath)
                    except Exception:
                        continue
        
        # Scan common user directories for .prcl files
        if scan_full:
            print('[List Projects] Scanning common directories for .prcl files...')
            common_dirs = []
            
            # Add common Windows directories
            import sys
            if sys.platform == 'win32':
                user_home = os.path.expanduser('~')
                common_dirs = [
                    os.path.join(user_home, 'Documents'),
                    os.path.join(user_home, 'Desktop'),
                    os.path.join(user_home, 'Downloads'),
                    user_home
                ]
            
            for directory in common_dirs:
                if not os.path.exists(directory):
                    continue
                
                try:
                    # Search recursively but limit depth to 3 levels
                    for root, dirs, files in os.walk(directory):
                        # Calculate depth
                        depth = root[len(directory):].count(os.sep)
                        if depth > 2:
                            dirs[:] = []  # Don't recurse deeper
                            continue
                        
                        for filename in files:
                            if filename.endswith('.prcl'):
                                filepath = os.path.join(root, filename)
                                
                                if filepath in project_paths_seen:
                                    continue
                                
                                try:
                                    with open(filepath, 'r', encoding='utf-8') as f:
                                        data = json.load(f)
                                    
                                    projects.append({
                                        'fileName': filename,
                                        'filePath': filepath,
                                        'projectName': data.get('projectName', filename.replace('.prcl', '')),
                                        'savedParcels': len(data.get('savedParcels', [])),
                                        'pointsFile': data.get('pointsFileName', 'N/A'),
                                        'lastModified': os.path.getmtime(filepath)
                                    })
                                    project_paths_seen.add(filepath)
                                except Exception:
                                    continue
                except Exception as e:
                    print(f'[List Projects] Error scanning {directory}: {e}')
                    continue
        
        # Also include projects from recent files (includes custom paths from Save As)
        # Repair paths if corrupt/moved before pruning
        recent = load_recent_files()
        
        # Common directories to search when a path is broken/corrupted
        _search_roots = [
            os.path.join(os.path.expanduser('~'), 'OneDrive', 'share', 'dwg'),
            os.path.join(os.path.expanduser('~'), 'OneDrive'),
            os.path.join(os.path.expanduser('~'), 'Documents'),
            os.path.join(os.path.expanduser('~'), 'Desktop'),
            os.path.join(os.path.expanduser('~'), 'Downloads'),
            DATA_DIR,
        ]

        def _recover_path(entry_path, entry_name):
            """Try to find a file by name when its stored path no longer exists."""
            target = entry_name or (os.path.basename(entry_path) if entry_path else '')
            if not target:
                return None
            for root_dir in _search_roots:
                if not os.path.exists(root_dir):
                    continue
                for root, dirs, files in os.walk(root_dir):
                    if target in files:
                        found = os.path.join(root, target)
                        print(f'[List Projects] Recovered missing path: {entry_path} → {found}')
                        return found
            return None

        cleaned_projects = []
        cleaned_points = []
        needs_cleanup = False
        
        # Clean projects in recent files — repair corrupted/broken paths first
        for file_entry in recent.get('projects', []):
            filepath = file_entry.get('path', '')
            if filepath and os.path.exists(filepath):
                cleaned_projects.append(file_entry)
            else:
                # Try to recover the real path
                recovered = _recover_path(filepath, file_entry.get('name', ''))
                if recovered:
                    file_entry = dict(file_entry)
                    file_entry['path'] = recovered
                    cleaned_projects.append(file_entry)
                    needs_cleanup = True  # Path was repaired, save it
                else:
                    needs_cleanup = True  # File truly gone — drop it
        
        # Clean points in recent files — same recovery
        for file_entry in recent.get('points', []):
            filepath = file_entry.get('path', '')
            if filepath and os.path.exists(filepath):
                cleaned_points.append(file_entry)
            else:
                recovered = _recover_path(filepath, file_entry.get('name', ''))
                if recovered:
                    file_entry = dict(file_entry)
                    file_entry['path'] = recovered
                    cleaned_points.append(file_entry)
                    needs_cleanup = True
                else:
                    needs_cleanup = True
        
        # Save repaired list
        if needs_cleanup:
            recent['projects'] = cleaned_projects
            recent['points'] = cleaned_points
            save_recent_files(recent)
        
        # Now process cleaned projects list
        for file_entry in cleaned_projects:
            filepath = file_entry.get('path', '')
            
            # Double-check file still exists (race condition protection)
            if not filepath or not os.path.exists(filepath):
                continue
            
            if filepath not in project_paths_seen:
                try:
                    # Check if it's already in DATA_DIR (skip to avoid duplicates)
                    if not filepath.startswith(DATA_DIR):
                        pdata = None
                        for enc in ['utf-8', 'utf-8-sig', 'cp1256', 'cp1252', 'latin1']:
                            try:
                                with open(filepath, 'r', encoding=enc) as f:
                                    pdata = json.load(f)
                                break
                            except Exception:
                                pass
                        if pdata is None:
                            continue
                        
                        # Get last modified time
                        last_modified = os.path.getmtime(filepath)
                        
                        projects.append({
                            'fileName': os.path.basename(filepath),
                            'filePath': filepath,
                            'projectName': pdata.get('projectName', file_entry.get('name', '').replace('.prcl', '')),
                            'savedParcels': len(pdata.get('savedParcels', [])),
                            'pointsFile': pdata.get('pointsFileName', 'N/A'),
                            'lastModified': last_modified
                        })
                        project_paths_seen.add(filepath)
                except Exception:
                    # If file can't be read, skip it
                    continue
        
        # Sort by last modified
        projects.sort(key=lambda x: x['lastModified'], reverse=True)
        
        print(f'[List Projects] Returning {len(projects)} projects')
        print('[List Projects] ========== END LIST PROJECTS ==========')
        
        return jsonify(projects)
    
    except Exception as e:
        print(f'[List Projects ERROR] ========== EXCEPTION ==========')
        print(f'[List Projects ERROR] {e}')
        print(f'[List Projects ERROR] Error type: {type(e).__name__}')
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/check-file-modified', methods=['POST'])
def check_file_modified():
    """Check if a file has been modified"""
    try:
        data = request.get_json()
        file_path = data.get('filePath', '')
        
        if not os.path.exists(file_path):
            return jsonify({'error': 'File not found'}), 404
        
        modified_time = os.path.getmtime(file_path)
        
        return jsonify({'modified': modified_time})
    
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/reload-points-file', methods=['POST'])
def reload_points_file():
    """Reload points from file"""
    try:
        data = request.get_json()
        file_path = data.get('filePath', '')
        
        if not os.path.exists(file_path):
            return jsonify({'error': 'File not found'}), 404
        
        # Read points with automatic deduplication (duplicates are reported, not silently lost)
        points = []
        seen_point_ids = set()
        duplicates = []
        skipped_lines = 0
        for line in _read_text_file(file_path).splitlines():
            line = line.strip().lstrip('\ufeff')
            if not line or line.startswith('#') or line.startswith('//'):
                continue

            line = line.replace(';', ',')
            parts = [p.strip() for p in (line.split(',') if ',' in line else line.split()) if p.strip()]

            if len(parts) >= 3:
                try:
                    point_id = parts[0].strip()
                    x, y = float(parts[1]), float(parts[2])
                    if not point_id or not (math.isfinite(x) and math.isfinite(y)):
                        skipped_lines += 1
                        continue
                    if point_id in seen_point_ids:
                        duplicates.append(point_id)
                        continue
                    seen_point_ids.add(point_id)
                    points.append({'id': point_id, 'x': x, 'y': y})
                except ValueError:
                    skipped_lines += 1
            else:
                skipped_lines += 1

        # Add to recent files
        metadata = {'pointsCount': len(points)}
        add_to_recent_files('points', file_path, os.path.basename(file_path), metadata)
        
        return jsonify({'points': points, 'count': len(points), 'duplicateIds': duplicates[:100],
                        'duplicateCount': len(duplicates), 'skippedLines': skipped_lines})
    
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/import-points', methods=['POST'])
def import_points():
    """
    Import points from text data
    Expected JSON: { "data": "id,x,y\n1,0,0\n2,100,0\n..." }
    """
    try:
        data = request.get_json() or {}
        text_data = data.get('data') or data.get('content') or ''
        if not isinstance(text_data, str):
            text_data = str(text_data)
        
        points = []
        seen_point_ids = set()
        duplicates = []
        for line in text_data.lstrip('\ufeff').strip().split('\n'):
            line = line.strip().lstrip('\ufeff')
            if not line or line.startswith('#') or line.startswith('//'):
                continue
            
            # Replace semicolons and tabs with commas
            line = line.replace(';', ',').replace('\t', ',')
            
            # Split by comma or whitespace
            parts = [p.strip() for p in (line.split(',') if ',' in line else line.split()) if p.strip()]
            
            if len(parts) >= 3:
                try:
                    point_id = parts[0].strip()
                    if not point_id:
                        continue
                    if point_id in seen_point_ids:
                        duplicates.append(point_id)
                        continue
                    x = float(parts[1])
                    y = float(parts[2])
                    if not (math.isnan(x) or math.isnan(y) or math.isinf(x) or math.isinf(y)):
                        seen_point_ids.add(point_id)
                        points.append({'id': point_id, 'x': x, 'y': y})
                except (ValueError, TypeError):
                    continue
        
        if not points:
            return jsonify({'error': 'No valid coordinate points found in input text'}), 400

        
        return jsonify({'points': points, 'count': len(points), 'duplicateIds': duplicates[:100],
                        'duplicateCount': len(duplicates)})
    
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/save-points-file', methods=['POST'])
def save_points_file():
    """
    Save points back to .pnt/.txt file
    Expected JSON: { "fileName": "points.pnt", "content": "text data", "filePath": "..." }
    """
    try:
        data = request.get_json()
        file_name = data.get('fileName', 'points.pnt')
        content = data.get('content', '')
        file_path = data.get('filePath', '')
        
        # If we have a path, use it; otherwise save to data directory
        if file_path and os.path.dirname(file_path):
            save_path = file_path
        else:
            save_path = os.path.join(DATA_DIR, os.path.basename(file_name))
        if _is_blocked_write_path(save_path):
            return jsonify({'error': 'This file type cannot be saved by Parcel Tools'}), 400
        
        # Ensure directory exists
        os.makedirs(os.path.dirname(save_path) if os.path.dirname(save_path) else DATA_DIR, exist_ok=True)
        
        # Write file
        if not isinstance(content, str):
            return jsonify({'error': 'content must be text'}), 400
        _atomic_write_text(save_path, content)
        
        return jsonify({
            'success': True,
            'message': 'Points file saved successfully',
            'fileName': os.path.basename(save_path),
            'filePath': save_path
        })
    
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/export-points', methods=['POST'])
def export_points():
    """
    Export points to text format
    Expected JSON: { "points": [{"id": "1", "x": 0, "y": 0}, ...] }
    """
    try:
        data = request.get_json(silent=True)
        points = data.get('points', []) if isinstance(data, dict) else None
        if not isinstance(points, list):
            return jsonify({'error': 'points must be a list'}), 400
        points = [p for p in points if isinstance(p, dict)]
        
        lines = ['# Parcel Tools - Point Export', f'# Generated: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}', '# Format: ID, X, Y', '']
        
        for point in points:
            lines.append(f"{point.get('id', '')}, {point.get('x', 0)}, {point.get('y', 0)}")
        
        return jsonify({'data': '\n'.join(lines)})
    
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ─── HIGH-CONCURRENCY MULTI-FILE COMPRESSION & ARCHIVING ENGINE ──────────────

def _process_file_for_archive(file_entry):
    """
    Worker task to read and prepare a single file entry for streaming compression.
    Memory-safe: reads in chunks or handles in-memory strings.
    """
    archive_name = file_entry.get('archiveName', '').strip()
    source_path = file_entry.get('sourcePath')
    content = file_entry.get('content')
    base64_content = file_entry.get('base64Content')

    if not archive_name:
        if source_path:
            archive_name = os.path.basename(source_path)
        else:
            archive_name = f"file_{int(time.time() * 1000)}"

    # Normalize archive name (forward slashes for zip standard)
    archive_name = _safe_archive_name(archive_name)

    if source_path and os.path.isfile(source_path):
        size = os.path.getsize(source_path)
        return {
            "type": "disk",
            "archive_name": archive_name,
            "source_path": source_path,
            "size": size,
            "error": None
        }
    elif content is not None:
        data_bytes = content.encode('utf-8') if isinstance(content, str) else bytes(content)
        return {
            "type": "memory",
            "archive_name": archive_name,
            "data": data_bytes,
            "size": len(data_bytes),
            "error": None
        }
    elif base64_content:
        try:
            import base64
            data_bytes = base64.b64decode(base64_content)
            return {
                "type": "memory",
                "archive_name": archive_name,
                "data": data_bytes,
                "size": len(data_bytes),
                "error": None
            }
        except Exception as e:
            return {
                "archive_name": archive_name,
                "error": f"Base64 decode error: {e}"
            }
    else:
        return {
            "archive_name": archive_name,
            "error": f"File source not found or inaccessible: {source_path}"
        }


@app.route('/api/compress-files', methods=['POST'])
def compress_files_endpoint():
    """
    Concurrent multi-file compression endpoint.
    Compresses numerous files simultaneously with chunked streaming and memory bounds.
    Body: {
        "files": [ { "sourcePath": "...", "archiveName": "..." }, ... ],
        "outputPath": "C:\\path\\output.zip", // Optional (if omitted, creates temp zip)
        "compressionLevel": 6, // 1 to 9
        "comment": "Parcel Tools Archive"
    }
    """
    start_time = time.time()
    try:
        data = request.get_json() or {}
        files = data.get('files', [])
        output_path = data.get('outputPath')
        compression_level = int(data.get('compressionLevel', 6))
        compression_level = max(1, min(9, compression_level))
        comment = data.get('comment', 'Parcel Tools Compressed Archive')

        if not files or not isinstance(files, list):
            return jsonify({'error': 'A non-empty list of files is required for compression'}), 400

        # If no outputPath provided, generate a managed temporary archive path
        if not output_path:
            import tempfile
            temp_dir = os.path.join(tempfile.gettempdir(), 'parcel_tools_archives')
            os.makedirs(temp_dir, exist_ok=True)
            output_path = os.path.join(temp_dir, f"archive_{int(time.time() * 1000)}.zip")

        if not str(output_path).lower().endswith('.zip'):
            return jsonify({'error': 'Output path must end with .zip'}), 400

        output_dir = os.path.dirname(output_path)
        if output_dir:
            os.makedirs(output_dir, exist_ok=True)

        # 1. Parallelize file inspection and resolution across thread pool
        futures = [compression_executor.submit(_process_file_for_archive, f) for f in files]
        prepared_files = []
        errors = []
        total_original_bytes = 0

        for future in as_completed(futures):
            res = future.result()
            if res.get('error'):
                errors.append(res['error'])
            else:
                prepared_files.append(res)
                total_original_bytes += res.get('size', 0)

        if not prepared_files:
            return jsonify({'error': 'No valid files could be read for compression', 'details': errors}), 400

        # 2. Stream files into Zip archive using chunked buffers (thread-safe write lock)
        CHUNK_SIZE = 64 * 1024  # 64 KB streaming buffer
        with _file_io_lock:
            with zipfile.ZipFile(output_path, mode='w', compression=zipfile.ZIP_DEFLATED, compresslevel=compression_level) as zip_out:
                if comment:
                    zip_out.comment = comment.encode('utf-8')

                for p_file in prepared_files:
                    arch_name = p_file['archive_name']
                    if p_file['type'] == 'disk':
                        # Stream from disk in chunks to avoid loading whole large file into RAM
                        with open(p_file['source_path'], 'rb') as f_in:
                            with zip_out.open(arch_name, mode='w') as f_out:
                                while True:
                                    chunk = f_in.read(CHUNK_SIZE)
                                    if not chunk:
                                        break
                                    f_out.write(chunk)
                    elif p_file['type'] == 'memory':
                        zip_out.writestr(arch_name, p_file['data'])

        compressed_size = os.path.getsize(output_path)
        elapsed_ms = int((time.time() - start_time) * 1000)
        saved_bytes = max(0, total_original_bytes - compressed_size)
        ratio_pct = ((saved_bytes / total_original_bytes) * 100) if total_original_bytes > 0 else 0

        return jsonify({
            'success': True,
            'outputPath': output_path,
            'fileName': os.path.basename(output_path),
            'filesCount': len(prepared_files),
            'skippedCount': len(errors),
            'errors': errors,
            'originalSizeBytes': total_original_bytes,
            'compressedSizeBytes': compressed_size,
            'savedBytes': saved_bytes,
            'compressionRatioPercent': round(ratio_pct, 2),
            'durationMs': elapsed_ms
        })

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': f"Compression failed: {str(e)}"}), 500


@app.route('/api/project/export-archive', methods=['POST'])
def export_project_archive():
    """
    High-speed comprehensive project archive exporter.
    Packages project JSON, active .pnt coordinates file, CAD drawing, and manifest into a single compressed .zip.
    """
    start_time = time.time()
    try:
        data = request.get_json() or {}
        project_name = data.get('projectName', 'ParcelProject').strip() or 'ParcelProject'
        project_data = data.get('projectData', {})
        points_filepath = data.get('pointsFilePath')
        cad_filepath = data.get('cadFilePath')
        output_filepath = data.get('outputPath')
        include_reports = data.get('includeReports', True)

        # Sanitize project name
        safe_name = re.sub(r'[^\w\-_\. ]', '_', project_name)

        if not output_filepath:
            import tempfile
            temp_dir = os.path.join(tempfile.gettempdir(), 'parcel_tools_archives')
            os.makedirs(temp_dir, exist_ok=True)
            output_filepath = os.path.join(temp_dir, f"{safe_name}_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip")

        if not str(output_filepath).lower().endswith('.zip'):
            return jsonify({'error': 'Output path must end with .zip'}), 400

        files_to_compress = []

        # 1. Project data JSON
        project_json_str = json.dumps(project_data, indent=2, ensure_ascii=False)
        files_to_compress.append({
            'archiveName': f"{safe_name}.prcl",
            'content': project_json_str
        })

        # 2. Points file (.pnt)
        if points_filepath and os.path.isfile(points_filepath):
            files_to_compress.append({
                'archiveName': f"coordinates/{os.path.basename(points_filepath)}",
                'sourcePath': points_filepath
            })
        elif project_data.get('points'):
            # Export in-memory points
            lines = ['# Exported Coordinates from Parcel Tools', f'# Date: {datetime.now().isoformat()}', '']
            for pid, pt in project_data.get('points', {}).items():
                lines.append(f"{pid}, {pt.get('x', 0)}, {pt.get('y', 0)}")
            files_to_compress.append({
                'archiveName': f"coordinates/points_{safe_name}.pnt",
                'content': '\n'.join(lines)
            })

        # 3. CAD drawing (.dwg or .dxf)
        if cad_filepath and os.path.isfile(cad_filepath):
            files_to_compress.append({
                'archiveName': f"cad/{os.path.basename(cad_filepath)}",
                'sourcePath': cad_filepath
            })

        # 4. Manifest
        manifest = {
            "projectName": project_name,
            "exportedAt": datetime.now().isoformat(),
            "software": "Parcel Tools Desktop 2.0",
            "parcelsCount": len(project_data.get('savedParcels', [])),
            "pointsCount": len(project_data.get('points', {})),
            "version": APP_VERSION
        }
        files_to_compress.append({
            'archiveName': 'manifest.json',
            'content': json.dumps(manifest, indent=2)
        })

        # Execute chunked streaming compression
        with _file_io_lock:
            with zipfile.ZipFile(output_filepath, mode='w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zip_out:
                zip_out.comment = f"Parcel Tools Project Archive: {project_name}".encode('utf-8')
                for item in files_to_compress:
                    arch_name = item['archiveName']
                    if 'sourcePath' in item and os.path.isfile(item['sourcePath']):
                        zip_out.write(item['sourcePath'], arch_name)
                    elif 'content' in item:
                        zip_out.writestr(arch_name, item['content'].encode('utf-8'))

        compressed_size = os.path.getsize(output_filepath)
        elapsed_ms = int((time.time() - start_time) * 1000)

        return jsonify({
            'success': True,
            'outputPath': output_filepath,
            'fileName': os.path.basename(output_filepath),
            'filesCount': len(files_to_compress),
            'compressedSizeBytes': compressed_size,
            'durationMs': elapsed_ms,
            'manifest': manifest
        })

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': f"Project archive export failed: {str(e)}"}), 500


@app.route('/api/compress/status', methods=['GET'])
def get_compression_status():
    """
    Concurrency & compression health check endpoint.
    Reports active worker threads, CPU concurrency level, and thread pool state.
    """
    return jsonify({
        'status': 'healthy',
        'maxWorkers': MAX_CONCURRENT_WORKERS,
        'cpuCount': os.cpu_count() or 4,
        'threadsActive': threading.active_count(),
        'compressionEngine': 'zipfile_deflate_chunked'
    })





# A run starts and ends with a non-Latin character; a single space or - : . between two such characters stays inside it
_PDF_NONLATIN_SPAN = re.compile(r'[^\x00-\xff](?:[ \-:.]?[^\x00-\xff])*')
_PDF_UNICODE_FONT = {'name': None, 'checked': False}
_PDF_FONT_CANDIDATES = [
    r'C:\Windows\Fonts\tahoma.ttf', r'C:\Windows\Fonts\arial.ttf', r'C:\Windows\Fonts\segoeui.ttf',
    '/Library/Fonts/Arial Unicode.ttf', '/System/Library/Fonts/Supplemental/Arial.ttf',
    '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf', '/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf',
    '/data/data/com.termux/files/usr/share/fonts/TTF/DejaVuSans.ttf',  # the phone install
]


def _pdf_unicode_font():
    """Name of a registered TrueType font with Arabic/Unicode coverage, or None if the system has none."""
    if not _PDF_UNICODE_FONT['checked']:
        _PDF_UNICODE_FONT['checked'] = True
        try:
            from reportlab.pdfbase import pdfmetrics
            from reportlab.pdfbase.ttfonts import TTFont
            for path in _PDF_FONT_CANDIDATES:
                if os.path.exists(path):
                    try:
                        pdfmetrics.registerFont(TTFont('PT-Unicode', path))
                        _PDF_UNICODE_FONT['name'] = 'PT-Unicode'
                        break
                    except Exception as e:
                        print(f'[PDF] Could not load font {path}: {e}')
        except Exception as e:
            print(f'[PDF] Unicode font unavailable: {e}')
    return _PDF_UNICODE_FONT['name']


def _pdf_shape(text):
    """Join Arabic letters and put right-to-left text in visual order (needs arabic_reshaper + python-bidi)."""
    try:
        import arabic_reshaper
        from bidi.algorithm import get_display
        # No ligatures: many fonts lack glyphs like the Allah ligature and would draw an empty box
        reshaper = arabic_reshaper.ArabicReshaper(configuration={'support_ligatures': False})
        return get_display(reshaper.reshape(text))
    except Exception:
        return text


def _pdf_draw_line(c, x, y, text):
    """canvas.drawString that also handles non-Latin characters (e.g. Arabic names/IDs).
    Plain Latin text is drawn exactly as before."""
    text = '' if text is None else str(text)
    if all(ord(ch) <= 255 for ch in text):
        c.drawString(x, y, text)
        return
    uni = _pdf_unicode_font()
    if not uni:
        c.drawString(x, y, text)
        return
    name, size = c._fontname, c._fontsize
    pos = 0
    for m in _PDF_NONLATIN_SPAN.finditer(text):
        for run, is_uni in ((text[pos:m.start()], False), (m.group(0), True)):
            if not run:
                continue
            if is_uni:
                c.setFont(uni, size)
                original_len = len(run)
                run = _pdf_shape(run)
            else:
                c.setFont(name, size)
            c.drawString(x, y, run)
            width = c.stringWidth(run, uni if is_uni else name, size)
            if is_uni:
                # keep the monospaced table columns aligned after an Arabic ID
                width = max(width, original_len * c.stringWidth('M', name, size))
            x += width
        pos = m.end()
    tail = text[pos:]
    if tail:
        c.setFont(name, size)
        c.drawString(x, y, tail)
    c.setFont(name, size)


@app.route('/api/export-pdf', methods=['POST'])
def export_pdf():
    """
    Export parcels to PDF - PROFESSIONAL SURVEYING FORMAT
    Expected JSON: { "parcels": [...], "points": {...} }
    """
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfgen import canvas
        import io
        import base64
        
        data = request.get_json()
        parcels = data.get('parcels', [])
        points_by_id = data.get('points', {})
        file_heading = data.get('fileHeading', {})
        error_results = data.get('errorResults', None)  # Current/Unsaved calculation
        saved_error_calculations = data.get('savedErrorCalculations', []) # List of saved calculations
        is_buggy = data.get('isBuggy', False)
        
        # Create PDF in memory
        buffer = io.BytesIO()
        c = canvas.Canvas(buffer, pagesize=A4)
        width, height = A4
        
        def draw_bg_watermark(canvas_obj):
            if is_buggy:
                canvas_obj.saveState()
                canvas_obj.setFillColorRGB(0.95, 0.8, 0.8)
                canvas_obj.setFont("Helvetica-Bold", 36)
                canvas_obj.translate(width / 2, height / 2)
                canvas_obj.rotate(45)
                canvas_obj.drawCentredString(0, 0, "DEMO VERSION - UNSAVED BUILD")
                canvas_obj.restoreState()

        # Draw watermark on first page
        draw_bg_watermark(c)
        
        # Track if heading was added (only once) and page count
        heading_added = False
        page_count = 1
        
        def draw_page_number(canvas_obj, p_count):
            canvas_obj.saveState()
            canvas_obj.setFont("Courier-Bold", 10)
            page_text = f"Page {p_count}"
            canvas_obj.drawRightString(width - 40, 50, page_text)
            canvas_obj.restoreState()
        
        # Build robust normalized lookup dictionary for all points
        normalized_points = {}
        for k, v in points_by_id.items():
            if isinstance(v, dict):
                x_val = float(v.get('x', v.get('X', 0.0)))
                y_val = float(v.get('y', v.get('Y', 0.0)))
            elif isinstance(v, (list, tuple)):
                x_val = float(v[0])
                y_val = float(v[1])
            else:
                x_val = float(getattr(v, 'x', 0.0))
                y_val = float(getattr(v, 'y', 0.0))
            k_str = str(k).strip()
            normalized_points[k_str] = {'x': x_val, 'y': y_val}
            try:
                normalized_points[int(k_str)] = {'x': x_val, 'y': y_val}
            except (ValueError, TypeError):
                pass
        
        def get_point(pid):
            if pid in normalized_points:
                return normalized_points[pid]
            pid_str = str(pid).strip()
            if pid_str in normalized_points:
                return normalized_points[pid_str]
            try:
                return normalized_points.get(int(pid_str))
            except (ValueError, TypeError):
                return None

        def deg_to_dms_val(deg):
            deg = (deg + 360.0) % 360.0
            d = int(deg)
            rem_min = (deg - d) * 60.0
            m = int(rem_min)
            s = round((rem_min - m) * 60.0)
            if s >= 60:
                s -= 60
                m += 1
            if m >= 60:
                m -= 60
                d = (d + 1) % 360
            return d + (m / 100.0) + (s / 10000.0)

        for parcel_idx, parcel in enumerate(parcels):
            # Only add new page if we run out of space, not for each parcel
            if parcel_idx == 0:
                y_position = height - 40
            else:
                # Calculate if the entire parcel can fit on the current page
                temp_ids = parcel.get('ids', [])
                temp_ids_unique = temp_ids[:-1] if len(temp_ids) >= 2 and temp_ids[-1] == temp_ids[0] else temp_ids[:]
                temp_curves = parcel.get('curves', [])
                req_h = 130 + (len(temp_ids_unique) * 12) + (len(temp_curves) * 12 if temp_curves else 0)
                
                # Check if we need a new page
                if (y_position - req_h < 50) and (y_position < height - 100):
                    draw_page_number(c, page_count)
                    
                    c.showPage()
                    draw_bg_watermark(c)
                    page_count += 1
                    y_position = height - 40
                else:
                    y_position -= 30  # Space between parcels
            
            # Add file heading on first page only if it exists and has content
            if not heading_added and file_heading:
                # Check if heading has any actual content
                has_content = any([
                    file_heading.get('block'),
                    file_heading.get('quarter'),
                    file_heading.get('parcels'),
                    file_heading.get('place'),
                    file_heading.get('additionalInfo')
                ])
                
                if has_content:
                    c.setFont("Courier-Bold", 11)
                    _pdf_draw_line(c, 40, y_position, "=" * 60)
                    y_position -= 15
                    
                    if file_heading.get('block'):
                        _pdf_draw_line(c, 40, y_position, f"BLOCK: {file_heading['block']}")
                        y_position -= 12
                    if file_heading.get('quarter'):
                        _pdf_draw_line(c, 40, y_position, f"QUARTER: {file_heading['quarter']}")
                        y_position -= 12
                    if file_heading.get('parcels'):
                        _pdf_draw_line(c, 40, y_position, f"PARCELS: {file_heading['parcels']}")
                        y_position -= 12
                    if file_heading.get('place'):
                        _pdf_draw_line(c, 40, y_position, f"PLACE: {file_heading['place']}")
                        y_position -= 12
                    if file_heading.get('additionalInfo'):
                        y_position -= 5
                        c.setFont("Courier", 9)
                        _pdf_draw_line(c, 40, y_position, file_heading['additionalInfo'])
                        y_position -= 12
                    
                    c.setFont("Courier-Bold", 11)
                    _pdf_draw_line(c, 40, y_position, "=" * 60)
                    y_position -= 25
                    
                    heading_added = True
            
            parcel_num = parcel.get('number')
            parcel_num = 'N/A' if parcel_num is None else parcel_num
            ids = parcel.get('ids', [])
            area = _num(parcel.get('area', 0)) or 0.0
            curves = parcel.get('curves', [])
            
            # Get unique IDs (remove closing duplicate)
            ids_unique = ids[:-1] if len(ids) >= 2 and ids[-1] == ids[0] else ids[:]
            
            # PARCEL NUMBER
            c.setFont("Courier", 12)
            _pdf_draw_line(c, 40, y_position, f"PARCEL  NUMBER    {parcel_num}")
            y_position -= 30
            
            # ANGLES IN DEGREES
            c.setFont("Courier", 10)
            _pdf_draw_line(c, 40, y_position, "ANGLES   IN   DEGREES")
            y_position -= 15
            _pdf_draw_line(c, 40, y_position, "=" * 60)
            y_position -= 25
            
            # Table header
            c.setFont("Courier", 9)
            header = f"{'FROM':<4}  {'TO':<4}  {'DISTANCE':>8}  {'AZIMUTH':>8}    {'POINT':<5}  {'Y':>10}  {'X':>10}"
            _pdf_draw_line(c, 40, y_position, header)
            y_position -= 12
            
            sep = f"{'====':<4}  {'====':<4}  {'========':>8}  {'========':>8}    {'=====':<5}  {'==========':>10}  {'==========':>10}"
            _pdf_draw_line(c, 40, y_position, sep)
            y_position -= 12
            
            # Calculate and draw each leg
            for i in range(len(ids_unique)):
                from_id = ids_unique[i]
                to_id = ids_unique[(i + 1) % len(ids_unique)]
                
                from_pt = get_point(from_id)
                to_pt = get_point(to_id)
                
                if from_pt is not None and to_pt is not None:
                    # Calculate distance
                    dy_plot = to_pt['x'] - from_pt['x']
                    dx_plot = to_pt['y'] - from_pt['y']
                    distance = math.sqrt(dy_plot * dy_plot + dx_plot * dx_plot)
                    
                    # Calculate azimuth in DD.MMSS format (Degrees, Minutes, Seconds)
                    ang_deg = math.degrees(math.atan2(dy_plot, dx_plot))
                    azimuth = deg_to_dms_val(ang_deg)
                    
                    # Format line: FROM, TO, DISTANCE, AZIMUTH, POINT (from_id), Y (from_pt.x), X (from_pt.y)
                    line = (
                        f"{str(from_id):<4}  {str(to_id):<4}  "
                        f"{distance:>8.2f}  {azimuth:>8.4f}    "
                        f"{str(from_id):<5}  {from_pt['x']:>10.2f}  {from_pt['y']:>10.2f}"
                    )
                    _pdf_draw_line(c, 40, y_position, line)
                    y_position -= 12
                    
                    if y_position < 100:
                        draw_page_number(c, page_count)
                        
                        c.showPage()
                        draw_bg_watermark(c)
                        page_count += 1
                        y_position = height - 40
                        
                        # Redraw table header on new page
                        c.setFont("Courier", 9)
                        _pdf_draw_line(c, 40, y_position, header)
                        y_position -= 12
                        _pdf_draw_line(c, 40, y_position, sep)
                        y_position -= 12
            
            y_position -= 10
            
            # Curve calculations if any
            if curves:
                for curve in curves:
                    from_id = curve.get('from')
                    to_id = curve.get('to')
                    M = float(curve.get('M', 0) or 0)
                    sign = curve.get('sign', 1)
                    
                    from_pt = get_point(from_id)
                    to_pt = get_point(to_id)
                    
                    if from_pt is not None and to_pt is not None:
                        
                        # Calculate chord length
                        dx = to_pt['x'] - from_pt['x']
                        dy = to_pt['y'] - from_pt['y']
                        C = math.sqrt(dx * dx + dy * dy)
                        
                        # Calculate radius and segment area
                        R = (C * C) / (8.0 * M) + (M / 2.0) if M > 0 else 0
                        theta = 2.0 * math.asin(min(1.0, C / (2.0 * R))) if R > 0 else 0
                        if R > 0 and M > R:
                            theta = 2.0 * math.pi - theta  # arc longer than a half circle
                        seg_area = 0.5 * R * R * (theta - math.sin(theta)) if R > 0 else 0
                        
                        # F value (sagitta factor)
                        # F value (sagitta factor)
                        F = M
                        
                        sign_symbol = "(+)" if sign == 1 else "(-)"
                        
                        curve_line = f"FROM PARCEL  {from_id} --> {to_id} = {C:.2f}   R = {R:.2f}   F = {F:.3f}   {sign_symbol}   PARCEL AREA= {seg_area:.2f}"
                        _pdf_draw_line(c, 40, y_position, curve_line)
                        y_position -= 12
                        
                        # Check for page break inside curves loop
                        if y_position < 100:
                            draw_page_number(c, page_count)
                            
                            c.showPage()
                            draw_bg_watermark(c)
                            page_count += 1
                            y_position = height - 40
                            
                            # Redraw curves header
                            c.setFont("Courier-Bold", 10)
                            _pdf_draw_line(c, 40, y_position, "CURVES (continued):")
                            y_position -= 15
                            c.setFont("Courier", 9)
                
                y_position -= 10
            
            # Final AREA
            c.setFont("Courier", 11)
            _pdf_draw_line(c, 40, y_position, f"AREA = {area:.3f}")
            y_position -= 30
        
        
        # Combine all error calculations to print
        # Prefer saved calculations, but include current if provided and list is empty, 
        # or just append current if it's not saved?
        # Let's simple combine them.
        all_calculations = []
        if saved_error_calculations:
            all_calculations.extend(saved_error_calculations)
        
        # Check if current error_results should be added (if not already in saved by ID logic? 
        # Current result usually doesn't have ID unless saved... logic is loose)
        # For now, if we have saved calculations, we assume the user manages what they want via "Save".
        # If saved list is empty, we fall back to showing the current one (legacy behavior).
        if not all_calculations and error_results:
            all_calculations.append(error_results)
            
        # If we have any calculations to show
        if all_calculations:
            
            # Start on a new page if we are near the bottom
            if y_position < 100:
                draw_page_number(c, page_count)
                c.showPage()
                draw_bg_watermark(c)
                page_count += 1
                y_position = height - 40
            else:
                 y_position -= 20
            
            # Main Header for Error Section
            c.setFont("Courier-Bold", 14)
            _pdf_draw_line(c, 40, y_position, "ERROR CALCULATIONS REPORT")
            y_position -= 25
            
            for index, calc in enumerate(all_calculations):
                # Check for space for header
                if y_position < 150:
                    draw_page_number(c, page_count)
                    c.showPage()
                    draw_bg_watermark(c)
                    page_count += 1
                    y_position = height - 40
                
                # Calculation Header
                name = calc.get('name', f'Calculation #{index + 1}')
                timestamp = calc.get('timestamp', '')
                if timestamp:
                    try:
                        # Simple format cleanup if it's ISO
                        date_part = timestamp.split('T')[0]
                        time_part = timestamp.split('T')[1][:8]
                        timestamp = f"{date_part} {time_part}"
                    except:
                        pass
                
                c.setFont("Courier-Bold", 12)
                _pdf_draw_line(c, 40, y_position, "=" * 60)
                y_position -= 15
                _pdf_draw_line(c, 40, y_position, f"{name}  {timestamp}")
                y_position -= 15
                _pdf_draw_line(c, 40, y_position, "=" * 60)
                y_position -= 25
                
                # Overall Summary
                c.setFont("Courier-Bold", 10)
                _pdf_draw_line(c, 40, y_position, "SUMMARY:")
                y_position -= 20
                
                c.setFont("Courier", 9)
                _pdf_draw_line(c, 40, y_position, f"Total Registered Area:    {calc['totalRegisteredArea']:.4f} m²")
                y_position -= 15
                _pdf_draw_line(c, 40, y_position, f"Total Calculated Area:    {calc['totalCalculatedArea']:.4f} m²")
                y_position -= 15
                _pdf_draw_line(c, 40, y_position, f"Absolute Difference:      {calc['absoluteDifference']:.4f} m²")
                y_position -= 15
                _pdf_draw_line(c, 40, y_position, f"Permissible Error:        {calc['permissibleError']:.4f} m²")
                y_position -= 20
                
                # Formula
                c.setFont("Courier", 8)
                formula_text = f"Formula: Permissible Error = 0.8 * sqrt({calc['totalRegisteredArea']:.2f}) + 0.002 * {calc['totalRegisteredArea']:.2f}"
                _pdf_draw_line(c, 40, y_position, formula_text)
                y_position -= 20
                
                # Status
                c.setFont("Courier-Bold", 10)
                if calc['exceedsLimit']:
                    _pdf_draw_line(c, 40, y_position, "WARNING: ERROR EXCEEDS PERMISSIBLE LIMITS - Using original areas")
                else:
                    _pdf_draw_line(c, 40, y_position, "OK: WITHIN PERMISSIBLE LIMITS - Areas adjusted proportionally")
                y_position -= 30
                
                # Parcel Results Table Header
                c.setFont("Courier-Bold", 10)
                _pdf_draw_line(c, 40, y_position, "PARCEL BREAKDOWN:")
                y_position -= 20
                
                # Table header
                c.setFont("Courier", 8)
                header_line = f"{'Parcel #':<12} {'Original (m²)':>15} {'Adjusted (m²)':>15} {'Rounded (m²)':>15} {'Points':>8}"
                _pdf_draw_line(c, 40, y_position, header_line)
                y_position -= 12
                
                sep_line = f"{'-'*12:<12} {'-'*15:>15} {'-'*15:>15} {'-'*15:>15} {'-'*8:>8}"
                _pdf_draw_line(c, 40, y_position, sep_line)
                y_position -= 15
                
                # Parcel rows
                c.setFont("Courier", 8)
                for parcel_result in calc['parcelResults']:
                    if y_position < 60:
                        draw_page_number(c, page_count)
                        
                        c.showPage()
                        draw_bg_watermark(c)
                        page_count += 1
                        y_position = height - 40
                        c.setFont("Courier", 8)
                    
                    parcel_num = str(parcel_result['parcelNumber'])
                    original = parcel_result['calculatedArea']
                    adjusted = parcel_result['adjustedArea']
                    rounded = parcel_result['roundedArea']
                    points = parcel_result['pointCount']
                    
                    row_line = f"{parcel_num:<12} {original:>15.4f} {adjusted:>15.4f} {rounded:>15} {points:>8}"
                    _pdf_draw_line(c, 40, y_position, row_line)
                    y_position -= 12
                
                # Total row
                if y_position < 60:
                    draw_page_number(c, page_count)
                    
                    c.showPage()
                    draw_bg_watermark(c)
                    page_count += 1
                    y_position = height - 40
                
                y_position -= 5
                c.setFont("Courier-Bold", 8)
                total_original = sum(p['calculatedArea'] for p in calc['parcelResults'])
                total_adjusted = sum(p['adjustedArea'] for p in calc['parcelResults'])
                total_rounded = sum(p['roundedArea'] for p in calc['parcelResults'])
                total_points = sum(p['pointCount'] for p in calc['parcelResults'])
                
                total_line = f"{'TOTAL:':<12} {total_original:>15.4f} {total_adjusted:>15.4f} {total_rounded:>15} {total_points:>8}"
                _pdf_draw_line(c, 40, y_position, total_line)
                y_position -= 40 # Space between calculations
        
        # Add final page number
        draw_page_number(c, page_count)
        
        c.save()
        
        # Convert to base64 to send to frontend
        buffer.seek(0)
        pdf_data = base64.b64encode(buffer.read()).decode('utf-8')
        
        return jsonify({'pdfData': pdf_data, 'fileName': 'parcels_export.pdf'})
    
    except ImportError:
        return jsonify({'error': 'ReportLab not installed. Run: pip install reportlab'}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/ai/ask', methods=['POST'])
def ai_ask():
    """
    Assistant endpoint. If OPENAI_API_KEY is set, forwards to OpenAI.
    Otherwise, answers from local docs/FAQs with simple keyword ranking.
    Expected JSON: { "messages": [{role, content}, ...] }
    """
    try:
        data = request.get_json(silent=True)
        data = data if isinstance(data, dict) else {}
        messages = data.get('messages', [])
        messages = messages if isinstance(messages, list) else []
        user_q = ''
        for m in reversed(messages):
            if isinstance(m, dict) and m.get('role') == 'user' and isinstance(m.get('content'), str):
                user_q = m['content'].strip()
                break
        if not user_q:
            return jsonify({ 'answer': 'Please type a question about Parcel Tools.' })

        # If OpenAI key is present, try using it
        cfg = load_ai_config()
        openai_key = os.environ.get('OPENAI_API_KEY') or cfg.get('openai_api_key')
        model = cfg.get('model', 'gpt-4o-mini')
        if openai_key:
            try:
                import requests
                prompt = (
                    "You are the Parcel Tools in-app assistant. Answer briefly and concretely. "
                    "Focus on how to use features of the Electron+React app with Python backend: "
                    "points loading, area calculator with curves, project save/load, PDF export, auto-watch.\n\n"
                    f"User: {user_q}"
                )
                resp = requests.post(
                    'https://api.openai.com/v1/chat/completions',
                    headers={
                        'Authorization': f'Bearer {openai_key}',
                        'Content-Type': 'application/json'
                    },
                    json={
                        'model': model,
                        'messages': [
                            { 'role': 'system', 'content': 'You are a helpful assistant for the Parcel Tools desktop app.' },
                            { 'role': 'user', 'content': prompt }
                        ],
                        'temperature': 0.2
                    }, timeout=12
                )
                if resp.ok:
                    data = resp.json()
                    answer = data['choices'][0]['message']['content']
                    return jsonify({ 'answer': answer })
            except Exception:
                pass  # Fall back to local docs

        # Built-in help (works offline and in the installed app)
        from assistant_faq import best_answer
        entry = best_answer(user_q)
        if entry:
            return jsonify({'answer': f"{entry['title']}\n\n{entry['answer']}"})
        return jsonify({'answer': (
            "I couldn't find that in the built-in help. Try asking about: loading points, closing a parcel, curves (M value), "
            "saving parcels and projects, PDF export, CAD / hatch import, error calculations, or licenses. "
            "For free-form questions add an OpenAI key in Work Mode → Assistant."
        )})

    except Exception as e:
        print(f'[Assistant ERROR] {e}')
        return jsonify({ 'answer': 'Sorry, the assistant ran into a problem. Please try again.' })


@app.route('/api/ai/config', methods=['GET', 'POST'])
def ai_config():
    try:
        # Get user ID from query params or headers
        user_id = None  # never trust a client-supplied user id (cross-account access); local storage is used
        
        if request.method == 'GET':
            if user_id:
                # Get from Firebase
                print(f'[AI Config] Getting from Firebase for user: {user_id}')
                cfg = firebase_service.get_ai_config(user_id)
            else:
                # Fallback to local
                cfg = load_ai_config()
            
            safe_cfg = {
                'hasKey': bool(cfg.get('openai_api_key') or os.environ.get('OPENAI_API_KEY')),
                'model': cfg.get('model', 'gpt-4o-mini')
            }
            return jsonify(safe_cfg)
        else:
            data = request.get_json() or {}
            
            if user_id:
                # Get from Firebase
                cfg = firebase_service.get_ai_config(user_id)
            else:
                # Get from local
                cfg = load_ai_config()
            
            if 'openai_api_key' in data and data['openai_api_key']:
                cfg['openai_api_key'] = data['openai_api_key']
            if 'model' in data and data['model']:
                cfg['model'] = data['model']
            
            if user_id:
                # Save to Firebase
                print(f'[AI Config] Saving to Firebase for user: {user_id}')
                result = firebase_service.save_ai_config(user_id, cfg)
                ok = result.get('success', False)
            else:
                # Save to local
                ok = save_ai_config(cfg)
            
            return jsonify({ 'success': ok })
    except Exception as e:
        print(f'[AI Config ERROR] {e}')
        return jsonify({ 'success': False, 'error': str(e) }), 500


@app.route('/api/recent-files', methods=['GET'])
def get_recent_files():
    """Get recent files history - with automatic cleanup of deleted files"""
    try:
        # Get user ID from query params or headers
        user_id = None  # never trust a client-supplied user id (cross-account access); local storage is used
        
        if user_id:
            # Try Firebase first
            print(f'[Recent Files] Getting from Firebase for user: {user_id}')
            recent = firebase_service.get_recent_files(user_id)
        else:
            # Fallback to local JSON
            print('[Recent Files] No user ID, using local storage')
            recent = load_recent_files()
        
        # Clean up deleted files from recent files
        cleaned_projects = []
        cleaned_points = []
        needs_save = False
        
        # Clean projects
        for file_entry in recent.get('projects', []):
            filepath = file_entry.get('path', '')
            if filepath and os.path.exists(filepath):
                cleaned_projects.append(file_entry)
            else:
                needs_save = True  # File was deleted, need to save cleaned list
        
        # Clean points
        for file_entry in recent.get('points', []):
            filepath = file_entry.get('path', '')
            if filepath and os.path.exists(filepath):
                cleaned_points.append(file_entry)
            else:
                needs_save = True  # File was deleted, need to save cleaned list
        
        # Save cleaned list if needed
        if needs_save:
            recent['projects'] = cleaned_projects
            recent['points'] = cleaned_points
            if user_id:
                firebase_service.save_recent_files(user_id, recent)
            else:
                save_recent_files(recent)
        
        return jsonify(recent)
    except Exception as e:
        print(f'[Recent Files ERROR] {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/recent-files', methods=['POST'])
def add_recent_file():
    """Add a file to recent files history"""
    try:
        data = request.get_json() or {}
        file_type = data.get('type')  # 'projects' or 'points'
        file_path = data.get('path', '')
        file_name = data.get('name', '')
        metadata = data.get('metadata', {})
        user_id = None  # never trust a client-supplied user id
        
        if not file_type or not file_path or not file_name:
            return jsonify({'error': 'Missing required fields: type, path, name'}), 400
        
        if file_type not in ['projects', 'points']:
            return jsonify({'error': 'Type must be "projects" or "points"'}), 400
        
        if user_id:
            # Sync to Firebase
            print(f'[Recent Files] Syncing to Firebase for user: {user_id}')
            recent = firebase_service.get_recent_files(user_id)
            file_list = recent.get(file_type, [])
            
            # Remove if already exists
            file_list = [f for f in file_list if f.get('path') != file_path]
            
            # Add to beginning
            file_entry = {
                'path': file_path,
                'name': file_name,
                'lastAccessed': datetime.now().isoformat(),
                'metadata': metadata
            }
            file_list.insert(0, file_entry)
            file_list = file_list[:50]  # Keep last 50
            
            recent[file_type] = file_list
            firebase_service.save_recent_files(user_id, recent)
        else:
            # Use local storage
            add_to_recent_files(file_type, file_path, file_name, metadata)
        
        return jsonify({'success': True})
    except Exception as e:
        print(f'[Recent Files ERROR] {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/recent-files/clear', methods=['POST'])
def clear_recent_files():
    """Clear recent files history"""
    try:
        data = request.get_json() or {}
        file_type = data.get('type')  # 'projects', 'points', or None for all
        
        with _recent_files_lock:
            recent = load_recent_files()
            if file_type:
                if file_type in recent:
                    recent[file_type] = []
            else:
                recent = {'projects': [], 'points': []}
            save_recent_files(recent)
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ============================================================================
# LICENSE MANAGEMENT ENDPOINTS
# ============================================================================

@app.route('/api/license/status', methods=['GET'])
def get_license_status():
    """Get current license status"""
    try:
        # Debug logging
        license_file = license_manager.license_file
        print(f'[API] ═══ LICENSE STATUS CHECK ═══')
        print(f'[API] License file path: {license_file}')
        print(f'[API] File exists: {os.path.exists(license_file)}')
        
        # 1. First, check if user session token is passed in header
        token = request.headers.get('X-Session-Token', '')
        email_to_check = None
        user_id_to_check = None
        
        if token:
            try:
                machine_hash = license_manager.get_machine_id_hash()
                uid, _ = license_manager.verify_session_token(token, machine_hash)
                user_id_to_check = uid
                print(f'[API] Verified X-Session-Token. UID: {uid}')
            except Exception as e:
                print(f'[API] Warning: Session token verification failed: {e}')
        
        # 2. Check if local license file exists to read email
        if os.path.exists(license_file):
            print(f'[API] File size: {os.path.getsize(license_file)} bytes')
            try:
                with open(license_file, 'r', encoding='utf-8') as f:
                    license_data = json.load(f)
                    email_to_check = license_data.get('email')
                    print(f'[API] Email from license file: {email_to_check}')
            except Exception as e:
                print(f'[API] Error reading license file: {e}')
        else:
            print(f'[API] ❌ License file NOT FOUND!')
            
        # 3. Check online active status in Firestore
        is_blocked = False
        user_data = None
        if user_id_to_check:
            user_data = firebase_service.get_user(user_id_to_check)
        elif email_to_check:
            user_data = firebase_service.get_user_by_email(email_to_check)
            
        if user_data:
            if user_data.get('is_active') is False:
                is_blocked = True
                print(f'[API] 🚨 USER ACCOUNT BLOCKED: {user_data.get("email")}')
            elif user_data.get('account_type') == 'demo':
                # License was deactivated online by admin
                if os.path.exists(license_file):
                    try:
                        os.remove(license_file)
                        print(f'[API] 🗑️ Local license file removed because account_type is demo (deactivated by admin)')
                    except Exception as e:
                        print(f'[API] Could not remove local license file: {e}')
                
        if is_blocked:
            blocked_status = {
                'status': 'blocked',
                'is_valid': False,
                'message': 'Your account has been disabled. Please contact support.'
            }
            print(f'[API] Blocked status returned: {blocked_status}')
            print(f'[API] ═══════════════════════════')
            return jsonify(blocked_status)
            
        mode = request.args.get('mode', 'premium')
        if user_data and user_data.get('account_type') == 'demo':
            trial_start = user_data.get('trial_start')
            if trial_start:
                status = license_manager._compute_trial_response(
                    trial_start,
                    'Demo Trial Expired - Please Download the Full Version',
                    'Demo Trial'
                )
            else:
                status = license_manager._check_demo_trial_status()
        elif user_data and user_data.get('account_type') == 'premium':
            # Premium confirmed in Firestore — always activated regardless of local file
            email_val = user_data.get('email', email_to_check or 'premium_user@parceltools.com')
            # Re-create local license file if missing so future offline checks work
            local_status = license_manager.get_license_info()
            if not local_status.get('is_valid'):
                try:
                    # Only a verified session (not a local file's email) may restore the local license
                    if user_id_to_check:
                        license_manager.activate_from_account(email_val)
                    print(f'[API] Auto-recreated local license for premium user: {email_val}')
                except Exception as e:
                    print(f'[API] Warning: auto-create license failed: {e}')
            # Firestore is source of truth — always return activated for premium
            status = {
                'status': 'activated',
                'is_valid': True,
                'email': email_val,
                'activated_date': user_data.get('upgraded_at', user_data.get('created_at', datetime.now().isoformat())),
                'message': 'Licensed version (Premium Account)'
            }
        else:
            status = license_manager.get_license_info()
        print(f'[API] Status result (mode={mode}): {status}')
        print(f'[API] ═══════════════════════════')
        return jsonify(status)
    except Exception as e:
        print(f'[API] ERROR in get_license_status: {e}')
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e), 'is_valid': False}), 500


# Trial mode removed - customers must purchase license


@app.route('/api/license/activate', methods=['POST'])
def activate_license():
    """Activate a paid license key"""
    try:
        data = request.json
        license_key = data.get('license_key', '').strip()
        email = data.get('email', '').strip()
        
        print(f'[API] ═══ LICENSE ACTIVATION ═══')
        print(f'[API] Email: {email}')
        print(f'[API] Key: {license_key[:4]}…(hidden)')
        
        if not license_key or not email:
            return jsonify({
                'success': False,
                'error': 'License key and email are required'
            }), 400
        
        result = license_manager.activate_license(license_key, email)
        print(f'[API] Activation result: {result}')
        
        # Verify file was created
        license_file = license_manager.license_file
        if os.path.exists(license_file):
            print(f'[API] ✅ License file created: {license_file}')
            print(f'[API] File size: {os.path.getsize(license_file)} bytes')
            # Test immediate readback
            test = license_manager.get_license_info()
            print(f'[API] Immediate readback: {test}')
        else:
            print(f'[API] ❌ WARNING: File NOT created at: {license_file}')
        print(f'[API] ═══════════════════════════')
        
        if result.get('success'):
            try:
                user_record = firebase_service.get_user_by_email(email)
                if user_record and user_record.get('uid'):
                    firebase_service.save_license(user_record['uid'], {
                        'key': license_key, 'email': email,
                        'activated_date': datetime.now().isoformat(), 'type': 'paid'
                    })
                    print(f'[API] Updated user {email} account_type to premium in Firestore')
            except Exception as db_err:
                print(f'[API] Note: Could not update user in Firestore: {db_err}')
            return jsonify(result)
        else:
            return jsonify(result), 400
            
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/license/deactivate', methods=['POST'])
def deactivate_license():
    """Deactivate current license both locally, in Firestore, and on Gumroad"""
    try:
        token = request.headers.get('X-Session-Token', '')
        user_id = None
        if token:
            try:
                user_id, _ = license_manager.verify_session_token(token, license_manager.get_machine_id_hash())
            except Exception as e:
                print(f'[API] Note verifying session token for deactivation: {e}')

        # 1. If user is logged in, update Firestore so account becomes demo
        if user_id:
            try:
                firebase_service.deactivate_user_license(user_id)
                print(f'[API] Deactivated online user license in Firestore for UID: {user_id}')
            except Exception as e:
                print(f'[API] Warning updating Firestore on deactivation: {e}')

        # 2. Deactivate local license and release Gumroad activation slot
        result = license_manager.deactivate_license()
        return jsonify(result)
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


# ============================================================================
# DXF / DWG FILE IMPORT
# ============================================================================

def _convert_dwg_to_dxf(dwg_path: str) -> str:
    """
    Convert a DWG file to DXF.
    Strategy:
      1. AutoCAD Core Console (accoreconsole.exe) - Headless, completely silent background converter.
      2. ODA File Converter (free CLI tool)
      3. AutoCAD COM automation (falls back to visible/running AutoCAD instance if Core Console fails)
      4. Raise helpful RuntimeError if neither available
    Returns the absolute path to the generated DXF file.
    """
    import tempfile, shutil, subprocess, glob

    def log_debug(msg):
        print(f"[dwg-convert] {msg}")

    log_debug(f"=== Starting _convert_dwg_to_dxf ===")
    log_debug(f"Input path: {dwg_path}")

    out_dir = tempfile.mkdtemp(prefix="parcel_tools_dwg_")
    log_debug(f"Temp output directory: {out_dir}")
    
    # Create a separate temporary input directory with an ASCII path
    # and copy the input DWG to "input.dwg" to bypass Unicode file path bugs in AutoCAD COM and ODA.
    temp_in_dir = os.path.join(out_dir, "input_files")
    os.makedirs(temp_in_dir, exist_ok=True)
    temp_dwg_path = os.path.join(temp_in_dir, "input.dwg")
    
    try:
        shutil.copy2(dwg_path, temp_dwg_path)
        use_temp_paths = True
        log_debug(f"Copied DWG successfully to: {temp_dwg_path}")
    except Exception as e:
        use_temp_paths = False
        log_debug(f"Failed to copy DWG to temp paths: {e}")

    dxf_out = os.path.join(out_dir, "input.dxf" if use_temp_paths else os.path.splitext(os.path.basename(dwg_path))[0] + ".dxf")
    active_dwg_path = temp_dwg_path if use_temp_paths else dwg_path

    # ── A converter chosen by the server owner (web server: ODA File Converter on Linux) ──
    configured = os.environ.get('PARCEL_TOOLS_DWG_CONVERTER', '').strip()
    if configured:
        in_dir = temp_in_dir if use_temp_paths else os.path.dirname(dwg_path)
        fname = "input.dwg" if use_temp_paths else os.path.basename(dwg_path)
        try:
            subprocess.run(
                [configured, in_dir, out_dir, "ACAD2018", "DXF", "0", "1", fname],
                check=True, capture_output=True, timeout=120
            )
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"The DWG converter ({configured}) failed: {e.stderr.decode(errors='replace').strip()}")
        except (OSError, subprocess.TimeoutExpired) as e:
            raise RuntimeError(f"The DWG converter ({configured}) could not run: {e}")
        if not os.path.isfile(dxf_out):
            raise RuntimeError(f"The DWG converter ({configured}) produced no DXF file")
        return dxf_out

    # ── Method 1: AutoCAD Core Console (completely silent command-line converter) ──
    if sys.platform == "win32":
        try:
            accore_candidates = glob.glob(r"C:\Program Files\Autodesk\AutoCAD *\accoreconsole.exe")
            log_debug(f"AutoCAD accoreconsole candidates: {accore_candidates}")
            accore_exe = next((p for p in accore_candidates if os.path.isfile(p)), None)
            log_debug(f"Selected accore_exe: {accore_exe}")
            
            if accore_exe:
                script_path = os.path.join(out_dir, "export.scr")
                with open(script_path, "w", encoding="utf-8") as scr:
                    # _DXFOUT -> output path -> 16 (decimal accuracy) -> _QUIT -> N (do not save changes)
                    scr.write(f'_DXFOUT\n"{os.path.abspath(dxf_out)}"\n16\n_QUIT\nN\n')
                
                # Run accoreconsole silently
                log_debug(f"Running accoreconsole command: {[accore_exe, '/i', os.path.abspath(active_dwg_path), '/s', script_path]}")
                proc_res = subprocess.run(
                    [accore_exe, "/i", os.path.abspath(active_dwg_path), "/s", script_path],
                    check=True, capture_output=True, timeout=40
                )
                log_debug(f"accoreconsole stdout: {proc_res.stdout.decode(errors='replace')}")
                if os.path.isfile(dxf_out):
                    log_debug(f"Conversion successful via accoreconsole: {dxf_out}")
                    return dxf_out
                else:
                    log_debug(f"dxf_out file was not generated: {dxf_out}")
        except Exception as e:
            log_debug(f"AutoCAD Core Console conversion failed with exception: {e}")

    # ── Method 2: ODA File Converter ──────────────────────────────────────────
    oda_candidates = [
        r"C:\Program Files\ODA\ODAFileConverter\ODAFileConverter.exe",
        r"C:\Program Files (x86)\ODA\ODAFileConverter\ODAFileConverter.exe",
        shutil.which("ODAFileConverter"),
    ]
    oda_exe = next((p for p in oda_candidates if p and os.path.isfile(p)), None)

    if oda_exe:
        try:
            in_dir = temp_in_dir if use_temp_paths else os.path.dirname(dwg_path)
            fname = "input.dwg" if use_temp_paths else os.path.basename(dwg_path)
            subprocess.run(
                [oda_exe, in_dir, out_dir, "ACAD2018", "DXF", "0", "1", fname],
                check=True, capture_output=True, timeout=60
            )
            if os.path.isfile(dxf_out):
                print(f"[parse-cad] DWG→DXF via ODA: {dxf_out}")
                return dxf_out
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"ODA conversion failed: {e.stderr.decode(errors='replace')}")

    acad_error = None
    # ── Method 3: AutoCAD COM (fallback if Core Console/ODA not available) ──
    if sys.platform == "win32":
        try:
            import win32com.client
            import pythoncom
            pythoncom.CoInitialize()
            try:
                acad = win32com.client.GetActiveObject("AutoCAD.Application")
            except Exception:
                acad = win32com.client.Dispatch("AutoCAD.Application")
                acad.Visible = False

            # Open Read-Only to avoid locking issues if the user already has the file open
            doc = acad.Documents.Open(os.path.abspath(active_dwg_path), True)
            
            # Suppress all dialogs and warnings (EXPERT=5 suppresses the custom objects version conflict dialog)
            try:
                doc.SetVariable("FILEDIA", 0)
                doc.SetVariable("CMDDIA", 0)
                doc.SetVariable("EXPERT", 5)
                doc.SetVariable("PROXYGRAPHICS", 1)
                doc.SetVariable("PROXYNOTICE", 0)
            except Exception:
                pass

            # Try saving as DXF using newer to older formats
            # 65 = AC2018 DXF, 61 = AC2013 DXF, 49 = AC2010 DXF, 37 = AC2007 DXF, 13 = AC2000 DXF
            saved = False
            for fmt_code in [65, 61, 49, 37, 13]:
                try:
                    doc.SaveAs(os.path.abspath(dxf_out), fmt_code)
                    saved = True
                    break
                except Exception:
                    continue
            
            doc.Close(False)

            if saved and os.path.isfile(dxf_out):
                print(f"[parse-cad] DWG→DXF via AutoCAD COM: {dxf_out}")
                return dxf_out
            else:
                raise RuntimeError("AutoCAD rejected the save formats or the file was locked.")
        except Exception as e:
            acad_error = str(e)
            print(f"[parse-cad] AutoCAD COM unavailable: {e}")

    # ── No converter available ────────────────────────────────────────────────
    error_msg = "Could not convert DWG file. "
    if acad_error:
        error_msg += f"\nAutoCAD Error: {acad_error}"
    error_msg += "\n\nPlease either:\n• Keep AutoCAD OPEN on your computer while importing\n• OR Download the free ODA File Converter."
    
    raise RuntimeError(error_msg)



def _signed_poly_area(pts):
    """Signed shoelace area (positive = counter-clockwise) of a closed or open point list."""
    total = 0.0
    n = len(pts)
    for i in range(n):
        j = (i + 1) % n
        total += pts[i]['x'] * pts[j]['y'] - pts[j]['x'] * pts[i]['y']
    return total / 2.0


def _bulge_arc_params(px, py, nx, ny, bulge):
    """Bulge + endpoints -> arc parameters (same convention as LWPOLYLINE arcs)."""
    theta = 4.0 * math.atan(abs(bulge))
    d = math.hypot(nx - px, ny - py)
    if d < 1e-9:
        return None
    r = d / (2.0 * math.sin(theta / 2.0))
    mx_c, my_c = (px + nx) / 2.0, (py + ny) / 2.0
    dx_c, dy_c = nx - px, ny - py
    perp_len = math.hypot(-dy_c, dx_c)
    if perp_len < 1e-9:
        return None
    pdx, pdy = -dy_c / perp_len, dx_c / perp_len
    s = math.sqrt(max(0.0, r * r - (d / 2.0) ** 2))
    sign = 1 if bulge > 0 else -1
    if abs(bulge) > 1.0:
        sign = -sign  # arc longer than a half circle: centre lies on the other side of the chord
    cx_arc = mx_c + sign * s * pdx
    cy_arc = my_c + sign * s * pdy
    return {
        "cx": round(float(cx_arc), 6), "cy": round(float(cy_arc), 6), "r": round(float(r), 6),
        "startAngle": round(float(math.atan2(py - cy_arc, px - cx_arc)), 8),
        "endAngle": round(float(math.atan2(ny - cy_arc, nx - cx_arc)), 8),
        "ccw": bool(bulge > 0),
        "M": round(float(r * (1.0 - math.cos(theta / 2.0))), 6),
        "theta": round(float(theta), 8),
    }


def _outline_from_bulge_vertices(verts):
    """Closed outline given as [(x, y, bulge), ...] -> (tessellated points, segments with exact arcs),
    the same structure the backend produces for LWPOLYLINE so the frontend can use real corners + true arcs."""
    final_pts, segments = [], []
    n = len(verts)
    for idx, (px, py, bulge) in enumerate(verts):
        final_pts.append({"x": round(float(px), 4), "y": round(float(py), 4)})
        segments.append({"type": "line", "x": round(float(px), 4), "y": round(float(py), 4)})
        if abs(bulge) > 1e-9:
            nx, ny = verts[(idx + 1) % n][0], verts[(idx + 1) % n][1]
            arc = _bulge_arc_params(px, py, nx, ny, bulge)
            if arc:
                segments.append({"type": "arc", **arc})
                theta = 4.0 * math.atan(abs(bulge))
                a_start, a_end = arc["startAngle"], arc["endAngle"]
                if bulge > 0:
                    if a_end <= a_start:
                        a_end += 2 * math.pi
                else:
                    if a_end >= a_start:
                        a_end -= 2 * math.pi
                steps = max(24, int(abs(theta) / math.radians(2)))
                for si in range(1, steps):
                    a = a_start + (si / steps) * (a_end - a_start)
                    final_pts.append({"x": round(float(arc["cx"] + arc["r"] * math.cos(a)), 4),
                                      "y": round(float(arc["cy"] + arc["r"] * math.sin(a)), 4)})
    return final_pts, segments


def _ring_signed_area(verts):
    """Signed area of a ring's corner polygon (arcs ignored): positive = counter-clockwise."""
    n = len(verts)
    return sum(verts[k][0] * verts[(k + 1) % n][1] - verts[(k + 1) % n][0] * verts[k][1] for k in range(n)) / 2.0


def _point_in_polygon_pts(x, y, pts):
    inside = False
    n = len(pts)
    j = n - 1
    for k in range(n):
        xi, yi, xj, yj = pts[k]['x'], pts[k]['y'], pts[j]['x'], pts[j]['y']
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
            inside = not inside
        j = k
    return inside


def _reverse_ring(verts):
    """Same ring walked the other way (an arc's bulge changes sign when it is walked backwards)."""
    n = len(verts)
    return [(verts[n - 1 - k][0], verts[n - 1 - k][1], -verts[(n - 2 - k) % n][2]) for k in range(n)]


def _split_arc_vertex(verts, idx):
    """Split the arc that starts at verts[idx] into two equal arcs (adds a corner at its middle)."""
    n = len(verts)
    px, py, b = verts[idx]
    nx, ny = verts[(idx + 1) % n][0], verts[(idx + 1) % n][1]
    arc = _bulge_arc_params(px, py, nx, ny, b)
    if not arc:
        return False
    a0, a1 = arc["startAngle"], arc["endAngle"]
    if b > 0:
        if a1 <= a0:
            a1 += 2 * math.pi
    else:
        if a1 >= a0:
            a1 -= 2 * math.pi
    am = (a0 + a1) / 2.0
    half = math.tan(math.atan(b) / 2.0)
    verts[idx] = (px, py, half)
    verts.insert(idx + 1, (arc["cx"] + arc["r"] * math.cos(am), arc["cy"] + arc["r"] * math.sin(am), half))
    return True


def _ensure_min_corners(verts):
    """The area calculator needs at least 3 corners: a half-disc (2 corners + arc) gets its arc split."""
    guard = 0
    while len(verts) < 3 and guard < 4:
        idx = max(range(len(verts)), key=lambda k: abs(verts[k][2]))
        if abs(verts[idx][2]) < 1e-9 or not _split_arc_vertex(verts, idx):
            break
        guard += 1
    return verts


def _drop_repeated_vertices(verts, tol=1e-9):
    out = []
    for v in verts:
        if out and math.hypot(v[0] - out[-1][0], v[1] - out[-1][1]) <= tol:
            continue
        out.append(v)
    if len(out) > 1 and math.hypot(out[0][0] - out[-1][0], out[0][1] - out[-1][1]) <= tol:
        out.pop()
    return out


def _edge_path_ring(path):
    """Edge boundary made of lines and arcs -> ring [(x, y, bulge)]; None if it contains anything else
    (ellipse, spline) or the edges do not form one continuous loop."""
    tol = 1e-5
    two_pi = 2.0 * math.pi
    segs = []   # [start, end, bulge]
    edges = list(path.edges)
    for e in edges:
        name = type(e).__name__
        if name == 'LineEdge':
            segs.append([(float(e.start[0]), float(e.start[1])), (float(e.end[0]), float(e.end[1])), 0.0])
        elif name == 'ArcEdge':
            cx, cy, r = float(e.center[0]), float(e.center[1]), float(e.radius)
            if abs(float(e.end_angle) - float(e.start_angle)) >= 360.0 - 1e-6 and len(edges) == 1:
                # a complete circle in one edge: four quarter arcs
                a0 = math.radians(float(e.start_angle))
                sgn = 1.0 if e.ccw else -1.0
                q = sgn * math.tan(math.pi / 8.0)
                return [(cx + r * math.cos(a0 + sgn * k * math.pi / 2.0), cy + r * math.sin(a0 + sgn * k * math.pi / 2.0), q) for k in range(4)]
            a0, a1 = math.radians(float(e.start_angle)), math.radians(float(e.end_angle))
            sweep = (a1 - a0) % two_pi if e.ccw else -((a0 - a1) % two_pi)
            if abs(sweep) < 1e-9:
                return None
            segs.append([(cx + r * math.cos(a0), cy + r * math.sin(a0)), (cx + r * math.cos(a1), cy + r * math.sin(a1)), math.tan(sweep / 4.0)])
        else:
            return None
    if len(segs) < 2:
        return None
    chain = [segs.pop(0)]
    while segs:
        end = chain[-1][1]
        for k, (s, t, b) in enumerate(segs):
            if math.hypot(s[0] - end[0], s[1] - end[1]) < tol:
                chain.append(segs.pop(k))
                break
            if math.hypot(t[0] - end[0], t[1] - end[1]) < tol:
                segs.pop(k)
                chain.append([t, s, -b])
                break
        else:
            return None
    if math.hypot(chain[-1][1][0] - chain[0][0][0], chain[-1][1][1] - chain[0][0][1]) > tol:
        return None
    return [(s[0], s[1], b) for s, t, b in chain]


def _flattened_hatch_rings(entity, boundary):
    """Fallback for boundaries with ellipses/splines/gaps: one flattened ring per continuous piece."""
    from ezdxf import path as ezpath
    try:
        elevation = float(entity.dxf.elevation.z)
    except Exception:
        elevation = 0.0
    p = ezpath.from_hatch_boundary_path(boundary, ocs=entity.ocs(), elevation=elevation)
    rings = []
    for sub in p.sub_paths():
        pts = [(float(v.x), float(v.y), 0.0) for v in sub.flattening(0.005)]
        pts = _drop_repeated_vertices(pts)
        if len(pts) >= 3:
            rings.append(pts)
    return rings


def _hatch_rings(entity):
    """Every boundary loop of a hatch as a ring [(x, y, bulge)], keeping true arcs wherever possible."""
    try:
        ext = tuple(entity.dxf.get('extrusion', (0, 0, 1)))
    except Exception:
        ext = (0, 0, 1)
    plain = abs(ext[0]) < 1e-9 and abs(ext[1]) < 1e-9 and ext[2] > 0.999999
    rings = []
    for boundary in entity.paths:
        ring = None
        if plain:
            kind = type(boundary).__name__
            if kind == 'PolylinePath':
                ring = [(float(v[0]), float(v[1]), float(v[2]) if len(v) > 2 else 0.0) for v in boundary.vertices]
            elif kind == 'EdgePath':
                ring = _edge_path_ring(boundary)
        if ring is not None:
            ring = _ensure_min_corners(_drop_repeated_vertices(ring))
            if len(ring) >= 3:
                rings.append(ring)
        else:
            rings.extend(_flattened_hatch_rings(entity, boundary))
    return rings


def _bridge_hole_into_ring(ring, hole, outer_sign):
    """Join a hole to the outer ring with a zero-width bridge (a single ring with the hole walked the opposite
    way), so that one polygon + its true arcs describes 'outer minus hole'."""
    if _ring_signed_area(hole) * outer_sign > 0:
        hole = _reverse_ring(hole)
    best = None
    for i, o in enumerate(ring):
        for j, h in enumerate(hole):
            d = (o[0] - h[0]) ** 2 + (o[1] - h[1]) ** 2
            if best is None or d < best[0]:
                best = (d, i, j)
    _, i, j = best
    rotated = hole[j:] + hole[:j]
    o = ring[i]
    return (ring[:i] + [(o[0], o[1], 0.0)] + rotated + [(rotated[0][0], rotated[0][1], 0.0)] + [o] + ring[i + 1:])


def _hatch_to_outlines(entity):
    """Hatch -> list of closed outlines [(x, y, bulge)]: one per outer boundary, holes bridged in."""
    rings = _hatch_rings(entity)
    if not rings:
        return []
    infos = []
    for r in rings:
        pts = _outline_from_bulge_vertices(r)[0]
        infos.append({'ring': r, 'pts': pts, 'area': abs(_ring_signed_area([(q['x'], q['y'], 0) for q in pts]))})
    for i, info in enumerate(infos):
        fx, fy = info['ring'][0][0], info['ring'][0][1]
        containers = [k for k, other in enumerate(infos)
                      if k != i and other['area'] > info['area'] and _point_in_polygon_pts(fx, fy, other['pts'])]
        info['depth'] = len(containers)
        info['parent'] = min(containers, key=lambda k: infos[k]['area']) if containers else None
    outlines = []
    for i, info in enumerate(infos):
        if info['depth'] % 2 != 0:
            continue                                   # a hole: handled with its outer ring
        ring = list(info['ring'])
        outer_sign = _ring_signed_area(ring) or 1.0
        loops = [info['ring']]                      # outer boundary + holes, for drawing (no bridge line)
        for k, other in enumerate(infos):
            if other['depth'] % 2 == 1 and other['parent'] == i:
                ring = _bridge_hole_into_ring(ring, other['ring'], outer_sign)
                loops.append(other['ring'])
        outlines.append((ring, loops))
    return outlines


def _hatch_style(entity):
    """How AutoCAD draws this hatch: solid colour, gradient, or pattern lines (angle/base/offset/dashes)."""
    style = {'solid': True, 'name': '', 'lines': [], 'gradient': None}
    try:
        style['name'] = str(entity.dxf.get('pattern_name', '') or '')
        solid = bool(entity.dxf.get('solid_fill', 1))
        grad = getattr(entity, 'gradient', None)
        if grad:
            def hexcol(c):
                return '#%02x%02x%02x' % (int(c[0]), int(c[1]), int(c[2]))
            style['gradient'] = {'color1': hexcol(grad.color1), 'color2': hexcol(grad.color2),
                                 'rotation': float(grad.rotation), 'name': str(grad.name)}
        pattern = getattr(entity, 'pattern', None)
        if not solid and pattern is not None and len(pattern.lines) > 0:
            style['solid'] = False
            for pl in pattern.lines[:64]:
                style['lines'].append({
                    'angle': float(pl.angle),
                    'base': [float(pl.base_point[0]), float(pl.base_point[1])],
                    'offset': [float(pl.offset[0]), float(pl.offset[1])],
                    'dashes': [float(x) for x in pl.dash_length_items],
                })
    except Exception as ex:
        print(f"[parse-cad] hatch style unavailable: {ex}")
    return style


def _parse_dxf_file(dxf_path: str) -> dict:
    """Parse a DXF file and return entities + raw points."""
    try:
        # pyrefly: ignore [missing-import]
        import ezdxf
    except ImportError as e:
        import sys
        raise RuntimeError(f"ezdxf library not installed or import failed. sys.path: {sys.path}, Error: {str(e)}")

    try:
        doc = ezdxf.readfile(dxf_path)
    except Exception as e:
        raise RuntimeError(f"Could not read DXF file: {e}")

    entities = []
    raw_points = []
    point_counter = [1]

    def add_raw_point(x, y, z=0):
        try:
            fx = float(x)
            fy = float(y)
            if math.isnan(fx) or math.isnan(fy) or math.isinf(fx) or math.isinf(fy):
                return None
            pid = f"DXF_{point_counter[0]}"
            point_counter[0] += 1
            raw_points.append({"id": pid, "x": round(fx, 4), "y": round(fy, 4)})
            return pid
        except (ValueError, TypeError):
            return None

    def get_ent_color(entity, doc, override_layer=None):
        try:
            aci = entity.dxf.color
            # aci 256 is 'ByLayer', aci 0 is 'ByBlock'
            if aci == 256 or aci == 0:
                try:
                    layer_name = override_layer if override_layer else getattr(entity.dxf, 'layer', '0')
                    if layer_name in doc.layers:
                        aci = doc.layers.get(layer_name).color
                except:
                    pass
            
            if aci and 0 < aci < 256:
                r, g, b = ezdxf.colors.aci2rgb(aci)
                return f"#{r:02x}{g:02x}{b:02x}"
        except:
            pass
        return None

    # Determine which layer represents land parcels/boundaries.
    # In cadastral surveying (e.g., Palestine/Israel drawings), the primary parcel boundary layer is 'GIS'.
    all_doc_layers = set()
    try:
        if hasattr(doc, 'layers'):
            for l in doc.layers:
                all_doc_layers.add(str(l.dxf.name).strip().upper())
    except Exception:
        pass
    has_gis_layer = any(l == 'GIS' or 'GIS' in l for l in all_doc_layers)

    def is_parcel_boundary_layer(layer_name: str) -> bool:
        if not layer_name:
            return False
        lu = str(layer_name).strip().upper()
        if has_gis_layer:
            return (lu == 'GIS' or 'GIS' in lu)
        return any(k in lu for k in ['PARCEL', 'PLOT', 'TABU', 'QUSAI', 'QASIMA', 'BOUNDARY OF PARTITION'])

    def append_poly_or_explode(poly_type, closed, pts, segments_list, layer_name, color, filled=False, extra=None):
        if not pts or len(pts) < 2:
            return
        # If filled SOLID or if it IS on the GIS/Parcel boundary layer, keep as polyline
        if filled or is_parcel_boundary_layer(layer_name):
            ent_dict = {
                "type": poly_type,
                "closed": closed,
                "points": pts,
                "layer": layer_name,
                "color": color
            }
            if segments_list:
                ent_dict["segments"] = segments_list
            if filled:
                ent_dict["filled"] = True
            if extra:
                ent_dict.update(extra)
            entities.append(ent_dict)
        else:
            # Explode non-GIS polylines into individual unselectable line segments
            num_pts = len(pts)
            limit = num_pts if closed else num_pts - 1
            for i in range(limit):
                p1 = pts[i]
                p2 = pts[(i + 1) % num_pts]
                entities.append({
                    "type": "LINE",
                    "x1": p1["x"],
                    "y1": p1["y"],
                    "x2": p2["x"],
                    "y2": p2["y"],
                    "points": [p1, p2],
                    "layer": layer_name,
                    "color": color,
                    "closed": False
                })

    # Only read from Layouts. Block instances (INSERT) in layouts will be exploded.
    # We do NOT read doc.blocks directly because that gives unscaled/unplaced definitions at origin!
    all_entities = []
    try:
        for layout in doc.layouts:
            all_entities.extend(list(layout))
    except Exception as e:
        print(f"[parse-cad] Warning reading layouts: {e}")

    def process_entity(entity, parent_layer=None):
        try:
            etype = entity.dxftype()
        except:
            return

        try:
            ent_layer = getattr(entity.dxf, 'layer', '0')
            if parent_layer and (not ent_layer or ent_layer == '0' or ent_layer.lower() == 'defpoints'):
                entity.dxf.layer = parent_layer
        except Exception:
            pass

        if etype == "INSERT":
            try:
                ins_layer = getattr(entity.dxf, 'layer', '0')
                if parent_layer and (not ins_layer or ins_layer == '0' or ins_layer.lower() == 'defpoints'):
                    ins_layer = parent_layer
                for virt_ent in entity.virtual_entities():
                    process_entity(virt_ent, parent_layer=ins_layer)
                if hasattr(entity, 'attribs'):
                    for attrib in entity.attribs:
                        process_entity(attrib, parent_layer=ins_layer)
            except Exception:
                pass
            return

        if etype == "LWPOLYLINE":
            try:
                raw_pts = list(entity.get_points("xyb"))
                closed = bool(entity.closed)
                final_pts = []
                segments = []   # for pixel-perfect arc rendering on the canvas

                for idx, (px, py, bulge) in enumerate(raw_pts):
                    final_pts.append({"x": round(float(px), 4), "y": round(float(py), 4)})

                    if abs(bulge) > 1e-9 and (closed or idx < len(raw_pts) - 1):
                        next_idx = (idx + 1) % len(raw_pts)
                        nx, ny = raw_pts[next_idx][0], raw_pts[next_idx][1]
                        arc_params = _bulge_arc_params(px, py, nx, ny, bulge)
                        if arc_params:
                            # Add the start point as a line-to segment, then the arc
                            segments.append({"type": "line", "x": round(float(px), 4), "y": round(float(py), 4)})
                            segments.append({"type": "arc", **arc_params})
                            # Tessellate for point array (used in area calc + hit test)
                            theta = 4.0 * math.atan(abs(bulge))
                            a_start = arc_params["startAngle"]
                            a_end   = arc_params["endAngle"]
                            cx_arc  = arc_params["cx"]
                            cy_arc  = arc_params["cy"]
                            r       = arc_params["r"]
                            if bulge > 0:
                                if a_end <= a_start: a_end += 2 * math.pi
                            else:
                                if a_end >= a_start: a_end -= 2 * math.pi
                            steps = max(24, int(abs(theta) / math.radians(2)))
                            for si in range(1, steps):
                                t = si / steps
                                a = a_start + t * (a_end - a_start)
                                final_pts.append({"x": round(float(cx_arc + r * math.cos(a)), 4),
                                                  "y": round(float(cy_arc + r * math.sin(a)), 4)})
                        else:
                            segments.append({"type": "line", "x": round(float(px), 4), "y": round(float(py), 4)})
                    else:
                        segments.append({"type": "line", "x": round(float(px), 4), "y": round(float(py), 4)})

                if float(entity.dxf.get('extrusion', (0, 0, 1))[2]) < 0:
                    # drawn in a flipped coordinate system: mirror X, and use the flattened points (exact arcs would be mirrored too)
                    final_pts = [{"x": -p["x"], "y": p["y"]} for p in final_pts]
                    segments = None
                append_poly_or_explode("LWPOLYLINE", closed, final_pts, segments, entity.dxf.layer, get_ent_color(entity, doc))
            except Exception as ex:
                print(f"[parse-cad] LWPOLYLINE failed: {ex}")

        elif etype == "POLYLINE":
            try:
                final_pts = []
                segments = []
                verts = list(entity.vertices)
                closed = bool(entity.is_closed)

                for idx, v in enumerate(verts):
                    px = float(v.dxf.location.x)
                    py = float(v.dxf.location.y)
                    final_pts.append({"x": round(px, 4), "y": round(py, 4)})
                    bulge = float(v.dxf.get('bulge', 0.0))

                    if abs(bulge) > 1e-9 and (closed or idx < len(verts) - 1):
                        next_idx = (idx + 1) % len(verts)
                        nx = float(verts[next_idx].dxf.location.x)
                        ny = float(verts[next_idx].dxf.location.y)
                        arc_params = _bulge_arc_params(px, py, nx, ny, bulge)
                        if arc_params:
                            segments.append({"type": "line", "x": round(px, 4), "y": round(py, 4)})
                            segments.append({"type": "arc", **arc_params})
                            theta = 4.0 * math.atan(abs(bulge))
                            a_start = arc_params["startAngle"]
                            a_end   = arc_params["endAngle"]
                            cx2     = arc_params["cx"]
                            cy2     = arc_params["cy"]
                            r2      = arc_params["r"]
                            if bulge > 0:
                                if a_end <= a_start: a_end += 2 * math.pi
                            else:
                                if a_end >= a_start: a_end -= 2 * math.pi
                            steps2 = max(24, int(abs(theta) / math.radians(2)))
                            for si2 in range(1, steps2):
                                t2 = si2 / steps2
                                a2 = a_start + t2 * (a_end - a_start)
                                final_pts.append({"x": round(float(cx2 + r2 * math.cos(a2)), 4),
                                                  "y": round(float(cy2 + r2 * math.sin(a2)), 4)})
                        else:
                            segments.append({"type": "line", "x": round(px, 4), "y": round(py, 4)})
                    else:
                        segments.append({"type": "line", "x": round(px, 4), "y": round(py, 4)})

                append_poly_or_explode("POLYLINE", closed, final_pts, segments, entity.dxf.layer, get_ent_color(entity, doc))
            except Exception as ex:
                print(f"[parse-cad] POLYLINE failed: {ex}")

        elif etype == "LINE":
            try:
                s, e = entity.dxf.start, entity.dxf.end
                entities.append({
                    "type": "LINE",
                    "closed": False,
                    "points": [
                        {"x": round(float(s.x), 4), "y": round(float(s.y), 4)},
                        {"x": round(float(e.x), 4), "y": round(float(e.y), 4)},
                    ],
                    "layer": entity.dxf.layer,
                    "color": get_ent_color(entity, doc)
                })
            except Exception:
                pass
                
        elif etype == "ARC":
            try:
                center = entity.dxf.center
                radius = entity.dxf.radius
                start_angle = math.radians(entity.dxf.start_angle)
                end_angle = math.radians(entity.dxf.end_angle)
                
                if end_angle <= start_angle:
                    end_angle += 2 * math.pi
                    
                points = []
                steps = max(16, int((end_angle - start_angle) / math.radians(2)))
                mirrored = float(entity.dxf.get('extrusion', (0, 0, 1))[2]) < 0
                for i in range(steps + 1):
                    angle = start_angle + (end_angle - start_angle) * (i / steps)
                    px = center.x + radius * math.cos(angle)
                    py = center.y + radius * math.sin(angle)
                    if mirrored:  # arc drawn in a flipped coordinate system (extrusion 0,0,-1)
                        px = -px
                    points.append({"x": round(float(px), 4), "y": round(float(py), 4)})
                
                entities.append({
                    "type": "ARC",
                    "closed": False,
                    "points": points,
                    "layer": entity.dxf.layer,
                    "color": get_ent_color(entity, doc)
                })
            except Exception:
                pass

        elif etype == "CIRCLE":
            try:
                center = entity.dxf.center
                radius = entity.dxf.radius
                points = []
                steps = 360
                cx_w = -center.x if float(entity.dxf.get('extrusion', (0, 0, 1))[2]) < 0 else center.x
                for i in range(steps):
                    angle = 2 * math.pi * (i / steps)
                    px = cx_w + radius * math.cos(angle)
                    py = center.y + radius * math.sin(angle)
                    points.append({"x": round(float(px), 4), "y": round(float(py), 4)})
                points.append(points[0]) # Close circle
                
                entities.append({
                    "type": "CIRCLE",
                    "closed": True,
                    "points": points,
                    "layer": entity.dxf.layer,
                    "color": get_ent_color(entity, doc)
                })
            except Exception:
                pass

        elif etype == "SPLINE":
            try:
                from ezdxf import path as ezdxf_path
                sp = ezdxf_path.make_path(entity)
                pts = []
                for vertex in sp.flattening(0.1):
                    pts.append({"x": round(float(vertex.x), 4), "y": round(float(vertex.y), 4)})
                if len(pts) >= 2:
                    append_poly_or_explode("LWPOLYLINE", bool(entity.closed), pts, None, entity.dxf.layer, get_ent_color(entity, doc))
            except Exception as ex:
                print(f"[parse-cad] SPLINE failed: {ex}")

        elif etype == "POINT":
            try:
                loc = entity.dxf.location
                add_raw_point(loc.x, loc.y)
                # Also add as a small drawable circle so it's visible on canvas
                steps = 8
                radius = 0.05 # Small point indicator
                pts = []
                for i in range(steps):
                    angle = 2 * math.pi * (i / steps)
                    px = loc.x + radius * math.cos(angle)
                    py = loc.y + radius * math.sin(angle)
                    pts.append({"x": round(float(px), 4), "y": round(float(py), 4)})
                pts.append(pts[0])
                entities.append({
                    "type": "CIRCLE",
                    "closed": True,
                    "points": pts,
                    "layer": entity.dxf.layer,
                    "color": get_ent_color(entity, doc)
                })
            except Exception:
                pass

        elif etype == "DIMENSION":
            try:
                # Path 1: try ezdxf explosion — works for most DXF dimension types
                virts = list(entity.virtual_entities())
                if virts:
                    for virt in virts:
                        process_entity(virt)
                else:
                    raise ValueError("virtual_entities() returned empty — using fallback")
            except Exception:
                # Path 2: manual fallback — extract geometry directly from DXF attributes
                try:
                    txt = ""
                    try:
                        txt = entity.plain_text()
                    except Exception:
                        txt = str(entity.dxf.get('text', ''))

                    def _safe_pt(attr_name):
                        """Return (x, y) from a DXF attribute regardless of Vec3 vs tuple."""
                        v = entity.dxf.get(attr_name, None)
                        if v is None:
                            return None
                        try:
                            return (float(v.x), float(v.y))
                        except AttributeError:
                            try:
                                return (float(v[0]), float(v[1]))
                            except Exception:
                                return None

                    col = get_ent_color(entity, doc)
                    lyr = entity.dxf.layer

                    # Draw measurement line between defpoint2 and defpoint3 if available
                    p1 = _safe_pt('defpoint2') or _safe_pt('defpoint')
                    p2 = _safe_pt('defpoint3') or _safe_pt('defpoint4') or _safe_pt('defpoint2')
                    if p1 and p2 and p1 != p2:
                        entities.append({
                            "type": "LINE", "closed": False,
                            "points": [
                                {"x": round(p1[0], 4), "y": round(p1[1], 4)},
                                {"x": round(p2[0], 4), "y": round(p2[1], 4)},
                            ],
                            "layer": lyr, "color": col
                        })

                    # Draw dimension text at text_midpoint
                    if txt:
                        tp = _safe_pt('text_midpoint') or p1
                        if tp:
                            txt_h = float(entity.dxf.get('text_height', 2.5))
                            entities.append({
                                "type": "TEXT_LABEL",
                                "text": txt,
                                "x": round(tp[0], 4), "y": round(tp[1], 4),
                                "halign": "center", "valign": "middle",
                                "points": [{"x": round(tp[0], 4), "y": round(tp[1], 4)}],
                                "layer": lyr, "color": col, "height": txt_h
                            })
                except Exception as fb_err:
                    print(f"[parse-cad] DIMENSION fallback failed: {fb_err}")



        elif etype == "LEADER":
            try:
                # Leaders are lines (often pointing to text)
                pts = []
                for p in entity.vertices:
                    pts.append({"x": round(float(p.x), 4), "y": round(float(p.y), 4)})
                if len(pts) >= 2:
                    entities.append({
                        "type": "LINE",
                        "closed": False,
                        "points": pts,
                        "layer": entity.dxf.layer,
                        "color": get_ent_color(entity, doc)
                    })
            except Exception:
                pass

        elif etype == "HATCH":
            try:
                outlines = _hatch_to_outlines(entity)
                if outlines:
                    style = {"hatch": _hatch_style(entity)}
                    for outline, loops in outlines:
                        pts_x, segs_x = _outline_from_bulge_vertices(outline)
                        extra = dict(style)
                        if len(loops) > 1:          # holes: also send the separate loops so no bridge line is drawn
                            extra["rings"] = [_outline_from_bulge_vertices(r)[0] for r in loops]
                        append_poly_or_explode("POLYLINE", True, pts_x, segs_x, entity.dxf.layer,
                                               get_ent_color(entity, doc), filled=True, extra=extra)
                    return
            except Exception as e:
                print(f"[parse-cad] exact hatch outline failed, flattening instead: {e}")
            try:
                from ezdxf import path
                hatch_paths = path.from_hatch(entity)
                all_paths_points = []
                for p in hatch_paths:
                    points = []
                    for vertex in p.flattening(0.005):
                        points.append({"x": round(float(vertex.x), 4), "y": round(float(vertex.y), 4)})
                    if len(points) >= 3:
                        # Ensure closed
                        if points[0]['x'] != points[-1]['x'] or points[0]['y'] != points[-1]['y']:
                            points.append(points[0])
                        all_paths_points.append(points)
                
                if all_paths_points:
                    def calc_area(pts):
                        a = 0
                        for i in range(len(pts)-1):
                            a += pts[i]['x'] * pts[i+1]['y'] - pts[i+1]['x'] * pts[i]['y']
                        return abs(a) / 2.0

                    def point_in_polygon(x, y, poly):
                        inside = False
                        n = len(poly)
                        if n < 3: return False
                        p1x, p1y = poly[0]['x'], poly[0]['y']
                        for i in range(1, n + 1):
                            p2x, p2y = poly[i % n]['x'], poly[i % n]['y']
                            if y > min(p1y, p2y):
                                if y <= max(p1y, p2y):
                                    if x <= max(p1x, p2x):
                                        if p1y != p2y:
                                            xinters = (y - p1y) * (p2x - p1x) / (p2y - p1y) + p1x
                                        if p1x == p2x or x <= xinters:
                                            inside = not inside
                            p1x, p1y = p2x, p2y
                        return inside

                    all_paths_points.sort(key=calc_area, reverse=True)
                    outer_boundaries = []

                    for pts in all_paths_points:
                        # Check if this path is inside any known outer boundary
                        parent_idx = -1
                        for i, ob in enumerate(outer_boundaries):
                            if point_in_polygon(pts[0]['x'], pts[0]['y'], ob):
                                parent_idx = i
                                break
                                
                        if parent_idx == -1:
                            # Not inside anything, so it's a new separate outer boundary
                            outer_boundaries.append(pts)
                        else:
                            # It's a hole inside outer_boundaries[parent_idx]. A hole must wind the OPPOSITE
                            # way to its outer ring (so its area is subtracted); CAD files use either direction.
                            outer_signed = _signed_poly_area(outer_boundaries[parent_idx])
                            hole_signed = _signed_poly_area(pts)
                            hole_points = pts[::-1] if outer_signed * hole_signed > 0 else pts[:]
                            if hole_points[0]['x'] == hole_points[-1]['x'] and hole_points[0]['y'] == hole_points[-1]['y']:
                                hole_points.pop()
                                
                            outer_points = outer_boundaries[parent_idx]
                            min_dist = float('inf')
                            best_outer_i = 0
                            best_hole_i = 0
                            
                            for oi, opt in enumerate(outer_points):
                                for hi, hpt in enumerate(hole_points):
                                    dist = (opt['x'] - hpt['x'])**2 + (opt['y'] - hpt['y'])**2
                                    if dist < min_dist:
                                        min_dist = dist
                                        best_outer_i = oi
                                        best_hole_i = hi
                                        
                            hole_points = hole_points[best_hole_i:] + hole_points[:best_hole_i]
                            hole_points.append(hole_points[0])
                            
                            outer_boundaries[parent_idx] = outer_points[:best_outer_i+1] + hole_points + [outer_points[best_outer_i]] + outer_points[best_outer_i+1:]
                            
                    fallback_style = {"hatch": _hatch_style(entity)}
                    for ob in outer_boundaries:
                        if len(ob) >= 2:
                            append_poly_or_explode("POLYLINE", True, ob, None, entity.dxf.layer, get_ent_color(entity, doc), filled=True, extra=fallback_style)
            except Exception as e:
                print(f"[parse-cad] Hatch conversion failed: {e}")

        elif etype == "SOLID":
            # SOLID is a filled triangle/quadrilateral (3 or 4 vertices)
            try:
                pts = []
                for attr in ('vtx0', 'vtx1', 'vtx2', 'vtx3'):
                    try:
                        v = entity.dxf.get(attr)
                        if v is not None:
                            pts.append({"x": round(float(v.x), 4), "y": round(float(v.y), 4)})
                    except Exception:
                        pass
                if len(pts) >= 3:
                    # DXF SOLID vertex order is: vtx0, vtx1, vtx3, vtx2 (Z pattern → correct winding)
                    if len(pts) == 4:
                        pts = [pts[0], pts[1], pts[3], pts[2]]
                    append_poly_or_explode("LWPOLYLINE", True, pts, None, entity.dxf.layer, get_ent_color(entity, doc), filled=True)
            except Exception as e:
                print(f"[parse-cad] SOLID conversion failed: {e}")

        elif etype == "ELLIPSE":
            try:
                cx = float(entity.dxf.center.x)
                cy = float(entity.dxf.center.y)
                # major axis vector
                mx = float(entity.dxf.major_axis.x)
                my = float(entity.dxf.major_axis.y)
                major = math.hypot(mx, my)
                ratio = float(entity.dxf.ratio)  # minor/major
                minor = major * ratio
                rotation = math.atan2(my, mx)
                start_param = float(entity.dxf.get('start_param', 0))
                end_param = float(entity.dxf.get('end_param', math.pi * 2))
                steps = max(36, int(abs(end_param - start_param) * 18))
                pts = []
                for i in range(steps + 1):
                    t = start_param + (end_param - start_param) * i / steps
                    lx = math.cos(t) * major
                    ly = math.sin(t) * minor
                    rx = lx * math.cos(rotation) - ly * math.sin(rotation)
                    ry = lx * math.sin(rotation) + ly * math.cos(rotation)
                    pts.append({"x": round(cx + rx, 4), "y": round(cy + ry, 4)})
                closed = abs(end_param - start_param) >= math.pi * 2 - 0.01
                if len(pts) >= 2:
                    append_poly_or_explode("LWPOLYLINE", closed, pts, None, entity.dxf.layer, get_ent_color(entity, doc))
            except Exception as e:
                print(f"[parse-cad] Ellipse conversion failed: {e}")

        elif etype in ("TEXT", "MTEXT", "ATTRIB"):
            try:
                txt_content = entity.plain_text()
                # Use insert for TEXT/ATTRIB, and insert or attachment_point for MTEXT
                ins = entity.dxf.get('insert', (0,0,0))
                if etype == "ATTRIB":
                    # Attributes often use align_point if justified
                    if entity.dxf.get('halign', 0) != 0 or entity.dxf.get('valign', 0) != 0:
                        ins = entity.dxf.get('align_point', ins)
                
                halign_str = "left"
                valign_str = "alphabetic"
                if etype == "TEXT":
                    halign = entity.dxf.get('halign', 0)
                    valign = entity.dxf.get('valign', 0)
                    if halign in (1, 4): halign_str = "center"
                    elif halign == 2: halign_str = "right"
                    if valign == 2: valign_str = "middle"
                    elif valign == 3: valign_str = "top"
                    if halign != 0 or valign != 0:
                        ins = entity.dxf.get('align_point', ins)
                elif etype == "MTEXT":
                    attach = entity.dxf.get('attachment_point', 1)
                    if attach in (2, 5, 8): halign_str = "center"
                    elif attach in (3, 6, 9): halign_str = "right"
                    if attach in (1, 2, 3): valign_str = "top"
                    elif attach in (4, 5, 6): valign_str = "middle"
                pt_x = round(float(ins.x), 4)
                pt_y = round(float(ins.y), 4)
                rot = entity.dxf.get('rotation', 0.0)
                entities.append({
                    "type": "TEXT_LABEL",
                    "text": txt_content,
                    "x": pt_x,
                    "y": pt_y,
                    "halign": halign_str,
                    "valign": valign_str,
                    "rotation": round(float(rot), 2),
                    "points": [{"x": pt_x, "y": pt_y}],
                    "layer": entity.dxf.layer,
                    "color": get_ent_color(entity, doc),
                    "height": round(float(
                        # MTEXT uses char_height, TEXT/ATTRIB use height
                        entity.dxf.get('char_height', 2.0) if etype == 'MTEXT'
                        else entity.dxf.get('height', 2.0)
                    ), 4)
                })
            except Exception as e:
                print(f"[parse-cad] Text conversion failed: {e}")

    for entity in all_entities:
        process_entity(entity)

    # Extract layer information
    layers_data = []
    for layer in doc.layers:
        try:
            layers_data.append({
                "name": layer.dxf.name,
                "color": layer.color,
                "is_off": layer.is_off(),
                "is_frozen": layer.is_frozen(),
                "visible": not layer.is_off() and not layer.is_frozen()
            })
        except Exception:
            pass

    return {"entities": entities, "raw_points": raw_points, "layers": layers_data}


def _resolve_dynamic_cad_path(file_path: str) -> str:
    """Resolve file paths across different drive letters or user home directories."""
    if not file_path or os.path.isfile(file_path):
        return file_path

    user_home = os.path.expanduser('~')

    # 1. Drive letter substitution (e.g. Y:\\OneDrive\\... -> C:\\Users\\<user>\\OneDrive\\...)
    if len(file_path) > 2 and file_path[1] == ':':
        rel = file_path[2:].lstrip('\\/')
        candidate = os.path.join(user_home, rel)
        if os.path.isfile(candidate):
            return candidate
        candidate_c = os.path.join('C:\\', rel)
        if os.path.isfile(candidate_c):
            return candidate_c

    # 2. User directory substitution (e.g. C:\\Users\\OtherUser\\... -> C:\\Users\\<current_user>\\...)
    parts = os.path.normpath(file_path).split(os.sep)
    if len(parts) >= 3 and parts[0].endswith(':') and parts[1].lower() == 'users':
        rel = os.sep.join(parts[3:])
        candidate = os.path.join(user_home, rel)
        if os.path.isfile(candidate):
            return candidate

    return file_path


@app.route('/api/parse-cad', methods=['POST'])
def parse_cad():
    """
    Parse a DXF or DWG file and return drawable entities.
    Body: { "filePath": "C:\\path\\to\\file.dxf" }
    """
    try:
        data = request.get_json()
        file_path = data.get('filePath', '').strip()

        if not file_path:
            return jsonify({"error": "filePath is required"}), 400

        file_path = _resolve_dynamic_cad_path(file_path)

        if not os.path.isfile(file_path):
            return jsonify({"error": f"File not found: {file_path}"}), 404

        ext = os.path.splitext(file_path)[1].lower()

        if ext == ".dwg":
            try:
                dxf_path = _convert_dwg_to_dxf(file_path)
            except RuntimeError as e:
                import traceback
                print(f"[parse-cad ERROR] DWG conversion failed: {e}")
                traceback.print_exc()
                return jsonify({"error": str(e), "oda_required": True}), 422
        elif ext == ".dxf":
            dxf_path = file_path
        else:
            return jsonify({"error": "Only .dxf and .dwg files are supported"}), 400

        result = _parse_dxf_file(dxf_path)
        result["fileName"] = os.path.basename(file_path)
        result["fileType"] = ext.lstrip(".")

        return jsonify(result)

    except RuntimeError as e:
        import traceback
        print(f"[parse-cad ERROR] RuntimeError: {e}")
        traceback.print_exc()
        return jsonify({"error": str(e)}), 422
    except Exception as e:
        print(f"[parse-cad ERROR] {e}")
        return jsonify({"error": f"Unexpected error: {e}"}), 500


if __name__ == '__main__':
    start_background_refresh(DATA_DIR)   # keep the disposable-email list current without a new release
    print("==> Starting Parcel Tools Backend API...")
    print("==> API running on http://127.0.0.1:5000")
    print(f"==> Concurrent worker pool initialized ({MAX_CONCURRENT_WORKERS} workers)")
    print("==> Ready to accept simultaneous connections from Electron app")
    app.run(host='127.0.0.1', port=5000, debug=False, use_reloader=False, threaded=True)



