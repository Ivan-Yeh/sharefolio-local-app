'use strict';

// Manages the backend's Python environment in .venv:
//   node scripts/python.js setup   create .venv and install dependencies
//   node scripts/python.js build   bundle the backend with PyInstaller

const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');

const root = path.join(__dirname, '..');
const isWindows = process.platform === 'win32';
const venvPython = isWindows
  ? path.join(root, '.venv', 'Scripts', 'python.exe')
  : path.join(root, '.venv', 'bin', 'python');

function run(command, args) {
  const result = spawnSync(command, args, { cwd: root, stdio: 'inherit' });
  if (result.error) {
    console.error(`Could not run ${command}: ${result.error.message}`);
    process.exit(1);
  }
  if (result.status !== 0) process.exit(result.status ?? 1);
}

function setup() {
  if (!fs.existsSync(venvPython)) {
    run(process.env.PYTHON || (isWindows ? 'python' : 'python3'), ['-m', 'venv', '.venv']);
  }
  run(venvPython, ['-m', 'pip', 'install', '-r', 'backend/requirements-build.txt']);
}

function build() {
  if (!fs.existsSync(venvPython)) {
    console.error('Python environment not found. Run "npm run setup" first.');
    process.exit(1);
  }
  run(venvPython, [
    '-m', 'PyInstaller', '--noconfirm',
    '--distpath', 'backend-dist',
    '--workpath', 'backend-build',
    'backend/sharefolio-backend.spec',
  ]);
}

const commands = { setup, build };
const command = commands[process.argv[2]];
if (!command) {
  console.error('Usage: node scripts/python.js <setup|build>');
  process.exit(1);
}
command();
