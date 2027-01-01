'use strict';

// Connects Claude Desktop to Sharefolio's MCP server and opens it with a prompt.
//
// Claude reads its list of MCP servers from claude_desktop_config.json when it starts,
// so connecting means adding an entry there and restarting Claude if it is running.

const { execFile } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const { promisify } = require('node:util');

const run = promisify(execFile);
const sleep = (ms) => new Promise((resolve) => { setTimeout(resolve, ms); });

const SERVER_NAME = 'Sharefolio';
const DOWNLOAD_URL = 'https://claude.ai/download';
const MAX_PROMPT_LENGTH = 5000;
const QUIT_TIMEOUT_MS = 15_000;

/**
 * electron: the electron module (app and shell are used).
 * serverCommand: () => [command, args] that starts the MCP server.
 */
module.exports = function createClaude({ app, shell }, serverCommand, platform = process.platform) {
  const isWindows = platform === 'win32';
  let restartNeeded = false; // the entry was repaired while Claude was running

  // ── Claude's config file ──────────────────────────────────────────────────

  function configFiles() {
    const roaming = path.join(app.getPath('appData'), 'Claude');
    if (!isWindows) return [path.join(roaming, 'claude_desktop_config.json')];

    // The packaged Windows app keeps its own private copy of the AppData folder
    const packages = path.join(process.env.LOCALAPPDATA || path.join(app.getPath('home'), 'AppData', 'Local'), 'Packages');
    let folders = [];
    try {
      folders = fs.readdirSync(packages)
        .filter((name) => /^Claude_[a-z0-9]+$/i.test(name))
        .map((name) => path.join(packages, name, 'LocalCache', 'Roaming', 'Claude'));
    } catch { /* no packaged apps */ }
    if (!folders.length || fs.existsSync(roaming)) folders.push(roaming);
    return folders.map((folder) => path.join(folder, 'claude_desktop_config.json'));
  }

  function readConfig(file) {
    let text;
    try {
      text = fs.readFileSync(file, 'utf8').replace(/^\uFEFF/, '');
    } catch (error) {
      if (error.code === 'ENOENT') return {};
      throw error;
    }
    if (!text.trim()) return {};
    const config = JSON.parse(text);
    const isObject = (value) => value && typeof value === 'object' && !Array.isArray(value);
    if (!isObject(config) || !isObject(config.mcpServers ?? {})) throw new Error('Unexpected content');
    return config;
  }

  function writeEntry(file) {
    const config = readConfig(file); // throws rather than overwrite a file it can't read
    const [command, args] = serverCommand();
    const env = { PYTHONUTF8: '1' };
    if (process.env.SHAREFOLIO_DATA_DIR) env.SHAREFOLIO_DATA_DIR = path.resolve(process.env.SHAREFOLIO_DATA_DIR);
    config.mcpServers = { ...config.mcpServers, [SERVER_NAME]: { command, args, env } };

    fs.mkdirSync(path.dirname(file), { recursive: true });
    const target = fs.existsSync(file) ? fs.realpathSync(file) : file;
    const temp = `${target}.sharefolio-tmp`;
    fs.writeFileSync(temp, JSON.stringify(config, null, 2), { mode: 0o600 });
    fs.renameSync(temp, target);
  }

  /** 'ok', 'broken' (Sharefolio was moved) or 'missing' */
  function entryState(file) {
    let entry;
    try {
      entry = readConfig(file).mcpServers?.[SERVER_NAME];
    } catch {
      return 'missing'; // writeEntry reports the problem
    }
    if (!entry || typeof entry.command !== 'string') return 'missing';
    const dataDir = process.env.SHAREFOLIO_DATA_DIR ? path.resolve(process.env.SHAREFOLIO_DATA_DIR) : undefined;
    if (entry.env?.SHAREFOLIO_DATA_DIR !== dataDir) return 'missing';
    const files = [entry.command, ...(entry.args ?? []).filter((arg) => path.isAbsolute(arg))];
    return files.every((name) => fs.existsSync(name)) ? 'ok' : 'broken';
  }

  /** Why this copy of Sharefolio has no lasting location that Claude could start it from. */
  function locationProblem() {
    if (!app.isPackaged) return null;
    if (process.env.PORTABLE_EXECUTABLE_FILE) return 'portable';
    return /^\/Volumes\/|\/AppTranslocation\//.test(process.resourcesPath) ? 'not_in_applications' : null;
  }

  // ── The Claude app ────────────────────────────────────────────────────────

  async function isInstalled() {
    try {
      const info = await app.getApplicationInfoForProtocol('claude://');
      // Not the copy in the opened download, before it is dragged to Applications
      if (info.path && !/^\/Volumes\/|\/\.Trash\//.test(info.path)) return true;
    } catch { /* nothing opens claude:// links */ }
    return !isWindows && ['/Applications', path.join(app.getPath('home'), 'Applications')]
      .some((folder) => fs.existsSync(path.join(folder, 'Claude.app')));
  }

  /** Process ids of the Claude app. Claude Code's command is also called "claude"; leave it alone. */
  async function runningIds() {
    try {
      const { stdout } = isWindows
        ? await run('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command',
          'Get-Process claude -ErrorAction SilentlyContinue | '
          + "Where-Object { $_.Path -match '\\\\AnthropicClaude\\\\|\\\\WindowsApps\\\\Claude_' } | "
          + 'ForEach-Object { $_.Id }'], { windowsHide: true })
        : await run('ps', ['-axo', 'pid=,comm=']);
      return stdout.split('\n')
        .filter((line) => isWindows || /\/Claude\.app\/Contents\/MacOS\/Claude$/.test(line.trim()))
        .map((line) => Number.parseInt(line, 10))
        .filter(Number.isInteger);
    } catch {
      return [];
    }
  }

  async function waitUntilClosed(timeout) {
    const deadline = Date.now() + timeout;
    while (Date.now() < deadline) {
      if (!(await runningIds()).length) return true;
      await sleep(300);
    }
    return false;
  }

  /** Quit Claude. Only called after the user agreed to it. */
  async function quit() {
    const ids = await runningIds();
    if (!ids.length) return true;
    if (!isWindows) {
      for (const id of ids) {
        try { process.kill(id, 'SIGTERM'); } catch { /* already gone */ } // a normal quit for an Electron app
      }
      return waitUntilClosed(QUIT_TIMEOUT_MS);
    }
    // Closing the window leaves Claude running in the taskbar corner, so end it afterwards
    const forEach = (action) => run('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command',
      `Get-Process -Id ${ids.join(',')} -ErrorAction SilentlyContinue | ForEach-Object { ${action} }`],
    { windowsHide: true }).catch(() => {});
    await forEach('$_.CloseMainWindow() | Out-Null');
    if (await waitUntilClosed(3000)) return true;
    await forEach('Stop-Process -Id $_.Id -Force');
    return waitUntilClosed(5000);
  }

  // ── Used by main.js ───────────────────────────────────────────────────────

  /**
   * Open Claude with the prompt filled in, connecting it first if needed.
   * Resolves with what happened: 'opened', 'connected' (and opened), or what the user
   * has to do first: 'not_installed', 'restart_needed', 'quit_failed', 'config_unreadable',
   * 'portable', 'not_in_applications'.
   */
  async function launch(prompt, { restart = false } = {}) {
    if (!(await isInstalled())) return 'not_installed';

    const files = configFiles();
    const connected = files.every((file) => entryState(file) === 'ok');
    if (!connected || restartNeeded) {
      const problem = locationProblem();
      if (problem) return problem;
      if ((await runningIds()).length) {
        if (!restart) return 'restart_needed';
        if (!(await quit())) return 'quit_failed';
        await sleep(1000); // let macOS notice, or it tries to open the app that just quit
      }
      try {
        // After quitting, so Claude can't save its own older copy over it
        files.forEach(writeEntry);
      } catch (error) {
        console.error('Could not update the Claude settings:', error);
        return 'config_unreadable';
      }
      restartNeeded = false;
    }

    const text = String(prompt).slice(0, MAX_PROMPT_LENGTH);
    await shell.openExternal(`claude://claude.ai/new?q=${encodeURIComponent(text)}`);
    return connected ? 'opened' : 'connected';
  }

  /** If Sharefolio was moved since it was connected, correct its location in Claude's settings. */
  async function repair() {
    if (locationProblem()) return;
    const broken = configFiles().filter((file) => entryState(file) === 'broken');
    if (!broken.length) return;
    broken.forEach(writeEntry);
    restartNeeded = (await runningIds()).length > 0;
  }

  return { launch, repair, isInstalled, download: () => shell.openExternal(DOWNLOAD_URL) };
};
