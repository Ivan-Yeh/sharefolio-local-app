'use strict';

const { contextBridge, ipcRenderer } = require('electron');

// Used by backend/static/js/claude.js
contextBridge.exposeInMainWorld('sharefolioClaude', {
  launch: (prompt, options) => ipcRenderer.invoke('claude:launch', prompt, options),
  isInstalled: () => ipcRenderer.invoke('claude:is-installed'),
  download: () => ipcRenderer.invoke('claude:download'),
});

// Used by backend/static/js/theme.js
contextBridge.exposeInMainWorld('sharefolioTheme', {
  set: (theme) => ipcRenderer.invoke('theme:set', theme),
});

// Used by backend/static/js/update.js
contextBridge.exposeInMainWorld('sharefolioUpdates', {
  check: (force) => ipcRenderer.invoke('updates:check', force),
});
