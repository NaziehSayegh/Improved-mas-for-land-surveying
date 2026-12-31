// Calls to the server's workspace, and saving something onto the phone.
import { API_BASE_URL } from '../config';

const url = (path, query) => `${API_BASE_URL}/api/web/files${path}${query ? `?${new URLSearchParams(query)}` : ''}`;

async function ask(input, init) {
  const response = await fetch(input, init);
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(body.error || `Request failed (${response.status})`);
  }
  return response;
}

export const listFolder = async (dir) => (await ask(url('', dir ? { dir } : null))).json();

export const uploadFile = async (file, dir) => {
  const form = new FormData();
  form.append('file', file, file.name);
  if (dir) form.append('dir', dir);
  return (await ask(url('/upload'), { method: 'POST', body: form })).json();
};

export const deleteEntry = (path) => ask(url('', { path }), { method: 'DELETE' });

export function downloadBlob(blob, name) {
  const link = document.createElement('a');
  link.href = URL.createObjectURL(blob);
  link.download = name;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(link.href), 60000);
}

// Downloads go through fetch because a plain link cannot carry the session token
export const downloadEntry = async (path, name) => downloadBlob(await (await ask(url('/download', { path }))).blob(), name);
export const downloadBackup = async () => downloadBlob(await (await ask(url('/backup'))).blob(), 'parcel-tools-backup.zip');

// A file chosen on the phone has no path. Put a copy on the server and give it that one,
// so the screens can reopen and watch it as they do on the desktop.
export async function attachServerPath(file) {
  if (!window.electronAPI?.isWeb) return file;
  try {
    const saved = await uploadFile(file);
    Object.defineProperty(file, 'path', { value: saved.path, configurable: true });
  } catch (error) {
    console.warn('Could not keep a copy on the server; opening the file from the phone only', error);
  }
  return file;
}
