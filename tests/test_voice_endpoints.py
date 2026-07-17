from __future__ import annotations

import json
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select

from app.api import routes as api_routes
from app.auth.dependencies import get_current_user
from app.db.models import Job, JobDispatch, User
from app.models import GenerateRequest, RegenerateTTSRequest, VoiceDesignRequest
from tests.voice_test_support import (
    VALID_WAV,
    DummyForm,
    DummyRequest,
    DummyUpload,
    create_clone,
    create_job,
    create_test_env,
    run,
)


def _invalid_bearer_request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/voices",
            "headers": [(b"authorization", b"Bearer invalid")],
        }
    )


def test_list_voices_authenticated(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    monkeypatch.setattr("app.api.routes.settings.ELEVENLABS_API_KEY", "")

    async def _case():
        async with env.session_factory() as db:
            return await api_routes.list_voices(user=env.verified_user, db=db)

    voices = run(_case())
    assert len(voices) >= 3
    assert {voice["provider"] for voice in voices} == {"edge"}


def test_list_voices_unauthenticated(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)

    async def _case():
        async with env.session_factory() as db:
            return await get_current_user(
                request=_invalid_bearer_request(),
                credentials=HTTPAuthorizationCredentials(scheme="Bearer", credentials="invalid"),
                db=db,
            )

    with pytest.raises(HTTPException) as exc:
        run(_case())
    assert exc.value.status_code == 401


def test_list_voices_includes_user_clones(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    clone = create_clone(env)
    monkeypatch.setattr("app.api.routes.settings.ELEVENLABS_API_KEY", "")

    async def _case():
        async with env.session_factory() as db:
            return await api_routes.list_voices(user=env.verified_user, db=db)

    voices = run(_case())
    assert any(voice.get("clone_id") == str(clone.id) and voice.get("is_clone") for voice in voices)


def test_clone_voice_success(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    monkeypatch.setattr("app.api.routes.settings.ELEVENLABS_API_KEY", "test-key")
    monkeypatch.setattr(
        "app.services.elevenlabs_provider.ElevenLabsProvider.clone_voice", AsyncMock(return_value="cloned_voice_1")
    )

    async def _case():
        async with env.session_factory() as db:
            return await api_routes.clone_voice.__wrapped__(
                request=DummyRequest(
                    form=DummyForm(
                        files=[DummyUpload("sample.wav", VALID_WAV)],
                        fields={"name": "Minha voz", "description": "Amostra"},
                    )
                ),
                user=env.verified_user,
                db=db,
            )

    payload = run(_case())
    assert payload["voice_id"] == "cloned_voice_1"


def test_clone_voice_no_files(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    monkeypatch.setattr("app.api.routes.settings.ELEVENLABS_API_KEY", "test-key")

    async def _case():
        async with env.session_factory() as db:
            return await api_routes.clone_voice.__wrapped__(
                request=DummyRequest(form=DummyForm(fields={"name": "Minha voz"})),
                user=env.verified_user,
                db=db,
            )

    with pytest.raises(HTTPException) as exc:
        run(_case())
    assert exc.value.status_code == 400


def test_clone_voice_max_limit(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    monkeypatch.setattr("app.api.routes.settings.ELEVENLABS_API_KEY", "test-key")
    for idx in range(5):
        create_clone(env, name=f"Clone {idx}", external_voice_id=f"clone_{idx}")

    async def _case():
        async with env.session_factory() as db:
            return await api_routes.clone_voice.__wrapped__(
                request=DummyRequest(
                    form=DummyForm(files=[DummyUpload("sample.wav", VALID_WAV)], fields={"name": "Excesso"})
                ),
                user=env.verified_user,
                db=db,
            )

    with pytest.raises(HTTPException) as exc:
        run(_case())
    assert exc.value.status_code == 400
    assert "Máximo de 5 vozes" in exc.value.detail


def test_clone_voice_unauthenticated(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)

    async def _case():
        async with env.session_factory() as db:
            return await get_current_user(
                request=_invalid_bearer_request(),
                credentials=HTTPAuthorizationCredentials(scheme="Bearer", credentials="invalid"),
                db=db,
            )

    with pytest.raises(HTTPException) as exc:
        run(_case())
    assert exc.value.status_code == 401


def test_clone_voice_no_elevenlabs_key(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    monkeypatch.setattr("app.api.routes.settings.ELEVENLABS_API_KEY", "")

    async def _case():
        async with env.session_factory() as db:
            return await api_routes.clone_voice.__wrapped__(
                request=DummyRequest(
                    form=DummyForm(files=[DummyUpload("sample.wav", VALID_WAV)], fields={"name": "Minha voz"})
                ),
                user=env.verified_user,
                db=db,
            )

    with pytest.raises(HTTPException) as exc:
        run(_case())
    assert exc.value.status_code == 503


def test_delete_clone_success(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    clone = create_clone(env)
    monkeypatch.setattr("app.api.routes.settings.ELEVENLABS_API_KEY", "test-key")
    delete_mock = AsyncMock()
    monkeypatch.setattr("app.services.elevenlabs_provider.ElevenLabsProvider.delete_voice", delete_mock)

    async def _case():
        async with env.session_factory() as db:
            return await api_routes.delete_voice(clone_id=str(clone.id), user=env.verified_user, db=db)

    payload = run(_case())
    assert payload["status"] == "deleted"
    delete_mock.assert_awaited_once_with("el_clone_123")


def test_delete_clone_not_found(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)

    async def _case():
        async with env.session_factory() as db:
            return await api_routes.delete_voice(
                clone_id="5fd8df17-5ac6-40d8-a0e5-c4d2b0ebef63",
                user=env.verified_user,
                db=db,
            )

    with pytest.raises(HTTPException) as exc:
        run(_case())
    assert exc.value.status_code == 404


def test_delete_clone_other_user(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    clone = create_clone(env, user_id=env.other_verified_user.id, name="Outra voz", external_voice_id="other_voice")

    async def _case():
        async with env.session_factory() as db:
            return await api_routes.delete_voice(clone_id=str(clone.id), user=env.verified_user, db=db)

    with pytest.raises(HTTPException) as exc:
        run(_case())
    assert exc.value.status_code == 404


def test_upload_audio_success(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    job = create_job(env)
    monkeypatch.setattr(
        "app.services.custom_audio_provider.validate_audio_file",
        lambda _path: {"duration": 10.5, "size_bytes": 1024, "format": "wav"},
    )
    normalize_mock = Mock()
    monkeypatch.setattr("app.services.custom_audio_provider.normalize_audio", normalize_mock)
    monkeypatch.setattr("app.services.transcriber.transcribe_with_timestamps", lambda _path: [{"word": "ola"}])

    async def _case():
        async with env.session_factory() as db:
            return await api_routes.upload_audio.__wrapped__(
                request=DummyRequest(form=DummyForm(file=DummyUpload("audio.wav", VALID_WAV))),
                job_id=str(job.id),
                user=env.verified_user,
                db=db,
            )

    payload = run(_case())
    assert payload["audio_url"].split("?")[0].endswith("/narration.wav")
    assert payload["words"] == [{"word": "ola"}]
    normalize_mock.assert_called_once()


def test_upload_audio_too_large(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    job = create_job(env)

    async def _case():
        async with env.session_factory() as db:
            return await api_routes.upload_audio.__wrapped__(
                request=DummyRequest(
                    form=DummyForm(file=DummyUpload("audio.wav", VALID_WAV + b"x" * (50 * 1024 * 1024)))
                ),
                job_id=str(job.id),
                user=env.verified_user,
                db=db,
            )

    with pytest.raises(HTTPException) as exc:
        run(_case())
    assert exc.value.status_code == 400


def test_upload_audio_no_file(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    job = create_job(env)

    async def _case():
        async with env.session_factory() as db:
            return await api_routes.upload_audio.__wrapped__(
                request=DummyRequest(),
                job_id=str(job.id),
                user=env.verified_user,
                db=db,
            )

    with pytest.raises(HTTPException) as exc:
        run(_case())
    assert exc.value.status_code == 400


def test_upload_audio_validates_format(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    job = create_job(env)
    monkeypatch.setattr(
        "app.services.custom_audio_provider.validate_audio_file",
        lambda _path: (_ for _ in ()).throw(ValueError("Formato de áudio não reconhecido")),
    )

    async def _case():
        async with env.session_factory() as db:
            return await api_routes.upload_audio.__wrapped__(
                request=DummyRequest(form=DummyForm(file=DummyUpload("audio.wav", VALID_WAV))),
                job_id=str(job.id),
                user=env.verified_user,
                db=db,
            )

    with pytest.raises(HTTPException) as exc:
        run(_case())
    assert exc.value.status_code == 400
    assert "Formato de áudio não reconhecido" in exc.value.detail


def test_upload_audio_unauthenticated(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)

    async def _case():
        async with env.session_factory() as db:
            return await get_current_user(
                request=_invalid_bearer_request(),
                credentials=HTTPAuthorizationCredentials(scheme="Bearer", credentials="invalid"),
                db=db,
            )

    with pytest.raises(HTTPException) as exc:
        run(_case())
    assert exc.value.status_code == 401


def test_generate_with_edge_costs_1_credit(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    monkeypatch.setattr(api_routes.settings, "DISK_RESERVE_BYTES", 0)
    monkeypatch.setattr(api_routes.settings, "JOB_DISK_HEADROOM_BYTES", 0)
    kick = Mock()
    monkeypatch.setattr(api_routes.kick_job_dispatch, "apply_async", kick)

    async def _case():
        async with env.session_factory() as db:
            before = (await db.get(User, env.verified_user.id)).credits
            response = await api_routes.generate.__wrapped__(
                request=DummyRequest(),
                req=GenerateRequest(
                    topic="Tema valido para video edge provider",
                    style="educational",
                    duration_target=45,
                    voice_provider="edge",
                ),
                user=env.verified_user,
                db=db,
            )
            after = (await db.get(User, env.verified_user.id)).credits
            dispatch = (
                await db.execute(select(JobDispatch).where(JobDispatch.job_id == response["job_id"]))
            ).scalar_one()
            return before, after, response, dispatch

    before, after, response, dispatch = run(_case())
    assert response["credit_cost"] == 1
    assert before - after == 1
    assert dispatch.debited_credits == 1
    assert dispatch.payload["voice_provider"] == "edge"
    assert dispatch.state == "pending"
    kick.assert_called_once()


def test_generate_with_elevenlabs_costs_2_credits(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    monkeypatch.setattr(api_routes.settings, "DISK_RESERVE_BYTES", 0)
    monkeypatch.setattr(api_routes.settings, "JOB_DISK_HEADROOM_BYTES", 0)
    kick = Mock()
    monkeypatch.setattr(api_routes.kick_job_dispatch, "apply_async", kick)

    async def _case():
        async with env.session_factory() as db:
            before = (await db.get(User, env.verified_user.id)).credits
            response = await api_routes.generate.__wrapped__(
                request=DummyRequest(),
                req=GenerateRequest(
                    topic="Tema valido para video premium elevenlabs",
                    style="educational",
                    duration_target=45,
                    voice_provider="elevenlabs",
                    voice_config={"voice_id": "el_123"},
                ),
                user=env.verified_user,
                db=db,
            )
            after = (await db.get(User, env.verified_user.id)).credits
            dispatch = (
                await db.execute(select(JobDispatch).where(JobDispatch.job_id == response["job_id"]))
            ).scalar_one()
            return before, after, response, dispatch

    before, after, response, dispatch = run(_case())
    assert response["credit_cost"] == 2
    assert before - after == 2
    assert dispatch.debited_credits == 2
    assert dispatch.payload["voice_provider"] == "elevenlabs"
    assert dispatch.state == "pending"
    kick.assert_called_once()


def test_generate_with_elevenlabs_insufficient_credits(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    monkeypatch.setattr(api_routes.settings, "DISK_RESERVE_BYTES", 0)
    monkeypatch.setattr(api_routes.settings, "JOB_DISK_HEADROOM_BYTES", 0)

    async def _case():
        async with env.session_factory() as db:
            user = await db.get(User, env.verified_user.id)
            user.credits = 1
            await db.commit()
            return await api_routes.generate.__wrapped__(
                request=DummyRequest(),
                req=GenerateRequest(
                    topic="Tema valido para video premium elevenlabs",
                    style="educational",
                    duration_target=45,
                    voice_provider="elevenlabs",
                    voice_config={"voice_id": "el_123"},
                ),
                user=env.verified_user,
                db=db,
            )

    with pytest.raises(HTTPException) as exc:
        run(_case())
    assert exc.value.status_code == 402


def test_generate_persists_voice_config_in_dispatch_outbox(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    monkeypatch.setattr(api_routes.settings, "DISK_RESERVE_BYTES", 0)
    monkeypatch.setattr(api_routes.settings, "JOB_DISK_HEADROOM_BYTES", 0)
    kick = Mock()
    monkeypatch.setattr(api_routes.kick_job_dispatch, "apply_async", kick)

    async def _case():
        async with env.session_factory() as db:
            response = await api_routes.generate.__wrapped__(
                request=DummyRequest(),
                req=GenerateRequest(
                    topic="Tema valido para video premium elevenlabs",
                    style="educational",
                    duration_target=45,
                    voice_provider="elevenlabs",
                    voice_config={"voice_id": "el_abc123"},
                ),
                user=env.verified_user,
                db=db,
            )
            dispatch = (
                await db.execute(select(JobDispatch).where(JobDispatch.job_id == response["job_id"]))
            ).scalar_one()
            return response, dispatch

    response, dispatch = run(_case())
    assert dispatch.payload["voice_provider"] == "elevenlabs"
    assert dispatch.payload["voice_config"] == {"voice_id": "el_abc123"}
    assert dispatch.state == "pending"
    assert response["status"] == "queued"
    kick.assert_called_once()


def test_generate_backwards_compatible(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    monkeypatch.setattr(api_routes.settings, "DISK_RESERVE_BYTES", 0)
    monkeypatch.setattr(api_routes.settings, "JOB_DISK_HEADROOM_BYTES", 0)
    kick = Mock()
    monkeypatch.setattr(api_routes.kick_job_dispatch, "apply_async", kick)

    async def _case():
        async with env.session_factory() as db:
            before = (await db.get(User, env.verified_user.id)).credits
            response = await api_routes.generate.__wrapped__(
                request=DummyRequest(),
                req=GenerateRequest(
                    topic="Tema valido para fluxo antigo compatível", style="educational", duration_target=45
                ),
                user=env.verified_user,
                db=db,
            )
            after = (await db.get(User, env.verified_user.id)).credits
            job = await db.get(Job, response["job_id"])
            dispatch = (await db.execute(select(JobDispatch).where(JobDispatch.job_id == job.id))).scalar_one()
            return before, after, response, job, dispatch

    before, after, response, job, dispatch = run(_case())
    assert response["credit_cost"] == 1
    assert job.voice_provider == "edge"
    assert before - after == 1
    assert dispatch.payload["voice_provider"] == "edge"
    assert dispatch.state == "pending"
    kick.assert_called_once()


def test_regenerate_tts_with_edge(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    job = create_job(env, script={"narration": "texto original", "scenes": []})
    job_dir = env.storage_dir / "jobs" / str(job.id)
    job_dir.mkdir(parents=True)
    (job_dir / "script.json").write_text(json.dumps({"narration": "texto original", "scenes": []}))
    synth_mock = AsyncMock(return_value=str(job_dir / "narration.wav"))
    monkeypatch.setattr("app.services.tts.synthesize_narration_async", synth_mock)
    monkeypatch.setattr("app.services.transcriber.transcribe_with_timestamps", lambda _path: [{"word": "ola"}])

    async def _case():
        async with env.session_factory() as db:
            return await api_routes.regenerate_tts(
                job_id=str(job.id),
                req=RegenerateTTSRequest(voice_provider="edge", voice_id="pt-BR-AntonioNeural"),
                user=env.verified_user,
                db=db,
            )

    payload = run(_case())
    assert payload["audio_url"].split("?")[0].endswith("/narration.wav")
    synth_mock.assert_awaited_once()


def test_regenerate_tts_with_elevenlabs(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    job = create_job(env, script={"narration": "texto original", "scenes": []})
    job_dir = env.storage_dir / "jobs" / str(job.id)
    job_dir.mkdir(parents=True)
    (job_dir / "script.json").write_text(json.dumps({"narration": "texto original", "scenes": []}))
    synth_mock = AsyncMock(return_value=job_dir / "narration.wav")
    monkeypatch.setattr("app.api.routes.settings.ELEVENLABS_API_KEY", "test-key")
    monkeypatch.setattr("app.services.elevenlabs_provider.ElevenLabsProvider.synthesize", synth_mock)
    monkeypatch.setattr("app.services.transcriber.transcribe_with_timestamps", lambda _path: [{"word": "ola"}])

    async def _case():
        async with env.session_factory() as db:
            return await api_routes.regenerate_tts(
                job_id=str(job.id),
                req=RegenerateTTSRequest(voice_provider="elevenlabs", voice_id="el_123"),
                user=env.verified_user,
                db=db,
            )

    payload = run(_case())
    assert payload["audio_url"].split("?")[0].endswith("/narration.wav")
    synth_mock.assert_awaited_once()


# --- Cobranca de credito em endpoints pagos do editor (anti-abuso) ---


def test_clone_voice_debits_credits(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    monkeypatch.setattr("app.api.routes.settings.ELEVENLABS_API_KEY", "test-key")
    monkeypatch.setattr(
        "app.services.elevenlabs_provider.ElevenLabsProvider.clone_voice", AsyncMock(return_value="cloned_voice_1")
    )

    async def _case():
        async with env.session_factory() as db:
            before = (await db.get(User, env.verified_user.id)).credits
            await api_routes.clone_voice.__wrapped__(
                request=DummyRequest(
                    form=DummyForm(
                        files=[DummyUpload("sample.wav", VALID_WAV)],
                        fields={"name": "Minha voz", "description": "Amostra"},
                    )
                ),
                user=env.verified_user,
                db=db,
            )
            after = (await db.get(User, env.verified_user.id)).credits
            return before, after

    before, after = run(_case())
    assert before - after == 5  # CREDIT_COST_VOICE_CLONE


def test_clone_voice_insufficient_credits_blocks_api(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    monkeypatch.setattr("app.api.routes.settings.ELEVENLABS_API_KEY", "test-key")
    clone_mock = AsyncMock(return_value="cloned_voice_1")
    monkeypatch.setattr("app.services.elevenlabs_provider.ElevenLabsProvider.clone_voice", clone_mock)

    async def _case():
        async with env.session_factory() as db:
            user = await db.get(User, env.verified_user.id)
            user.credits = 1
            await db.commit()
            return await api_routes.clone_voice.__wrapped__(
                request=DummyRequest(
                    form=DummyForm(
                        files=[DummyUpload("sample.wav", VALID_WAV)],
                        fields={"name": "Minha voz", "description": "Amostra"},
                    )
                ),
                user=env.verified_user,
                db=db,
            )

    with pytest.raises(HTTPException) as exc:
        run(_case())
    assert exc.value.status_code == 402
    clone_mock.assert_not_awaited()  # nao gasta API paga sem credito


def test_clone_voice_refunds_on_api_failure(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    monkeypatch.setattr("app.api.routes.settings.ELEVENLABS_API_KEY", "test-key")
    monkeypatch.setattr(
        "app.services.elevenlabs_provider.ElevenLabsProvider.clone_voice",
        AsyncMock(side_effect=RuntimeError("ElevenLabs down")),
    )

    async def _case():
        async with env.session_factory() as db:
            before = (await db.get(User, env.verified_user.id)).credits
            try:
                await api_routes.clone_voice.__wrapped__(
                    request=DummyRequest(
                        form=DummyForm(
                            files=[DummyUpload("sample.wav", VALID_WAV)],
                            fields={"name": "Minha voz", "description": "Amostra"},
                        )
                    ),
                    user=env.verified_user,
                    db=db,
                )
            except HTTPException:
                pass
            after = (await db.get(User, env.verified_user.id)).credits
            return before, after

    before, after = run(_case())
    assert before == after  # credito devolvido apos falha da API


def test_design_voice_debits_credits(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "app.services.elevenlabs_provider.ElevenLabsProvider.design_voice",
        AsyncMock(return_value="designed_voice_1"),
    )

    async def _case():
        async with env.session_factory() as db:
            before = (await db.get(User, env.verified_user.id)).credits
            await api_routes.design_voice.__wrapped__(
                request=DummyRequest(),
                req=VoiceDesignRequest(name="Narrador", description="narrador grave e misterioso para teste"),
                user=env.verified_user,
                db=db,
            )
            after = (await db.get(User, env.verified_user.id)).credits
            return before, after

    before, after = run(_case())
    assert before - after == 5  # CREDIT_COST_VOICE_DESIGN


def test_design_voice_insufficient_credits_blocks_api(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    design_mock = AsyncMock(return_value="designed_voice_1")
    monkeypatch.setattr("app.services.elevenlabs_provider.ElevenLabsProvider.design_voice", design_mock)

    async def _case():
        async with env.session_factory() as db:
            user = await db.get(User, env.verified_user.id)
            user.credits = 1
            await db.commit()
            return await api_routes.design_voice.__wrapped__(
                request=DummyRequest(),
                req=VoiceDesignRequest(name="Narrador", description="narrador grave e misterioso para teste"),
                user=env.verified_user,
                db=db,
            )

    with pytest.raises(HTTPException) as exc:
        run(_case())
    assert exc.value.status_code == 402
    design_mock.assert_not_awaited()


def test_regenerate_tts_elevenlabs_debits_credits(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    job = create_job(env, script={"narration": "texto original", "scenes": []})
    job_dir = env.storage_dir / "jobs" / str(job.id)
    job_dir.mkdir(parents=True)
    (job_dir / "script.json").write_text(json.dumps({"narration": "texto original", "scenes": []}))
    synth_mock = AsyncMock(return_value=job_dir / "narration.wav")
    monkeypatch.setattr("app.api.routes.settings.ELEVENLABS_API_KEY", "test-key")
    monkeypatch.setattr("app.services.elevenlabs_provider.ElevenLabsProvider.synthesize", synth_mock)
    monkeypatch.setattr("app.services.transcriber.transcribe_with_timestamps", lambda _path: [{"word": "ola"}])

    async def _case():
        async with env.session_factory() as db:
            before = (await db.get(User, env.verified_user.id)).credits
            await api_routes.regenerate_tts(
                job_id=str(job.id),
                req=RegenerateTTSRequest(voice_provider="elevenlabs", voice_id="el_123"),
                user=env.verified_user,
                db=db,
            )
            after = (await db.get(User, env.verified_user.id)).credits
            return before, after

    before, after = run(_case())
    assert before - after == 2  # CREDIT_COST_ELEVENLABS


def test_regenerate_tts_edge_is_free(tmp_path, monkeypatch):
    env = create_test_env(tmp_path, monkeypatch)
    job = create_job(env, script={"narration": "texto original", "scenes": []})
    job_dir = env.storage_dir / "jobs" / str(job.id)
    job_dir.mkdir(parents=True)
    (job_dir / "script.json").write_text(json.dumps({"narration": "texto original", "scenes": []}))
    monkeypatch.setattr(
        "app.services.tts.synthesize_narration_async", AsyncMock(return_value=str(job_dir / "narration.wav"))
    )
    monkeypatch.setattr("app.services.transcriber.transcribe_with_timestamps", lambda _path: [{"word": "ola"}])

    async def _case():
        async with env.session_factory() as db:
            before = (await db.get(User, env.verified_user.id)).credits
            await api_routes.regenerate_tts(
                job_id=str(job.id),
                req=RegenerateTTSRequest(voice_provider="edge", voice_id="pt-BR-AntonioNeural"),
                user=env.verified_user,
                db=db,
            )
            after = (await db.get(User, env.verified_user.id)).credits
            return before, after

    before, after = run(_case())
    assert before == after  # Edge e gratuito, nao debita
