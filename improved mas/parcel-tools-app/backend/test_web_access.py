"""Web mode: the app served to one owner over the internet."""
import os

import pytest

import app as app_module
import web_mode
from license_manager import LicenseManager

HOST = 'parcels.example.com'
OWNER = 'owner@example.com'


@pytest.fixture
def web(monkeypatch, tmp_path):
    monkeypatch.setenv('PARCEL_TOOLS_WEB', '1')
    monkeypatch.setenv('PARCEL_TOOLS_OWNER_EMAIL', OWNER)
    monkeypatch.setenv('PARCEL_TOOLS_PUBLIC_HOST', HOST)
    monkeypatch.setenv('PARCEL_TOOLS_DATA', str(tmp_path))
    dist = tmp_path / 'dist'
    dist.mkdir()
    (dist / 'index.html').write_text('<div id="root"></div>')
    monkeypatch.setenv('PARCEL_TOOLS_DIST', str(dist))
    web_mode.reset_login_limit()
    calls = []

    def fake_sign_in(email, password):
        calls.append(email)
        raise Exception('INVALID_PASSWORD')

    monkeypatch.setattr(app_module, '_firebase_sign_in', fake_sign_in)
    client = app_module.app.test_client()
    client.environ_base['HTTP_HOST'] = HOST
    client.sign_in_calls = calls
    return client


def login(client, email=OWNER, **kw):
    return client.post('/api/auth/login', json={'email': email, 'password': 'x'}, **kw)


def test_signup_is_off(web):
    r = web.post('/api/auth/signup', json={'email': OWNER, 'password': 'secret123'})
    assert r.status_code == 403 and r.get_json()['code'] == 'WEB_SIGNUP_OFF'


def test_other_accounts_are_refused_before_firebase(web):
    r = login(web, 'stranger@example.com')
    assert r.status_code == 403 and r.get_json()['code'] == 'NOT_OWNER'
    assert web.sign_in_calls == []


def test_owner_email_is_case_insensitive(web):
    assert login(web, 'OWNER@Example.com').status_code == 401  # reached the password check


def test_sixth_failed_login_is_rate_limited(web):
    assert [login(web).status_code for _ in range(6)] == [401] * 5 + [429]
    assert len(web.sign_in_calls) == 5


def test_one_visitor_cannot_lock_out_another(web):
    for _ in range(6):
        login(web, headers={'X-Forwarded-For': '203.0.113.9'})
    assert login(web, headers={'X-Forwarded-For': '198.51.100.4'}).status_code == 401


def test_stranger_cannot_trigger_password_emails(web, monkeypatch):
    sent = []
    monkeypatch.setattr(app_module, '_firebase_rest', lambda *a: sent.append(a))
    monkeypatch.setattr(app_module, '_email_verification_enforced', lambda: True)
    r = web.post('/api/auth/forgot-password', json={'email': 'stranger@example.com'})
    assert r.status_code == 200 and sent == []


def test_hosts(web):
    assert web.get('/api/license/status').status_code == 200
    assert web.get('/api/license/status', headers={'Host': 'evil.example.net'}).status_code == 421
    # A hosting company's health check calls by an internal address
    assert web.get('/api/health', headers={'Host': '10.0.0.7:8080'}).status_code == 200


def test_debug_paths_is_gone(web):
    lm = app_module.license_manager
    token = lm.generate_session_token('u', lm.get_machine_id_hash())
    assert web.get('/api/debug/paths', headers={'X-Session-Token': token}).status_code == 404


def test_server_identity_survives_restarts(web, tmp_path):
    first = LicenseManager(str(tmp_path)).get_machine_id()
    assert LicenseManager(str(tmp_path)).get_machine_id() == first
    assert (tmp_path / 'server_id').read_text().strip() == first


def test_serves_the_built_app(web):
    assert b'id="root"' in web.get('/').data
    assert web.get('/../app.py').status_code in (400, 404)


def test_desktop_mode_does_not_serve_pages():
    assert app_module.app.test_client().get('/').status_code == 404


def test_configure_points_home_at_the_data_folder(web, tmp_path, monkeypatch):
    for name in ('HOME', 'LOCALAPPDATA', 'PORTABLE_EXECUTABLE_DIR'):
        monkeypatch.setenv(name, os.environ.get(name, ''))
    web_mode.configure()
    assert os.environ['HOME'] == str(tmp_path)
    assert web_mode.workspace() == os.path.join(str(tmp_path), 'Documents')
    assert os.path.isdir(web_mode.workspace())


@pytest.mark.parametrize('missing', ['PARCEL_TOOLS_OWNER_EMAIL', 'PARCEL_TOOLS_PUBLIC_HOST', 'PARCEL_TOOLS_DATA'])
def test_web_mode_refuses_to_start_half_configured(web, monkeypatch, missing):
    monkeypatch.delenv(missing)
    with pytest.raises(RuntimeError, match=missing):
        web_mode.configure()
