"""Every test uses a temporary private folder, never the real one."""
import copy
import os
import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HOME = Path(tempfile.mkdtemp(prefix="job-agent-test-")).resolve()
os.environ["JOB_AGENT_HOME"] = str(HOME)
os.environ["HERMES_HOME"] = str(HOME / "hermes")
shutil.copytree(REPO / "examples", HOME, dirs_exist_ok=True)
sys.path.insert(0, str(REPO / "agent"))

import pytest  # noqa: E402

import common  # noqa: E402


@pytest.fixture
def cfg():
    return copy.deepcopy(common.load_config())


@pytest.fixture
def conn():
    c = common.db()
    for table in ("decisions", "labels", "jobs", "runs", "state"):
        c.execute(f"DELETE FROM {table}")
    c.commit()
    yield c
    c.close()


def pytest_sessionfinish():
    import logging
    logging.shutdown()
    shutil.rmtree(HOME, ignore_errors=True)
