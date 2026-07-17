import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import pytest_asyncio
import stripe
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

os.environ.setdefault("OPEN_ROUTER_API_KEY", "test-key")
os.environ.setdefault("PEXELS_API_KEY", "test-key")
os.environ.setdefault("JWT_SECRET", "test-jwt-secret-not-for-production-0123456789")

from app.api import routes as api_routes
from app.auth import routes as auth_routes
from app.auth.service import create_access_token
from app.config import settings
from app.db.base import Base
from app.db.engine import get_db
from app.db.models import CreditPurchase, Job, User
from app.main import create_app
from app.payments.schemas import CREDIT_PACKAGES
from app.payments.snapshot import freeze_purchase_snapshot
from app.worker import tasks as worker_tasks


class FakeRedis:
    def __init__(self):
        self.data: dict[str, dict[str, str]] = {}
        self.values: dict[str, str] = {}
        self.expirations: dict[str, int] = {}

    def hset(self, key: str, mapping: dict[str, str]):
        self.data.setdefault(key, {}).update({k: str(v) for k, v in mapping.items()})

    def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.data.get(key, {}))

    def hget(self, key: str, field: str) -> str | None:
        return self.data.get(key, {}).get(field)

    def set(self, key: str, value: str, ex: int | None = None, nx: bool = False):
        if nx and key in self.values:
            return None  # redis-py: SET NX em chave existente retorna None
        self.values[key] = str(value)
        if ex is not None:
            self.expirations[key] = ex
        return True

    def get(self, key: str) -> str | None:
        return self.values.get(key)

    def incr(self, key: str) -> int:
        n = int(self.values.get(key, "0")) + 1
        self.values[key] = str(n)
        return n

    def decr(self, key: str) -> int:
        n = int(self.values.get(key, "0")) - 1
        self.values[key] = str(n)
        return n

    def expire(self, key: str, seconds: int):
        self.expirations[key] = seconds

    def ttl(self, key: str) -> int:
        if key not in self.values and key not in self.data:
            return -2
        return self.expirations.get(key, -1)

    def delete(self, key: str):
        self.data.pop(key, None)
        self.values.pop(key, None)
        self.expirations.pop(key, None)

    def scan_iter(self, match: str = "*", count: int = 100):
        import fnmatch

        for key in list(self.data.keys()) + list(self.values.keys()):
            if fnmatch.fnmatch(key, match):
                yield key

    def clear(self):
        self.data.clear()
        self.values.clear()
        self.expirations.clear()


@pytest.fixture(autouse=True)
def _isolate_worker_redis(monkeypatch):
    # Testes de task que nao usam a fixture `app` falavam com o Redis REAL do .env,
    # lendo/escrevendo estado de producao (ex.: job:job-1:cancelled vazado fazia os
    # testes de retry receberem {"cancelled": True}). Default = FakeRedis novo por
    # teste; a fixture `app` re-patcha depois com a instancia compartilhada dela.
    monkeypatch.setattr(worker_tasks, "_redis", FakeRedis())
    monkeypatch.setattr(api_routes, "_redis", FakeRedis())


@pytest.fixture(autouse=True)
def _block_checkout_stripe_network(monkeypatch):
    """Keep checkout tests offline while preserving legacy Session.create test doubles."""
    from app.payments import checkout_outbox

    def blocked_create(**_kwargs):
        raise AssertionError("Stripe network is blocked in tests; install an explicit checkout double")

    monkeypatch.setattr(stripe.checkout.Session, "create", staticmethod(blocked_create))

    class NoNetworkRequestsClient:
        def __init__(self, *, timeout):
            self.timeout = timeout

    class Sessions:
        @staticmethod
        def create(params, options=None):
            return stripe.checkout.Session.create(**params, **(options or {}))

        @staticmethod
        def list(_params, _options=None):
            raise AssertionError("Stripe list network is blocked in tests; install an explicit checkout double")

    class NoNetworkStripeClient:
        def __init__(self, _api_key, **_kwargs):
            self.v1 = SimpleNamespace(checkout=SimpleNamespace(sessions=Sessions()))

    monkeypatch.setattr(checkout_outbox.stripe, "RequestsClient", NoNetworkRequestsClient)
    monkeypatch.setattr(checkout_outbox.stripe, "StripeClient", NoNetworkStripeClient)


