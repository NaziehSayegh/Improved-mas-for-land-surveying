// Starts the test server on a throwaway data folder and resolves when it answers.
const { spawn } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');

async function startServer(port = 5077) {
  const data = fs.mkdtempSync(path.join(os.tmpdir(), 'pt-web-'));
  const child = spawn(process.env.PYTHON || 'python3', [path.join(__dirname, 'web-e2e-server.py'), String(port)],
    { env: { ...process.env, PARCEL_TOOLS_DATA: data }, stdio: ['ignore', fs.openSync(path.join(data, 'server.log'), 'w'), fs.openSync(path.join(data, 'server.err'), 'w')] });
  const url = `http://localhost:${port}`;
  for (let i = 0; i < 100; i++) {
    await new Promise((r) => setTimeout(r, 200));
    try {
      if ((await fetch(`${url}/api/health`)).ok) return { url, data, stop: () => child.kill() };
    } catch { /* not up yet */ }
  }
  child.kill();
  throw new Error(`Test server did not start; see ${data}/server.err`);
}

module.exports = { startServer };
