// Helpers for opening a .prcl file that was double-clicked in the file manager.

const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// The Python engine can take much longer to start than the window (first start after boot,
// antivirus scan), so ask until it answers instead of guessing a delay.
export async function waitForBackend(fetchFn, healthUrl, { timeoutMs = 90000, intervalMs = 500, sleep = pause } = {}) {
  for (let waited = 0; waited <= timeoutMs; waited += intervalMs) {
    try {
      const res = await fetchFn(healthUrl, { cache: 'no-store' });
      if (res.ok) return true;
    } catch {
      // not listening yet
    }
    await sleep(intervalMs);
  }
  return false;
}

// Opening a file replaces the project on screen: save it first, and ask if it cannot be saved.
export async function canReplaceProject({ hasUnsavedChanges, projectPath, save, confirm }) {
  if (!hasUnsavedChanges) return true;
  if (projectPath && await save()) return true;
  return confirm();
}