@pytest.fixture(autouse=True)
def reset_rate_limiters():
    for limiter in (auth_routes.limiter, api_routes.limiter):
        storage = getattr(limiter, "_storage", None)
        if storage is not None and hasattr(storage, "reset"):
            storage.reset()


@pytest_asyncio.fixture
async def test_db(tmp_path, monkeypatch):
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir()

    db_path = tmp_path / "test.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _enable_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    monkeypatch.setattr(settings, "STORAGE_DIR", storage_dir)
    # Admission tests override these explicitly; ordinary API tests must not
    # depend on how much free space happens to remain on the developer host.
    monkeypatch.setattr(settings, "DISK_RESERVE_BYTES", 0)
    monkeypatch.setattr(settings, "JOB_DISK_HEADROOM_BYTES", 0)
    monkeypatch.setattr(settings, "CORS_ORIGINS", "http://localhost:3003")
    monkeypatch.setattr(settings, "MP_WEBHOOK_SECRET", "")
    # Suite imune ao .env local: com Turnstile ativo em prod (secret no .env), os testes de
    # register levariam 400 anti-bot. Testes de Turnstile setam o secret explicitamente.
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "")
    monkeypatch.setattr(settings, "READINESS_BYPASS_SECRET", "")
    # Promo de compra ativa no .env (ex.: PURCHASE_BONUS_PERCENT=20) mudaria os valores
    # creditados e quebraria asserts exatos dos testes de webhook. Testes de bonus setam 20.
    monkeypatch.setattr(settings, "PURCHASE_BONUS_PERCENT", 0)

    async def override_get_db():
        async with session_factory() as session:
            yield session

    yield {
        "engine": engine,
        "session_factory": session_factory,
        "override_get_db": override_get_db,
        "storage_dir": storage_dir,
    }

    await engine.dispose()


@pytest_asyncio.fixture
async def app(test_db, monkeypatch):
    fake_redis = FakeRedis()
    dispatch_pipeline = MagicMock()
    dispatch_kick = MagicMock()
    rerender_task = SimpleNamespace(delay=MagicMock())
    rerender_task.apply_async = MagicMock(side_effect=lambda **kwargs: rerender_task.delay(*kwargs["args"][:2]))

    monkeypatch.setattr(api_routes, "_redis", fake_redis)
    monkeypatch.setattr(worker_tasks, "_redis", fake_redis)
    monkeypatch.setattr(worker_tasks, "dispatch_pipeline", dispatch_pipeline)
    monkeypatch.setattr(api_routes.kick_job_dispatch, "apply_async", dispatch_kick)
    monkeypatch.setattr(worker_tasks, "task_rerender_video", rerender_task)
    monkeypatch.setattr(auth_routes, "send_verification_email", MagicMock(return_value=True))
    monkeypatch.setattr(auth_routes, "send_password_reset_email", MagicMock(return_value=True))
    monkeypatch.setattr(auth_routes, "send_account_deleted_email", MagicMock(return_value=True))

    app = create_app()
    app.dependency_overrides[get_db] = test_db["override_get_db"]
    app.state.fake_redis = fake_redis
    app.state.dispatch_pipeline = dispatch_pipeline
    app.state.dispatch_kick = dispatch_kick
    app.state.rerender_task = rerender_task
    return app


