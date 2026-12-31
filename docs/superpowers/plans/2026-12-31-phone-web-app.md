# Parcel Tools Phone Web App Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Run all of Parcel Tools as a private, phone-friendly website while the Windows app stays as it is.

**Architecture:** The Flask backend gains a "web mode" (env-gated) that serves the built React app, admits only the owner and confines files to one workspace. The browser gets a `window.electronAPI` stand-in, so existing screens keep calling the same functions. Screens then get narrow layouts and touch gestures.

**Tech Stack:** Python 3.13, Flask, gunicorn, React 18, Vite, Tailwind, Playwright (pre-installed), Docker.

**Spec:** `docs/superpowers/specs/2026-12-31-phone-web-app-design.md`

All paths below are relative to `improved mas/parcel-tools-app/`.

## Global Constraints
- Every server behaviour change is gated on `PARCEL_TOOLS_WEB=1`; without it the desktop app behaves as today.
- Calculation code is not copied or rewritten.
- Only the account in `PARCEL_TOOLS_OWNER_EMAIL` can sign in; sign-up is off.
- No secret, key or personal email is committed.
- Env names: `PARCEL_TOOLS_WEB`, `PARCEL_TOOLS_OWNER_EMAIL`, `PARCEL_TOOLS_PUBLIC_HOST`, `PARCEL_TOOLS_DATA` (persistent disk), `PARCEL_TOOLS_DWG_CONVERTER`.
- Layout widths to pass: 320, 360, 412, 750, 900 px; rotating or resizing must not lose unsaved work.
- Baseline: 246 backend tests pass on Linux (`cd backend && python -m pytest -q --ignore=python-embed`); `npm test` for frontend units.

## Review Focus
1. A project saved on the PC (Windows paths like `C:\...\a.pnt`) is uploaded: it opens and finds its points and drawing. (Task 3)
2. A path inside a request or a project file points outside the workspace: refused. (Task 3)
3. The server restarts or is redeployed: the owner stays signed in and files remain. (Task 2)
4. The phone folds or unfolds mid-edit: points, selection and unsaved state survive. (Task 7)
5. A two-finger pinch that starts as a tap: the view zooms and no corner is added or moved. (Task 6)

---

### Task 1: DWG conversion on Linux (the riskiest part)

**Files:** Modify `backend/app.py` (`_convert_dwg_to_dxf`); Test `backend/test_web_dwg.py`

**Interfaces:** Produces: `_convert_dwg_to_dxf(dwg_path: str) -> str` uses `PARCEL_TOOLS_DWG_CONVERTER` first when set (called ODA-style: input dir, output dir, version, `DXF`, recurse `0`, audit `1`); raises `RuntimeError` naming the converter on failure.

- [ ] Write `test_converter_env_is_used` (a fake converter script writes `input.dxf`; assert the returned path exists) and `test_converter_failure_raises` (fake exits 1; `pytest.raises(RuntimeError)`). Run, expect FAIL.
- [ ] Implement; run the tests, expect PASS.
- [ ] Try the real Linux ODA File Converter (needs `xvfb`) on the owner's sample drawing and compare entity and layer counts with the desktop. Read ODA's licence terms first. If the download host is blocked, the terms forbid server use, or there is no sample yet: report it, do not mark DWG done, continue with Task 2.
- [ ] Commit.

### Task 2: Web mode, owner-only access

**Files:** Create `backend/web_mode.py`; Modify `backend/app.py` (data dir, host guard, signup/login/verify/forgot-password, static serving), `backend/license_manager.py` (`get_machine_id`); Test `backend/test_web_access.py`

**Interfaces:** Produces:
`web_mode.enabled() -> bool`; `web_mode.data_root() -> str`; `web_mode.workspace() -> str` (`<data_root>/Documents`, and `HOME=data_root` so existing home-folder searches stay inside); `web_mode.is_owner(email: str) -> bool` (case-insensitive; False if unset).

- [ ] Write tests with exact expectations: signup → 403 `WEB_SIGNUP_OFF`; login as another email → 403 `NOT_OWNER` before any Firebase call; a sixth failed login within 15 minutes → 429; `Host` equal to `PARCEL_TOOLS_PUBLIC_HOST` accepted, other → 421; `/api/debug/paths` → 404; `get_machine_id()` identical across two `LicenseManager(data_root)` instances (stored random id); `GET /` returns the built `dist/index.html`; web mode refuses to start without owner email and public host; with web mode off, the existing tests still pass.
- [ ] Run, expect FAIL. Implement. Run all backend tests, expect PASS.
- [ ] Commit.

### Task 3: Files: workspace API and path confinement

**Files:** Create `backend/web_files.py` (blueprint); Modify `backend/web_mode.py`, `backend/app.py` (load, search, archive routes); Test `backend/test_web_files.py`

**Interfaces:** Consumes Task 2. Produces:
- `web_mode.confine(path: str) -> str`: resolved path inside `workspace()`, else `PermissionError` (→ 403 `OUTSIDE_WORKSPACE`). Resolves symlinks.
- `GET /api/web/files?dir=` → `{dir, entries:[{name,path,isDir,size,modified}]}`
- `POST /api/web/files/upload` (multipart `file`, `dir`) → `{path,name}`; limit 200 MB; same name gets ` (2)`
- `GET /api/web/files/download?path=`; `POST /api/web/files/mkdir`; `DELETE /api/web/files?path=`; `GET /api/web/files/backup` (zip of the workspace)

