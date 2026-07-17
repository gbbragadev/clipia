import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "load_test_readonly.py"
SPEC = importlib.util.spec_from_file_location("load_test_readonly", SCRIPT)
assert SPEC and SPEC.loader
load_test = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = load_test
SPEC.loader.exec_module(load_test)


def test_percentile_uses_nearest_rank() -> None:
    assert load_test.percentile(range(1, 101), 0.95) == 95
    assert load_test.percentile([], 0.95) == 0


def test_summary_and_gate_reject_one_percent_error_boundary() -> None:
    samples = [load_test.Sample("api", 100.0, 200, True) for _ in range(99)]
    samples.append(load_test.Sample("api", 200.0, 503, False, "http_503"))

    report = load_test.summarize(samples)

    assert report["requests"] == 100
    assert report["error_rate_percent"] == 1.0
    assert report["failure_kinds"] == {"http_503": 1}
    assert not load_test.gate_passed(
        report,
        max_error_rate_percent=1.0,
        max_p95_ms=750,
        max_p99_ms=1500,
    )


def test_gate_accepts_fast_error_free_samples() -> None:
    report = load_test.summarize([load_test.Sample("landing", 120.0, 200, True) for _ in range(100)])

    assert load_test.gate_passed(
        report,
        max_error_rate_percent=1.0,
        max_p95_ms=750,
        max_p99_ms=1500,
    )


def test_gate_rejects_when_one_target_breaches_even_if_aggregate_passes() -> None:
    samples = [load_test.Sample("landing", 100.0, 200, True) for _ in range(100)]
    samples.extend(load_test.Sample("health", 100.0, 200, True) for _ in range(99))
    samples.append(load_test.Sample("health", 100.0, 503, False, "http_503"))

    report = load_test.summarize(samples)
    assert report["error_rate_percent"] == 0.5
    assert not load_test.gate_passed(
        report,
        max_error_rate_percent=1.0,
        max_p95_ms=750,
        max_p99_ms=1500,
    )


def test_default_cadence_models_concurrent_sessions_not_one_hundred_rps() -> None:
    args = load_test.build_parser().parse_args(["--target", "health=https://clipia.example/health"])

    assert args.users == 100
    assert args.think_seconds == 8.0


@pytest.mark.parametrize("raw", ["missing-separator", "x=ftp://example.com", "=https://example.com"])
def test_target_parser_rejects_non_http_or_incomplete_targets(raw: str) -> None:
    with pytest.raises(Exception):
        load_test.parse_target(raw)


def test_script_contains_no_mutating_http_method() -> None:
    source = SCRIPT.read_text(encoding="utf-8")

    assert "client.get(" in source
    for method in ("client.post(", "client.put(", "client.patch(", "client.delete("):
        assert method not in source


def test_optional_auth_header_is_parsed_but_report_contract_never_mentions_its_value() -> None:
    assert load_test.parse_header("Authorization=Bearer top-secret") == (
        "Authorization",
        "Bearer top-secret",
    )
    args = load_test.build_parser().parse_args(
        [
            "--target",
            "jobs=https://clipia.example/api/v1/jobs",
            "--header",
            "Authorization=Bearer top-secret",
        ]
    )

    report_shape = {
        "configured_header_names": sorted(dict(args.headers)),
        "targets_configured": [load_test.asdict(target) for target in args.targets],
    }
    assert "top-secret" not in json.dumps(report_shape)


def test_bearer_env_option_does_not_require_token_on_the_command_line(monkeypatch) -> None:
    monkeypatch.setenv("CLIPIA_LOAD_BEARER", "top-secret")
    args = load_test.build_parser().parse_args(
        [
            "--target",
            "jobs=https://clipia.example/api/v1/jobs",
            "--bearer-env",
            "CLIPIA_LOAD_BEARER",
            "--hold-seconds",
            "0.1",
        ]
    )

    assert args.bearer_env == "CLIPIA_LOAD_BEARER"
    assert "top-secret" not in repr(args)


def test_bearer_file_supports_independent_load_identities(tmp_path) -> None:
    token_file = tmp_path / "tokens.txt"
    token_file.write_text("token-one\ntoken-two\n", encoding="utf-8")
    args = load_test.build_parser().parse_args(
        [
            "--target",
            "jobs=https://clipia.example/api/v1/jobs",
            "--bearer-file",
            str(token_file),
        ]
    )

    assert args.bearer_file == str(token_file)
    source = SCRIPT.read_text(encoding="utf-8")
    assert "One client/cookie jar" in source
    assert "bearer_tokens[index % len(bearer_tokens)]" in source


@pytest.mark.parametrize("raw", ["Host=evil.example", "X-Test=line\r\nInjected=yes", "missing"])
def test_header_parser_rejects_unsafe_or_incomplete_headers(raw: str) -> None:
    with pytest.raises(Exception):
        load_test.parse_header(raw)