@pytest_asyncio.fixture
async def client(app):
    transport = ASGITransport(app=app, client=("127.0.0.1", 50000), raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        yield async_client


@pytest_asyncio.fixture
async def client_factory(app):
    clients = []

    @asynccontextmanager
    async def _make(ip: str = "127.0.0.1"):
        transport = ASGITransport(app=app, client=(ip, 50000), raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
            clients.append(async_client)
            yield async_client

    yield _make

    for async_client in clients:
        await async_client.aclose()


@pytest_asyncio.fixture
async def db_session(test_db):
    async with test_db["session_factory"]() as session:
        yield session


@pytest.fixture
def auth_headers():
    def _headers(user: User) -> dict[str, str]:
        return {"Authorization": f"Bearer {create_access_token(str(user.id))}"}

    return _headers


@pytest_asyncio.fixture
async def user_factory(test_db):
    async def _create_user(
        *,
        email: str = "user@example.com",
        name: str = "Test User",
        password_hash: str = "hashed-password",
        credits: int = 0,
        plan: str = "free",
        verified: bool = False,
        verification_code: str | None = "123456",
        verification_expires=None,
    ) -> User:
        from datetime import datetime, timedelta, timezone

        if verification_expires is None and verification_code is not None:
            verification_expires = datetime.now(timezone.utc) + timedelta(minutes=10)

        async with test_db["session_factory"]() as session:
            user = User(
                email=email,
                name=name,
                password_hash=password_hash,
                credits=credits,
                plan=plan,
                email_verified=verified,
                verification_code=verification_code if not verified else None,
                verification_expires=verification_expires if not verified else None,
            )
            session.add(user)
            await session.commit()
            await session.refresh(user)
            return user

    return _create_user


@pytest_asyncio.fixture
async def verified_user(user_factory):
    from app.auth.service import hash_password

    return await user_factory(
        email="verified@example.com",
        password_hash=hash_password("supersecret"),
        credits=5,
        verified=True,
        verification_code=None,
        verification_expires=None,
    )


@pytest_asyncio.fixture
async def other_verified_user(user_factory):
    from app.auth.service import hash_password

    return await user_factory(
        email="other-verified@example.com",
        password_hash=hash_password("supersecret"),
        credits=5,
        verified=True,
        verification_code=None,
        verification_expires=None,
    )


@pytest_asyncio.fixture
async def admin_user(user_factory):
    from app.auth.service import hash_password

    return await user_factory(
        email="admin@example.com",
        name="Admin User",
        password_hash=hash_password("supersecret"),
        credits=10,
        plan="admin",
        verified=True,
        verification_code=None,
        verification_expires=None,
    )


@pytest_asyncio.fixture
async def unverified_user(user_factory):
    from app.auth.service import hash_password

    return await user_factory(
        email="pending@example.com",
        password_hash=hash_password("supersecret"),
        credits=0,
        verified=False,
    )


@pytest_asyncio.fixture
async def job_factory(test_db, verified_user):
    async def _create_job(
        *,
        user_id=None,
        status: str = "queued",
        pending_credits: float = 0.0,
        editor_state: dict | None = None,
        script: dict | None = None,
        template_id: str = "stock_narration",
    ) -> Job:
        async with test_db["session_factory"]() as session:
            job = Job(
                user_id=user_id or verified_user.id,
                topic="Topic",
                style="educational",
                duration_target=45,
                status=status,
                pending_credits=pending_credits,
                editor_state=editor_state,
                script=script,
                template_id=template_id,
            )
            session.add(job)
            await session.commit()
            await session.refresh(job)
            return job

    return _create_job


@pytest_asyncio.fixture
async def purchase_factory(test_db, verified_user):
    purchase_number = 0

    async def _create_purchase(
        *,
        user_id=None,
        package_name: str = "starter",
        status: str = "pending",
        provider: str = "mercadopago",
        mp_preference_id: str = "pref_123",
        mp_payment_id: str | None = None,
        bonus_credits: int | None = None,
        payment_state: str | None = None,
        snapshot: bool = False,
    ) -> CreditPurchase:
        nonlocal purchase_number
        purchase_number += 1
        pkg = CREDIT_PACKAGES[package_name]
        if mp_preference_id == "pref_123":
            if provider == "stripe":
                mp_preference_id = f"cs_test_{purchase_number}"
            elif purchase_number > 1:
                mp_preference_id = f"pref_{purchase_number}"
        if bonus_credits is None:
            bonus_credits = pkg["credits"] * settings.PURCHASE_BONUS_PERCENT // 100
        async with test_db["session_factory"]() as session:
            purchase = CreditPurchase(
                id=uuid.uuid4(),
                user_id=user_id or verified_user.id,
                package_name=package_name,
                credits_amount=pkg["credits"],
                price_brl=pkg["price_brl"],
                provider=provider,
                mp_preference_id=mp_preference_id,
                mp_payment_id=mp_payment_id,
                bonus_credits=bonus_credits,
                status=status,
                payment_state=payment_state,
                currency="BRL",
            )
            if snapshot:
                freeze_purchase_snapshot(purchase)
            session.add(purchase)
            await session.commit()
            await session.refresh(purchase)
            return purchase

    return _create_purchase


@pytest.fixture
def storage_dir(test_db) -> Path:
    return test_db["storage_dir"]


import base64  # noqa: E402 — appended after module-level imports


@pytest.fixture
def tiny_png_b64() -> str:
    """Minimal valid PNG bytes, base64-encoded — for mocking image API responses."""
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x00\x03\x00\x01"
        b"\xc4[\x8d\x9a"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    return base64.b64encode(png_bytes).decode()
