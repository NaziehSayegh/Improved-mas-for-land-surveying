"""Web mode files: everything stays inside the owner's workspace."""
import io
import json
import os
import zipfile

import pytest

import app as app_module
import web_mode
from test_support import authed_client


@pytest.fixture
def web(monkeypatch, tmp_path):
    monkeypatch.setenv('PARCEL_TOOLS_WEB', '1')
    monkeypatch.setenv('PARCEL_TOOLS_OWNER_EMAIL', 'owner@example.com')
    monkeypatch.setenv('PARCEL_TOOLS_PUBLIC_HOST', 'localhost')
    monkeypatch.setenv('PARCEL_TOOLS_DATA', str(tmp_path / 'data'))
    ws = tmp_path / 'data' / 'Documents'
    ws.mkdir(parents=True)
    (tmp_path / 'secret.pnt').write_text('1,1,1\n')
    os.symlink(tmp_path, ws / 'way-out')
    client = authed_client(app_module)
    client.ws = str(ws)
    client.outside = str(tmp_path / 'secret.pnt')
    return client


def upload(client, name, content, folder=None):
    return client.post('/api/web/files/upload', content_type='multipart/form-data',
                       data={'file': (io.BytesIO(content.encode()), name), 'dir': folder or client.ws})


def bad_paths(client):
    return [client.outside, '../secret.pnt', os.path.join(client.ws, 'way-out', 'secret.pnt')]


PATH_REQUESTS = [
    ('/api/check-file-modified', lambda p: {'filePath': p}),
    ('/api/reload-points-file', lambda p: {'filePath': p}),
    ('/api/project/load', lambda p: {'filePath': p}),
    ('/api/project/save', lambda p: {'filePath': p, 'projectData': {}}),
    ('/api/save-points-file', lambda p: {'filePath': p, 'content': 'x'}),
    ('/api/parse-cad', lambda p: {'filePath': p}),
    ('/api/recent-files', lambda p: {'type': 'points', 'path': p, 'name': 'n'}),
    ('/api/compress-files', lambda p: {'files': [{'sourcePath': p}]}),
    ('/api/compress-files', lambda p: {'files': [{'content': 'x'}], 'outputPath': p}),
    ('/api/project/export-archive', lambda p: {'pointsFilePath': p}),
    ('/api/project/export-archive', lambda p: {'cadFilePath': p}),
    ('/api/project/export-archive', lambda p: {'outputPath': p}),
]


@pytest.mark.parametrize('route,body', PATH_REQUESTS)
def test_paths_outside_the_workspace_are_refused(web, route, body):
    for path in bad_paths(web):
        r = web.post(route, json=body(path))
        assert r.status_code == 403 and r.get_json()['code'] == 'OUTSIDE_WORKSPACE', (route, path, r.status_code)


def test_file_routes_refuse_outside_paths(web):
    for path in bad_paths(web):
        assert web.get('/api/web/files', query_string={'dir': path}).status_code == 403
        assert web.get('/api/web/files/download', query_string={'path': path}).status_code == 403
        assert web.delete('/api/web/files', query_string={'path': path}).status_code == 403
        assert web.post('/api/web/files/mkdir', json={'path': path}).status_code == 403
        assert upload(web, 'a.pnt', 'x', folder=path).status_code == 403


def test_file_routes_need_a_session(web):
    anon = app_module.app.test_client()
    assert anon.get('/api/web/files').status_code == 401
    assert anon.get('/api/web/files/backup').status_code == 401


def test_file_routes_do_not_exist_on_the_desktop():
    assert authed_client(app_module).get('/api/web/files').status_code == 404


def test_upload_list_download_delete(web):
    first = upload(web, 'site.pnt', '1,0,0\n').get_json()
    second = upload(web, 'site.pnt', '2,0,0\n').get_json()
    assert first['name'] == 'site.pnt' and second['name'] == 'site (2).pnt'
    names = [e['name'] for e in web.get('/api/web/files').get_json()['entries']]
    assert 'site.pnt' in names and 'site (2).pnt' in names and 'way-out' not in names
    assert web.get('/api/web/files/download', query_string={'path': first['path']}).data == b'1,0,0\n'
    assert web.delete('/api/web/files', query_string={'path': first['path']}).status_code == 200
    assert not os.path.exists(first['path'])


def test_upload_cannot_escape_by_name_or_plant_programs(web):
    r = upload(web, '../../evil.pnt', 'x')
    assert r.get_json()['path'] == os.path.join(os.path.realpath(web.ws), 'evil.pnt')
    assert upload(web, 'run.bat', 'x').status_code == 400


def test_arabic_file_names_are_kept(web):
    assert upload(web, 'قطعة 5.pnt', 'x').get_json()['name'] == 'قطعة 5.pnt'


def test_workspace_itself_cannot_be_deleted(web):
    assert web.delete('/api/web/files', query_string={'path': web.ws}).status_code == 403


def test_backup_holds_the_files_but_not_what_links_point_to(web):
    upload(web, 'site.pnt', '1,0,0\n')
    z = zipfile.ZipFile(io.BytesIO(web.get('/api/web/files/backup').data))
    assert z.namelist() == ['site.pnt']


def test_project_from_the_pc_finds_its_points_and_drawing(web):
    points = upload(web, 'x.pnt', '1,0,0\n2,10,0\n3,10,10\n').get_json()['path']
    drawing = upload(web, 'plan.dxf', '0\nEOF\n').get_json()['path']
    project = {'pointsFilePath': 'C:\\Users\\a\\x.pnt', 'cadFilePath': 'C:\\Users\\a\\plan.dxf', 'savedParcels': []}
    sub = os.path.join(web.ws, 'jobs')
    os.makedirs(sub)
    saved = upload(web, 'job.prcl', json.dumps(project), folder=sub).get_json()['path']
    loaded = web.post('/api/project/load', json={'filePath': saved}).get_json()
    data = loaded.get('projectData') or loaded.get('project') or loaded
    assert sorted(data['loadedPoints']) == ['1', '2', '3']
    assert data['pointsFilePath'] == points and data['cadFilePath'] == drawing


def test_pc_path_in_a_request_means_the_uploaded_file_of_that_name(web):
    saved = upload(web, 'job.prcl', json.dumps({'savedParcels': []})).get_json()['path']
    r = web.post('/api/project/load', json={'filePath': 'C:\\Jobs\\job.prcl'})
    assert r.status_code == 200 and saved in json.dumps(r.get_json()).replace('\\\\', '\\')


def test_project_file_cannot_read_outside_the_workspace(web):
    project = {'pointsFilePath': web.outside, 'savedParcels': []}
    saved = upload(web, 'job.prcl', json.dumps(project)).get_json()['path']
    r = web.post('/api/project/load', json={'filePath': saved})
    data = r.get_json()
    data = data.get('projectData') or data.get('project') or data
    assert data['loadedPoints'] == {}


def test_load_by_name_cannot_climb_out(web):
    r = web.post('/api/project/load', json={'fileName': '../../../secret.pnt'})
    assert r.status_code == 400


def test_points_saved_by_name_land_in_the_workspace(web):
    r = web.post('/api/save-points-file', json={'fileName': 'new.pnt', 'content': 'x'})
    assert r.get_json()['filePath'] == os.path.join(os.path.realpath(web.ws), 'new.pnt')


def test_archive_without_a_destination_can_be_downloaded(web):
    r = web.post('/api/project/export-archive', json={'projectName': 'p', 'projectData': {}}).get_json()
    assert web.get('/api/web/files/download', query_string={'path': r['outputPath']}).status_code == 200
