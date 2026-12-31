// On the website there is no Electron. This gives the screens the same window.electronAPI they
// already use, backed by the server's workspace and the phone's own downloads.
export function installElectronShim(ui) {
  if (window.electronAPI) return;
  window.electronAPI = {
    isWeb: true,
    async showOpenDialog(options = {}) {
      const path = await ui.pickFile(options);
      return { canceled: !path, filePaths: path ? [path] : [] };
    },
    async showSaveDialog(options = {}) {
      const path = await ui.pickSavePath(options);
      return { canceled: !path, filePath: path || '' };
    },
    async saveAndOpenPDF(base64, fileName) {
      const bytes = Uint8Array.from(atob(base64), (c) => c.charCodeAt(0));
      ui.downloadBlob(new Blob([bytes], { type: 'application/pdf' }), fileName);
      return { success: true, filePath: fileName };
    },
    async openExternal(url) {
      window.open(url, '_blank', 'noopener');
      return { success: true };
    },
    async getAppVersion() {
      return typeof __APP_VERSION__ === 'string' ? __APP_VERSION__ : '';
    },
    async takePendingProjectFile() {
      return null;
    },
    onLoadProjectFile() {},
    removeLoadProjectFileListener() {},
  };
}
