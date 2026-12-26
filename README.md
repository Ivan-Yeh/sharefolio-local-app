# Sharefolio - Track Your Investments Like a Pro

A share portfolio tracker for macOS and Windows that computes performance metrics across multiple exchanges and currencies. Built with Electron, a Python (FastAPI) backend and SQLite. Prices come from Yahoo Finance via yfinance.

Key features: FIFO cost-basis accounting, multi-currency support (AUD, USD, TWD, CAD), time-weighted returns, periodic performance snapshots (monthly/quarterly/annual), and a Tax Tool that lists capital gains and income for a period.

This project is open source — feel free to clone the repo or [download the Mac app](https://ivan-yeh.github.io/sharefolio.html).

> **Disclaimer:** Sharefolio is a personal project intended for demonstration purposes only. Nothing in this application constitutes financial or tax advice, and past performance data shown is not indicative of future results. Always consult a qualified professional before making investment or tax decisions.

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

## How it works

1. `electron/main.js` starts the backend (`backend/server.py`, or its PyInstaller bundle in a built app) and shows a spinner.
2. The backend picks a free localhost port and prints it. Electron loads that address.
3. Electron adds a secret, generated at each launch, to every request. The backend rejects requests without it, so other programs and web pages can't read the portfolio.
4. The backend stops when Electron quits or crashes.

Data is stored in `~/Library/Application Support/Sharefolio` on macOS and `%APPDATA%\Sharefolio` on Windows.
