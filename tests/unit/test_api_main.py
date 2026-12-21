from __future__ import annotations

from panem_api import main as api_main
from panem_shared.settings import Settings


def test_main_builds_the_app_from_real_settings(monkeypatch):
    """`panem_api.main.main()` is the one place every `Settings` field the
    API reads is touched at startup, and nothing else exercises it -- a
    setting removed from `Settings` (or renamed upstream) surfaced only as
    the `panem.api` service crash-looping on a deployed snap. This runs the
    real function with only the network/process edges stubbed."""
    captured: dict[str, object] = {}
    monkeypatch.setattr(api_main, "get_settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr(api_main, "configure_logging", lambda **kwargs: None)
    monkeypatch.setattr(api_main.redis, "from_url", lambda *a, **k: object())
    monkeypatch.setattr(api_main, "make_engine", lambda settings: object())
    monkeypatch.setattr(api_main, "make_session_factory", lambda engine: None)
    monkeypatch.setattr(
        api_main.uvicorn, "run", lambda app, **kwargs: captured.update(app=app, **kwargs)
    )

    api_main.main()

    assert captured["app"].title  # a real FastAPI app was built and handed to uvicorn
    assert captured["port"] == Settings(_env_file=None).api_port
