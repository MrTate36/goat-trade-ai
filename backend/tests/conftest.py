import os
import sys
import tempfile

_tmp = tempfile.mkdtemp()
os.environ.update(DATABASE_URL=f"sqlite:///{_tmp}/test.db", AI_ENABLED="false", SCANNER_ENABLED="false",
                  APP_ENV="test", MARKET_DATA_PROVIDER="simulated")
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db as dbmod  # noqa: E402
from app.brokers.paper import reset_paper_broker  # noqa: E402
from app.db import Base, SessionLocal  # noqa: E402
from app.marketdata.real import set_provider  # noqa: E402
from app.marketdata.simulated import SimulatedProvider  # noqa: E402
from app.security import ratelimit  # noqa: E402

PASSWORD = "correct-horse-battery-staple"


@pytest.fixture()
def provider():
    p = SimulatedProvider(seed=11)
    set_provider(p)
    reset_paper_broker()
    yield p


@pytest.fixture()
def db(provider):
    dbmod.init_db()
    Base.metadata.drop_all(dbmod.engine)
    Base.metadata.create_all(dbmod.engine)
    ratelimit.reset()
    s = SessionLocal()
    yield s
    s.close()


@pytest.fixture()
def client(db):
    from app.main import app

    with TestClient(app) as c:
        c.headers["X-Requested-With"] = "goat"
        r = c.post("/api/auth/register", json={"email": "owner@example.com", "password": PASSWORD})
        assert r.status_code == 200, r.text
        yield c


@pytest.fixture()
def user(client, db):
    from app.models import User

    return db.query(User).first()
