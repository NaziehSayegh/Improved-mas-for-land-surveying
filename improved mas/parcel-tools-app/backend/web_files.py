"""Web mode files. The desktop app uses Windows open and save dialogs; the website browses one
workspace folder instead, and no request may reach outside it."""
import io
import ntpath
import os
import re
import shutil
import tempfile
import zipfile

from flask import Blueprint, jsonify, request, send_file

import web_mode

MAX_UPLOAD_BYTES = 200 * 1024 * 1024
_WINDOWS_PATH = re.compile(r'^([A-Za-z]:|\\\\)')
_PATH_KEYS = ('filePath', 'path', 'pointsFilePath', 'cadFilePath', 'outputPath')
# These two look a file up by name, so a path saved on the PC can be matched to the uploaded copy
_FINDS_BY_NAME = ('/api/project/load', '/api/parse-cad')

blueprint = Blueprint('web_files', __name__, url_prefix='/api/web/files')
is_blocked_write_path = None  # set by app.py, so uploads follow the same rule as saving


def confine_request_paths():
    """Rewrite every path in the request to a real path inside the workspace, or raise PermissionError."""
    data = request.get_json(silent=True) if request.is_json else None
    if not isinstance(data, dict):
        return
    route = request.path.rstrip('/')

    def fix(holder, key):
        value = holder.get(key)
        if not value:
            return
        if not isinstance(value, str):
            raise PermissionError(value)
        if _WINDOWS_PATH.match(value) and route in _FINDS_BY_NAME:
            name = ntpath.basename(value)
            holder[key] = web_mode.find_in_workspace(name) or os.path.join(web_mode.workspace(), name)
        else:
            holder[key] = web_mode.confine(value)

    for key in _PATH_KEYS:
        fix(data, key)
    if isinstance(data.get('files'), list):
        for entry in data['files']:
            if isinstance(entry, dict):
                fix(entry, 'sourcePath')
    if isinstance(data.get('fileName'), str):
        data['fileName'] = ntpath.basename(data['fileName'])

    # Without a destination these would write somewhere the phone cannot download from
    if route == '/api/save-points-file' and not data.get('filePath'):
        data['filePath'] = web_mode.confine(data.get('fileName') or 'points.pnt')
    if route in ('/api/compress-files', '/api/project/export-archive') and not data.get('outputPath'):
        name = re.sub(r'[^\w\-. ]', '_', str(data.get('projectName') or 'archive'))
        data['outputPath'] = _free_name(os.path.join(web_mode.workspace(), 'Exports', name + '.zip'))
        os.makedirs(os.path.dirname(data['outputPath']), exist_ok=True)


def _free_name(path):
    base, ext = os.path.splitext(path)
    number = 2
    while os.path.exists(path):
        path = f'{base} ({number}){ext}'
        number += 1
    return path


@blueprint.before_request
def _web_only():
    if not web_mode.enabled():
        return jsonify({'error': 'Not found'}), 404
    return None


@blueprint.route('', methods=['GET'])
def list_folder():
    folder = web_mode.confine(request.args.get('dir') or web_mode.workspace())
    if not os.path.isdir(folder):
        return jsonify({'error': 'Folder not found'}), 404
    entries = []
    for item in os.scandir(folder):
        if item.is_symlink():
            continue
        info = item.stat()
        entries.append({'name': item.name, 'path': item.path, 'isDir': item.is_dir(),
                        'size': info.st_size, 'modified': info.st_mtime})
    entries.sort(key=lambda e: (not e['isDir'], e['name'].lower()))
    return jsonify({'dir': folder, 'entries': entries})


@blueprint.route('/upload', methods=['POST'])
def upload():
    if (request.content_length or 0) > MAX_UPLOAD_BYTES:
        return jsonify({'error': 'Files up to 200 MB can be uploaded'}), 413
    folder = web_mode.confine(request.form.get('dir') or web_mode.workspace())
    sent = request.files.get('file')
    name = ntpath.basename(sent.filename or '').strip() if sent else ''
    if name in ('', '.', '..'):
        return jsonify({'error': 'No file received'}), 400
    if is_blocked_write_path(name):
        return jsonify({'error': 'This file type cannot be saved by Parcel Tools'}), 400
    os.makedirs(folder, exist_ok=True)
    target = _free_name(os.path.join(folder, name))
    sent.save(target)
    return jsonify({'path': target, 'name': os.path.basename(target)})


@blueprint.route('/download', methods=['GET'])
def download():
    path = web_mode.confine(request.args.get('path', ''))
    if not os.path.isfile(path):
        return jsonify({'error': 'File not found'}), 404
    return send_file(path, as_attachment=True, download_name=os.path.basename(path))


@blueprint.route('/mkdir', methods=['POST'])
def make_folder():
    data = request.get_json(silent=True) or {}
    path = data.get('path')  # already confined by confine_request_paths
    if not path:
        return jsonify({'error': 'path is required'}), 400
    os.makedirs(path, exist_ok=True)
    return jsonify({'path': path})


@blueprint.route('', methods=['DELETE'])
def delete():
    path = web_mode.confine(request.args.get('path', ''))
    if path == web_mode.confine(web_mode.workspace()):
        raise PermissionError(path)
    if os.path.isdir(path):
        shutil.rmtree(path)
    elif os.path.isfile(path):
        os.remove(path)
    else:
        return jsonify({'error': 'File not found'}), 404
    return jsonify({'success': True})


@blueprint.route('/backup', methods=['GET'])
def backup():
    root = web_mode.confine(web_mode.workspace())
    spool = tempfile.SpooledTemporaryFile(max_size=32 * 1024 * 1024)
    with zipfile.ZipFile(spool, 'w', zipfile.ZIP_DEFLATED) as out:
        for folder, _, files in os.walk(root):  # does not follow links
            for name in files:
                full = os.path.join(folder, name)
                if not os.path.islink(full):
                    out.write(full, os.path.relpath(full, root))
    spool.seek(0)
    return send_file(spool, mimetype='application/zip', as_attachment=True, download_name='parcel-tools-backup.zip')
