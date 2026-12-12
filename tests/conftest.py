import asyncio

import pytest
from fastapi.testclient import TestClient

from app.api.server import create_app
from app.monitor.service import MonitorService
from app.storage.db import Database


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "monitor.db")
    yield database
    database.close()


@pytest.fixture
def service(db):
    monitor = MonitorService(db)
    yield monitor
    asyncio.run(monitor.prober.aclose())
    asyncio.run(monitor.speed.aclose())


@pytest.fixture
def client(service):
    app = create_app(service)
    with TestClient(app) as test_client:
        yield test_client
