import { app, BrowserWindow, ipcMain, dialog, shell } from 'electron';
import path from 'path';
import { fileURLToPath } from 'url';
import { spawn, execFile } from 'child_process';
import http from 'http';
import fs from 'fs';
import { createRequire } from 'module';
import { findProjectFile } from './projectFile.js';

const require = createRequire(import.meta.url);
const { autoUpdater } = require('electron-updater');

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

// ----------------------------------------------------------------------------
// DEBUG LOGGING SETUP
// ----------------------------------------------------------------------------
const logPath = path.join(app.getPath('home'), 'parcel_tools_frontend_debug.log');
// Only one copy of the app may run: a second double-click hands its file to the open window.
const isFirstInstance = app.requestSingleInstanceLock();
// A second copy must not wipe the log of the one that is running.
const logStream = fs.createWriteStream(logPath, { flags: isFirstInstance ? 'w' : 'a' });

function log(msg) {
  const timestamp = new Date().toISOString();
  const formatted = `[${timestamp}] ${msg}\n`;
  try {
    logStream.write(formatted);
    console.log(msg);
  } catch (e) {
    console.error(e);
  }
}

log('========== ELECTRON MAIN STARTING ==========');
log(`Node: ${process.version}`);
log(`Electron: ${process.versions.electron}`);
log(`App Path: ${app.getAppPath()}`);
log(`Is Packaged: ${app.isPackaged}`);

// Always run in premium mode
const APP_MODE = 'premium';
log(`[Main] APP_MODE: ${APP_MODE}`);

let mainWindow;
let pythonProcess;


function getBackendRoot() {
  if (app.isPackaged) {
    // backend files are unpacked to app.asar.unpacked/backend
    return path.join(process.resourcesPath, 'app.asar.unpacked', 'backend');
  }
  return path.join(__dirname, '../backend');
}

function getPythonExecutionConfig() {
  const backendRoot = getBackendRoot();
  const embeddedPath = path.join(backendRoot, 'python-embed', 'python.exe');

  if (fs.existsSync(embeddedPath)) {
    const pythonHome = path.dirname(embeddedPath);
    const sitePackages = path.join(pythonHome, 'Lib', 'site-packages');
    console.log('[Backend] Using embedded Python runtime:', embeddedPath);

    return {
      command: embeddedPath,
      env: {
        ...process.env,
        PYTHONHOME: pythonHome,
        PYTHONPATH: `${sitePackages}`,
        PYTHONUNBUFFERED: '1'
      }
    };
  }

  const fallback = process.platform === 'win32' ? 'python' : 'python3';
  console.log('[Backend] Embedded Python not found. Falling back to system interpreter:', fallback);
  return {
    command: fallback,
    env: { ...process.env, PYTHONUNBUFFERED: '1' }
  };
}

// Start Python backend
function startPythonBackend() {
  const backendRoot = getBackendRoot();
  const pythonScript = path.join(backendRoot, 'app.py');
  const { command, env } = getPythonExecutionConfig();

  // Tell the backend which version of the app it belongs to (used for the minimum-version / forced-update check)
  env.PARCEL_TOOLS_VERSION = app.getVersion();

  // Set environment variable to tell backend it's running in packaged mode
  if (app.isPackaged) {
    env.PORTABLE_EXECUTABLE_DIR = '1';
  }

  pythonProcess = spawn(command, [pythonScript], {
    cwd: backendRoot,
    env,
    windowsHide: true
  });

  log(`[Backend] Spawned python process with PID: ${pythonProcess.pid}`);

  pythonProcess.stdout.on('data', (data) => {
    const msg = `[Python] ${data}`.trim();
    log(msg);
  });

  pythonProcess.stderr.on('data', (data) => {
    const msg = `[Python Error] ${data}`.trim();
    console.error(msg);
    log(msg);
  });

  pythonProcess.on('error', (error) => {
    log(`[Backend] Failed to start Python process: ${error.message}`);
    console.error('[Backend] Failed to start Python process:', error);
    dialog.showErrorBox(
      'Parcel Tools Backend Error',
      'Could not start the built-in Parcel Tools engine.\n\n' +
      'Please make sure Windows Defender or antivirus is not blocking the app and try again.'
    );
  });

  pythonProcess.on('exit', (code, signal) => {
    log(`[Backend] Python process exited (code: ${code}, signal: ${signal})`);
    console.warn(`[Backend] Python process exited (code: ${code}, signal: ${signal})`);
  });
}

