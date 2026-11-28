"""API 测试夹具：每个测试使用独立临时 SQLite，避免污染演示库。"""

import os
import tempfile

import pytest

_tmpdir = tempfile.mkdtemp(prefix="prompter-test-")
os.environ["DATABASE_URL"] = f"sqlite:///{_tmpdir}/test.db"

from fastapi.testclient import TestClient  # noqa: E402

from app.db import Base, engine  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture()
def client():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with TestClient(app) as c:
        yield c
