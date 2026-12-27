from types import SimpleNamespace

import main


def _request(scope_path: str, url_path: str) -> SimpleNamespace:
    return SimpleNamespace(
        scope={"path": scope_path},
        url=SimpleNamespace(path=url_path),
        headers={},
    )


def test_trusted_origin_lock_uses_asgi_path_for_health_skip(monkeypatch):
    monkeypatch.setattr(main, "_origin_lock_enabled", lambda: True)
    monkeypatch.setattr(main, "_trusted_front_door_fdid", lambda: "expected")

    request = _request("/api/private", "/healthz")
    response = main.ArchmorphMiddleware._validate_trusted_origin(request, "test")

    assert response is not None
    assert response.status_code == 403


def test_trusted_origin_lock_skips_actual_health_route(monkeypatch):
    monkeypatch.setattr(main, "_origin_lock_enabled", lambda: True)

    request = _request("/healthz", "/api/private")

    assert main.ArchmorphMiddleware._validate_trusted_origin(request, "test") is None