// Forcefully kill Python backend and all child processes synchronously
function killPythonBackendSync() {
  if (pythonProcess) {
    log('[Backend] Forcefully killing Python backend process tree...');
    try {
      if (process.platform === 'win32') {
        require('child_process').execSync(`taskkill /F /PID ${pythonProcess.pid} /T`, { stdio: 'ignore' });
      } else {
        pythonProcess.kill('SIGKILL');
      }
    } catch (err) {
      // Process may already be terminated
    }
    pythonProcess = null;
  }
}

async function checkLicenseStatus(retries = 5, delay = 2000) {
  return new Promise((resolve) => {
    let attempts = 0;

    const tryCheck = () => {
      attempts++;
      console.log(`[License] Checking license status (attempt ${attempts}/${retries})...`);

      try {
        const url = `http://127.0.0.1:5000/api/license/status?mode=${APP_MODE}`;
        const request = http.get(url, (res) => {
          let data = '';
          res.on('data', (chunk) => { data += chunk; });
          res.on('end', () => {
            try {
              const licenseInfo = JSON.parse(data);
              console.log('[License] Status received:', licenseInfo);
              resolve(licenseInfo);
            } catch (err) {
              console.error('[License] Failed to parse response:', err);
              // Backend not ready, retry
              if (attempts < retries) {
                console.log(`[License] Retrying in ${delay / 1000}s...`);
                setTimeout(tryCheck, delay);
              } else {
                console.log('[License] Max retries reached, assuming valid');
                resolve({ is_valid: true, status: 'backend_timeout' });
              }
            }
          });
        });

        request.on('error', (err) => {
          console.error('[License] Connection error:', err.message);
          // Backend not ready, retry
          if (attempts < retries) {
            console.log(`[License] Retrying in ${delay / 1000}s...`);
            setTimeout(tryCheck, delay);
          } else {
            console.log('[License] Max retries reached, assuming valid');
            resolve({ is_valid: true, status: 'backend_unreachable' });
          }
        });

        request.setTimeout(3000, () => {
          console.error('[License] Request timeout');
          request.destroy();
          // Timeout, retry
          if (attempts < retries) {
            console.log(`[License] Retrying in ${delay / 1000}s...`);
            setTimeout(tryCheck, delay);
          } else {
            console.log('[License] Max retries reached, assuming valid');
            resolve({ is_valid: true, status: 'timeout' });
          }
        });
      } catch (err) {
        console.error('[License] Unexpected error:', err);
        // Unexpected error, retry
        if (attempts < retries) {
          console.log(`[License] Retrying in ${delay / 1000}s...`);
          setTimeout(tryCheck, delay);
        } else {
          console.log('[License] Max retries reached, assuming valid');
          resolve({ is_valid: true, status: 'error' });
        }
      }
    };

    // Start first attempt after a delay
    setTimeout(tryCheck, delay);
  });
}

