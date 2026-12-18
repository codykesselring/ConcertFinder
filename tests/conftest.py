import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from concerts.db import Base


@pytest.fixture
def session():
    """A fresh in-memory database per test. One shared connection that may be used from another
    thread, so tests can drive the real FastAPI app (its handlers run in worker threads)."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s
