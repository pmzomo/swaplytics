"""The page's JavaScript (number formatting) is tested with Node's own test runner, when Node is installed.

Every file that matches PATTERN runs, here and with `npm test`, so a new test file can never be left out of either."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT = Path(__file__).parent.parent
PATTERN = 'tests/js/*.test.mjs'


def test_npm_runs_the_same_files():
    scripts = json.loads((PROJECT / 'package.json').read_text(encoding='utf-8'))['scripts']
    assert scripts['test'] == f'node --test "{PATTERN}"'


@pytest.mark.skipif(shutil.which('node') is None, reason='Node is not installed')
def test_every_javascript_test_file_passes():
    files = sorted(str(path.relative_to(PROJECT).as_posix()) for path in PROJECT.glob(PATTERN))
    assert files
    # TAP output on every machine: Node picks another format by itself where the output is not a terminal
    done = subprocess.run(['node', '--test', '--test-reporter=tap', *files], cwd=PROJECT, capture_output=True,
                          text=True, encoding='utf-8', timeout=180, check=False)
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-2000:]
    ran = re.search(r'^# tests (\d+)$', done.stdout, re.MULTILINE)
    assert ran and int(ran.group(1)) > 0
