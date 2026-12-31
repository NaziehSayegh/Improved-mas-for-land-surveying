import { test } from 'node:test';
import assert from 'node:assert/strict';
import { installElectronShim } from './electronShim.js';

const fresh = (ui = {}) => {
  globalThis.window = {};
  installElectronShim(ui);
  return globalThis.window.electronAPI;
};

test('cancelled dialogs look like the desktop ones', async () => {
  const api = fresh({ pickFile: async () => null, pickSavePath: async () => null });
  assert.deepEqual(await api.showOpenDialog({}), { canceled: true, filePaths: [] });
  assert.deepEqual(await api.showSaveDialog({}), { canceled: true, filePath: '' });
});

test('chosen paths are returned', async () => {
  const api = fresh({ pickFile: async () => '/w/a.dxf', pickSavePath: async () => '/w/b.prcl' });
  assert.deepEqual(await api.showOpenDialog({}), { canceled: false, filePaths: ['/w/a.dxf'] });
  assert.deepEqual(await api.showSaveDialog({}), { canceled: false, filePath: '/w/b.prcl' });
});

test('a PDF is downloaded to the phone under its name', async () => {
  const got = [];
  const api = fresh({ downloadBlob: (blob, name) => got.push([blob, name]) });
  const result = await api.saveAndOpenPDF(btoa('%PDF-1.4'), 'Parcel_5.pdf');
  assert.equal(result.success, true);
  assert.equal(got[0][1], 'Parcel_5.pdf');
  assert.equal(got[0][0].type, 'application/pdf');
  assert.equal(await got[0][0].text(), '%PDF-1.4');
});

test('it says it is the web and offers no desktop updater', async () => {
  const api = fresh();
  assert.equal(api.isWeb, true);
  assert.equal(api.onUpdateAvailable, undefined);
  assert.equal(await api.takePendingProjectFile(), null);
});

test('the real desktop bridge is left alone', () => {
  const real = {};
  globalThis.window = { electronAPI: real };
  installElectronShim({});
  assert.equal(globalThis.window.electronAPI, real);
});
