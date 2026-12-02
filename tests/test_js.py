"""The page's number formatting is tested with Node's own test runner, when Node is installed."""
import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT = Path(__file__).parent.parent


@pytest.mark.skipif(shutil.which('node') is None, reason='Node is not installed')
def test_page_formatting():
    done = subprocess.run(['node', '--test', 'tests/js/format.test.mjs'], cwd=PROJECT, capture_output=True,
                          text=True, encoding='utf-8', timeout=120, check=False)
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-2000:]