function createWindow() {
  // Resolve preload script path - use absolute path for reliability
  // Use .cjs extension to explicitly use CommonJS (package.json has "type": "module")
  const preloadPath = path.resolve(__dirname, 'preload.cjs');
  console.log('[Main] Preload script path:', preloadPath);
  console.log('[Main] __dirname:', __dirname);

  // Verify preload file exists
  if (fs.existsSync(preloadPath)) {
    console.log('[Main] ✅ Preload script file exists');
    const stats = fs.statSync(preloadPath);
    console.log('[Main] Preload file size:', stats.size, 'bytes');
  } else {
    console.error('[Main] ❌ Preload script file NOT FOUND at:', preloadPath);
    console.error('[Main] Current __dirname:', __dirname);
    console.error('[Main] Files in electron directory:', fs.readdirSync(__dirname).join(', '));
  }

  mainWindow = new BrowserWindow({
    width: 1400,
    height: 900,
    minWidth: 1000,
    minHeight: 700,
    backgroundColor: '#0d1117',
    show: false, // Don't show until ready
    title: 'Parcel Tools - by Nazieh Sayegh',
    webPreferences: {
      nodeIntegration: false,
      contextIsolation: true,
      preload: preloadPath,
      // Keep web security ON everywhere; the backend's CORS allows the app's own origins.
      webSecurity: true,
      allowRunningInsecureContent: false,
      sandbox: false
    },
    frame: false,
    titleBarStyle: 'hidden',
    titleBarOverlay: {
      color: '#0d1117',
      symbolColor: '#8b949e',
      height: 32
    },
    autoHideMenuBar: true,
    icon: path.join(__dirname, '../build/app-icon.png')
  });

  // The window must never navigate away from the app or spawn new windows.
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (isSafeExternalUrl(url)) shell.openExternal(url);
    return { action: 'deny' };
  });
  mainWindow.webContents.on('will-navigate', (event, url) => {
    const current = mainWindow.webContents.getURL();
    const stripHash = (u) => u.split('#')[0];
    if (stripHash(url) !== stripHash(current)) {
      event.preventDefault();
      if (isSafeExternalUrl(url)) shell.openExternal(url);
    }
  });

  // Debug: Check if preload loaded
  mainWindow.webContents.on('did-finish-load', () => {
    mainWindow.webContents.executeJavaScript(`
      console.log('[Renderer] Page loaded - checking electronAPI...');
      console.log('[Renderer] window.electronAPI exists:', typeof window !== 'undefined' && !!window.electronAPI);
      console.log('[Renderer] window.electronAPI type:', typeof window.electronAPI);
      if (window.electronAPI) {
        console.log('[Renderer] window.electronAPI.showSaveDialog type:', typeof window.electronAPI.showSaveDialog);
      }
    `).catch(console.error);
  });

  // Show window when ready to prevent blank screen
  mainWindow.once('ready-to-show', async () => {
    mainWindow.show();
    mainWindow.focus();

    // Check license status (with retries to wait for backend)
    // In demo mode the React app handles the trial/expired UI — skip the native dialog.
    checkLicenseStatus(5, 2000).then(async (licenseInfo) => {
      console.log('[License] Final status:', licenseInfo);

      // Proceed to check license status

      // Only show dialog if we're SURE there's no license (not on timeout/error)
      if (licenseInfo && !licenseInfo.is_valid && licenseInfo.status === 'no_license') {
        console.log('[License] No valid license found, showing activation dialog');
        const options = {
          type: 'info',
          title: 'Parcel Tools License',
          message: 'License Required',
          detail: 'Parcel Tools requires a valid license to use.\n\nClick "Buy License" to purchase for $59.99\n\nAlready have a license? Click "Activate" to enter your key.',
          buttons: ['Buy License ($59.99)', 'Activate License', 'Later'],
          defaultId: 0
        };

        const response = await dialog.showMessageBox(mainWindow, options);

        if (response.response === 0 || response.response === 1) {
          // User wants to buy or activate - navigate to license page
          mainWindow.webContents.executeJavaScript(`
            if (window.location.hash !== '#/license') {
              window.location.hash = '#/license';
            }
          `).catch(err => console.error('Failed to navigate to license page:', err));
        }
      } else if (licenseInfo && licenseInfo.is_valid) {
        console.log('[License] ✅ Valid license found!');
      } else {
        console.log('[License] Could not verify license (backend issue), allowing access');
      }
    });
  });

  // Load app
  if (!app.isPackaged) {
    // Development mode - try multiple ports
    const loadDevServer = () => {
      mainWindow.loadURL('http://localhost:5173').then(() => {
        console.log('✓ Successfully loaded from port 5173');
        mainWindow.show();
        // mainWindow.webContents.openDevTools();
      }).catch(err => {
        console.error('Failed to load dev server, retrying in 1s...', err);
        setTimeout(loadDevServer, 1000);
      });
    };
    loadDevServer();
  } else {
    // Production mode
    // Use app.getAppPath() which works correctly with both ASAR and unpacked apps
    const appPath = app.getAppPath();
    const indexPath = path.join(appPath, 'dist', 'index.html');

    console.log('[Production] App path:', appPath);
    console.log('[Production] Loading from:', indexPath);
    console.log('[Production] __dirname:', __dirname);
    console.log('[Production] process.resourcesPath:', process.resourcesPath);

    mainWindow.loadFile(indexPath)
      .then(() => {
        console.log('[Production] Successfully loaded app');
      })
      .catch(err => {
        console.error('[Production] Error loading file:', err);
        console.error('[Production] Attempted path:', indexPath);

        // Try alternative path
        const altPath = path.join(__dirname, '..', 'dist', 'index.html');
        console.log('[Production] Trying alternative path:', altPath);

        mainWindow.loadFile(altPath).catch(err2 => {
          console.error('[Production] Alternative path also failed:', err2);

          mainWindow.show();
          const html = `
            <html>
              <body style="background: #0d1117; color: white; padding: 40px; font-family: monospace;">
                <h1>⚠️ Error loading application</h1>
                <p>Could not load the application interface.</p>
                <p style="margin-top: 20px; font-size: 12px; color: #888;">
                  Tried paths:<br/>
                  1. ${indexPath}<br/>
                  2. ${altPath}<br/>
                  <br/>
                  App path: ${appPath}<br/>
                  __dirname: ${__dirname}<br/>
                </p>
                <p style="margin-top: 20px;">Please reinstall the application.</p>
              </body>
            </html>
          `;
          mainWindow.loadURL('data:text/html;charset=utf-8,' + encodeURIComponent(html));
        });
      });
  }

  mainWindow.on('closed', () => {
    mainWindow = null;
  });
}

