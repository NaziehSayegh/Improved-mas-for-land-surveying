import test from 'node:test';
import assert from 'node:assert/strict';
import { waitForBackend, canReplaceProject } from './openProjectFile.js';
import { findProjectFile } from '../../electron/projectFile.js';

const noSleep = async () => {};

test('waits while the engine is still starting, then reports ready', async () => {
  let calls = 0;
  const fetchFn = async () => {
    calls += 1;
    if (calls < 20) throw new TypeError('Failed to fetch');
    return { ok: true };
  };
  assert.equal(await waitForBackend(fetchFn, 'http://x/api/health', { sleep: noSleep }), true);
  assert.equal(calls, 20);
});

test('gives up when the engine never answers', async () => {
  const fetchFn = async () => { throw new TypeError('Failed to fetch'); };
  const ready = await waitForBackend(fetchFn, 'u', { sleep: noSleep, timeoutMs: 2000, intervalMs: 500 });
  assert.equal(ready, false);
});

const run = async (state) => {
  const calls = [];
  const result = await canReplaceProject({
    hasUnsavedChanges: true,
    projectPath: 'C:\\a.prcl',
    save: async () => { calls.push('save'); return true; },
    confirm: async () => { calls.push('confirm'); return false; },
    ...state,
  });
  return { result, calls };
};

test('nothing unsaved: opens without saving or asking', async () => {
  assert.deepEqual(await run({ hasUnsavedChanges: false }), { result: true, calls: [] });
});

test('unsaved project with a file: saves it first', async () => {
  assert.deepEqual(await run({}), { result: true, calls: ['save'] });
});

test('unsaved project without a file: asks, and keeps it on Cancel', async () => {
  assert.deepEqual(await run({ projectPath: '' }), { result: false, calls: ['confirm'] });
});

test('save failed: asks before discarding', async () => {
  const { result } = await run({ save: async () => false });
  assert.equal(result, false);
});

test('finds the double-clicked file among the start arguments', () => {
  assert.equal(findProjectFile(['app.exe', '--flag', 'C:\\Jobs\\My Plot.PRCL'], 'C:\\x'), 'C:\\Jobs\\My Plot.PRCL');
  assert.equal(findProjectFile(['app', 'plot.prcl'], '/home/u'), '/home/u/plot.prcl');
  assert.equal(findProjectFile(['app.exe', '.'], '/home/u'), null);
});
