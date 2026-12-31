// Imported first by main.jsx: sets up the website's stand-ins. Does nothing in the desktop app.
import { installElectronShim } from './electronShim';
import { pickFile, pickSavePath } from './filePicker';
import { downloadBlob } from './files';
import './web.css';

if (typeof __WEB__ !== 'undefined' && __WEB__) {
  installElectronShim({ pickFile, pickSavePath, downloadBlob });
  if ('serviceWorker' in navigator) navigator.serviceWorker.register('./sw.js').catch(() => {});
}
