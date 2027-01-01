'use strict';

// Light and dark theme. The server renders each page in the saved theme; this switches it
// without a reload and gives the charts their colours. The colours are in css/theme.css.
(() => {
    const root = document.documentElement;
    const charts = [];
    const color = (name) => () => getComputedStyle(root).getPropertyValue(`--sf-${name}`).trim();
    const pie = color('pie');

    /** Like new Chart(), in the colours of the theme. The colours are functions, so that
        chart.update() picks up the new ones after a switch. */
    window.themedChart = (canvas, config) => {
        const { options, data } = config;
        for (const scale of Object.values(options.scales || {})) {
            scale.grid = { ...scale.grid, color: color('border') };
            scale.border = { ...scale.border, color: color('border') };
            scale.ticks = { ...scale.ticks, color: color('muted') };
            if (scale.title) scale.title.color = color('muted');
        }
        const plugins = options.plugins ||= {};
        if (plugins.legend !== false) {
            plugins.legend = { ...plugins.legend, labels: { ...plugins.legend?.labels, color: color('text') } };
        }
        data.datasets.forEach((dataset, index) => {
            if (config.type === 'pie') {
                dataset.backgroundColor = ({ dataIndex = 0 }) => {
                    const slices = pie().split(/\s+/);
                    return slices[dataIndex % slices.length];
                };
                dataset.borderColor = color('surface');
            } else {
                const own = color(`chart-${index + 1}`);
                dataset.borderColor = dataset.backgroundColor = own;
                if (config.type === 'line') { // soft area below the line
                    dataset.fill = true;
                    dataset.pointBackgroundColor = own;
                    dataset.backgroundColor = () => `${own()}26`;
                }
            }
        });
        const chart = new Chart(canvas, config);
        charts.push(chart);
        return chart;
    };

    // The title bar and the start screen follow. Missing in a normal browser.
    const tellWindow = () => window.sharefolioTheme?.set(root.dataset.bsTheme);

    function apply(theme) {
        root.dataset.bsTheme = theme;
        for (const button of document.querySelectorAll('.theme-switch button')) {
            button.setAttribute('aria-pressed', String(button.dataset.theme === theme));
        }
        charts.forEach((chart) => chart.update('none'));
        tellWindow();
    }

    document.addEventListener('click', (event) => {
        const theme = event.target.closest?.('.theme-switch button')?.dataset.theme;
        if (!theme || theme === root.dataset.bsTheme) return;
        apply(theme);
        fetch('/theme', { method: 'POST', body: new URLSearchParams({ theme }) });
    });
    tellWindow();
})();