// The double-clicked file waits here until the window asks for it (engine started, user logged in).
let fileToOpen = null;

function queueProjectFile(filePath) {
  if (!filePath) return;
  fileToOpen = filePath;
  log(`[Main] Project file to open: ${filePath}`);
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send('load-project-file');
  }
}

ipcMain.handle('take-pending-project-file', () => {
  const filePath = fileToOpen;
  fileToOpen = null;
  return filePath;
});

// Windows / Linux: the file is a command-line argument, of this copy or of a second one
queueProjectFile(findProjectFile(process.argv, process.cwd()));

app.on('second-instance', (event, argv, workingDirectory) => {
  if (mainWindow && !mainWindow.isDestroyed()) {
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.show();
    mainWindow.focus();
  }
  queueProjectFile(findProjectFile(argv, workingDirectory));
});

// macOS
app.on('open-file', (event, filePath) => {
  event.preventDefault();
  if (filePath.toLowerCase().endsWith('.prcl')) queueProjectFile(filePath);
});

// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
// AUTO-UPDATE CONFIGURATION
// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

if (app.isPackaged) {
  // Configure auto-updater (only in production)
  autoUpdater.logger = console;
  autoUpdater.autoDownload = false; // Don't auto-download, ask user via rich UI first
  autoUpdater.autoInstallOnAppQuit = true;

  // Auto-updater event handlers - forward cleanly to Renderer UI
  autoUpdater.on('checking-for-update', () => {
    console.log('[Auto-Update] Checking for updates...');
  });

  autoUpdater.on('update-available', (info) => {
    console.log('[Auto-Update] Update available:', info.version);
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send('update-available', {
        version: info.version,
        currentVersion: app.getVersion(),
        releaseNotes: info.releaseNotes || null,
        releaseDate: info.releaseDate || null
      });
    }
  });

  autoUpdater.on('update-not-available', () => {
    console.log('[Auto-Update] No updates available');
  });

  autoUpdater.on('download-progress', (progressObj) => {
    const percent = Math.round(progressObj.percent);
    console.log(`[Auto-Update] Download progress: ${percent}%`);
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.setProgressBar(progressObj.percent / 100);
      mainWindow.webContents.send('update-progress', {
        percent,
        bytesPerSecond: progressObj.bytesPerSecond,
        transferred: progressObj.transferred,
        total: progressObj.total
      });
    }
  });

  autoUpdater.on('update-downloaded', (info) => {
    console.log('[Auto-Update] Update downloaded successfully');
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.setProgressBar(-1);
      mainWindow.webContents.send('update-downloaded', {
        version: info?.version || 'Latest'
      });
    }
  });

  autoUpdater.on('error', (err) => {
    console.error('[Auto-Update] Error:', err.message);
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send('update-error', err.message);
    }
  });
}

