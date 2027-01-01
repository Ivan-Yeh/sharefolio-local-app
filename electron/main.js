'use strict';

const { app, BrowserWindow, Menu, dialog, ipcMain, nativeTheme, net, session, shell } = require('electron');
const { spawn } = require('node:child_process');
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const readline = require('node:readline');
const createClaude = require('./claude');
const createUpdates = require('./updates');

const BACKEND_START_TIMEOUT_MS = 120_000; // first launch can be slow while the OS scans the binaries
const TOKEN = crypto.randomBytes(32).toString('hex');

// Electron's default profile folder would be the same "Sharefolio" folder that
// holds the user's database. Keep browser files out of it.
app.setPath('userData', path.join(app.getPath('appData'), 'sharefolio-electron'));

let backend = null;
let backendUrl = null;
let mainWindow = null;
let quitting = false;

// ── Python backend ──────────────────────────────────────────────────────────

function backendCommand() {
  const isWindows = process.platform === 'win32';
  if (app.isPackaged) {
    const exe = isWindows ? 'sharefolio-backend.exe' : 'sharefolio-backend';
    return [path.join(process.resourcesPath, 'backend', exe), []];
  }
  const root = path.join(__dirname, '..');
  const python = isWindows
    ? path.join(root, '.venv', 'Scripts', 'python.exe')
    : path.join(root, '.venv', 'bin', 'python');
  if (!fs.existsSync(python)) {
    throw new Error('Python environment not found. Run "npm run setup" first.');
  }
  return [python, [path.join(root, 'backend', 'server.py')]];
}

const claude = createClaude({ app, shell }, () => {
  const [command, args] = backendCommand();
  return [command, [...args, '--mcp']];
});
const updates = createUpdates({ app, net });

/** Start the backend and resolve with its URL once it reports its port. */
function startBackend() {
  return new Promise((resolve, reject) => {
    const [command, args] = backendCommand();
    backend = spawn(command, args, {
      env: { ...process.env, SHAREFOLIO_TOKEN: TOKEN, PYTHONUTF8: '1', PYTHONUNBUFFERED: '1' },
      stdio: ['ignore', 'pipe', 'pipe'],
      windowsHide: true,
    });

    let recentErrors = '';
    const timer = setTimeout(
      () => reject(new Error('The backend took too long to start.')),
      BACKEND_START_TIMEOUT_MS,
    );

    readline.createInterface({ input: backend.stdout }).on('line', (line) => {
      const match = /^SHAREFOLIO_PORT=(\d+)$/.exec(line.trim());
      if (match) {
        clearTimeout(timer);
        resolve(`http://127.0.0.1:${match[1]}`);
      }
    });
    backend.stderr.on('data', (chunk) => {
      process.stderr.write(chunk);
      recentErrors = (recentErrors + chunk).slice(-2000);
    });
    backend.on('error', (error) => {
      clearTimeout(timer);
      reject(error);
    });
    backend.on('exit', (code) => {
      clearTimeout(timer);
      const error = new Error(`The backend stopped (code ${code}).\n\n${recentErrors}`);
      if (backendUrl) fail(error);
      else reject(error);
    });
  });
}

function fail(error) {
  if (quitting) return;
  quitting = true;
  dialog.showErrorBox('Sharefolio could not run', error.message);
  app.quit();
}

// ── Window ──────────────────────────────────────────────────────────────────

const isInternal = (url) => URL.canParse(url) && new URL(url).origin === backendUrl;

