# Sharefolio - Track Your Investments Like a Pro

A share portfolio tracker for macOS and Windows that computes performance metrics across multiple exchanges and currencies. Built with Electron, a Python (FastAPI) backend and SQLite. Prices come from Yahoo Finance via yfinance.

Key features: FIFO cost-basis accounting, multi-currency support (AUD, USD, TWD, CAD), time-weighted returns, periodic performance snapshots (monthly/quarterly/annual), and a Tax Tool that lists capital gains and income for a period. You can also use it by chatting with Claude.

This project is open source — feel free to clone the repo or [download the Mac app](https://ivan-yeh.github.io/sharefolio.html).

> **Disclaimer:** Sharefolio is a personal project intended for demonstration purposes only. Nothing in this application constitutes financial or tax advice, and past performance data shown is not indicative of future results. Always consult a qualified professional before making investment or tax decisions.

## Use it with Claude

Every page has a **Launch Claude** button. It opens [Claude Desktop](https://claude.ai/download) with a suggested question for that page. Claude can then:

- add, edit and delete trades and income, one or many at a time, including dividend reinvestments; it asks for any missing details before it records anything
- import transactions from a CSV file dropped into the chat, whatever its column names
- summarise holdings, performance and capital gains, and change settings

The first click sets everything up: if Claude Desktop is missing, Sharefolio opens the download page and waits for the installation, then connects it. If Claude is already open, it asks to restart it once. After that the button opens Claude directly. Claude replies in the language chosen in Sharefolio's settings.

Portfolio data that Claude reads to answer you is sent to Anthropic as part of the chat. Nothing is sent if you don't use Claude. The portable Windows version can't be connected, because it has no fixed location.

## Requirements

- Node.js 22.12 or later
- Python 3.13

## Develop

```bash
npm run setup   # install Node packages, create .venv, install Python packages
npm start
```

To try things out without touching your real portfolio, use another data folder:

```bash
SHAREFOLIO_DATA_DIR=/tmp/sharefolio-test npm start
```

## Build

| Command | Run it on | Output in `release/` |
| --- | --- | --- |
| `npm run build:mac` | macOS | `mac-arm64/Sharefolio.app` and `Sharefolio-<version>-arm64.dmg` |
| `npm run build:win` | Windows | `Sharefolio-Setup-<version>.exe` and `Sharefolio-Portable-<version>.exe` |

The Python backend can only be bundled on the system it is meant for, so the `.exe` cannot be built on a Mac. Without a Windows computer, run the **Build desktop app** workflow from the repository's Actions tab and download the result.

On macOS the app is built for the architecture of the computer that builds it.

The builds are not signed with a developer certificate. On another computer, macOS asks for approval under System Settings → Privacy & Security, and Windows shows a SmartScreen warning.

## Release a new version

When Sharefolio opens, it looks at the latest release on GitHub. If that has a higher version number and a file for the user's system (`.dmg` or `.exe`), a notice links to the download page.

1. Raise the version: `npm version 2.1.0 --no-git-tag-version`. Commit and push.
2. In the repository's Actions tab, run **Build desktop app** with **Create a draft release** ticked.
3. Open the draft under Releases, write what's new, try the files, and publish it.

The version is read from the release's tag, or from its title if the tag has none.

## How it works

1. `electron/main.js` starts the backend (`backend/server.py`, or its PyInstaller bundle in a built app) and shows a spinner.
2. The backend picks a free localhost port and prints it. Electron loads that address.
3. Electron adds a secret, generated at each launch, to every request. The backend rejects requests without it, so other programs and web pages can't read the portfolio.
4. The backend stops when Electron quits or crashes.
5. Claude Desktop starts its own copy of the backend with `--mcp` (`backend/mcp_server.py`), which works on the same database whether or not Sharefolio is open. `electron/claude.js` adds it to Claude's `claude_desktop_config.json`.

Data is stored in `~/Library/Application Support/Sharefolio` on macOS and `%APPDATA%\Sharefolio` on Windows.
