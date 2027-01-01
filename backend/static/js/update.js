'use strict';

// Tells the user about a new version (templates/_update.html) and runs the "Check for
// updates" button on the Settings page. electron/updates.js asks GitHub.
(() => {
    const bridge = window.sharefolioUpdates; // from electron/preload.js; missing in a normal browser
    if (!bridge) return;
    const byId = (id) => document.getElementById(id);
    const notice = byId('update-notice');
    const title = byId('update-notice-title');
    const close = byId('update-notice-close');
    const download = byId('update-notice-download');
    const settings = byId('update-settings');
    const DISMISSED = 'update-dismissed'; // the browser storage is emptied when the app quits

    function showNotice({ latest }) {
        if (sessionStorage.getItem(DISMISSED)) return;
        title.textContent = title.dataset.text.replace('{version}', latest);
        notice.showPopover();
    }

    function showInSettings({ state, current, latest }) {
        const result = byId('update-result');
        byId('update-current').textContent = current;
        result.textContent = result.dataset[state].replace('{version}', latest);
        byId('update-settings-download').hidden = state !== 'available';
        settings.hidden = false;
    }

    close.addEventListener('click', () => {
        sessionStorage.setItem(DISMISSED, '1');
        notice.hidePopover();
    });

    // The link opens in the browser. Leave behind what to do next.
    download.addEventListener('click', () => {
        const text = byId('update-notice-text');
        sessionStorage.setItem(DISMISSED, '1');
        text.textContent = text.dataset.after;
        close.textContent = close.dataset.after;
        download.hidden = true;
    });

    if (settings) {
        const button = byId('update-check');
        button.addEventListener('click', async () => {
            button.disabled = true;
            byId('update-result').textContent = byId('update-result').dataset.checking;
            showInSettings(await bridge.check(true));
            button.disabled = false;
        });
    }

    bridge.check(false).then((result) => {
        if (settings) showInSettings(result); // says it on the page, no need for the notice
        else if (result.state === 'available') showNotice(result);
    });
})();
