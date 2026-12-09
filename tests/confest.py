import os
import tempfile
from pathlib import Path

# These must be set BEFORE the app is imported
_tmp = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = "sqlite:///" + Path(_tmp, "test.db").as_posix()
os.environ["JWT_SECRET"] = "test-secret-for-pytest-only-0123456789abcdef"
os.environ["PAYSTACK_SECRET_KEY"] = "sk_test_unit_secret"
os.environ["ADMIN_EMAILS"] = "admin@example.com"
os.environ["ENABLE_SCHEDULER"] = "false"
os.environ.pop("ALLOW_MANUAL_INCOME", None)

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def clean_db():
    import database
    import models  # noqa: F401  (registers the tables)
    import ratelimit
    database.Base.metadata.drop_all(database.engine)
    database.Base.metadata.create_all(database.engine)
    ratelimit.reset()
    yield


@pytest.fixture
def db():
    from database import SessionLocal
    s = SessionLocal()
    yield s
    s.close()


@pytest.fixture
def client():
    import main
    return TestClient(main.app)