"""Structural tests for GitHub Actions workflows, Node 26 LTS upgrade, and hardening."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

WORKFLOW_FILES = (
    "ingest-refresh.yml",
    "cause-list-refresh.yml",
    "ci.yml",
    "security.yml",
    "nightly-evals.yml",
)


def _load_workflow(name: str) -> tuple[str, dict[str, Any]]:
    path = WORKFLOWS_DIR / name
    assert path.is_file(), f"Missing workflow file: {path}"
    raw = path.read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw)
    assert isinstance(parsed, dict), f"Workflow {name} did not parse to a YAML mapping"
    return raw, parsed


def _iter_steps(parsed: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    steps: list[tuple[str, dict[str, Any]]] = []
    for job_id, job in (parsed.get("jobs") or {}).items():
        for step in job.get("steps") or []:
            if isinstance(step, dict):
                steps.append((str(job_id), step))
    return steps


def _get_on_block(parsed: dict[str, Any]) -> dict[str, Any]:
    raw_map: dict[Any, Any] = parsed
    on_block = raw_map.get("on") if "on" in raw_map else raw_map.get(True)
    assert isinstance(on_block, dict)
    return on_block


# ---------------------------------------------------------------------------
# 1. Node 24 GitHub Actions across all workflows
# ---------------------------------------------------------------------------


def test_all_workflows_parse_and_use_node24_actions() -> None:
    expected_setup_uv = "astral-sh/setup-uv@v10.4.2"

    for wf_name in WORKFLOW_FILES:
        raw, parsed = _load_workflow(wf_name)
        assert "actions/checkout@v4" not in raw, f"{wf_name} still uses actions/checkout@v4"
        assert "astral-sh/setup-uv@v6" not in raw, f"{wf_name} still uses setup-uv@v6"
        assert "actions/cache@v4" not in raw, f"{wf_name} still uses actions/cache@v4"
        assert "actions/upload-artifact@v4" not in raw, f"{wf_name} still uses upload-artifact@v4"
        assert "gitleaks/gitleaks-action@v2" not in raw, f"{wf_name} still uses gitleaks-action@v2"

        for job_id, step in _iter_steps(parsed):
            uses = str(step.get("uses", ""))
            if not uses:
                continue
            if uses.startswith("actions/checkout@"):
                assert uses == "actions/checkout@v7", f"{wf_name}:{job_id} -> {uses}"
            elif uses.startswith("astral-sh/setup-uv@"):
                assert uses == expected_setup_uv, (
                    f"{wf_name}:{job_id} must pin exact {expected_setup_uv}, got {uses}"
                )
                with_cfg = step.get("with") or {}
                if with_cfg.get("enable-cache") is True:
                    assert with_cfg.get("prune-cache") is True, (
                        f"{wf_name}:{job_id} enables uv cache without prune-cache: true"
                    )
            elif uses.startswith("actions/cache"):
                assert uses in {"actions/cache/restore@v6", "actions/cache/save@v6"}, (
                    f"{wf_name}:{job_id} -> {uses}"
                )
            elif uses.startswith("actions/upload-artifact@"):
                assert uses == "actions/upload-artifact@v7", f"{wf_name}:{job_id} -> {uses}"
            elif uses.startswith("gitleaks/gitleaks-action@"):
                assert uses == "gitleaks/gitleaks-action@v3", f"{wf_name}:{job_id} -> {uses}"


def test_ingest_refresh_checkout_disables_persist_credentials() -> None:
    _, parsed = _load_workflow("ingest-refresh.yml")
    checkout_steps = [
        step
        for _, step in _iter_steps(parsed)
        if str(step.get("uses", "")).startswith("actions/checkout@")
    ]
    assert checkout_steps
    for step in checkout_steps:
        with_cfg = step.get("with") or {}
        assert with_cfg.get("persist-credentials") is False


# ---------------------------------------------------------------------------
# 2. Node.js 26 LTS upgrade across workflows, Docker, package.json, and docs
# ---------------------------------------------------------------------------


def test_ci_and_security_use_node_26() -> None:
    _, ci_yml = _load_workflow("ci.yml")
    ci_node_steps = [
        step
        for _, step in _iter_steps(ci_yml)
        if str(step.get("uses", "")).startswith("actions/setup-node@")
    ]
    assert ci_node_steps
    for step in ci_node_steps:
        assert (step.get("with") or {}).get("node-version") == "26"

    _, sec_yml = _load_workflow("security.yml")
    sec_node_steps = [
        step
        for _, step in _iter_steps(sec_yml)
        if str(step.get("uses", "")).startswith("actions/setup-node@")
    ]
    assert sec_node_steps
    for step in sec_node_steps:
        assert (step.get("with") or {}).get("node-version") == "26"


def test_dockerfile_web_package_json_and_docs_upgraded_from_node_20() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    expected_from = (
        "FROM node:26-alpine@sha256:"
        "25872ce423ce85ce4998f8add762111cafba01acd22447fb776e30ec0b11938b AS web-builder"
    )
    assert expected_from in dockerfile
    assert "node:26-alpine" in dockerfile
    assert "node:20-alpine" not in dockerfile

    pkg = json.loads((REPO_ROOT / "web" / "package.json").read_text(encoding="utf-8"))
    assert pkg.get("engines", {}).get("node") == ">=22.0.0"

    for rel in (".railway/railway.ts", "docker-compose.yml", "CONTRIBUTING.md"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "Node 20" not in text, f"{rel} still references Node 20"
        assert "Node.js 20" not in text, f"{rel} still references Node.js 20"
        assert "Node 26" in text or "Node.js 26" in text, f"{rel} should document Node 26"


# ---------------------------------------------------------------------------
# 3. Hardened ingest-refresh.yml (Approach A + retries + telemetry)
# ---------------------------------------------------------------------------


def test_ingest_refresh_hardening_structure() -> None:
    raw, parsed = _load_workflow("ingest-refresh.yml")
    on_block = _get_on_block(parsed)
    assert on_block["schedule"] == [{"cron": "23 21 * * *"}]

    refresh_job = parsed["jobs"]["refresh"]
    assert int(refresh_job["timeout-minutes"]) >= 200
    job_env = refresh_job.get("env") or {}
    assert job_env.get("PYTHONUNBUFFERED") == "1"
    assert job_env.get("NYAYA_DUCKDB_MEMORY_LIMIT") == "8GB"
    assert job_env.get("NYAYA_INGEST_WORKERS") == "8"

    steps = refresh_job["steps"]
    by_id = {str(s["id"]): s for s in steps if isinstance(s, dict) and "id" in s}

    # Pre-flight disk cleanup & workspace selection
    all_runs = "\n".join(str(s.get("run", "")) for s in steps)
    for toolchain in (
        "/usr/share/dotnet",
        "/opt/ghc",
        "/usr/local/lib/android",
        "/opt/hostedtoolcache/CodeQL",
    ):
        assert toolchain in all_runs
    assert "/mnt/nyaya-ingest" in all_runs
    assert "NYAYA_WORK_DIR=" in all_runs
    assert "NYAYA_BUILD_DIR=" in all_runs
    assert "GITHUB_ENV" in all_runs
    assert "df -h" in all_runs
    assert "free -m" in all_runs

    # Safe cache restore / save
    restore_steps = [
        s for s in steps if str(s.get("uses", "")) == "actions/cache/restore@v6"
    ]
    save_steps = [
        s for s in steps if str(s.get("uses", "")) == "actions/cache/save@v6"
    ]
    assert len(restore_steps) == 1
    assert len(save_steps) == 1
    restore_step = restore_steps[0]
    save_step = save_steps[0]
    assert "dry_run != true" in str(restore_step.get("if", ""))
    expected_key = (
        "ingest-state-${{ inputs.tier || 'daily' }}-"
        "hc${{ inputs.hc_year_from || '2020' }}-${{ github.run_id }}"
    )
    assert (restore_step.get("with") or {}).get("key") == expected_key
    restore_keys = str((restore_step.get("with") or {}).get("restore-keys", ""))
    assert "ingest-state-${{ inputs.tier || 'daily' }}-hc${{ inputs.hc_year_from || '2020' }}-" in restore_keys
    assert "ingest-state-${{ inputs.tier || 'daily' }}-" in restore_keys

    save_if = str(save_step.get("if", ""))
    assert "inputs.dry_run != true" in save_if
    assert "steps.sync.outcome == 'success'" in save_if
    assert (save_step.get("with") or {}).get("key") == expected_key
    assert "ingest_state.sqlite" in all_runs

    # Fetch baseline manifest step
    assert "fetch-baseline" in raw
    assert "baseline-manifest.json" in raw

    # Split build steps with individual timeouts, strict shell, and required flags
    required_ids = (
        "sync",
        "build_sqlite",
        "build_lance",
        "build_parquet",
        "gate",
        "retrieval_eval",
        "publish",
    )
    for step_id in required_ids:
        assert step_id in by_id, f"Missing step id {step_id!r} in ingest-refresh.yml"
        step = by_id[step_id]
        assert int(step.get("timeout-minutes", 0)) > 0, f"Step {step_id} missing timeout-minutes"
        run_script = str(step.get("run", ""))
        assert "set -euo pipefail" in run_script, f"Step {step_id} missing set -euo pipefail"

    step_ids_in_order = [str(s["id"]) for s in steps if isinstance(s, dict) and "id" in s]
    assert step_ids_in_order.index("gate") < step_ids_in_order.index("retrieval_eval")
    assert step_ids_in_order.index("retrieval_eval") < step_ids_in_order.index("publish")

    assert int(by_id["sync"]["timeout-minutes"]) == 45
    assert "--summary-out" in str(by_id["sync"]["run"])
    assert "sync-summary.json" in str(by_id["sync"]["run"])

    assert int(by_id["build_sqlite"]["timeout-minutes"]) == 20
    assert "baseline-manifest.json" in str(by_id["build_sqlite"]["run"])

    assert int(by_id["build_lance"]["timeout-minutes"]) == 45
    lance_run = str(by_id["build_lance"]["run"])
    assert "--lance-tables" in lance_run
    assert "sc_chunks,hc_hot_chunks" in lance_run
    assert "--duckdb-memory-limit" in lance_run

    assert int(by_id["build_parquet"]["timeout-minutes"]) == 30
    pq_run = str(by_id["build_parquet"]["run"])
    assert "--duckdb-memory-limit" in pq_run
    assert "--datasets" in pq_run
    assert "supreme_court,high_court" in pq_run
    assert "--hc-year-from" in pq_run

    assert int(by_id["gate"]["timeout-minutes"]) == 20
    gate_run = str(by_id["gate"]["run"])
    assert "--strict" in gate_run
    assert "--delta-mode" in gate_run
    assert "--baseline-manifest" in gate_run
    assert "--lance-tables" in gate_run
    assert "gate-report.json" in gate_run

    eval_step = by_id["retrieval_eval"]
    assert int(eval_step["timeout-minutes"]) == 15
    assert "inputs.dry_run != true" in str(eval_step.get("if", ""))
    eval_run = str(eval_step["run"])
    assert "nyaya-core.sqlite" in eval_run
    assert 'eval/retrieval_eval.py --fixture "$NYAYA_BUILD_DIR"' in eval_run
    assert "retrieval-eval.txt" in eval_run

    assert int(by_id["publish"]["timeout-minutes"]) == 30
    pub_run = str(by_id["publish"]["run"])
    for secret_name in (
        "NYAYA_BUCKET_ENDPOINT",
        "NYAYA_BUCKET_NAME",
        "NYAYA_BUCKET_ACCESS_KEY_ID",
        "NYAYA_BUCKET_SECRET_ACCESS_KEY",
    ):
        assert secret_name in pub_run, f"publish step must validate {secret_name}"
    assert "--merge-baseline" in pub_run
    assert "--baseline-manifest" in pub_run
    assert "--delta-mode" in pub_run

    # Always-on summary + artifact upload
    assert "GITHUB_STEP_SUMMARY" in all_runs
    upload_steps = [
        s for s in steps if str(s.get("uses", "")) == "actions/upload-artifact@v7"
    ]
    assert len(upload_steps) == 1
    upload_step = upload_steps[0]
    assert "always()" in str(upload_step.get("if", ""))
    upload_paths = str((upload_step.get("with") or {}).get("path", ""))
    assert "OUTCOME_EVAL" in raw
    assert "${{ steps.retrieval_eval.outcome }}" in raw
    for artifact_name in (
        "gate-report.json",
        "gate-pass.json",
        "sync-summary.json",
        "retrieval-eval.txt",
    ):
        assert artifact_name in upload_paths


# ---------------------------------------------------------------------------
# 4. Hardened cause-list-refresh.yml
# ---------------------------------------------------------------------------


def test_cause_list_refresh_hardening_structure() -> None:
    _, parsed = _load_workflow("cause-list-refresh.yml")
    on_block = _get_on_block(parsed)
    assert on_block["schedule"] == [{"cron": "30 0 * * 1-6"}]

    job = parsed["jobs"]["refresh-cause-lists"]
    job_env = job.get("env") or {}
    assert job_env.get("PYTHONUNBUFFERED") == "1"

    runs = "\n".join(str(s.get("run", "")) for s in job["steps"])
    assert "set -euo pipefail" in runs
    for secret_name in (
        "NYAYA_BUCKET_ENDPOINT",
        "NYAYA_BUCKET_NAME",
        "NYAYA_BUCKET_ACCESS_KEY_ID",
        "NYAYA_BUCKET_SECRET_ACCESS_KEY",
    ):
        assert secret_name in runs, f"cause-list-refresh must validate {secret_name}"
    assert "GITHUB_STEP_SUMMARY" in runs
    assert "::warning::" in runs
    assert "total_entries" in runs
    assert "error_items" in runs
    assert 'INPUT_FIXTURE" = "true"' in runs


# ---------------------------------------------------------------------------
# 5. CI Matrix, Packaging Smoke, Release Gate, Nightly Evals & .railway TS
# ---------------------------------------------------------------------------


def test_ci_workflow_matrix_packaging_web_and_docker_e2e() -> None:
    _, ci_yml = _load_workflow("ci.yml")
    jobs = ci_yml["jobs"]

    python_runs = "\n".join(str(s.get("run", "")) for s in jobs["python"]["steps"])
    assert "uv run mypy nyaya/ eval/" in python_runs
    assert "uv run pytest -n auto --cov=nyaya" in python_runs
    assert "uv run python scripts/export_schemas.py --check" in python_runs

    matrix_job = jobs["python-matrix"]
    assert matrix_job["strategy"]["fail-fast"] is False
    includes = matrix_job["strategy"]["matrix"]["include"]
    pairs = {(item["os"], str(item["python-version"])) for item in includes}
    assert pairs == {
        ("ubuntu-latest", "3.11"),
        ("ubuntu-latest", "3.13"),
        ("windows-latest", "3.12"),
    }
    matrix_runs = "\n".join(str(s.get("run", "")) for s in matrix_job["steps"])
    assert "uv sync --extra http --extra ingest --dev" in matrix_runs
    assert 'uv run pytest -n auto -m "not slow"' in matrix_runs

    pkg_job = jobs["packaging-smoke"]
    assert pkg_job["runs-on"] == "ubuntu-latest"
    pkg_runs = "\n".join(str(s.get("run", "")) for s in pkg_job["steps"])
    assert "uv build" in pkg_runs
    assert "uv venv /tmp/pkg-smoke" in pkg_runs
    assert "dist/*.whl" in pkg_runs
    assert "/tmp/pkg-smoke/bin/nyaya-mcp" in pkg_runs
    assert "tools/list" in pkg_runs
    assert "len(tools) == 15" in pkg_runs

    web_runs = "\n".join(str(s.get("run", "")) for s in jobs["web"]["steps"])
    assert "npm run typecheck" in web_runs
    assert "npm run test:ui:coverage" in web_runs
    assert "../.railway" in web_runs
    assert "tsc -p tsconfig.json --noEmit" in web_runs

    docker_steps = jobs["docker"]["steps"]
    docker_runs = "\n".join(str(s.get("run", "")) for s in docker_steps)
    assert "npx playwright install --with-deps chromium" in docker_runs
    assert "npm run test:e2e" in docker_runs
    e2e_steps = [s for s in docker_steps if "npm run test:e2e" in str(s.get("run", ""))]
    assert len(e2e_steps) == 1
    assert (e2e_steps[0].get("env") or {}).get("PLAYWRIGHT_BASE_URL") == "http://127.0.0.1:8000"


def test_nightly_evals_workflow_structure() -> None:
    _, parsed = _load_workflow("nightly-evals.yml")
    on_block = _get_on_block(parsed)
    assert on_block["schedule"] == [{"cron": "0 3 * * *"}]
    assert "workflow_dispatch" in on_block

    eval_job = parsed["jobs"]["evals"]
    steps = eval_job["steps"]
    runs = "\n".join(str(s.get("run", "")) for s in steps)
    assert "uv run python eval/retrieval_eval.py --fixture tests/fixtures/mini_corpus" in runs
    assert "uv run python tests/eval_coverage_relevance.py" in runs
    assert "uv run python tests/bench_performance.py" in runs
    assert "GITHUB_STEP_SUMMARY" in runs

    upload_steps = [
        s for s in steps if str(s.get("uses", "")) == "actions/upload-artifact@v7"
    ]
    assert len(upload_steps) == 1


def test_railway_tsconfig_exists_and_is_strict() -> None:
    tsconfig_path = REPO_ROOT / ".railway" / "tsconfig.json"
    assert tsconfig_path.is_file(), f"Missing {tsconfig_path}"
    cfg = json.loads(tsconfig_path.read_text(encoding="utf-8"))
    co = cfg["compilerOptions"]
    assert co["noEmit"] is True
    assert co["moduleResolution"] == "bundler"
    assert co["target"] == "ES2022"
    assert co["skipLibCheck"] is True
    assert co["strict"] is True
    assert cfg["include"] == ["railway.ts"]


# ---------------------------------------------------------------------------
# 6. Audit hardening invariants (H1, H2, H9, M15, L4)
# ---------------------------------------------------------------------------


def test_strict_npm_ci_in_workflows_and_dockerfile() -> None:
    for wf_name in ("ci.yml", "security.yml"):
        raw, _ = _load_workflow(wf_name)
        assert "npm ci || npm install" not in raw, f"{wf_name} must use strict npm ci"
        assert "npm install --no-audit" not in raw, f"{wf_name} must use strict npm ci"
        assert "npm ci --no-audit --no-fund" in raw, f"{wf_name} missing npm ci"

    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "npm ci --no-audit --no-fund --include=dev" in dockerfile
    assert "npm install --no-audit" not in dockerfile


def test_dockerfile_direct_exposure_and_nyaya_ingest_cleanup() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "NYAYA_ALLOW_DIRECT_EXPOSURE=1" in dockerfile
    assert "rm -f /usr/local/bin/uv /usr/local/bin/nyaya-ingest" in dockerfile
    assert "synthetic mini_corpus" in dockerfile


def test_cause_list_majority_failure_and_artifact_upload() -> None:
    _, parsed = _load_workflow("cause-list-refresh.yml")
    job = parsed["jobs"]["refresh-cause-lists"]
    steps = job["steps"]
    runs = "\n".join(str(s.get("run", "")) for s in steps)

    assert "majority_failed" in runs
    assert "robots_blocked_forums" in runs
    assert "unexpected_failed_count * 2 > eligible_portals" in runs
    assert "should_publish and not published" in runs
    assert "unset NYAYA_BUCKET_ENDPOINT NYAYA_BUCKET_NAME" in runs
    assert "::notice::Missing Railway Bucket secrets" not in runs

    upload_steps = [
        s for s in steps if str(s.get("uses", "")) == "actions/upload-artifact@v7"
    ]
    assert len(upload_steps) == 1
    assert "always()" in str(upload_steps[0].get("if", ""))
    assert "cause-list-summary.json" in str((upload_steps[0].get("with") or {}).get("path", ""))


def test_ingest_refresh_delta_eval_and_bucket_secret_handling() -> None:
    _, parsed = _load_workflow("ingest-refresh.yml")
    steps = parsed["jobs"]["refresh"]["steps"]
    by_id = {str(s["id"]): s for s in steps if isinstance(s, dict) and "id" in s}

    fetch_run = str(by_id["fetch_baseline"]["run"])
    assert "::warning::Bucket secrets not fully configured" in fetch_run
    assert "unset NYAYA_BUCKET_ENDPOINT" in fetch_run
    assert "nyaya-core.sqlite.zst.sha256" in fetch_run
    assert "Backfilled baseline core_sqlite from GitHub Release" in fetch_run

    eval_run = str(by_id["retrieval_eval"]["run"])
    assert "baseline-manifest.json" in eval_run
    assert "core_sqlite" in eval_run
    assert "sha256" in eval_run
    assert "zstandard" in eval_run
    assert "--categories central_act,constitution,concordance,invalidation,sc_judgment,refusal" in eval_run
    assert "::notice::Delta build without nyaya-core.sqlite" not in eval_run

    pub_run = str(by_id["publish"]["run"])
    assert "unset NYAYA_BUCKET_ENDPOINT" in pub_run
    assert "::error::Missing Railway Bucket secrets" in pub_run
    assert "exit 1" in pub_run
    assert "::warning::Missing Railway Bucket secrets" in pub_run
    assert "::notice::Missing Railway Bucket secrets" not in pub_run


def test_ci_wheel_smoke_tests_missing_manifest_failure() -> None:
    _, ci_yml = _load_workflow("ci.yml")
    pkg_runs = "\n".join(str(s.get("run", "")) for s in ci_yml["jobs"]["packaging-smoke"]["steps"])
    assert "-u NYAYA_MANIFEST_URL" in pkg_runs
    assert "missing.returncode != 0" in pkg_runs
    assert "'sync', '--pack', 'core'" in pkg_runs
    assert "--no-download" in pkg_runs
    assert "--offline-only" in pkg_runs


def test_compose_railway_and_env_example_runtime_vars_in_sync() -> None:
    compose_raw = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    compose = yaml.safe_load(compose_raw)
    assert isinstance(compose, dict)
    env_list = compose["services"]["nyaya"]["environment"]
    env_keys = {str(entry).split("=", 1)[0] for entry in env_list}

    required_shared = {
        "NYAYA_MANIFEST_URL",
        "NYAYA_MANIFEST_TTL_S",
        "NYAYA_OFFLINE_ONLY",
        "NYAYA_LOG_LEVEL",
        "NYAYA_ENABLE_OCR",
        "NYAYA_HYBRID_SEARCH",
        "NYAYA_EMBEDDING_ENDPOINT",
        "NYAYA_EMBEDDING_MODEL",
        "NYAYA_LIVE_DOCKET_API_URL",
        "NYAYA_LIVE_DOCKET_API_KEY",
        "NYAYA_LIVE_DOCKET_PUBLIC",
        "NYAYA_MAX_PDF_BYTES",
        "REDIS_URL",
        "NYAYA_TRUSTED_PROXY_CIDRS",
        "NYAYA_ALLOWED_HOSTS",
        "NYAYA_ALLOWED_ORIGINS",
        "NYAYA_OPERATOR_API_KEY",
        "NYAYA_REQUIRE_API_KEY",
        "NYAYA_PREVIEW_PUBLIC",
        "OPENAI_API_KEY",
        "NVIDIA_API_KEY",
    }
    missing_compose = sorted(required_shared - env_keys)
    assert not missing_compose, f"docker-compose.yml missing runtime env vars: {missing_compose}"

    railway_ts = (REPO_ROOT / ".railway" / "railway.ts").read_text(encoding="utf-8")
    for var in (
        "NYAYA_OPERATOR_API_KEY",
        "NYAYA_REQUIRE_API_KEY",
        "NYAYA_PREVIEW_PUBLIC",
        "NYAYA_LIVE_DOCKET_PUBLIC",
        "NYAYA_ALLOWED_HOSTS",
        "NYAYA_ALLOWED_ORIGINS",
        "NYAYA_TRUSTED_PROXY_CIDRS",
        "NYAYA_LOG_LEVEL",
        "NYAYA_MANIFEST_URL",
        "NYAYA_MANIFEST_TTL_S",
        "NYAYA_MAX_PDF_BYTES",
        "NYAYA_OFFLINE_ONLY",
    ):
        assert f"{var}: preserve()" in railway_ts, f".railway/railway.ts missing {var}: preserve()"

    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    for var in (
        "HF_TOKEN",
        "NYAYA_DUCKDB_MEMORY_LIMIT",
        "NYAYA_INGEST_WORKERS",
        "NYAYA_MANIFEST_TTL_S",
        "NYAYA_PUBLIC_BASE_URL",
        "NYAYA_REQUIRE_SOURCE_PINS",
        "NYAYA_UPDATE_SOURCE_PINS",
        "RAILWAY_ENVIRONMENT",
        "NYAYA_MAX_PDF_BYTES",
        "testserver",
        "healthcheck.railway.app",
        "::1/128",
        "169.254.0.0/16",
        "fc00::/7",
        "fd00::/8",
    ):
        assert var in env_example, f".env.example missing {var!r}"
