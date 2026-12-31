import pytest

from adobe_fpa import ingest, pipeline


@pytest.fixture(scope="session")
def payload():
    return ingest.latest_payload()


@pytest.fixture
def conn():
    """A connection whose work is always rolled back, so tests never alter the real database."""
    connection = pipeline.connect()
    yield connection
    connection.rollback()
    connection.close()


@pytest.fixture
def cur(conn):
    with conn.cursor() as cursor:
        yield cursor