// IPC Handlers for rich in-app update management
ipcMain.handle('start-download-update', async () => {
  try {
    console.log('[Auto-Update] Starting download...');
    return await autoUpdater.downloadUpdate();
  } catch (err) {
    console.error('[Auto-Update] Download error:', err);
    throw err;
  }
});

ipcMain.handle('quit-and-install-update', async () => {
  try {
    console.log('[Auto-Update] Preparing to quit and install update...');
    killPythonBackendSync();
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.destroy();
    }
    setTimeout(() => {
      autoUpdater.quitAndInstall(false, true);
    }, 600);
    return true;
  } catch (err) {
    console.error('[Auto-Update] Install error:', err);
    throw err;
  }
});

ipcMain.handle('check-for-updates', async () => {
  try {
    if (app.isPackaged) {
      return await autoUpdater.checkForUpdates();
    }
    return null;
  } catch (err) {
    console.error('[Auto-Update] Check error:', err);
    throw err;
  }
});

// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

app.whenReady().then(() => {
  if (!isFirstInstance) {
    app.quit();
    return;
  }

  // Set file associations for .prcl files
  if (process.platform === 'win32') {
    app.setAsDefaultProtocolClient('prcl');
  }

  startPythonBackend();
  createWindow();

  // Check for updates (only in production, after 5 seconds)
  if (app.isPackaged) {
    setTimeout(() => {
      console.log('[Auto-Update] Checking for updates...');
      autoUpdater.checkForUpdates().catch(err => {
        console.log('[Auto-Update] Check skipped:', err.message);
      });
    }, 5000);
  }

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) {
      createWindow();
    }
  });
});

app.on('before-quit', () => {
  killPythonBackendSync();
});

app.on('will-quit', () => {
  killPythonBackendSync();
});

app.on('window-all-closed', () => {
  killPythonBackendSync();
  if (process.platform !== 'darwin') {
    app.quit();
  }
});

app.on('quit', () => {
  killPythonBackendSync();
});

// IPC handlers
ipcMain.handle('get-app-version', () => {
  return app.getVersion();
});

// Save file dialog
ipcMain.handle('show-save-dialog', async (event, options) => {
  console.log('[Main] show-save-dialog called with options:', options);

  // Use the window that sent the message if mainWindow is not available
  const windowToUse = BrowserWindow.fromWebContents(event.sender) || mainWindow;

  if (!windowToUse) {
    console.error('[Main] No window available for dialog');
    return { canceled: true, error: 'No window available' };
  }

  try {
    const dialogOptions = {
      title: options.title || 'Save As',
      defaultPath: options.defaultPath || 'MyProject.prcl',
      filters: options.filters || [
        { name: 'Project Files', extensions: ['prcl'] },
        { name: 'All Files', extensions: ['*'] }
      ],
      properties: ['createDirectory', 'showOverwriteConfirmation']
    };

    console.log('[Main] Showing save dialog with options:', dialogOptions);

    const result = await dialog.showSaveDialog(windowToUse, dialogOptions);

    console.log('[Main] Dialog result:', result);

    if (result.canceled) {
      return { canceled: true };
    }

    if (result.filePath) {
      return {
        canceled: false,
        filePath: result.filePath
      };
    }

    return { canceled: true, error: 'No file path returned' };
  } catch (error) {
    console.error('[Main] Dialog error:', error);
    return { canceled: true, error: error.message };
  }
});

// Open file dialog
ipcMain.handle('show-open-dialog', async (event, options) => {
  console.log('[Main] show-open-dialog called with options:', options);

  const windowToUse = BrowserWindow.fromWebContents(event.sender) || mainWindow;

  if (!windowToUse) {
    console.error('[Main] No window available for dialog');
    return { canceled: true, error: 'No window available' };
  }

  try {
    const dialogOptions = {
      title: options.title || 'Open File',
      filters: options.filters || [
        { name: 'Project Files', extensions: ['prcl'] },
        { name: 'All Files', extensions: ['*'] }
      ],
      properties: options.properties || ['openFile']
    };

    console.log('[Main] Showing open dialog with options:', dialogOptions);

    const result = await dialog.showOpenDialog(windowToUse, dialogOptions);

    console.log('[Main] Open dialog result:', result);

    if (result.canceled) {
      return { canceled: true };
    }

    if (result.filePaths && result.filePaths.length > 0) {
      return {
        canceled: false,
        filePaths: result.filePaths,
        filePath: result.filePaths[0]
      };
    }

    return { canceled: true, error: 'No file selected' };
  } catch (error) {
    console.error('[Main] Open dialog error:', error);
    return { canceled: true, error: error.message };
  }
});

