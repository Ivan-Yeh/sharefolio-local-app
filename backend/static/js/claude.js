'use strict';

// "Launch Claude" button (templates/_claude.html). electron/claude.js does the work and
// answers with a state; each state other than 'opened' has a text in the dialog.
(() => {
    const bridge = window.sharefolioClaude; // from electron/preload.js; missing in a normal browser
    const byId = (id) => document.getElementById(id);
    const button = byId('claude-launch');
    const dialog = byId('claude-dialog');
    const action = byId('claude-dialog-action');
    const texts = JSON.parse(byId('claude-texts').textContent);
    let poll = null;

    function show(state) {
        const { title, text, action: label } = texts[state] || texts.failed;
        byId('claude-dialog-title').textContent = title;
        byId('claude-dialog-text').textContent = text;
        byId('claude-dialog-spinner').hidden = !['waiting', 'working'].includes(state);
        byId('claude-dialog-close').hidden = state === 'working';
        action.textContent = label || '';
        action.hidden = !label;
        action.onclick = ['not_installed', 'waiting'].includes(state)
            ? download
            : () => launch({ restart: ['restart_needed', 'quit_failed'].includes(state) });
        if (!dialog.open) dialog.showModal();
    }

    async function launch(options) {
        stopWaiting();
        button.disabled = true;
        // Nothing to see if Claude opens right away, which is every time but the first
        const slow = setTimeout(() => show('working'), options ? 0 : 600);
        let state;
        try {
            state = await bridge.launch(button.dataset.prompt, options);
        } catch (error) {
            console.error(error);
            state = 'failed';
        }
        clearTimeout(slow);
        button.disabled = false;
        if (state === 'opened') dialog.close();
        else show(state);
    }

    /** Open the download page, then carry on by itself as soon as Claude is installed. */
    function download() {
        bridge.download();
        show('waiting');
        stopWaiting();
        const check = async () => {
            if (await bridge.isInstalled().catch(() => false)) {
                if (poll) launch();
            } else if (poll) {
                poll = setTimeout(check, 2000);
            }
        };
        poll = setTimeout(check, 2000);
    }

    function stopWaiting() {
        clearTimeout(poll);
        poll = null;
    }

    button.addEventListener('click', () => {
        if (bridge) launch();
        else window.location.href = `claude://claude.ai/new?q=${encodeURIComponent(button.dataset.prompt)}`;
    });
    byId('claude-dialog-close').addEventListener('click', () => dialog.close());
    dialog.addEventListener('cancel', (event) => {
        if (byId('claude-dialog-close').hidden) event.preventDefault(); // Esc while connecting
    });
    dialog.addEventListener('close', stopWaiting);
})();
