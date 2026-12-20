"""Linux/WSL: Python 3.11, Node 22. From repository root:
python -m pip install -r requirements-dev.txt playwright==1.66.1
python -m playwright install --with-deps chromium
python tools/check_all.py

Set CHROMIUM_PATH for a system browser or SX_EVIDENCE for an output folder.
All checks run on synthetic local data. No production settings or accounts required.
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    out = Path(os.environ['SX_EVIDENCE']).resolve() if os.environ.get('SX_EVIDENCE') else Path(
        tempfile.mkdtemp(prefix='sx-check-'))
    out.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, SX_EVIDENCE=str(out))
    py = sys.executable
    steps = [
        [py, '-m', 'ruff', 'check', '.'],
        [py, '-m', 'pytest', '-q', '--tb=short'],
        ['node', '--check', 'webapp/app.js'],
        ['node', '--test', 'tests/webapp_ui.test.cjs'],
        [py, 'tools/bench_guard.py', '--budget', '--out', str(out / 'benchmark.json')],
        [py, 'tools/check_drawer.py'],
    ]
    for command in steps:
        print('+', *command, flush=True)
        subprocess.run(command, cwd=ROOT, env=env, check=True)
    print('PASS. Evidence:', out)


if __name__ == '__main__':
    main()