// Open external URL
// Only plain web links and mail links may leave the app. Anything else (file:, smb:, custom
// protocol handlers, ...) could launch programs, so it is refused.
function isSafeExternalUrl(url) {
  try {
    const u = new URL(String(url));
    return u.protocol === 'https:' || u.protocol === 'mailto:';
  } catch {
    return false;
  }
}

ipcMain.handle('open-external', async (event, url) => {
  if (!isSafeExternalUrl(url)) {
    log(`[Main] Blocked open-external for disallowed URL: ${String(url).slice(0, 200)}`);
    return false;
  }
  await shell.openExternal(String(url));
  return true;
});

// Save PDF and open it
ipcMain.handle('save-and-open-pdf', async (event, pdfData, fileName) => {
  try {
    console.log('[Main] save-and-open-pdf called, fileName:', fileName);

    if (!pdfData) {
      console.error('[Main] No PDF data provided');
      return { success: false, error: 'No PDF data provided' };
    }

    const windowToUse = BrowserWindow.fromWebContents(event.sender) || mainWindow;

    if (!windowToUse) {
      console.error('[Main] No window available');
      return { success: false, error: 'No window available' };
    }

    // Show save dialog for PDF
    const dialogOptions = {
      title: 'Save PDF As',
      defaultPath: fileName || 'parcels_export.pdf',
      filters: [
        { name: 'PDF Files', extensions: ['pdf'] },
        { name: 'All Files', extensions: ['*'] }
      ],
      properties: ['createDirectory', 'showOverwriteConfirmation']
    };

    console.log('[Main] Showing save dialog...');
    const result = await dialog.showSaveDialog(windowToUse, dialogOptions);

    if (result.canceled) {
      console.log('[Main] User canceled save dialog');
      return { success: false, canceled: true };
    }

    if (!result.filePath) {
      console.error('[Main] No file path selected');
      return { success: false, error: 'No file path selected' };
    }

    // Ensure file path has .pdf extension
    let filePath = result.filePath;
    if (!filePath.toLowerCase().endsWith('.pdf')) {
      filePath += '.pdf';
    }

    console.log('[Main] Saving PDF to:', filePath);

    // Convert base64 to buffer and write file
    const pdfBuffer = Buffer.from(pdfData, 'base64');
    fs.writeFileSync(filePath, pdfBuffer);

    console.log('[Main] PDF saved successfully, file size:', pdfBuffer.length, 'bytes');

    // Verify file exists before opening
    if (!fs.existsSync(filePath)) {
      console.error('[Main] File was not created:', filePath);
      return { success: false, error: 'File was not created' };
    }

    console.log('[Main] Opening PDF with shell.openPath...');

    // Open the PDF file
    // shell.openPath returns a promise that resolves with an error string if it fails
    const openError = await shell.openPath(filePath);

    if (openError) {
      console.error('[Main] shell.openPath returned error:', openError);
      // Try alternative method on Windows
      if (process.platform === 'win32') {
        try {
          console.log('[Main] Trying Windows exec method...');

          // Fall back to Explorer, passing the path as an argument (never through a shell string)
          execFile('explorer.exe', [filePath], (error) => {
            if (error && error.code !== 1) {
              console.error('[Main] Error opening PDF with explorer:', error);
            }
          });

          // Give it a moment to execute
          await new Promise(resolve => setTimeout(resolve, 500));
          console.log('[Main] PDF should be opening with exec method');
        } catch (execError) {
          console.error('[Main] Error with exec:', execError);
          return { success: false, error: `Failed to open PDF: ${openError}` };
        }
      } else {
        return { success: false, error: `Failed to open PDF: ${openError}` };
      }
    } else {
      console.log('[Main] PDF opened successfully with shell.openPath');
    }

    return { success: true, filePath: filePath };
  } catch (error) {
    console.error('[Main] Error saving/opening PDF:', error);
    console.error('[Main] Error stack:', error.stack);
    return { success: false, error: error.message || 'Unknown error' };
  }
});


