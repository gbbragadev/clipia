from pathlib import Path

from app.config import Settings

ROOT = Path(__file__).resolve().parents[1]


def test_database_pool_has_a_bounded_single_process_budget() -> None:
    settings = Settings(_env_file=None)

    assert settings.DB_POOL_SIZE == 12
    assert settings.DB_MAX_OVERFLOW == 8
    assert settings.DB_POOL_TIMEOUT_SECONDS == 5
    assert settings.DB_POOL_SIZE + settings.DB_MAX_OVERFLOW <= 20


def test_windows_api_launcher_has_explicit_overload_limits() -> None:
    source = (ROOT / "scripts" / "_run-backend.ps1").read_text(encoding="utf-8")

    assert "--workers', '1'" in source
    assert "--limit-concurrency" in source
    assert "-Default 160" in source
    assert "--backlog" in source
    assert "-Default 256" in source
    assert "--timeout-keep-alive" in source
    assert "-Default 5" in source
    assert "--no-access-log" in source


def test_notebook_config_documents_capacity_knobs() -> None:
    source = (ROOT / "scripts" / "notebook" / "always-on.config.example.psd1").read_text(encoding="utf-8")

    for setting in (
        "API_LIMIT_CONCURRENCY",
        "API_BACKLOG",
        "API_KEEP_ALIVE_SECONDS",
        "DB_POOL_SIZE",
        "DB_MAX_OVERFLOW",
        "DB_POOL_TIMEOUT_SECONDS",
    ):
        assert setting in source


def test_redis_and_celery_have_bounded_loss_averse_capacity() -> None:
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    celery = (ROOT / "app" / "worker" / "celery_app.py").read_text(encoding="utf-8")

    assert "--maxmemory 768mb --maxmemory-policy noeviction" in compose
    assert "--auto-aof-rewrite-percentage 100" in compose
    assert '"visibility_timeout": 1800' in celery
    assert "result_expires=24 * 60 * 60" in celery


def test_api_redis_pool_is_bounded_and_has_network_timeouts() -> None:
    settings = Settings(_env_file=None)
    source = (ROOT / "app" / "redis_pool.py").read_text(encoding="utf-8")

    assert settings.REDIS_MAX_CONNECTIONS == 64
    assert settings.REDIS_POOL_WAIT_SECONDS == 1
    assert settings.REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS == 2
    assert settings.REDIS_SOCKET_TIMEOUT_SECONDS == 2
    assert "BlockingConnectionPool.from_url" in source
    assert "socket_connect_timeout=settings.REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS" in source
    assert "socket_timeout=settings.REDIS_SOCKET_TIMEOUT_SECONDS" in source