- [ ] Write tests: every route that takes a path (`filePath`, `path`, `pointsFilePath`, `cadFilePath`, `outputPath`, `files[]`) refuses `/etc/passwd`, `../x` and a symlink leading out; anonymous requests → 401; a `.prcl` naming `C:\Users\a\x.pnt` loads the uploaded `x.pnt` (use `ntpath.basename`); a `.prcl` naming `/etc/hostname` does not read it.
- [ ] Run, expect FAIL. Implement with one `before_request` check over request paths plus `confine` on paths read from inside project files. Run all tests, expect PASS.
- [ ] Commit.

### Task 4: The app runs in a phone browser

**Files:** Create `src/web/electronShim.js`, `src/web/FilePicker.jsx`, `src/web/uploadFile.js`, `public/manifest.webmanifest`, `public/sw.js`, `scripts/web-e2e.cjs`; Modify `src/config.js`, `src/main.jsx`, `index.html`, `package.json` (`build:web`, `test:web`), the file inputs in `DataFiles.jsx` and `ParcelCalculator.jsx`; Test `src/web/electronShim.test.mjs`

**Interfaces:** Consumes Task 3 routes. Produces:
- `API_BASE_URL === ''` when `VITE_WEB=1`.
- `installElectronShim(ui)`: `showOpenDialog(opts) -> {canceled, filePaths}`, `showSaveDialog(opts) -> {canceled, filePath}`, `saveAndOpenPDF(base64, name) -> {success, filePath}` (downloads to phone), `openExternal(url)`, `getAppVersion()`, `takePendingProjectFile() -> null`. No updater methods; callers must tolerate their absence.
- `attachServerPath(file: File) -> Promise<File>`: uploads and defines `file.path`, so existing handlers work unchanged.

- [ ] Write shim unit tests (cancel returns `{canceled:true}`, PDF triggers a download with the given name, no `onUpdateAvailable`). Run `npm test`, expect FAIL.
- [ ] Implement; the manifest is `display: standalone`; the service worker caches nothing (install only).
- [ ] Write `web-e2e.cjs`: start the server in web mode with a test owner and fake sign-in, then sign in, load a points file, compute an area (assert it equals `/api/calculate-area` on the desktop mode for the same points), save, reload, export PDF. Run `npm run test:web`, expect PASS.
- [ ] Commit.

### Task 5: Narrow layouts: shell and simple screens

**Files:** Create `src/hooks/useLayout.js`; Modify `PageLayout.jsx`, `StatusBar.jsx`, `utils/dialogs.js`, `MainMenu`, `Login`, `ForgotPassword`, `License`, `DataFiles`, `WorkMode`, `Assistant`, `AdminPanel`; extend `scripts/web-e2e.cjs`

**Interfaces:** Produces: `useLayout() -> {narrow: boolean}` (`narrow` below 600 px).

- [ ] Add e2e checks per route at each constraint width: no horizontal page overflow; every visible button at least 40 px and fully on screen; dialogs fit and scroll. Run, expect FAIL.
- [ ] Implement: cards stack, tables become row cards, on-screen buttons for F1/Esc. Run, expect PASS; look at screenshots at 360 and 750.
- [ ] Commit.

### Task 6: Touch gestures on every drawing

**Files:** Create `src/utils/gestures.js`, `src/hooks/useCanvasGestures.js`; Modify the canvases in `ParcelCalculator.jsx`, `DxfImport.jsx`, `Plotting.jsx`; Test `src/utils/gestures.test.mjs`

**Interfaces:** Produces: `createGestureRecognizer({onTap(x,y), onPan(dx,dy), onPinch(scale,cx,cy), onDrag(phase,x,y)}) -> {down(e), move(e), up(e), cancel(e)}` (pointer events; `tapSlop` 8 px).

- [ ] Write tests: one-finger small movement → tap; larger → pan; second finger before release → pinch and no tap/drag; lifting one of two fingers does not tap. Run, expect FAIL.
- [ ] Implement; keep the mouse behaviour; `touch-action: none` on canvases; while dragging a corner show a magnifier offset above the finger.
- [ ] Add e2e touch checks on each canvas. Run `npm test` and `npm run test:web`, expect PASS.
- [ ] Commit.

### Task 7: Narrow layouts: calculator, CAD import, plotting

**Files:** Modify `ParcelCalculator.jsx`, `DxfImport.jsx`, `Plotting.jsx`, `ParcelLists.jsx`; extend `scripts/web-e2e.cjs`

**Interfaces:** Consumes `useLayout`, gestures.

- [ ] Add e2e: the Task 5 width checks on the three screens and their dialogs; resize 360 → 750 → 360 during an unsaved edit and assert points, selection and unsaved flag are unchanged; undo/redo buttons reachable. Run, expect FAIL.
- [ ] Implement: narrow = drawing on top with tabs for panels; wide = side by side. Panels are hidden, not unmounted, so state survives.
- [ ] Run, expect PASS; review screenshots. Commit.

### Task 8: Package, document, verify

**Files:** Create `deploy/Dockerfile`, `deploy/README.md`; Modify `backend/requirements.txt` (`gunicorn`)

- [ ] Dockerfile: build web assets, run `gunicorn -w 1 --threads 8` (one worker: in-memory state), volume at `PARCEL_TOOLS_DATA`. Build and run it; `curl` `/api/health` → 200.
- [ ] README: env variables, the admin key as a host secret (needed for the admin panel; never committed), HTTPS, daily backup, DWG converter, add to home screen. Compare current hosting prices from the providers' pages for the owner to choose.
- [ ] Walk the spec's feature checklist at 360 and 750 px and record pass/fail per item in the README.
- [ ] Run all tests and `scripts/check-package.cjs` expectations (no web-only secret in the desktop build). Commit.
