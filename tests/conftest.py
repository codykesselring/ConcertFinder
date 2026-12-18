import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from concerts.db import Base


@pytest.fixture
def session():
    """A fresh in-memory database per test."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s
