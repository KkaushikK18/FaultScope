import pytest
from fastapi import HTTPException

from app.api import dependencies


class FakeSession:
    pass


@pytest.mark.parametrize("status_code", [400, 404, 409])
def test_route_http_exception_is_not_rewritten(monkeypatch, status_code):
    session = FakeSession()
    closed = False

    def fake_get_db():
        nonlocal closed
        try:
            yield session
        finally:
            closed = True

    monkeypatch.setattr(dependencies, "get_db", fake_get_db)
    dependency = dependencies.get_database_session()
    assert next(dependency) is session

    route_error = HTTPException(status_code=status_code, detail="route error")
    with pytest.raises(HTTPException) as raised:
        dependency.throw(route_error)

    assert raised.value is route_error
    assert closed


def test_session_acquisition_failure_is_503(monkeypatch):
    def broken_get_db():
        raise RuntimeError("session creation failed")
        yield

    monkeypatch.setattr(dependencies, "get_db", broken_get_db)
    dependency = dependencies.get_database_session()

    with pytest.raises(HTTPException) as raised:
        next(dependency)

    assert raised.value.status_code == 503
