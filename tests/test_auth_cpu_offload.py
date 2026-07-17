import ast
import inspect
import threading

import pytest

from app.auth import routes as auth_routes


@pytest.mark.asyncio
async def test_password_hash_runs_outside_the_event_loop_thread(monkeypatch):
    event_loop_thread = threading.get_ident()
    observed: dict[str, int] = {}

    def fake_hash(password: str) -> str:
        observed["thread"] = threading.get_ident()
        return f"hashed:{password}"

    monkeypatch.setattr(auth_routes, "hash_password", fake_hash)

    assert await auth_routes._hash_password_async("Secret123") == "hashed:Secret123"
    assert observed["thread"] != event_loop_thread


@pytest.mark.asyncio
async def test_password_verification_runs_outside_the_event_loop_thread(monkeypatch):
    event_loop_thread = threading.get_ident()
    observed: dict[str, int] = {}

    def fake_verify(plain: str, hashed: str) -> bool:
        observed["thread"] = threading.get_ident()
        return plain == "Secret123" and hashed == "stored-hash"

    monkeypatch.setattr(auth_routes, "verify_password", fake_verify)

    assert await auth_routes._verify_password_async("Secret123", "stored-hash") is True
    assert observed["thread"] != event_loop_thread


def test_async_auth_handlers_do_not_call_sync_password_primitives_directly():
    tree = ast.parse(inspect.getsource(auth_routes))
    primitive_references: dict[str, set[str]] = {
        "hash_password": set(),
        "verify_password": set(),
    }
    helper_calls: dict[str, set[str]] = {
        "_hash_password_async": set(),
        "_verify_password_async": set(),
    }

    for function in (node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))):
        for node in ast.walk(function):
            if isinstance(node, ast.Name) and node.id in primitive_references:
                primitive_references[node.id].add(function.name)
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            if node.func.id in helper_calls:
                helper_calls[node.func.id].add(function.name)

    assert primitive_references == {
        "hash_password": {"_hash_password_async"},
        "verify_password": {"_verify_password_async"},
    }
    assert helper_calls["_hash_password_async"] == {
        "register",
        "reset_password",
        "change_password",
        "delete_account",
    }
    assert helper_calls["_verify_password_async"] == {
        "login",
        "change_password",
        "delete_account",
    }