function openExternal(url) {
  if (/^https?:\/\//i.test(url)) shell.openExternal(url);
}

/** Title bar, start screen and window background. The pages get their theme from the backend. */
function setTheme(theme) {
  nativeTheme.themeSource = theme === 'dark' ? 'dark' : 'light';
  mainWindow?.setBackgroundColor(backgroundColor());
}

const backgroundColor = () => (nativeTheme.themeSource === 'dark' ? '#12181e' : '#f4f8fd');

/** The theme the user chose, needed before the backend runs. */
function savedTheme() {
  const folder = process.env.SHAREFOLIO_DATA_DIR || path.join(app.getPath('appData'), 'Sharefolio');
  try {
    return JSON.parse(fs.readFileSync(path.join(folder, 'config.json'), 'utf8')).theme;
  } catch {
    return 'light'; // no settings yet
  }
}

function createWindow() {
  mainWindow = new BrowserWindow({
    title: 'Sharefolio',
    width: 1440,
    height: 900,
    minWidth: 900,
    minHeight: 600,
    backgroundColor: backgroundColor(),
    webPreferences: {
      partition: 'sharefolio', // in-memory: the port changes on every launch
      preload: path.join(__dirname, 'preload.js'),
      devTools: !app.isPackaged,
    },
  });
  mainWindow.on('closed', () => { mainWindow = null; });

  const { webContents } = mainWindow;

  // target="_blank" links and window.open: app pages stay in this window,
  // everything else opens in the system browser.
  webContents.setWindowOpenHandler(({ url }) => {
    if (isInternal(url)) webContents.loadURL(url);
    else openExternal(url);
    return { action: 'deny' };
  });
  webContents.on('will-navigate', (event) => {
    if (isInternal(event.url)) return;
    event.preventDefault();
    openExternal(event.url);
  });

  mainWindow.loadFile(path.join(__dirname, 'splash.html'));
}

function configureSession() {
  const ses = session.fromPartition('sharefolio');

  ses.webRequest.onBeforeSendHeaders({ urls: ['http://127.0.0.1/*'] }, (details, callback) => {
    const requestHeaders = { ...details.requestHeaders };
    if (isInternal(details.url)) requestHeaders['X-Sharefolio-Token'] = TOKEN;
    callback({ requestHeaders });
  });

  // "Save CSV" buttons
  ses.on('will-download', (_event, item) => {
    item.setSaveDialogOptions({
      defaultPath: item.getFilename(),
      filters: [
        { name: 'CSV Files', extensions: ['csv'] },
        { name: 'All Files', extensions: ['*'] },
      ],
    });
  });

  ses.setPermissionRequestHandler((_webContents, _permission, callback) => callback(false));
}

/** Functions the pages can call through preload.js. Only Sharefolio's own pages may use them. */
function configureBridge() {
  const handle = (channel, handler) => ipcMain.handle(channel, (event, ...args) => {
    if (!event.senderFrame || !isInternal(event.senderFrame.url)) throw new Error('Forbidden');
    return handler(...args);
  });
  handle('claude:launch', (prompt, options) => claude.launch(prompt, { restart: options?.restart === true }));
  handle('claude:is-installed', () => claude.isInstalled());
  handle('claude:download', () => claude.download());
  handle('theme:set', setTheme);
  handle('updates:check', (force) => updates.check(force === true));
  claude.repair().catch((error) => console.error('Could not repair the Claude connection:', error));
}

function configureMenu() {
  if (process.platform !== 'darwin') {
    Menu.setApplicationMenu(null);
    return;
  }
  // macOS needs an Edit menu for copy and paste shortcuts to work.
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    { role: 'appMenu' },
    { role: 'editMenu' },
    {
      label: 'View',
      submenu: [
        { role: 'reload' },
        ...(app.isPackaged ? [] : [{ role: 'toggleDevTools' }]),
        { type: 'separator' },
        { role: 'resetZoom' },
        { role: 'zoomIn' },
        { role: 'zoomOut' },
        { type: 'separator' },
        { role: 'togglefullscreen' },
      ],
    },
    { role: 'windowMenu' },
  ]));
}

// ── App lifecycle ───────────────────────────────────────────────────────────

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (!mainWindow) return;
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.focus();
  });

  app.on('window-all-closed', () => app.quit());

  app.on('before-quit', () => { quitting = true; });
  app.on('will-quit', () => { if (backend) backend.kill(); });

  app.whenReady().then(async () => {
    configureMenu();
    configureSession();
    configureBridge();
    setTheme(savedTheme());
    createWindow();
    try {
      backendUrl = await startBackend();
      if (mainWindow) await mainWindow.loadURL(backendUrl);
    } catch (error) {
      fail(error);
    }
  });
}
