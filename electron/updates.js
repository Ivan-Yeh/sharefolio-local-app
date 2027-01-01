'use strict';

// Looks for a newer Sharefolio on GitHub. It only tells the user: installing is up to them,
// because macOS allows automatic updates only for apps signed with an Apple certificate.

const LATEST_RELEASE_URL = 'https://api.github.com/repos/Ivan-Yeh/sharefolio-local-app/releases/latest';
const TIMEOUT_MS = 10_000;
const HOUR_MS = 3_600_000;

/** [2, 1, 0] from the first of the texts with a version in it, such as "Sharefolio v2.1.0". */
function parseVersion(...texts) {
  for (const text of texts) {
    const match = /(\d+)\.(\d+)\.(\d+)/.exec(text || '');
    if (match) return match.slice(1).map(Number);
  }
  return null;
}

function isNewer(a, b) {
  const index = a.findIndex((part, i) => part !== b[i]);
  return index !== -1 && a[index] > b[index];
}

/** electron: the electron module (app and net are used). */
module.exports = function createUpdates({ app, net }, platform = process.platform) {
  const installer = platform === 'win32' ? /\.exe$/i : /\.dmg$/i;
  let last = null; // { result, time }
  let running = null;

  async function fetchLatest() {
    const current = app.getVersion();
    try {
      const response = await net.fetch(LATEST_RELEASE_URL, {
        headers: { Accept: 'application/vnd.github+json' },
        cache: 'no-store',
        credentials: 'omit',
        signal: AbortSignal.timeout(TIMEOUT_MS),
      });
      if (!response.ok) throw new Error(`GitHub answered ${response.status}`);
      const release = await response.json();
      const files = release.assets.map((asset) => asset.name).filter((name) => installer.test(name));
      const latest = parseVersion(release.tag_name, release.name, ...files);
      if (!latest) throw new Error('The latest release has no version number');
      // A release without a file for this system is of no use to this user
      const available = files.length > 0 && isNewer(latest, parseVersion(current));
      return { state: available ? 'available' : 'latest', current, latest: latest.join('.') };
    } catch (error) {
      console.error('Could not check for updates:', error.message);
      return { state: 'failed', current };
    }
  }

  /** Every page asks, so the answer is kept for a while. force: the user asked for a check. */
  async function check(force = false) {
    if (running) return running;
    const maxAge = last?.result.state === 'failed' ? HOUR_MS / 6 : HOUR_MS * 6;
    if (!force && last && Date.now() - last.time < maxAge) return last.result;
    running = fetchLatest();
    last = { result: await running, time: Date.now() };
    running = null;
    return last.result;
  }

  return { check };
};
