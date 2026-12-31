// The website's open and save dialog: browse the workspace, upload from the phone, download, delete.
import { listFolder, uploadFile, deleteEntry, downloadEntry, downloadBackup } from './files';
import { customConfirm } from '../utils/dialogs';

const el = (tag, props = {}, ...children) => {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
};

const button = (label, onclick, className = '') => el('button', { type: 'button', textContent: label, onclick, className: `web-btn ${className}` });

// mode: 'open' resolves to a file path, 'save' to a new path, 'manage' only to null
function openPicker({ mode, title, filters = [], defaultPath = '' }) {
  const extensions = filters.flatMap((f) => f.extensions || []).filter((e) => e !== '*').map((e) => `.${e.toLowerCase()}`);
  const wanted = (name) => mode !== 'open' || !extensions.length || extensions.some((e) => name.toLowerCase().endsWith(e));

  return new Promise((resolve) => {
    let folder = '';
    let root = '';
    const list = el('div', { className: 'web-list' });
    const where = el('div', { className: 'web-where' });
    const status = el('div', { className: 'web-status', role: 'status' });
    const nameInput = el('input', { className: 'web-name', ariaLabel: 'File name', value: defaultPath.split(/[/\\]/).pop() });
    const upload = el('input', { type: 'file', hidden: true, multiple: true });

    const done = (value) => { overlay.remove(); resolve(value); };
    const say = (error) => { status.textContent = error?.message || ''; };
    const run = (work) => async () => { try { say(); await work(); } catch (error) { say(error); } };

    const show = async (dir) => {
      const data = await listFolder(dir);
      folder = data.dir;
      root = root || data.dir;
      where.textContent = `My files${folder.slice(root.length)}`;
      list.replaceChildren();
      if (folder !== root) list.append(button('⬆ Back', run(() => show(folder.slice(0, folder.lastIndexOf('/')))), 'web-row'));
      for (const entry of data.entries.filter((e) => e.isDir || wanted(e.name))) {
        const choose = entry.isDir
          ? run(() => show(entry.path))
          : () => { if (mode === 'open') done(entry.path); else nameInput.value = entry.name; };
        const row = el('div', { className: 'web-row' }, button(`${entry.isDir ? '📁' : '📄'} ${entry.name}`, choose, 'web-pick'));
        if (!entry.isDir) row.append(button('⬇', run(() => downloadEntry(entry.path, entry.name))));
        row.append(button('🗑', run(async () => {
          if (!await customConfirm(`Delete "${entry.name}"? This cannot be undone.`)) return;
          await deleteEntry(entry.path);
          await show(folder);
        })));
        list.append(row);
      }
      if (!list.children.length) list.append(el('p', { className: 'web-empty', textContent: 'No files here yet.' }));
    };

    upload.onchange = run(async () => {
      let last;
      for (const file of upload.files) {
        status.textContent = `Uploading ${file.name}…`;
        last = await uploadFile(file, folder);
      }
      upload.value = '';
      say();
      await show(folder);
      if (mode === 'open' && last && wanted(last.name)) done(last.path);
    });

    const actions = el('div', { className: 'web-actions' },
      button('Upload from phone', () => upload.click()),
      ...(mode === 'manage' ? [button('Download everything', run(downloadBackup))] : []),
      button(mode === 'manage' ? 'Close' : 'Cancel', () => done(null)),
      ...(mode === 'save' ? [button('Save', () => {
        const name = nameInput.value.trim().replace(/[/\\]/g, '_');
        if (name) done(`${folder || root}/${name}`);
      }, 'web-primary')] : []));

    const box = el('div', { className: 'web-dialog', role: 'dialog', ariaLabel: title },
      el('h2', { textContent: title }), where, list,
      ...(mode === 'save' ? [nameInput] : []), status, actions, upload);
    const overlay = el('div', { className: 'web-overlay' }, box);
    document.body.appendChild(overlay);
    run(() => show(''))();
  });
}

export const pickFile = (options) => openPicker({ ...options, mode: 'open', title: options.title || 'Open file' });
export const pickSavePath = (options) => openPicker({ ...options, mode: 'save', title: options.title || 'Save as' });
export const manageFiles = () => openPicker({ mode: 'manage', title: 'My files' });
