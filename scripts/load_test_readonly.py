"""Read-only 100-user load gate for the public always-on stack.

The harness intentionally issues only GET requests. It is suitable for production
smokes because it cannot create users, debit credits, enqueue renders, or mutate
business data. A formal gate uses 60 seconds of ramp and 10 minutes of hold; short
runs are useful while tuning the notebook.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import re
import statistics
import time
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable
from urllib.parse import urlsplit

import httpx


@dataclass(frozen=True)
class Target:
    name: str
    url: str
    expected_status: int = 200


@dataclass(frozen=True)
class Sample:
    target: str
    latency_ms: float
    status_code: int
    ok: bool
    error: str | None = None


def percentile(values: Iterable[float], quantile: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    rank = max(1, math.ceil(len(ordered) * quantile))
    return round(ordered[min(rank - 1, len(ordered) - 1)], 2)


def summarize(samples: list[Sample]) -> dict[str, object]:
    latencies = [sample.latency_ms for sample in samples]
    failures = [sample for sample in samples if not sample.ok]
    by_target: dict[str, list[Sample]] = defaultdict(list)
    for sample in samples:
        by_target[sample.target].append(sample)

    def group_summary(group: list[Sample]) -> dict[str, object]:
        group_latencies = [sample.latency_ms for sample in group]
        group_failures = sum(not sample.ok for sample in group)
        return {
            "requests": len(group),
            "errors": group_failures,
            "error_rate_percent": round(group_failures * 100 / max(1, len(group)), 3),
            "latency_ms": {
                "mean": round(statistics.fmean(group_latencies), 2) if group_latencies else 0.0,
                "p50": percentile(group_latencies, 0.50),
                "p95": percentile(group_latencies, 0.95),
                "p99": percentile(group_latencies, 0.99),
                "max": round(max(group_latencies), 2) if group_latencies else 0.0,
            },
        }

    return {
        **group_summary(samples),
        "failure_kinds": dict(
            sorted(
                (kind, sum(sample.error == kind for sample in failures))
                for kind in {sample.error or f"http_{sample.status_code}" for sample in failures}
            )
        ),
        "targets": {name: group_summary(group) for name, group in sorted(by_target.items())},
        "latency_samples": len(latencies),
    }


def gate_passed(
    summary: dict[str, object],
    *,
    max_error_rate_percent: float,
    max_p95_ms: float,
    max_p99_ms: float,
) -> bool:
    latency = summary["latency_ms"]
    assert isinstance(latency, dict)
    aggregate_passed = (
        int(summary["requests"]) > 0
        and float(summary["error_rate_percent"]) < max_error_rate_percent
        and float(latency["p95"]) <= max_p95_ms
        and float(latency["p99"]) <= max_p99_ms
    )
    targets = summary.get("targets", {})
    assert isinstance(targets, dict)
    return aggregate_passed and all(
        gate_passed(
            target_summary,
            max_error_rate_percent=max_error_rate_percent,
            max_p95_ms=max_p95_ms,
            max_p99_ms=max_p99_ms,
        )
        for target_summary in targets.values()
    )


async def run_load(
    targets: list[Target],
    *,
    headers: dict[str, str] | None = None,
    bearer_tokens: list[str] | None = None,
    users: int,
    ramp_seconds: float,
    hold_seconds: float,
    think_seconds: float,
    timeout_seconds: float,
) -> list[Sample]:
    samples: list[Sample] = []
    started = time.perf_counter()
    deadline = started + ramp_seconds + hold_seconds
    timeout = httpx.Timeout(timeout_seconds)

    async def virtual_user(index: int) -> None:
        user_headers = {"User-Agent": "ClipIA-ReadOnly-LoadGate/1.0", **(headers or {})}
        if bearer_tokens:
            user_headers["Authorization"] = f"Bearer {bearer_tokens[index % len(bearer_tokens)]}"
        # One client/cookie jar and a small keep-alive pool per VU model
        # independent browser sessions instead of one globally warmed session.
        async with httpx.AsyncClient(
            follow_redirects=True,
            http2=True,
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
            timeout=timeout,
            headers=user_headers,
        ) as client:
            if users > 1 and ramp_seconds > 0:
                await asyncio.sleep(ramp_seconds * index / (users - 1))
            rng = random.Random(index)
            request_number = 0
            while time.perf_counter() < deadline:
                target = targets[(index + request_number) % len(targets)]
                request_number += 1
                request_started = time.perf_counter()
                status_code = 0
                error: str | None = None
                try:
                    response = await client.get(target.url)
                    status_code = response.status_code
                    await response.aread()
                    ok = status_code == target.expected_status
                    if not ok:
                        error = f"http_{status_code}"
                except httpx.TimeoutException:
                    ok = False
                    error = "timeout"
                except httpx.HTTPError as exc:
                    ok = False
                    error = type(exc).__name__
                samples.append(
                    Sample(
                        target=target.name,
                        latency_ms=round((time.perf_counter() - request_started) * 1000, 2),
                        status_code=status_code,
                        ok=ok,
                        error=error,
                    )
                )
                if think_seconds > 0:
                    await asyncio.sleep(think_seconds * rng.uniform(0.8, 1.2))

    await asyncio.gather(*(virtual_user(index) for index in range(users)))
    return samples


def parse_target(raw: str) -> Target:
    name, separator, url = raw.partition("=")
    if not separator or not name.strip() or not url.strip():
        raise argparse.ArgumentTypeError("target must use NAME=URL")
    parsed = urlsplit(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise argparse.ArgumentTypeError("target URL must be absolute HTTP(S)")
    return Target(name=name.strip(), url=url.strip())


def parse_header(raw: str) -> tuple[str, str]:
    name, separator, value = raw.partition("=")
    name = name.strip()
    value = value.strip()
    if not separator or not name or not value or any(char in raw for char in "\r\n"):
        raise argparse.ArgumentTypeError("header must use NAME=VALUE without newlines")
    if name.lower() in {"host", "content-length"}:
        raise argparse.ArgumentTypeError("host and content-length headers are managed by the client")
    return name, value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", action="append", type=parse_target, required=True, dest="targets")
    parser.add_argument(
        "--header",
        action="append",
        type=parse_header,
        default=[],
        dest="headers",
        help="Optional NAME=VALUE header. Values are never written to the report.",
    )
    parser.add_argument(
        "--bearer-env",
        help="Read a bearer token from this environment variable (safer than command-line history).",
    )
    parser.add_argument(
        "--bearer-file",
        help="Read one bearer token per line and assign identities round-robin to virtual users.",
    )
    parser.add_argument("--users", type=int, default=100)
    parser.add_argument("--ramp-seconds", type=float, default=60.0)
    parser.add_argument("--hold-seconds", type=float, default=600.0)
    # Mirrors the 8-10 s dashboard polling cadence: 100 concurrent sessions,
    # not an artificial 100 requests per second from one load generator.
    parser.add_argument("--think-seconds", type=float, default=8.0)
    parser.add_argument("--timeout-seconds", type=float, default=10.0)
    parser.add_argument("--max-error-rate-percent", type=float, default=1.0)
    parser.add_argument("--max-p95-ms", type=float, default=750.0)
    parser.add_argument("--max-p99-ms", type=float, default=1500.0)
    return parser


async def async_main(args: argparse.Namespace) -> int:
    if args.users < 1 or args.users > 1000:
        raise SystemExit("--users must be between 1 and 1000")
    headers = dict(args.headers)
    if args.bearer_env and args.bearer_file:
        raise SystemExit("use only one of --bearer-env or --bearer-file")
    bearer_tokens: list[str] = []
    if args.bearer_env:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", args.bearer_env):
            raise SystemExit("--bearer-env must be a valid environment variable name")
        bearer = os.environ.get(args.bearer_env, "").strip()
        if not bearer:
            raise SystemExit(f"environment variable {args.bearer_env} is empty")
        bearer_tokens = [bearer]
    elif args.bearer_file:
        bearer_path = Path(args.bearer_file).expanduser().resolve()
        bearer_tokens = [line.strip() for line in bearer_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        if not bearer_tokens:
            raise SystemExit("--bearer-file contains no tokens")
    if bearer_tokens:
        if any(name.lower() == "authorization" for name in headers):
            raise SystemExit("Authorization cannot be configured twice")
        configured_header_names = sorted([*headers, "Authorization"])
    else:
        configured_header_names = sorted(headers)
    origins = {(urlsplit(target.url).scheme, urlsplit(target.url).netloc) for target in args.targets}
    if (headers or bearer_tokens) and len(origins) != 1:
        raise SystemExit("authenticated headers require all targets to use one origin")
    samples = await run_load(
        args.targets,
        headers=headers,
        bearer_tokens=bearer_tokens,
        users=args.users,
        ramp_seconds=max(0.0, args.ramp_seconds),
        hold_seconds=max(0.1, args.hold_seconds),
        think_seconds=max(0.0, args.think_seconds),
        timeout_seconds=max(0.1, args.timeout_seconds),
    )
    report = summarize(samples)
    passed = gate_passed(
        report,
        max_error_rate_percent=args.max_error_rate_percent,
        max_p95_ms=args.max_p95_ms,
        max_p99_ms=args.max_p99_ms,
    )
    output = {
        "status": "passed" if passed else "failed",
        "read_only": True,
        "users": args.users,
        "ramp_seconds": args.ramp_seconds,
        "hold_seconds": args.hold_seconds,
        "targets_configured": [asdict(target) for target in args.targets],
        "configured_header_names": configured_header_names,
        "auth_identities": len(bearer_tokens),
        "thresholds": {
            "max_error_rate_percent": args.max_error_rate_percent,
            "max_p95_ms": args.max_p95_ms,
            "max_p99_ms": args.max_p99_ms,
        },
        "results": report,
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0 if passed else 1


def main() -> int:
    return asyncio.run(async_main(build_parser().parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
