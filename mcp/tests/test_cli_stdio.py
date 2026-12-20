"""Tests for pure-import ``mcp_app.py`` and ``cli.py`` dual-transport stdio/HTTP entrypoints."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
import zstandard as zstd

from nyaya import cli
from nyaya.config import Settings
from tests.test_tools_contract import EXPECTED_15_TOOLS

pytestmark = [pytest.mark.integration, pytest.mark.slow]


def test_mcp_app_import_and_create_mcp_never_calls_get_settings():
    """Importing nyaya.mcp_app and calling create_mcp() must not invoke get_settings()."""
    code = (
        "import nyaya.config as cfg\n"
        "def _forbid(): raise RuntimeError('get_settings called at import/create_mcp time!')\n"
        "cfg.get_settings = _forbid\n"
        "from nyaya.mcp_app import create_mcp\n"
        "mcp = create_mcp()\n"
        "print('OK')\n"
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"DATABASE_URL", "NVIDIA_API_KEY", "NYAYA_BUCKET_ENDPOINT"}
    }
    res = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(Path(__file__).resolve().parents[1]),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, f"stderr: {res.stderr}"
    assert res.stdout.strip() == "OK"


def test_stdio_jsonrpc_handshake_and_tools_list_zero_env_zero_stdout_noise(tmp_path: Path):
    """Subprocess stdio JSON-RPC initialize + tools/list works with 0 secrets and 0 non-JSON stdout bytes."""
    init_req = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "test-stdio", "version": "2.0.0"},
            },
        }
    )
    initialized_notif = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
    tools_req = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})

    clean_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("NYAYA_") and k not in {"DATABASE_URL", "NVIDIA_API_KEY", "REDIS_URL"}
    }

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "nyaya.cli",
            "--transport",
            "stdio",
            "--data-dir",
            str(tmp_path),
            "--no-download",
            "--offline-only",
        ],
        cwd=str(Path(__file__).resolve().parents[1]),
        env=clean_env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdin is not None
        assert proc.stdout is not None
        assert proc.stderr is not None

        proc.stdin.write(init_req + "\n")
        proc.stdin.flush()
        init_line = proc.stdout.readline()
        assert init_line.strip(), f"Expected initialize response on stdout, stderr={proc.stderr.read()!r}"
        init_resp = json.loads(init_line)
        assert init_resp.get("jsonrpc") == "2.0"
        assert init_resp.get("id") == 1
        assert "result" in init_resp

        proc.stdin.write(initialized_notif + "\n" + tools_req + "\n")
        proc.stdin.flush()
        tools_line = proc.stdout.readline()
        assert tools_line.strip(), f"Expected tools/list response on stdout, stderr={proc.stderr.read()!r}"
        tools_resp = json.loads(tools_line)
        assert tools_resp.get("jsonrpc") == "2.0"
        assert tools_resp.get("id") == 2
        tools = tools_resp["result"]["tools"]
        assert len(tools) == 15
        assert {t["name"] for t in tools} == EXPECTED_15_TOOLS

        proc.stdin.close()
        rc = proc.wait(timeout=45)
        remaining_out = proc.stdout.read()
        stderr_out = proc.stderr.read()
        assert rc == 0, f"stdio failed (rc={rc}): stderr={stderr_out!r}"
        assert "SQLite core database not found" in stderr_out
        assert "NYAYA_MANIFEST_URL" in stderr_out

        for line in remaining_out.splitlines():
            if line.strip():
                # Every single byte on stdout MUST be valid JSON-RPC 2.0
                msg = json.loads(line)
                assert msg.get("jsonrpc") == "2.0"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.close()
        if proc.stdout and not proc.stdout.closed:
            proc.stdout.close()
        if proc.stderr and not proc.stderr.closed:
            proc.stderr.close()


def _make_cli_settings(
    tmp_path: Path,
    *,
    manifest_url: str | None = None,
    offline_only: bool = False,
) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        cache_dir=tmp_path / "cache",
        bucket_endpoint=None,
        bucket_name=None,
        bucket_access_key_id=None,
        bucket_secret_access_key=None,
        bucket_region="auto",
        bucket_url_style="vhost",
        manifest_url=manifest_url,
        commercial_safe_only=False,
        offline_only=offline_only,
        duckdb_ext_dir=None,
        log_level="WARNING",
        port=8000,
        redis_url=None,
        trusted_proxy_hops=0,
    )


def test_cli_sync_subcommand_builds_local_core_with_explicit_fixture(tmp_path: Path):
    """`nyaya-mcp sync --pack core --fixture --data-dir <tmp>` builds nyaya-core.sqlite."""
    prev_env = dict(os.environ)
    try:
        rc = cli.main(
            [
                "sync",
                "--pack",
                "core",
                "--data-dir",
                str(tmp_path),
                "--offline-only",
                "--fixture",
            ]
        )
        assert rc == 0
        assert (tmp_path / "nyaya-core.sqlite").is_file()
    finally:
        os.environ.clear()
        os.environ.update(prev_env)


@pytest.mark.parametrize("pack", ["core", "lance", "parquet", "all"])
def test_cli_sync_without_manifest_url_fails_clearly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pack: str,
):
    """H6: sync without NYAYA_MANIFEST_URL and without --fixture must fail non-zero."""
    prev_env = dict(os.environ)
    try:
        monkeypatch.delenv("NYAYA_MANIFEST_URL", raising=False)
        monkeypatch.delenv("NYAYA_OFFLINE_ONLY", raising=False)
        rc = cli.main(["sync", "--pack", pack, "--data-dir", str(tmp_path)])
        captured = capsys.readouterr()
        assert rc != 0
        assert "NYAYA_MANIFEST_URL" in captured.err
        assert "--fixture" in captured.err
        assert not (tmp_path / "nyaya-core.sqlite").exists()
    finally:
        os.environ.clear()
        os.environ.update(prev_env)
        cli.get_settings.cache_clear()


def test_cli_sync_offline_only_without_fixture_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """H6: sync --offline-only without --fixture fails even when manifest URL is set."""
    prev_env = dict(os.environ)
    try:
        monkeypatch.setenv(
            "NYAYA_MANIFEST_URL",
            "https://github.com/paragmraw/nyaya/releases/latest/download/current-manifest.json",
        )
        rc = cli.main(["sync", "--pack", "core", "--offline-only", "--data-dir", str(tmp_path)])
        captured = capsys.readouterr()
        assert rc != 0
        assert "--offline-only" in captured.err
        assert "--fixture" in captured.err
    finally:
        os.environ.clear()
        os.environ.update(prev_env)
        cli.get_settings.cache_clear()


def test_cli_sync_fixture_unavailable_fails_clearly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """H6: wheel-like install missing tests.fixtures.mini_corpus fails instead of no-oping."""
    monkeypatch.setitem(sys.modules, "tests.fixtures.mini_corpus.builder", None)
    settings = _make_cli_settings(tmp_path, offline_only=True)
    with pytest.raises(RuntimeError, match="not available"):
        cli.sync_packs(settings, pack="core", fixture=True)


def test_cli_sync_empty_manifest_pack_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """H6: manifest with core_sqlite: null must fail instead of exiting 0 with {}."""
    manifest_url = "https://github.com/paragmraw/nyaya/releases/download/v1/current-manifest.json"
    transport = httpx.MockTransport(
        lambda _req: httpx.Response(200, json={"core_sqlite": None})
    )
    real_client = httpx.Client
    monkeypatch.setattr(
        cli.httpx,
        "Client",
        lambda *a, **kw: real_client(*a, transport=transport, **kw),
    )
    settings = _make_cli_settings(tmp_path, manifest_url=manifest_url)
    with pytest.raises(RuntimeError, match="No artifacts were synced"):
        cli.sync_packs(settings, pack="core")


@pytest.mark.parametrize(
    "redirect_location",
    [
        "http://objects.githubusercontent.com/nyaya-core.sqlite.zst",
        "https://127.0.0.1/nyaya-core.sqlite.zst",
        "https://169.254.169.254/latest/meta-data/",
        "https://evil.example.com/nyaya-core.sqlite.zst",
    ],
)
def test_cli_sync_blocks_unsafe_redirects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    redirect_location: str,
):
    """H8: CLI downloads reject HTTP downgrade, private/metadata IPs, and untrusted hosts."""
    manifest_url = "https://github.com/paragmraw/nyaya/releases/download/v1/manifest.json"
    core_url = "https://github.com/paragmraw/nyaya/releases/download/v1/nyaya-core.sqlite"
    good_sha = hashlib.sha256(b"SQLite format 3\x00").hexdigest()

    def _handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == manifest_url:
            return httpx.Response(
                200,
                json={"core_sqlite": {"url": core_url, "sha256": good_sha}},
            )
        if str(request.url) == core_url:
            return httpx.Response(302, headers={"Location": redirect_location})
        return httpx.Response(404)

    transport = httpx.MockTransport(_handler)
    real_client = httpx.Client
    monkeypatch.setattr(
        cli.httpx,
        "Client",
        lambda *a, **kw: real_client(*a, transport=transport, **kw),
    )
    settings = _make_cli_settings(tmp_path, manifest_url=manifest_url)
    with pytest.raises(ValueError, match="Blocked"):
        cli.sync_packs(settings, pack="core")


def test_cli_sync_allows_trusted_https_redirect_and_requires_sha256(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """H8: trusted HTTPS redirect succeeds; missing/empty SHA-256 fails closed before download."""
    payload = b"SQLite format 3\x00redirect-ok"
    payload_sha = hashlib.sha256(payload).hexdigest()
    manifest_url = "https://github.com/paragmraw/nyaya/releases/download/v1/manifest.json"
    core_url = "https://github.com/paragmraw/nyaya/releases/download/v1/nyaya-core.sqlite"
    cdn_url = "https://objects.githubusercontent.com/asset/nyaya-core.sqlite"
    hits: list[str] = []

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        hits.append(str(request.url))
        if str(request.url) == manifest_url:
            return httpx.Response(
                200,
                json={"core_sqlite": {"url": core_url, "sha256": payload_sha}},
            )
        if str(request.url) == core_url:
            return httpx.Response(302, headers={"Location": cdn_url})
        if str(request.url) == cdn_url:
            return httpx.Response(200, content=payload)
        return httpx.Response(404)

    real_client = httpx.Client
    monkeypatch.setattr(
        cli.httpx,
        "Client",
        lambda *a, **kw: real_client(*a, transport=httpx.MockTransport(_ok_handler), **kw),
    )
    s_ok = _make_cli_settings(tmp_path / "ok", manifest_url=manifest_url)
    synced = cli.sync_packs(s_ok, pack="core")
    assert synced["core"].read_bytes() == payload
    assert cdn_url in hits

    # Missing SHA-256 must fail closed without fetching core_url
    hits.clear()

    def _no_sha_handler(request: httpx.Request) -> httpx.Response:
        hits.append(str(request.url))
        if str(request.url) == manifest_url:
            return httpx.Response(200, json={"core_sqlite": {"url": core_url, "sha256": ""}})
        return httpx.Response(200, content=payload)

    monkeypatch.setattr(
        cli.httpx,
        "Client",
        lambda *a, **kw: real_client(*a, transport=httpx.MockTransport(_no_sha_handler), **kw),
    )
    s_no_sha = _make_cli_settings(tmp_path / "nosha", manifest_url=manifest_url)
    with pytest.raises(RuntimeError, match="Missing required SHA-256"):
        cli.sync_packs(s_no_sha, pack="core")
    assert core_url not in hits
    assert not (s_no_sha.data_dir / "nyaya-core.sqlite").exists()

    # Auto-download path also rejects HTTP manifest URLs
    s_http = _make_cli_settings(tmp_path / "http", manifest_url="http://example.org/manifest.json")
    assert cli._download_and_verify_core(s_http) is False


def test_cli_sync_skips_redundant_core_redownload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """L4: _sync_core_pack skips re-download when local file passes SHA-256 (plain and .zst)."""
    real_client = httpx.Client

    # 1. Plain uncompressed SQLite
    raw = b"SQLite format 3\x00skip-redownload"
    raw_sha = hashlib.sha256(raw).hexdigest()
    raw_url = "https://github.com/paragmraw/nyaya/releases/download/v1/nyaya-core.sqlite"
    dl_count = 0

    def _raw_handler(request: httpx.Request) -> httpx.Response:
        nonlocal dl_count
        if str(request.url) == raw_url:
            dl_count += 1
            return httpx.Response(200, content=raw)
        return httpx.Response(404)

    s_raw = _make_cli_settings(tmp_path / "raw")
    s_raw.data_dir.mkdir(parents=True, exist_ok=True)
    with real_client(transport=httpx.MockTransport(_raw_handler), follow_redirects=False) as client:
        mf_raw = {"core_sqlite": {"url": raw_url, "sha256": raw_sha}}
        assert cli._sync_core_pack(s_raw, mf_raw, client) == s_raw.data_dir / "nyaya-core.sqlite"
        assert dl_count == 1
        assert cli._sync_core_pack(s_raw, mf_raw, client) == s_raw.data_dir / "nyaya-core.sqlite"
        assert dl_count == 1
        # Corrupted local file triggers re-download
        (s_raw.data_dir / "nyaya-core.sqlite").write_bytes(b"corrupted")
        assert cli._sync_core_pack(s_raw, mf_raw, client) == s_raw.data_dir / "nyaya-core.sqlite"
        assert dl_count == 2
        assert (s_raw.data_dir / "nyaya-core.sqlite").read_bytes() == raw

    # 2. Compressed .zst SQLite (sidecar tracks source + decompressed SHA-256)
    zst_bytes = zstd.ZstdCompressor().compress(raw)
    zst_sha = hashlib.sha256(zst_bytes).hexdigest()
    zst_url = "https://github.com/paragmraw/nyaya/releases/download/v1/nyaya-core.sqlite.zst"
    zst_dl_count = 0

    def _zst_handler(request: httpx.Request) -> httpx.Response:
        nonlocal zst_dl_count
        if str(request.url) == zst_url:
            zst_dl_count += 1
            return httpx.Response(200, content=zst_bytes)
        return httpx.Response(404)

    s_zst = _make_cli_settings(tmp_path / "zst")
    s_zst.data_dir.mkdir(parents=True, exist_ok=True)
    with real_client(transport=httpx.MockTransport(_zst_handler), follow_redirects=False) as client:
        mf_zst = {"core_sqlite": {"url": zst_url, "sha256": zst_sha}}
        assert cli._sync_core_pack(s_zst, mf_zst, client) == s_zst.data_dir / "nyaya-core.sqlite"
        assert zst_dl_count == 1
        assert cli._sync_core_pack(s_zst, mf_zst, client) == s_zst.data_dir / "nyaya-core.sqlite"
        assert zst_dl_count == 1
        # Tampered local sqlite triggers re-download
        (s_zst.data_dir / "nyaya-core.sqlite").write_bytes(b"tampered")
        assert cli._sync_core_pack(s_zst, mf_zst, client) == s_zst.data_dir / "nyaya-core.sqlite"
        assert zst_dl_count == 2
        assert (s_zst.data_dir / "nyaya-core.sqlite").read_bytes() == raw


@pytest.mark.parametrize(
    ("argv0", "expected_prog"),
    [
        ("/usr/local/bin/nyaya", "nyaya"),
        ("/usr/local/bin/nyaya-mcp", "nyaya-mcp"),
        (r"C:\venv\Scripts\nyaya.exe", "nyaya"),
        ("/pkg/nyaya/__main__.py", "nyaya-mcp"),
        ("/pkg/nyaya/cli.py", "nyaya-mcp"),
        ("-c", "nyaya-mcp"),
    ],
)
def test_build_parser_resolves_prog_name(
    monkeypatch: pytest.MonkeyPatch,
    argv0: str,
    expected_prog: str,
):
    """L4: parser prog adapts to invocation name instead of hardcoding nyaya-mcp."""
    monkeypatch.setattr(sys, "argv", [argv0])
    parser = cli.build_parser()
    assert parser.prog == expected_prog
