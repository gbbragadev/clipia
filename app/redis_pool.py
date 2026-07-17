"""Centralized Redis connection pool for the ClipIA application."""

import redis

from app.config import settings

_pool = redis.BlockingConnectionPool.from_url(
    settings.REDIS_URL,
    decode_responses=True,
    max_connections=settings.REDIS_MAX_CONNECTIONS,
    timeout=settings.REDIS_POOL_WAIT_SECONDS,
    socket_connect_timeout=settings.REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS,
    socket_timeout=settings.REDIS_SOCKET_TIMEOUT_SECONDS,
    socket_keepalive=True,
    health_check_interval=settings.REDIS_HEALTH_CHECK_INTERVAL_SECONDS,
)


def get_redis() -> redis.Redis:
    """Return a Redis client using the shared connection pool."""
    return redis.Redis(connection_pool=_pool)
