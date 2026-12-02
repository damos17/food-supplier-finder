# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Test session setup.

Without this, the suite writes to `data/foodsupplier.db` - the same file the
demo uses - and the daily counters survive between runs. After two runs the
5-per-day live-search budget is spent and unrelated tests start failing with
429. Each test session gets its own database instead.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(autouse=True, scope="session")
def _session_database():
    """Point the app at a throwaway database for the whole test session.

    The store keeps a connection per thread; on Windows an open handle blocks
    the removal of the temporary directory, so the file is removed by hand
    after the directory is gone.
    """
    import os

    with tempfile.TemporaryDirectory(prefix="fsf-tests-", ignore_cleanup_errors=True) as tmpdir:
        db_path = Path(tmpdir) / "test.db"
        os.environ["DB_PATH"] = str(db_path)
        yield db_path
    # The file may still be locked on Windows; leaving it behind is fine, the
    # temporary directory itself is what matters.
    try:
        db_path.unlink(missing_ok=True)
    except OSError:
        pass
