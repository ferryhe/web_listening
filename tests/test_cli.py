import json
import sys
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import yaml
import pytest
from typer.testing import CliRunner

import web_listening.blocks.acquisition_tools as acquisition_tools
from web_listening.cli import app
from web_listening.blocks.acquisition_gateway import AcquisitionOutcome
from web_listening.blocks.acquisition_profile import (
    build_default_acquisition_profile,
    render_acquisition_profile_yaml,
)
from web_listening.blocks.crawler import FetchResult
from web_listening.blocks.access_gateway import AccessGatewayTransportError
from web_listening.blocks.governed_read import governed_read_failure_payload
from web_listening.blocks.monitor_scope_planner import (
    build_monitor_scope,
    load_monitor_scope_plan,
    render_yaml_text as render_scope_yaml_text,
)
from web_listening.blocks.storage import Storage
from web_listening.config import settings
from web_listening.contracts import acquisition_batch_result_v2_from_scope_run
from web_listening.models import (
    CrawlRun,
    CrawlScope,
    Document,
    FileObservation,
    Job,
    PageSnapshot,
    Site,
)


runner = CliRunner()


def _add_legacy_snapshot(storage: Storage, snapshot: PageSnapshot) -> PageSnapshot:
    attempt = storage.add_legacy_compatibility_attempt(
        scope_id=snapshot.scope_id,
        run_id=snapshot.run_id,
        identity=snapshot.final_url or f"historical-page-{snapshot.page_id}",
    )
    return storage.add_page_snapshot(
        snapshot.model_copy(update={"attempt_id": attempt.attempt_id})
    )


def _add_legacy_observation(
    storage: Storage, observation: FileObservation
) -> FileObservation:
    attempt = storage.add_legacy_compatibility_attempt(
        scope_id=observation.scope_id,
        run_id=observation.run_id,
        identity=observation.download_url,
        content_kind="document",
    )
    return storage.add_file_observation(
        observation.model_copy(update={"attempt_id": attempt.attempt_id})
    )


def test_preview_execution_plan_json_legacy_is_byte_identical(tmp_path: Path):
    scope = tmp_path / "scope.yaml"
    scope.write_text(
        """site_key: demo
seed_url: https://example.com/news
homepage_url: https://example.com/
allowed_page_prefixes: [/news]
allowed_file_prefixes: [/]
max_depth: 3
max_pages: 25
max_files: 10
based_on: {}
""",
        encoding="utf-8",
    )
    args = ["preview-execution-plan", "--scope-path", str(scope), "--json"]
    first = runner.invoke(app, args)
    second = runner.invoke(app, args)
    assert first.exit_code == second.exit_code == 0
    assert first.stdout == second.stdout
    payload = json.loads(first.stdout)
    assert payload["plan"]["mode"] == "legacy_compatibility"
    assert len(payload["plan"]["warnings"]) == 1


def test_preview_execution_plan_json_parser_and_compiler_errors_are_structured(
    tmp_path: Path,
):
    missing = runner.invoke(app, ["preview-execution-plan", "--json"])
    assert missing.exit_code != 0
    assert json.loads(missing.stdout)["error"]["code"] == "parser.invalid"
    scope = tmp_path / "scope.yaml"
    scope.write_text(
        "site_key: demo\nseed_url: https://example.com/\nbased_on: {site_skill_version: 1.0.0}\n",
        encoding="utf-8",
    )
    failed = runner.invoke(
        app, ["preview-execution-plan", "--scope-path", str(scope), "--json"]
    )
    assert failed.exit_code != 0
    assert json.loads(failed.stdout)["error"]["code"] == "input.invalid"
    assert str(tmp_path) not in failed.stdout


def test_preview_execution_plan_json_malformed_scope_yaml_is_stable_and_redacted(
    tmp_path: Path,
):
    scope = tmp_path / "SECRET-PATH-CANARY-scope.yaml"
    scope.write_text("site_key: [SECRET-CONTENT-CANARY\n", encoding="utf-8")
    args = ["preview-execution-plan", "--scope-path", str(scope), "--json"]

    first = runner.invoke(app, args)
    second = runner.invoke(app, args)

    assert first.exit_code == second.exit_code != 0
    assert first.stdout == second.stdout
    assert json.loads(first.stdout) == {
        "schema_version": "acquisition-execution-plan-preview.v1",
        "ok": False,
        "plan": None,
        "error": {
            "code": "input.invalid",
            "field": ".",
            "message": "preview input is invalid: ValueError",
        },
    }
    assert "SECRET-PATH-CANARY" not in first.stdout
    assert "SECRET-CONTENT-CANARY" not in first.stdout


def test_preview_execution_plan_json_sequence_scope_root_is_stable_and_redacted(
    tmp_path: Path,
):
    scope = tmp_path / "SECRET-PATH-CANARY-scope.yaml"
    scope.write_text("- SECRET-CONTENT-CANARY\n", encoding="utf-8")
    args = ["preview-execution-plan", "--scope-path", str(scope), "--json"]

    first = runner.invoke(app, args)
    second = runner.invoke(app, args)

    assert first.exit_code == second.exit_code != 0
    assert first.stdout == second.stdout
    assert json.loads(first.stdout) == {
        "schema_version": "acquisition-execution-plan-preview.v1",
        "ok": False,
        "plan": None,
        "error": {
            "code": "input.invalid",
            "field": ".",
            "message": "preview input is invalid: ValueError",
        },
    }
    assert "SECRET-PATH-CANARY" not in first.stdout
    assert "SECRET-CONTENT-CANARY" not in first.stdout


def test_preview_execution_plan_json_rejects_explicit_empty_governed_binding(
    tmp_path: Path,
):
    scope = tmp_path / "SECRET-CANARY-scope.yaml"
    scope.write_text(
        "site_key: demo\nseed_url: https://example.com/\nbased_on: {acquisition_profile_id: ''}\n",
        encoding="utf-8",
    )

    result = runner.invoke(
        app, ["preview-execution-plan", "--scope-path", str(scope), "--json"]
    )

    assert result.exit_code != 0
    assert json.loads(result.stdout) == {
        "schema_version": "acquisition-execution-plan-preview.v1",
        "ok": False,
        "plan": None,
        "error": {
            "code": "bindings.partial",
            "field": "based_on",
            "message": "governed acquisition bindings must be all present or all absent",
        },
    }
    assert "SECRET-CANARY" not in result.stdout


@pytest.mark.parametrize("limit_yaml", ["true", '"25"'])
def test_preview_execution_plan_json_rejects_coerced_scope_limits(
    tmp_path: Path, limit_yaml: str
):
    scope = tmp_path / "SECRET-CANARY-scope.yaml"
    scope.write_text(
        f"""site_key: demo
seed_url: https://example.com/news
homepage_url: https://example.com/
allowed_page_prefixes: [/news]
allowed_file_prefixes: [/]
max_depth: 3
max_pages: {limit_yaml}
max_files: 10
based_on: {{}}
""",
        encoding="utf-8",
    )
    result = runner.invoke(
        app, ["preview-execution-plan", "--scope-path", str(scope), "--json"]
    )
    assert result.exit_code != 0
    assert json.loads(result.stdout) == {
        "schema_version": "acquisition-execution-plan-preview.v1",
        "ok": False,
        "plan": None,
        "error": {
            "code": "input.invalid",
            "field": ".",
            "message": "preview input is invalid: ValueError",
        },
    }
    assert "SECRET-CANARY" not in result.stdout


@pytest.mark.parametrize(
    "invalid_list_yaml",
    ["allowed_page_prefixes: /news", "notes: [safe, 7]"],
)
def test_preview_execution_plan_json_rejects_invalid_scope_lists_deterministically_and_redacted(
    tmp_path: Path, invalid_list_yaml: str
):
    scope = tmp_path / "SECRET-CANARY-scope.yaml"
    scope.write_text(
        f"site_key: demo\nseed_url: https://example.com/\nbased_on: {{}}\n{invalid_list_yaml}\n",
        encoding="utf-8",
    )
    args = ["preview-execution-plan", "--scope-path", str(scope), "--json"]

    first = runner.invoke(app, args)
    second = runner.invoke(app, args)

    assert first.exit_code == second.exit_code != 0
    assert first.stdout == second.stdout
    assert json.loads(first.stdout) == {
        "schema_version": "acquisition-execution-plan-preview.v1",
        "ok": False,
        "plan": None,
        "error": {
            "code": "input.invalid",
            "field": ".",
            "message": "preview input is invalid: ValueError",
        },
    }
    assert "SECRET-CANARY" not in first.stdout
    assert "/news" not in first.stdout


@pytest.mark.parametrize(
    "invalid_mapping_yaml",
    [
        "fetch_config_json: false",
        "fetch_config_json: 0",
        "fetch_config_json: ''",
        "fetch_config_json: []",
        "selection_summary: {selected: '1'}",
        "selection_summary: {1: 0}",
    ],
)
def test_preview_execution_plan_json_rejects_invalid_scope_mappings_deterministically_and_redacted(
    tmp_path: Path, invalid_mapping_yaml: str
):
    scope = tmp_path / "SECRET-CANARY-scope.yaml"
    scope.write_text(
        f"site_key: demo\nseed_url: https://example.com/\nbased_on: {{}}\n{invalid_mapping_yaml}\n",
        encoding="utf-8",
    )
    args = ["preview-execution-plan", "--scope-path", str(scope), "--json"]

    first = runner.invoke(app, args)
    second = runner.invoke(app, args)

    assert first.exit_code == second.exit_code != 0
    assert first.stdout == second.stdout
    assert json.loads(first.stdout) == {
        "schema_version": "acquisition-execution-plan-preview.v1",
        "ok": False,
        "plan": None,
        "error": {
            "code": "input.invalid",
            "field": ".",
            "message": "preview input is invalid: ValueError",
        },
    }
    assert "SECRET-CANARY" not in first.stdout
    assert "selected" not in first.stdout


def test_preview_execution_plan_json_rejects_coerced_profile_authority(tmp_path: Path):
    scope = tmp_path / "scope.yaml"
    scope.write_text(
        "site_key: demo\nseed_url: https://example.com/\nbased_on: {}\n",
        encoding="utf-8",
    )
    profile = tmp_path / "SECRET-PATH-CANARY-profile.yaml"
    profile.write_text(
        """profile_id: demo
site_key: demo
generated_at: "2026-01-01T00:00:00Z"
quality_gates: {min_words: "SECRET-VALUE-CANARY"}
""",
        encoding="utf-8",
    )

    result = runner.invoke(
        app,
        [
            "preview-execution-plan",
            "--scope-path",
            str(scope),
            "--profile-path",
            str(profile),
            "--json",
        ],
    )

    assert result.exit_code != 0
    assert json.loads(result.stdout)["error"] == {
        "code": "input.invalid",
        "field": ".",
        "message": "preview input is invalid: ValueError",
    }
    assert "SECRET-PATH-CANARY" not in result.stdout
    assert "SECRET-VALUE-CANARY" not in result.stdout


def test_preview_execution_plan_json_rejects_non_string_governed_identity_deterministically(
    tmp_path: Path,
):
    scope = tmp_path / "SECRET-CANARY-scope.yaml"
    scope.write_text(
        "site_key: demo\nseed_url: https://example.com/\nbased_on: {acquisition_profile_id: 123}\n",
        encoding="utf-8",
    )
    args = ["preview-execution-plan", "--scope-path", str(scope), "--json"]
    first = runner.invoke(app, args)
    second = runner.invoke(app, args)
    assert first.exit_code == second.exit_code != 0
    assert first.stdout == second.stdout
    assert json.loads(first.stdout) == {
        "schema_version": "acquisition-execution-plan-preview.v1",
        "ok": False,
        "plan": None,
        "error": {
            "code": "input.invalid",
            "field": ".",
            "message": "preview input is invalid: ValueError",
        },
    }
    assert "123" not in first.stdout
    assert "SECRET-CANARY" not in first.stdout


@pytest.mark.parametrize("based_on_yaml", ["[]", "[acquisition_profile_id]"])
def test_preview_execution_plan_json_rejects_non_mapping_based_on_deterministically(
    tmp_path: Path, based_on_yaml: str
):
    scope = tmp_path / "SECRET-CANARY-scope.yaml"
    scope.write_text(
        f"site_key: demo\nseed_url: https://example.com/\nbased_on: {based_on_yaml}\n",
        encoding="utf-8",
    )
    args = ["preview-execution-plan", "--scope-path", str(scope), "--json"]

    first = runner.invoke(app, args)
    second = runner.invoke(app, args)

    assert first.exit_code == second.exit_code != 0
    assert first.stdout == second.stdout
    assert json.loads(first.stdout) == {
        "schema_version": "acquisition-execution-plan-preview.v1",
        "ok": False,
        "plan": None,
        "error": {
            "code": "input.invalid",
            "field": ".",
            "message": "preview input is invalid: ValueError",
        },
    }
    assert "SECRET-CANARY" not in first.stdout


@pytest.mark.parametrize("based_on_yaml", ["[]", "[acquisition_profile_id]"])
def test_default_scope_loader_preserves_non_mapping_based_on_compatibility(
    tmp_path: Path, based_on_yaml: str
):
    scope = tmp_path / "scope.yaml"
    scope.write_text(f"based_on: {based_on_yaml}\n", encoding="utf-8")

    loaded = load_monitor_scope_plan(scope)

    assert loaded.based_on == {}


def test_default_scope_loader_preserves_numeric_string_limits_for_bootstrap_callers(
    tmp_path: Path,
):
    scope = tmp_path / "scope.yaml"
    scope.write_text(
        "max_depth: '3'\nmax_pages: '25'\nmax_files: '10'\n", encoding="utf-8"
    )

    loaded = load_monitor_scope_plan(scope)

    assert (loaded.max_depth, loaded.max_pages, loaded.max_files) == (3, 25, 10)


def test_preview_json_missing_path_parser_error_is_redacted_and_stdout_only():
    canary = "/tmp/SECRET-CANARY-scope.yaml"
    result = runner.invoke(
        app, ["preview-execution-plan", "--scope-path", canary, "--json"]
    )
    assert result.exit_code != 0
    payload = json.loads(result.stdout)
    assert payload["error"] == {
        "code": "parser.invalid",
        "field": ".",
        "message": "invalid command arguments",
    }
    assert "SECRET-CANARY" not in result.output
    assert result.stderr == ""


def test_preview_execution_plan_human_parser_error_is_normal_human_output():
    result = runner.invoke(app, ["preview-execution-plan"])
    assert result.exit_code != 0
    assert "Usage:" in result.output
    assert not result.output.lstrip().startswith("{")


class FakeProbeAdapter:
    adapter_id = "web_http"

    def capture(self, url: str, *, config=None) -> FetchResult:
        text = " ".join(f"word{i}" for i in range(150))
        return FetchResult(
            raw_html="<html></html>",
            cleaned_html="<main></main>",
            content_text=text,
            markdown=text,
            fit_markdown=text,
            metadata_json={"link_count": 4, "document_link_count": 0},
            final_url=url,
            status_code=200,
        )


class FakeCloakProbeAdapter(FakeProbeAdapter):
    adapter_id = "cloakbrowser"

    def capture(self, url: str, *, config=None) -> FetchResult:
        result = super().capture(url, config=config)
        metadata = dict(result.metadata_json)
        metadata["driver"] = "cloakbrowser"
        metadata["request_user_agent"] = (config or {}).get("user_agent", "")
        return FetchResult(
            raw_html=result.raw_html,
            cleaned_html=result.cleaned_html,
            content_text=result.content_text,
            markdown=result.markdown,
            fit_markdown=result.fit_markdown,
            metadata_json=metadata,
            final_url=result.final_url,
            status_code=result.status_code,
        )


class CloseRecordingAdapter(FakeProbeAdapter):
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class CloseRecordingCrawler:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class CrawlerOwnedProbeAdapter(FakeProbeAdapter):
    def __init__(self):
        self.crawler = CloseRecordingCrawler()


class RaisingCloseRecordingAdapter(CloseRecordingAdapter):
    def capture(self, url: str, *, config=None) -> FetchResult:
        raise RuntimeError("capture failed")


def test_cli_help_registers_staged_workflow_commands():
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0
    for command_name in [
        "discover",
        "classify",
        "select",
        "plan-scope",
        "bootstrap-scope",
        "run-scope",
        "report-scope",
        "export-manifest",
        "list-jobs",
        "get-job",
        "create-monitor-task",
        "export-tracking-report",
        "list-acquisition-tools",
        "build-acquisition-profile",
        "probe-acquisition",
        "inspect-browseract",
    ]:
        assert command_name in result.output


def test_list_acquisition_tools_json_lists_probe_capabilities():
    result = runner.invoke(app, ["list-acquisition-tools", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["contract_version"] == "acquisition-tools.v1"
    tools = {tool["adapter"]: tool for tool in payload["tools"]}
    assert tools["web_http"]["probe_capable"] is True
    assert tools["browser_rendered"]["probe_capable"] is True
    assert (
        tools["browser_rendered"]["recommended_when"][0]
        == "dynamic JavaScript-rendered public pages"
    )
    assert tools["browser_rendered"]["runtime_status"] == "optional_runtime"
    assert tools["browser_rendered"]["optional_runtime"]["extra"] == "browser"
    assert tools["cloakbrowser"]["probe_capable"] is True
    assert tools["cloakbrowser"]["implemented_for_pr3_probing"] is True
    assert tools["cloakbrowser"]["optional_runtime"]["extra"] == "cloakbrowser"
    assert (
        tools["cloakbrowser"]["requires_profile_safety"]["allow_stealth_browser"]
        is True
    )
    assert tools["browseract"]["runtime_status"] == "optional_runtime_disabled"
    assert tools["browseract"]["probe_capable"] is False
    assert tools["batch_python"]["runtime_status"] == "reserved"


def test_inspect_browseract_json_unavailable_is_read_only_and_structured(
    tmp_path: Path,
):
    canary = "sk-secret-path-canary"
    result = runner.invoke(
        app,
        [
            "inspect-browseract",
            "--executable",
            str(tmp_path / canary / "missing"),
            "--json",
        ],
    )
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["schema_version"] == "browseract-inspection.v1"
    assert payload["available"] is False
    assert payload["errors"][0]["code"] == "executable_not_found"
    assert canary not in result.output


def test_inspect_browseract_json_accepts_fake_isolated_runtime(tmp_path: Path):
    bin_dir = tmp_path / "browseract-tool" / "bin"
    bin_dir.mkdir(parents=True)
    executable = bin_dir / "browser-act"
    fixture = (Path(__file__).parent / "fixtures" / "fake_browseract_cli.py").read_text(
        encoding="utf-8"
    )
    executable.write_text(
        fixture.replace("__TOOL_PYTHON__", str(bin_dir / "python")), encoding="utf-8"
    )
    executable.chmod(0o755)
    prefix = bin_dir.parent
    python = bin_dir / "python"
    python.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-I" ]; then\n'
        f'  printf \'%s\\n\' \'{{"python_version":"3.12","sys_prefix":"{prefix}","package_version":"1.0.6"}}\'\n'
        "  exit 0\n"
        "fi\n"
        f'exec {sys.executable} "$@"\n',
        encoding="utf-8",
    )
    python.chmod(0o755)
    result = runner.invoke(
        app, ["inspect-browseract", "--executable", str(executable), "--json"]
    )
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["available"] is True
    assert payload["browseract_version"] == "1.0.6"


def test_build_acquisition_profile_json_writes_yaml(tmp_path: Path):
    output_path = tmp_path / "acquisition-profile.yaml"

    result = runner.invoke(
        app,
        [
            "build-acquisition-profile",
            "--site-key",
            "demo",
            "--allowed-domain",
            "example.com",
            "--allow-stealth-browser",
            "--require-authorized-access",
            "--output",
            str(output_path),
            "--json",
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["contract_version"] == "acquisition-profile-build.v1"
    assert payload["output_path"] == str(output_path)
    assert payload["profile"]["site_key"] == "demo"
    assert payload["profile"]["safety"]["allowed_domains"] == ["example.com"]
    assert output_path.exists()
    written = yaml.safe_load(output_path.read_text(encoding="utf-8"))
    assert written["schema_version"] == "acquisition-profile.v1"
    assert written["site_key"] == "demo"
    assert "cloakbrowser" in written["fallback_order"]


def test_probe_acquisition_json_uses_helper(monkeypatch):
    def fake_probe_acquisition_url(**kwargs):
        assert kwargs["url"] == "https://example.com/"
        assert kwargs["site_key"] == "demo"
        assert kwargs["adapter_id"] == "web_http"
        assert kwargs["profile_path"] is None
        assert kwargs["allowed_domains"] == ["example.com"]
        assert kwargs["allow_stealth_browser"] is True
        assert kwargs["require_authorized_access"] is True
        return {
            "contract_version": "acquisition-probe.v1",
            "profile": {"site_key": "demo", "default_adapter": "web_http"},
            "attempt": {
                "schema_version": "capture-attempt.v1",
                "adapter": "web_http",
                "status": "passed",
                "url": "https://example.com/",
                "final_url": "https://example.com/",
                "status_code": 200,
                "word_count": 150,
                "link_count": 5,
                "document_link_count": 1,
                "failure_reason": "",
                "recommended_next_adapter": "",
                "metadata": {},
            },
            "available_tools": {
                "contract_version": "acquisition-tools.v1",
                "tools": [],
            },
            "next_action": "use_adapter_output",
        }

    monkeypatch.setattr(
        "web_listening.blocks.acquisition_tools.probe_acquisition_url",
        fake_probe_acquisition_url,
    )

    result = runner.invoke(
        app,
        [
            "probe-acquisition",
            "--url",
            "https://example.com/",
            "--site-key",
            "demo",
            "--allowed-domain",
            "example.com",
            "--allow-stealth-browser",
            "--require-authorized-access",
            "--json",
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["attempt"]["status"] == "passed"
    assert payload["attempt"]["status_code"] == 200


def test_probe_acquisition_allows_profile_path_without_site_key(
    tmp_path: Path, monkeypatch
):
    profile_path = tmp_path / "profile.yaml"
    profile = build_default_acquisition_profile(
        "profile-site", allowed_domains=["example.com"]
    )
    profile.quality_gates.min_words = 1
    profile.quality_gates.min_links = 1
    profile_path.write_text(render_acquisition_profile_yaml(profile), encoding="utf-8")
    monkeypatch.setattr(
        "web_listening.blocks.acquisition_tools.build_builtin_adapters",
        lambda: {"web_http": FakeProbeAdapter()},
    )

    result = runner.invoke(
        app,
        [
            "probe-acquisition",
            "--url",
            "https://example.com/",
            "--profile-path",
            str(profile_path),
            "--json",
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["profile"]["site_key"] == "profile-site"
    assert payload["attempt"]["status"] == "passed"


def test_probe_acquisition_rejects_profile_path_with_inline_overrides(tmp_path: Path):
    profile_path = tmp_path / "profile.yaml"
    profile = build_default_acquisition_profile(
        "profile-site", allowed_domains=["example.com"]
    )
    profile_path.write_text(render_acquisition_profile_yaml(profile), encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "probe-acquisition",
            "--url",
            "https://example.com/",
            "--profile-path",
            str(profile_path),
            "--allowed-domain",
            "example.com",
            "--allow-stealth-browser",
            "--json",
        ],
    )

    assert result.exit_code != 0
    assert "override fields are not allowed with profile_path" in result.output
    assert "allowed_domains" in result.output
    assert "allow_stealth_browser" in result.output


def test_probe_acquisition_rejects_cloakbrowser_without_explicit_profile_safety(
    monkeypatch,
):
    monkeypatch.setattr(
        acquisition_tools,
        "build_builtin_adapters",
        lambda: {"cloakbrowser": FakeCloakProbeAdapter()},
    )

    result = runner.invoke(
        app,
        [
            "probe-acquisition",
            "--url",
            "https://example.com/",
            "--site-key",
            "demo",
            "--adapter",
            "cloakbrowser",
            "--json",
        ],
    )

    assert result.exit_code != 0
    assert "requires" in result.output
    assert "safety.allow_stealth_browser=true" in result.output
    assert "safety.require_authorized_access=true" in result.output


def test_probe_acquisition_allows_cloakbrowser_with_authorized_profile_path(
    tmp_path: Path, monkeypatch
):
    profile_path = tmp_path / "cloak-profile.yaml"
    profile = build_default_acquisition_profile(
        "profile-site",
        allowed_domains=["example.com"],
        allow_stealth_browser=True,
        require_authorized_access=True,
    )
    profile.quality_gates.min_words = 1
    profile.quality_gates.min_links = 1
    profile_path.write_text(render_acquisition_profile_yaml(profile), encoding="utf-8")
    monkeypatch.setattr(
        acquisition_tools,
        "build_builtin_adapters",
        lambda: {"cloakbrowser": FakeCloakProbeAdapter()},
    )

    result = runner.invoke(
        app,
        [
            "probe-acquisition",
            "--url",
            "https://example.com/",
            "--profile-path",
            str(profile_path),
            "--adapter",
            "cloakbrowser",
            "--json",
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["profile"]["safety"]["allow_stealth_browser"] is True
    assert payload["profile"]["safety"]["require_authorized_access"] is True
    assert payload["attempt"]["adapter"] == "cloakbrowser"
    assert payload["attempt"]["status"] == "passed"
    assert payload["attempt"]["metadata"]["driver"] == "cloakbrowser"


def test_probe_acquisition_allows_cloakbrowser_with_inline_authorization(monkeypatch):
    monkeypatch.setattr(
        acquisition_tools,
        "build_builtin_adapters",
        lambda: {"cloakbrowser": FakeCloakProbeAdapter()},
    )

    result = runner.invoke(
        app,
        [
            "probe-acquisition",
            "--url",
            "https://example.com/",
            "--site-key",
            "demo",
            "--adapter",
            "cloakbrowser",
            "--allowed-domain",
            "example.com",
            "--allow-stealth-browser",
            "--require-authorized-access",
            "--json",
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["profile"]["safety"]["allowed_domains"] == ["example.com"]
    assert payload["profile"]["safety"]["allow_stealth_browser"] is True
    assert payload["profile"]["safety"]["require_authorized_access"] is True
    assert payload["attempt"]["adapter"] == "cloakbrowser"


def test_probe_acquisition_requires_site_key_when_no_profile_path():
    result = runner.invoke(
        app,
        [
            "probe-acquisition",
            "--url",
            "https://example.com/",
            "--json",
        ],
    )

    assert result.exit_code != 0
    assert "site_key is required when profile_path is not provided" in result.output


def test_probe_acquisition_rejects_credential_and_private_hosts():
    credential_result = runner.invoke(
        app,
        [
            "probe-acquisition",
            "--url",
            "https://user:pass@example.com/",
            "--site-key",
            "demo",
            "--json",
        ],
    )
    assert credential_result.exit_code != 0
    assert "must not include embedded credentials" in credential_result.output

    private_result = runner.invoke(
        app,
        [
            "probe-acquisition",
            "--url",
            "http://127.0.0.1/",
            "--site-key",
            "demo",
            "--json",
        ],
    )
    assert private_result.exit_code != 0
    assert "must not be a private" in private_result.output


def test_probe_acquisition_closes_built_in_adapters_after_success(monkeypatch):
    selected_adapter = CrawlerOwnedProbeAdapter()
    unused_adapter = CloseRecordingAdapter()
    monkeypatch.setattr(
        acquisition_tools,
        "build_builtin_adapters",
        lambda: {"web_http": selected_adapter, "browser_rendered": unused_adapter},
    )

    payload = acquisition_tools.probe_acquisition_url(
        url="https://example.com/",
        site_key="demo",
        adapter_id="web_http",
    )

    assert payload["attempt"]["status"] == "passed"
    assert selected_adapter.crawler.closed is True
    assert unused_adapter.closed is True


def test_probe_acquisition_closes_built_in_adapters_after_capture_exception(
    monkeypatch,
):
    selected_adapter = RaisingCloseRecordingAdapter()
    monkeypatch.setattr(
        acquisition_tools,
        "build_builtin_adapters",
        lambda: {"web_http": selected_adapter},
    )

    payload = acquisition_tools.probe_acquisition_url(
        url="https://example.com/",
        site_key="demo",
        adapter_id="web_http",
    )

    assert payload["attempt"]["status"] == "error"
    assert selected_adapter.closed is True


def test_add_site_rejects_invalid_fetch_config_json():
    result = runner.invoke(
        app,
        [
            "add-site",
            "https://example.com",
            "--fetch-config",
            '{"broken":',
        ],
    )

    assert result.exit_code != 0
    assert "Invalid JSON for --fetch-config" in result.output


def test_discover_command_reports_saved_paths(tmp_path: Path, monkeypatch):
    yaml_path = tmp_path / "plans" / "inventory.yaml"
    report_path = tmp_path / "reports" / "inventory.md"

    def fake_discover_sections(**kwargs):
        yaml_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        yaml_path.write_text("catalog: dev\n", encoding="utf-8")
        report_path.write_text("# Inventory\n", encoding="utf-8")
        return SimpleNamespace(yaml_path=yaml_path, report_path=report_path)

    monkeypatch.setattr(
        "web_listening.blocks.staged_workflow.discover_sections", fake_discover_sections
    )

    result = runner.invoke(
        app,
        [
            "discover",
            "--catalog",
            "dev",
            "--yaml-path",
            str(yaml_path),
            "--report-path",
            str(report_path),
        ],
    )

    assert result.exit_code == 0
    normalized_output = result.output.replace("\n", "")
    assert "Saved section inventory" in result.output
    assert "YAML:" in result.output
    assert str(yaml_path).replace("\n", "") in normalized_output
    assert str(report_path).replace("\n", "") in normalized_output


def test_classify_command_reports_saved_paths(tmp_path: Path, monkeypatch):
    inventory_path = tmp_path / "plans" / "inventory.yaml"
    yaml_path = tmp_path / "plans" / "classification.yaml"
    report_path = tmp_path / "reports" / "classification.md"
    inventory_path.parent.mkdir(parents=True, exist_ok=True)
    inventory_path.write_text("catalog: dev\n", encoding="utf-8")

    def fake_classify_sections(**kwargs):
        yaml_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        yaml_path.write_text("catalog: dev\n", encoding="utf-8")
        report_path.write_text("# Classification\n", encoding="utf-8")
        return SimpleNamespace(
            inventory_path=inventory_path, yaml_path=yaml_path, report_path=report_path
        )

    monkeypatch.setattr(
        "web_listening.blocks.staged_workflow.classify_sections", fake_classify_sections
    )

    result = runner.invoke(
        app,
        [
            "classify",
            "--catalog",
            "dev",
            "--inventory-path",
            str(inventory_path),
            "--yaml-path",
            str(yaml_path),
            "--report-path",
            str(report_path),
        ],
    )

    assert result.exit_code == 0
    normalized_output = result.output.replace("\n", "")
    assert "Saved section classification" in result.output
    assert "Inventory:" in result.output
    assert str(inventory_path).replace("\n", "") in normalized_output
    assert str(yaml_path).replace("\n", "") in normalized_output
    assert str(report_path).replace("\n", "") in normalized_output


def test_select_command_exposes_selection_artifact_path(tmp_path: Path):
    selection_path = tmp_path / "section_selection_demo.yaml"
    selection_path.write_text(
        """
site_key: "demo"
generated_at: "2026-04-07T01:20:54-04:00"
selection_mode: "manual_with_agent_assist"
review_status: "recommended_draft"
business_goal: "Track research."
selected_sections:
  - path: "/research"
    selection_reason: "Keep research."
deferred_sections:
  - path: "/news"
    selection_reason: "Review later."
""".strip()
        + "\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["select", "--selection-path", str(selection_path)])

    assert result.exit_code == 0
    normalized_output = result.output.replace("\n", "")
    assert "Selection artifact ready" in result.output
    assert str(selection_path).replace("\n", "") in normalized_output
    assert "site_key=demo" in result.output
    assert "selected=1" in result.output


def test_create_monitor_task_writes_yaml_artifact(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)

    result = runner.invoke(
        app,
        [
            "create-monitor-task",
            "--task-name",
            "demo-watch",
            "--site-url",
            "https://example.com/",
            "--task-description",
            "Track research updates.",
            "--goal",
            "Find new pages and files.",
            "--focus-topics",
            "research,reports",
            "--must-track-prefixes",
            "/research,/publications",
            "--prefer-file-types",
            "pdf,docx",
        ],
    )

    assert result.exit_code == 0
    assert "Saved monitor task:" in result.output
    output_path = tmp_path / "plans"
    written = list(output_path.glob("monitor_task_demo-watch_*.yaml"))
    assert len(written) == 1
    assert "task_name: demo-watch" in written[0].read_text(encoding="utf-8")

    json_result = runner.invoke(
        app,
        [
            "create-monitor-task",
            "--task-name",
            "demo-watch-json",
            "--site-url",
            "https://example.com/",
            "--task-description",
            "Track research updates.",
            "--goal",
            "Find new pages and files.",
            "--json",
        ],
    )

    assert json_result.exit_code == 0
    json_payload = json.loads(json_result.output)
    assert json_payload["contract_version"] == "job_delivery.v1"
    assert json_payload["job"]["job_type"] == "monitor_task.create"
    assert json_payload["artifact_contract"]["primary_kind"] == "monitor_task"
    assert json_payload["artifact_contract"]["primary_key"] == "task_path"


def test_create_monitor_task_honors_explicit_output_path(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    explicit_output = tmp_path / "custom" / "monitor-task.yaml"

    result = runner.invoke(
        app,
        [
            "create-monitor-task",
            "--task-name",
            "demo-watch",
            "--site-url",
            "https://example.com/",
            "--task-description",
            "Track research updates.",
            "--goal",
            "Find new pages and files.",
            "--output",
            str(explicit_output),
        ],
    )

    assert result.exit_code == 0
    assert explicit_output.exists()
    assert "task_name: demo-watch" in explicit_output.read_text(encoding="utf-8")


def test_create_monitor_task_rejects_invalid_site_url(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)

    result = runner.invoke(
        app,
        [
            "create-monitor-task",
            "--task-name",
            "demo-watch",
            "--site-url",
            "notaurl",
            "--task-description",
            "Track research updates.",
            "--goal",
            "Find new pages and files.",
        ],
    )

    assert result.exit_code != 0
    assert "site_url must be a valid http or https URL" in result.output


def test_list_jobs_and_get_job_commands_render_persisted_job(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(settings, "db_path", tmp_path / "cli-jobs.db")

    storage = Storage(settings.db_path)
    try:
        job = storage.add_job(
            Job(
                job_type="scope.report",
                status="completed",
                stage="completed",
                stage_message="Tracking report ready.",
                progress=100,
                scope_id=7,
                run_id=11,
                produced_artifacts={"output_path": str(tmp_path / "report.md")},
                artifact_summary={
                    "artifact_count": 1,
                    "artifact_keys": ["output_path"],
                },
                started_at=datetime.now(timezone.utc),
                finished_at=datetime.now(timezone.utc),
            )
        )
    finally:
        storage.close()

    list_result = runner.invoke(app, ["list-jobs", "--scope-id", "7"])
    assert list_result.exit_code == 0
    assert "scope.report" in list_result.output
    assert "completed" in list_result.output
    assert str(job.job_id) in list_result.output

    get_result = runner.invoke(app, ["get-job", str(job.job_id)])
    assert get_result.exit_code == 0
    assert f"job_id={job.job_id}" in get_result.output
    assert "stage=completed" in get_result.output
    assert "next_action=read_job_artifacts" in get_result.output
    assert "output_path" in get_result.output

    json_result = runner.invoke(app, ["get-job", str(job.job_id), "--json"])
    assert json_result.exit_code == 0
    json_payload = json.loads(json_result.output)
    assert json_payload["contract_version"] == "job_delivery.v1"
    assert json_payload["job"]["job_id"] == job.job_id
    assert (
        json_payload["artifact_contract"]["contract_version"] == "artifact_contract.v1"
    )
    assert json_payload["artifact_contract"]["primary_kind"] == "tracking_report"
    assert json_payload["artifact_contract"]["primary_path"] == str(
        tmp_path / "report.md"
    )
    assert json_payload["artifact_contract"]["path_map"]["output_path"] == str(
        tmp_path / "report.md"
    )


def test_export_tracking_report_writes_markdown_artifact(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "db_path", tmp_path / "cli-tracking.db")

    classification_path = tmp_path / "classification.yaml"
    classification_path.write_text(
        """
catalog: "dev"
sites:
  - site_key: "demo"
    display_name: "Demo"
    seed_url: "https://example.com/"
    homepage_url: "https://example.com/"
    fetch_mode: "http"
""".strip()
        + "\n",
        encoding="utf-8",
    )
    selection_path = tmp_path / "selection.yaml"
    selection_path.write_text(
        """
site_key: "demo"
generated_at: "2026-04-07T01:20:54-04:00"
selection_mode: "manual_with_agent_assist"
review_status: "recommended_draft"
business_goal: "Keep research."
selected_sections:
  - path: "/research"
    selection_reason: "Keep research."
""".strip()
        + "\n",
        encoding="utf-8",
    )
    scope_plan = build_monitor_scope(
        selection_path, classification_path=classification_path
    )
    scope_path = tmp_path / "monitor_scope.yaml"
    scope_path.write_text(render_scope_yaml_text(scope_plan), encoding="utf-8")

    task_path = tmp_path / "monitor_task.yaml"
    task_path.write_text(
        """
task_name: demo-watch
site_url: https://example.com/
task_description: Track research updates.
goal: Find changed research pages.
focus_topics:
  - research
report_style: briefing
change_severity_rules:
  new_page: medium
  changed_page: medium
  missing_page: medium
  new_file: high
  changed_file: medium
  missing_file: medium
handoff_requirements: []
notes: []
""".strip()
        + "\n",
        encoding="utf-8",
    )

    storage = Storage(settings.db_path)
    try:
        site = storage.add_site(Site(url="https://example.com/", name="Demo Tree"))
        scope = storage.add_crawl_scope(
            CrawlScope(
                site_id=site.id,
                seed_url="https://example.com/",
                allowed_origin="https://example.com",
                allowed_page_prefixes=["/research"],
                allowed_file_prefixes=["/"],
                fetch_mode="http",
                is_initialized=True,
            )
        )
        run = storage.add_crawl_run(
            CrawlRun(
                scope_id=scope.id,
                run_type="incremental",
                status="completed",
                started_at=datetime(2026, 4, 8, 12, 0, 0, tzinfo=timezone.utc),
                finished_at=datetime(2026, 4, 8, 12, 3, 0, tzinfo=timezone.utc),
                pages_seen=2,
                files_seen=1,
                pages_changed=1,
                files_changed=1,
            )
        )
        storage.update_crawl_scope(
            CrawlScope(
                **{
                    **scope.model_dump(),
                    "baseline_run_id": run.id,
                    "is_initialized": True,
                }
            )
        )
        page = storage.upsert_tracked_page(
            scope_id=scope.id,
            canonical_url="https://example.com/research/page-a",
            depth=1,
            run_id=run.id,
        )
        snapshot = _add_legacy_snapshot(
            storage,
            PageSnapshot(
                scope_id=scope.id,
                page_id=page.id,
                run_id=run.id,
                content_hash="hash-a",
                final_url="https://example.com/research/page-a",
            ),
        )
        storage.upsert_tracked_page(
            scope_id=scope.id,
            canonical_url="https://example.com/research/page-a",
            depth=1,
            run_id=run.id,
            latest_hash="hash-a",
            latest_snapshot_id=snapshot.id,
        )
        document = storage.add_document(
            Document(
                site_id=site.id,
                title="Research Report",
                url="https://example.com/files/report.pdf",
                download_url="https://example.com/files/report.pdf",
                page_url="https://example.com/research/page-a",
                downloaded_at=datetime(2026, 4, 8, 12, 2, 0, tzinfo=timezone.utc),
                local_path="data/downloads/_blobs/ab/report.pdf",
                sha256="abc123",
                doc_type="pdf",
            )
        )
        tracked_file = storage.upsert_tracked_file(
            scope_id=scope.id,
            canonical_url="https://example.com/files/report.pdf",
            run_id=run.id,
            latest_document_id=document.id,
            latest_sha256=document.sha256,
        )
        _add_legacy_observation(
            storage,
            FileObservation(
                scope_id=scope.id,
                run_id=run.id,
                page_id=page.id,
                file_id=tracked_file.id,
                document_id=document.id,
                discovered_url=tracked_file.canonical_url,
                download_url=tracked_file.canonical_url,
                tracked_local_path="data/downloads/_tracked/example.com/research/page-a/report--abc12345.pdf",
            ),
        )
    finally:
        storage.close()

    result = runner.invoke(
        app,
        [
            "export-tracking-report",
            "--scope-path",
            str(scope_path),
            "--task-path",
            str(task_path),
            "--run-id",
            str(run.id),
        ],
    )

    assert result.exit_code == 0
    assert "Saved tracking report:" in result.output
    written = list((tmp_path / "reports").glob("tracking_report_demo_*.md"))
    assert len(written) == 1
    markdown = written[0].read_text(encoding="utf-8")
    assert "# Tracking Report" in markdown
    assert "demo-watch" in markdown
    assert "Research Report" in markdown


def test_export_tracking_report_honors_explicit_output_path(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "db_path", tmp_path / "explicit-report.db")

    classification_path = tmp_path / "classification.yaml"
    classification_path.write_text(
        """
catalog: "dev"
sites:
  - site_key: "demo"
    display_name: "Demo"
    seed_url: "https://example.com/"
    homepage_url: "https://example.com/"
    fetch_mode: "http"
""".strip()
        + "\n",
        encoding="utf-8",
    )
    selection_path = tmp_path / "selection.yaml"
    selection_path.write_text(
        """
site_key: "demo"
generated_at: "2026-04-07T01:20:54-04:00"
selection_mode: "manual_with_agent_assist"
review_status: "recommended_draft"
business_goal: "Keep research."
selected_sections:
  - path: "/research"
    selection_reason: "Keep research."
""".strip()
        + "\n",
        encoding="utf-8",
    )
    scope_plan = build_monitor_scope(
        selection_path, classification_path=classification_path
    )
    scope_path = tmp_path / "monitor_scope.yaml"
    scope_path.write_text(render_scope_yaml_text(scope_plan), encoding="utf-8")

    storage = Storage(settings.db_path)
    try:
        site = storage.add_site(Site(url="https://example.com/", name="Demo Tree"))
        scope = storage.add_crawl_scope(
            CrawlScope(
                site_id=site.id,
                seed_url="https://example.com/",
                allowed_origin="https://example.com",
                allowed_page_prefixes=["/research"],
                allowed_file_prefixes=["/"],
                fetch_mode="http",
                is_initialized=True,
            )
        )
        run = storage.add_crawl_run(
            CrawlRun(
                scope_id=scope.id,
                run_type="bootstrap",
                status="completed",
                pages_seen=1,
            )
        )
        storage.update_crawl_scope(
            CrawlScope(
                **{
                    **scope.model_dump(),
                    "baseline_run_id": run.id,
                    "is_initialized": True,
                }
            )
        )
    finally:
        storage.close()

    explicit_output = tmp_path / "custom" / "tracking-report.yaml"
    result = runner.invoke(
        app,
        [
            "export-tracking-report",
            "--scope-path",
            str(scope_path),
            "--run-id",
            str(run.id),
            "--format",
            "yaml",
            "--output",
            str(explicit_output),
        ],
    )

    assert result.exit_code == 0
    assert explicit_output.exists()
    assert "site_key: demo" in explicit_output.read_text(encoding="utf-8")


def test_report_scope_rejects_invalid_format(tmp_path: Path):
    result = runner.invoke(
        app,
        [
            "report-scope",
            "--scope-path",
            str(tmp_path / "missing-scope.yaml"),
            "--format",
            "json",
        ],
    )

    assert result.exit_code != 0
    assert "--format must be one of: md, yaml" in result.output


def test_report_scope_command_supports_json_delivery_output(
    tmp_path: Path, monkeypatch
):
    report_path = tmp_path / "reports" / "tracking_report_demo.md"
    scope_path = tmp_path / "monitor_scope.yaml"
    scope_path.write_text(
        """
scope_fingerprint: demo
site_key: demo
display_name: Demo
catalog: dev
generated_at: 2026-04-14T00:00:00+00:00
selection_review_status: approved
selection_mode: manual
business_goal: Track research.
seed_url: https://example.com/
homepage_url: https://example.com/
fetch_mode: http
fetch_config_json: {}
tree_strategy: selected_scope
tree_budget_profile: selected_scope_default
file_scope_mode: site_root
allowed_page_prefixes:
  - /research
allowed_file_prefixes:
  - /
scope_id: 12
selected_focus_prefixes:
  - /research
excluded_page_prefixes: []
deferred_page_prefixes: []
excluded_categories: []
max_depth: 3
max_pages: 25
max_files: 10
based_on: {}
selection_summary: {}
notes: []
""".strip()
        + "\n",
        encoding="utf-8",
    )

    def fake_report_scope(**kwargs):
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text("# Scope Report\n", encoding="utf-8")
        return SimpleNamespace(
            output_path=report_path,
            output_format="md",
            report=SimpleNamespace(run_id=34),
        )

    monkeypatch.setattr(
        "web_listening.blocks.staged_workflow.report_scope", fake_report_scope
    )

    json_result = runner.invoke(
        app,
        [
            "report-scope",
            "--scope-path",
            str(scope_path),
            "--output",
            str(report_path),
            "--json",
        ],
    )

    assert json_result.exit_code == 0
    json_payload = json.loads(json_result.output)
    assert json_payload["contract_version"] == "job_delivery.v1"
    assert json_payload["job"]["job_type"] == "scope.report"
    assert json_payload["artifact_contract"]["primary_kind"] == "tracking_report"
    assert json_payload["artifact_contract"]["primary_path"] == str(report_path)


def test_report_scope_command_passes_acquisition_paths_and_records_artifacts(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(settings, "db_path", tmp_path / "report-scope-acquisition.db")
    report_path = tmp_path / "reports" / "tracking_report_demo.md"
    scope_path = tmp_path / "monitor_scope.yaml"
    profile_path = tmp_path / "acquisition_profile_demo.yaml"
    capture_attempt_path = tmp_path / "capture_attempt_demo.json"
    profile_path.write_text(
        "schema_version: acquisition-profile.v1\n", encoding="utf-8"
    )
    capture_attempt_path.write_text(
        '{"schema_version":"capture-attempt.v1"}\n', encoding="utf-8"
    )
    scope_path.write_text(
        """
scope_fingerprint: demo
site_key: demo
display_name: Demo
catalog: dev
generated_at: 2026-04-14T00:00:00+00:00
selection_review_status: approved
selection_mode: manual
business_goal: Track research.
seed_url: https://example.com/
homepage_url: https://example.com/
fetch_mode: http
fetch_config_json: {}
tree_strategy: selected_scope
tree_budget_profile: selected_scope_default
file_scope_mode: site_root
allowed_page_prefixes:
  - /research
allowed_file_prefixes:
  - /
scope_id: 12
selected_focus_prefixes:
  - /research
excluded_page_prefixes: []
deferred_page_prefixes: []
excluded_categories: []
max_depth: 3
max_pages: 25
max_files: 10
based_on: {}
selection_summary: {}
notes: []
""".strip()
        + "\n",
        encoding="utf-8",
    )

    def fake_report_scope(**kwargs):
        assert kwargs["acquisition_profile_path"] == str(profile_path)
        assert kwargs["capture_attempt_path"] == str(capture_attempt_path)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text("# Scope Report\n", encoding="utf-8")
        return SimpleNamespace(
            output_path=report_path,
            output_format="md",
            report=SimpleNamespace(run_id=34),
        )

    monkeypatch.setattr(
        "web_listening.blocks.staged_workflow.report_scope", fake_report_scope
    )

    result = runner.invoke(
        app,
        [
            "report-scope",
            "--scope-path",
            str(scope_path),
            "--output",
            str(report_path),
            "--acquisition-profile-path",
            str(profile_path),
            "--capture-attempt-path",
            str(capture_attempt_path),
            "--json",
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["artifacts"]["produced"]["acquisition_profile_path"] == str(
        profile_path
    )
    assert payload["artifacts"]["produced"]["capture_attempt_path"] == str(
        capture_attempt_path
    )


def test_bootstrap_scope_command_reports_saved_paths(tmp_path: Path, monkeypatch):
    report_path = tmp_path / "reports" / "bootstrap.md"
    summary_path = tmp_path / "reports" / "bootstrap-summary.md"
    scope_path = tmp_path / "monitor_scope.yaml"
    profile_path = tmp_path / "acquisition_profile.yaml"
    profile_path.write_text("profile_id: test\n", encoding="utf-8")
    scope_path.write_text(
        """
scope_fingerprint: demo
site_key: demo
display_name: Demo
catalog: dev
generated_at: 2026-04-14T00:00:00+00:00
selection_review_status: approved
selection_mode: manual
business_goal: Track research.
seed_url: https://example.com/
homepage_url: https://example.com/
fetch_mode: http
fetch_config_json: {}
tree_strategy: selected_scope
tree_budget_profile: selected_scope_default
file_scope_mode: site_root
allowed_page_prefixes:
  - /research
allowed_file_prefixes:
  - /
scope_id: 7
selected_focus_prefixes:
  - /research
excluded_page_prefixes: []
deferred_page_prefixes: []
excluded_categories: []
max_depth: 3
max_pages: 25
max_files: 10
based_on: {}
selection_summary: {}
notes: []
""".strip()
        + "\n",
        encoding="utf-8",
    )

    def fake_bootstrap_scope(**kwargs):
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text("# Bootstrap\n", encoding="utf-8")
        summary_path.write_text("# Summary\n", encoding="utf-8")
        return SimpleNamespace(
            plan=SimpleNamespace(scope_id=7),
            report_path=report_path,
            summary_path=summary_path,
            results=[SimpleNamespace(status="completed", scope_id=7, run_id=11)],
        )

    monkeypatch.setattr(
        "web_listening.blocks.staged_workflow.prepare_scope_execution",
        lambda **kwargs: SimpleNamespace(plan=SimpleNamespace(scope_id=7)),
    )
    monkeypatch.setattr(
        "web_listening.blocks.staged_workflow.bootstrap_scope", fake_bootstrap_scope
    )

    result = runner.invoke(
        app,
        [
            "bootstrap-scope",
            "--scope-path",
            str(scope_path),
            "--acquisition-profile-path",
            str(profile_path),
            "--report-path",
            str(report_path),
            "--summary-path",
            str(summary_path),
            "--include-summary",
        ],
    )

    assert result.exit_code == 0
    normalized_output = result.output.replace("\n", "")
    assert "Bootstrap scope finished" in result.output
    assert str(report_path).replace("\n", "") in normalized_output
    assert str(summary_path).replace("\n", "") in normalized_output
    assert "scope_id=7" in result.output
    assert "run_id=11" in result.output

    json_result = runner.invoke(
        app,
        [
            "bootstrap-scope",
            "--scope-path",
            str(scope_path),
            "--acquisition-profile-path",
            str(profile_path),
            "--report-path",
            str(report_path),
            "--summary-path",
            str(summary_path),
            "--include-summary",
            "--json",
        ],
    )

    assert json_result.exit_code == 0
    json_payload = json.loads(json_result.output)
    assert json_payload["contract_version"] == "job_delivery.v1"
    assert json_payload["job"]["job_type"] == "scope.bootstrap"
    assert json_payload["artifact_contract"]["primary_path"] == str(report_path)
    assert json_payload["artifact_contract"]["path_map"]["summary_path"] == str(
        summary_path
    )


@pytest.mark.parametrize("command", ["bootstrap-scope", "run-scope"])
def test_governed_scope_commands_expose_authority_options(command):
    result = runner.invoke(app, [command, "--help"])

    assert result.exit_code == 0
    assert "--acquisition-profile-path" in result.output
    assert "--site-skill-root" in result.output


@pytest.mark.parametrize(
    ("command", "job_type"),
    [("bootstrap-scope", "scope.bootstrap"), ("run-scope", "scope.run")],
)
def test_governed_scope_json_parser_errors_are_stable_redacted_and_stdout_only(
    command, job_type
):
    canary = "/tmp/SECRET-PARSER-CANARY-scope.yaml"
    args = [command, "--scope-path", canary, "--json"]

    first = runner.invoke(app, args)
    second = runner.invoke(app, args)

    assert first.exit_code == second.exit_code == 2
    assert first.stdout == second.stdout
    assert first.stderr == second.stderr == ""
    payload = json.loads(first.stdout)
    assert payload["contract_version"] == "job_delivery.v1"
    assert payload["job"]["job_type"] == job_type
    assert payload["job"]["status"] == "failed"
    assert payload["error"] == {
        "code": "parser.invalid",
        "detail": {},
        "is_retryable": False,
        "message": "invalid command arguments",
    }
    assert payload["artifacts"] == {"produced": {}, "summary": {}}
    assert payload["artifact_contract"]["path_map"] == {}
    assert "SECRET-PARSER-CANARY" not in first.output


@pytest.mark.parametrize(
    ("command", "job_type"),
    [("bootstrap-scope", "scope.bootstrap"), ("run-scope", "scope.run")],
)
def test_governed_scope_json_runtime_errors_are_stable_redacted_and_stdout_only(
    command,
    job_type,
    tmp_path: Path,
    monkeypatch,
):
    canary = f"SECRET-RUNTIME-CANARY:{tmp_path / 'scope.yaml'}"
    scope_path = tmp_path / "scope.yaml"
    profile_path = tmp_path / "profile.yaml"
    scope_path.write_text("site_key: demo\n", encoding="utf-8")
    profile_path.write_text("profile_id: demo\n", encoding="utf-8")

    def fail_after_parsing(_scope_path):
        raise RuntimeError(canary)

    monkeypatch.setattr(
        "web_listening.blocks.staged_workflow.prepare_scope_execution",
        lambda **kwargs: fail_after_parsing(kwargs["scope_path"]),
    )
    args = [
        command,
        "--scope-path",
        str(scope_path),
        "--acquisition-profile-path",
        str(profile_path),
        "--json",
    ]

    first = runner.invoke(app, args)
    second = runner.invoke(app, args)

    assert first.exit_code == second.exit_code == 1
    assert first.stdout == second.stdout
    assert first.stderr == second.stderr == ""
    payload = json.loads(first.stdout)
    assert payload["contract_version"] == "job_delivery.v1"
    assert payload["job"]["job_type"] == job_type
    assert payload["job"]["status"] == "failed"
    assert payload["job"]["stage"] == "runtime"
    assert payload["error"] == {
        "code": "runtime.failed",
        "detail": {},
        "is_retryable": False,
        "message": "command execution failed",
    }
    assert payload["artifacts"] == {"produced": {}, "summary": {}}
    assert payload["artifact_contract"]["path_map"] == {}
    assert "SECRET-RUNTIME-CANARY" not in first.output
    assert str(tmp_path) not in first.output

    human = runner.invoke(app, args[:-1])
    assert human.exit_code == 1
    assert isinstance(human.exception, RuntimeError)
    assert str(human.exception) == canary
    assert not human.stdout.lstrip().startswith("{")


def test_bootstrap_failed_result_is_generic_runtime_failure_and_is_not_persisted(
    tmp_path: Path,
    monkeypatch,
):
    canary = f"SECRET-BOOTSTRAP-CANARY:{tmp_path / 'private-report.md'}"
    scope_path = tmp_path / "scope.yaml"
    profile_path = tmp_path / "profile.yaml"
    scope_path.write_text("site_key: demo\n", encoding="utf-8")
    profile_path.write_text("profile_id: demo\n", encoding="utf-8")
    monkeypatch.setattr(
        "web_listening.blocks.staged_workflow.prepare_scope_execution",
        lambda **kwargs: SimpleNamespace(plan=SimpleNamespace(scope_id=7)),
    )
    monkeypatch.setattr(
        "web_listening.blocks.staged_workflow.bootstrap_scope",
        lambda **kwargs: SimpleNamespace(
            plan=SimpleNamespace(scope_id=7),
            report_path=tmp_path / "private-report.md",
            summary_path=None,
            results=[
                SimpleNamespace(
                    status="failed",
                    scope_id=7,
                    run_id=11,
                    notes=canary,
                )
            ],
        ),
    )
    persisted = []
    monkeypatch.setattr(
        "web_listening.blocks.job_orchestration.persist_job_result",
        lambda **kwargs: persisted.append(kwargs),
    )
    args = [
        "bootstrap-scope",
        "--scope-path",
        str(scope_path),
        "--acquisition-profile-path",
        str(profile_path),
        "--json",
    ]

    first = runner.invoke(app, args)
    second = runner.invoke(app, args)

    assert first.exit_code == second.exit_code == 1
    assert first.stdout == second.stdout
    assert first.stderr == second.stderr == ""
    payload = json.loads(first.stdout)
    assert payload["error"] == {
        "code": "runtime.failed",
        "detail": {},
        "is_retryable": False,
        "message": "command execution failed",
    }
    assert canary not in first.stdout
    assert str(tmp_path) not in first.stdout
    assert persisted == []

    human = runner.invoke(app, args[:-1])
    assert human.exit_code == 1
    assert isinstance(human.exception, RuntimeError)
    assert str(human.exception) == "bootstrap scope execution failed"
    assert not human.stdout.lstrip().startswith("{")
    assert canary not in human.stdout
    assert str(tmp_path) not in human.stdout
    assert persisted == []


def test_run_scope_initial_governed_rejection_is_persisted_acquisition_failure(
    tmp_path: Path,
    monkeypatch,
):
    db_path = tmp_path / "jobs.db"
    monkeypatch.setattr(settings, "db_path", db_path)
    scope_path = tmp_path / "scope.yaml"
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text("profile_id: demo\n", encoding="utf-8")
    scope_path.write_text(
        """
scope_fingerprint: demo
site_key: demo
display_name: Demo
catalog: dev
generated_at: 2026-04-14T00:00:00+00:00
selection_review_status: approved
selection_mode: manual
business_goal: Track research.
seed_url: https://example.com/
homepage_url: https://example.com/
fetch_mode: http
fetch_config_json: {}
tree_strategy: selected_scope
tree_budget_profile: selected_scope_default
file_scope_mode: site_root
allowed_page_prefixes: [/]
allowed_file_prefixes: [/]
scope_id: 5
selected_focus_prefixes: [/]
excluded_page_prefixes: []
deferred_page_prefixes: []
excluded_categories: []
max_depth: 3
max_pages: 25
max_files: 10
based_on: {}
selection_summary: {}
notes: []
""".strip()
        + "\n",
        encoding="utf-8",
    )
    closed = []

    class RejectedGateway:
        plan = SimpleNamespace(acquisition_fingerprint="a" * 64)

        def acquire(self, url, *, run_id, scope_id):
            return AcquisitionOutcome(
                request=SimpleNamespace(url=url, run_id=run_id),
                result=None,
                page=None,
                classification="executor_error",
                attempts=("web_http",),
                coverage_complete=True,
                attempt_records=(SimpleNamespace(reason="executor_error"),),
            )

        def close(self):
            closed.append(True)

    monkeypatch.setattr(
        "web_listening.blocks.staged_workflow._compile_acquisition_gateway",
        lambda *args, **kwargs: RejectedGateway(),
    )
    monkeypatch.setattr(
        "web_listening.blocks.staged_workflow.run_scope",
        lambda **kwargs: pytest.fail("rejected admission must not enter staged run"),
    )

    response = runner.invoke(
        app,
        [
            "run-scope",
            "--scope-path",
            str(scope_path),
            "--acquisition-profile-path",
            str(profile_path),
            "--json",
        ],
    )

    assert response.exit_code == 1
    payload = json.loads(response.stdout)
    acquisition = payload["acquisition_result"]
    assert payload["job"]["status"] == "failed"
    assert payload["error"]["code"] == "acquisition.not_full_success"
    assert acquisition["status"] == "failed"
    assert acquisition["full_success"] is False
    assert acquisition["counts"] == {
        "requested": 1,
        "succeeded": 0,
        "failed": 1,
        "unresolved": 0,
        "valid_snapshots": 0,
        "failed_evidence": 1,
    }
    assert acquisition["dispositions"] == [
        {
            "task_id": "demo",
            "requested_url": "https://example.com/",
            "disposition": "failed",
            "reason": "capture.executor_error",
            "artifact_id": None,
        }
    ]
    storage = Storage(db_path)
    try:
        jobs = storage.list_jobs(job_type="scope.run")
    finally:
        storage.close()
    assert len(jobs) == 1
    assert jobs[0].acquisition_result == acquisition
    assert closed == [True]


def test_run_scope_rollback_required_failure_stays_governed_and_unpersisted(
    tmp_path: Path,
    monkeypatch,
):
    db_path = tmp_path / "jobs.db"
    monkeypatch.setattr(settings, "db_path", db_path)
    scope_path = tmp_path / "scope.yaml"
    profile_path = tmp_path / "profile.yaml"
    scope_path.write_text("site_key: demo\n", encoding="utf-8")
    profile_path.write_text("profile_id: demo\n", encoding="utf-8")
    failure = AccessGatewayTransportError(
        "timeout", "SECRET-ROLLBACK-REQUIRED", retryable=True
    )

    def fail_prepare(**kwargs):
        del kwargs
        raise failure

    monkeypatch.setattr(
        "web_listening.blocks.staged_workflow.prepare_scope_execution", fail_prepare
    )

    response = runner.invoke(
        app,
        [
            "run-scope",
            "--scope-path",
            str(scope_path),
            "--acquisition-profile-path",
            str(profile_path),
            "--json",
        ],
    )

    assert response.exit_code == 1
    assert json.loads(response.stdout) == governed_read_failure_payload(failure)
    assert "acquisition_result" not in response.stdout
    assert "SECRET-ROLLBACK-REQUIRED" not in response.stdout
    assert not db_path.exists()


def test_run_scope_arbitrary_staged_failure_stays_generic_and_unpersisted(
    tmp_path: Path,
    monkeypatch,
):
    scope_path = tmp_path / "scope.yaml"
    profile_path = tmp_path / "profile.yaml"
    scope_path.write_text("site_key: demo\n", encoding="utf-8")
    profile_path.write_text("profile_id: demo\n", encoding="utf-8")
    canary = "SECRET-STAGED-RUNTIME"
    monkeypatch.setattr(
        "web_listening.blocks.staged_workflow.prepare_scope_execution",
        lambda **kwargs: SimpleNamespace(plan=SimpleNamespace(scope_id=5)),
    )

    def fail_staged(**kwargs):
        del kwargs
        raise RuntimeError(canary)

    monkeypatch.setattr(
        "web_listening.blocks.staged_workflow.run_scope", fail_staged
    )
    persisted = []
    monkeypatch.setattr(
        "web_listening.blocks.job_orchestration.persist_job_result",
        lambda **kwargs: persisted.append(kwargs),
    )

    response = runner.invoke(
        app,
        [
            "run-scope",
            "--scope-path",
            str(scope_path),
            "--acquisition-profile-path",
            str(profile_path),
            "--json",
        ],
    )

    assert response.exit_code == 1
    payload = json.loads(response.stdout)
    assert payload["error"] == {
        "code": "runtime.failed",
        "detail": {},
        "is_retryable": False,
        "message": "command execution failed",
    }
    assert "acquisition_result" not in payload
    assert canary not in response.stdout
    assert persisted == []


@pytest.mark.parametrize("command", ["bootstrap-scope", "run-scope"])
def test_governed_scope_human_parser_errors_remain_human(command):
    result = runner.invoke(app, [command])

    assert result.exit_code == 2
    assert "Usage:" in result.output
    assert not result.output.lstrip().startswith("{")


@pytest.mark.parametrize(
    ("command", "staged_name", "job_type"),
    [
        ("bootstrap-scope", "bootstrap_scope", "scope.bootstrap"),
        ("run-scope", "run_scope", "scope.run"),
    ],
)
def test_scope_cli_prepares_once_and_uses_sealed_artifact_plan(
    command,
    staged_name,
    job_type,
    tmp_path: Path,
    monkeypatch,
):
    scope_path = tmp_path / "scope.yaml"
    profile_path = tmp_path / "profile.yaml"
    scope_path.write_text("original authority", encoding="utf-8")
    profile_path.write_text("original profile", encoding="utf-8")
    sealed_plan = SimpleNamespace(scope_id=7)
    prepared = SimpleNamespace(plan=sealed_plan)
    prepare_calls = []

    def prepare_once(**kwargs):
        prepare_calls.append(kwargs)
        scope_path.write_text("changed authority", encoding="utf-8")
        profile_path.write_text("changed profile", encoding="utf-8")
        return prepared

    def execute_once(**kwargs):
        assert kwargs["prepared"] is prepared
        if staged_name == "bootstrap_scope":
            return SimpleNamespace(
                plan=sealed_plan,
                report_path=tmp_path / "bootstrap.md",
                summary_path=None,
                results=[SimpleNamespace(status="completed", scope_id=7, run_id=11)],
            )
        return SimpleNamespace(
            plan=sealed_plan,
            report_path=tmp_path / "run.md",
            acquisition_result_v2=acquisition_batch_result_v2_from_scope_run(
                CrawlRun(id=11, scope_id=7, status="completed", pages_seen=1),
                site_key="demo", requested_url="https://example.com/", artifact_id="scope-run-11:report",
            ),
            result=SimpleNamespace(
                site_key="demo",
                seed_url="https://example.com/",
                scope_id=7,
                run_id=11,
                status="completed",
                pages_seen=1,
                files_seen=0,
                page_failures=0,
                file_failures=0,
            ),
        )

    monkeypatch.setattr(
        "web_listening.blocks.monitor_scope_planner.load_monitor_scope_plan",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("preliminary scope load")),
    )
    monkeypatch.setattr(
        "web_listening.blocks.staged_workflow.prepare_scope_execution",
        prepare_once,
    )
    monkeypatch.setattr(
        f"web_listening.blocks.staged_workflow.{staged_name}",
        execute_once,
    )
    persisted = []
    monkeypatch.setattr(
        "web_listening.blocks.job_orchestration.persist_job_result",
        lambda **kwargs: (
            persisted.append(kwargs)
            or SimpleNamespace(
                job_id="job-1",
                job_type=job_type,
                status="succeeded",
                stage="completed",
                scope_id=7,
                run_id=11,
                produced_artifacts={},
                artifact_contract={"path_map": {}},
            )
        ),
    )

    result = runner.invoke(
        app,
        [
            command,
            "--scope-path",
            str(scope_path),
            "--acquisition-profile-path",
            str(profile_path),
        ],
    )

    assert result.exit_code == 0, result.output
    assert len(prepare_calls) == 1
    assert persisted[0]["scope_id"] == sealed_plan.scope_id


def test_run_scope_command_reports_saved_paths(tmp_path: Path, monkeypatch):
    report_path = tmp_path / "reports" / "run.md"
    scope_path = tmp_path / "monitor_scope.yaml"
    profile_path = tmp_path / "acquisition_profile.yaml"
    profile_path.write_text("profile_id: test\n", encoding="utf-8")
    scope_path.write_text(
        """
scope_fingerprint: demo
site_key: demo
display_name: Demo
catalog: dev
generated_at: 2026-04-14T00:00:00+00:00
selection_review_status: approved
selection_mode: manual
business_goal: Track research.
seed_url: https://example.com/
homepage_url: https://example.com/
fetch_mode: http
fetch_config_json: {}
tree_strategy: selected_scope
tree_budget_profile: selected_scope_default
file_scope_mode: site_root
allowed_page_prefixes:
  - /research
allowed_file_prefixes:
  - /
scope_id: 5
selected_focus_prefixes:
  - /research
excluded_page_prefixes: []
deferred_page_prefixes: []
excluded_categories: []
max_depth: 3
max_pages: 25
max_files: 10
based_on: {}
selection_summary: {}
notes: []
""".strip()
        + "\n",
        encoding="utf-8",
    )

    def fake_run_scope(**kwargs):
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text("# Run\n", encoding="utf-8")
        return SimpleNamespace(
            plan=SimpleNamespace(scope_id=5),
            report_path=report_path,
            acquisition_result_v2=acquisition_batch_result_v2_from_scope_run(
                CrawlRun(id=9, scope_id=5, status="completed", pages_seen=1),
                site_key="demo", requested_url="https://example.com/", artifact_id="scope-run-9:report",
            ),
            result=SimpleNamespace(
                site_key="demo",
                seed_url="https://example.com/",
                status="completed",
                scope_id=5,
                run_id=9,
                pages_seen=1,
                files_seen=0,
                page_failures=0,
                file_failures=0,
            ),
        )

    monkeypatch.setattr(
        "web_listening.blocks.staged_workflow.prepare_scope_execution",
        lambda **kwargs: SimpleNamespace(plan=SimpleNamespace(scope_id=5)),
    )
    monkeypatch.setattr(
        "web_listening.blocks.staged_workflow.run_scope", fake_run_scope
    )

    result = runner.invoke(
        app,
        [
            "run-scope",
            "--scope-path",
            str(scope_path),
            "--acquisition-profile-path",
            str(profile_path),
            "--report-path",
            str(report_path),
        ],
    )

    assert result.exit_code == 0
    assert "Run scope finished" in result.output
    assert report_path.name in result.output
    assert "scope_id=5" in result.output
    assert "run_id=9" in result.output

    json_result = runner.invoke(
        app,
        [
            "run-scope",
            "--scope-path",
            str(scope_path),
            "--acquisition-profile-path",
            str(profile_path),
            "--report-path",
            str(report_path),
            "--json",
        ],
    )

    assert json_result.exit_code == 0
    json_payload = json.loads(json_result.output)
    assert json_payload["contract_version"] == "job_delivery.v1"
    assert json_payload["job"]["job_type"] == "scope.run"
    assert json_payload["artifact_contract"]["primary_path"] == str(report_path)
    assert json_payload["artifact_contract"]["path_map"]["report_path"] == str(
        report_path
    )


@pytest.mark.parametrize(
    (
        "pages_seen",
        "files_seen",
        "page_failures",
        "file_failures",
        "expected_exit",
        "expected_status",
    ),
    [
        (2, 1, 0, 0, 0, "succeeded"),
        (2, 1, 1, 0, 1, "partial"),
        (2, 1, 0, 1, 1, "partial"),
        (0, 0, 1, 0, 1, "failed"),
    ],
    ids=["fully-successful", "mixed-page", "mixed-file", "failed"],
)
def test_run_scope_json_exposes_and_persists_canonical_acquisition_result(
    pages_seen,
    files_seen,
    page_failures,
    file_failures,
    expected_exit,
    expected_status,
    tmp_path: Path,
    monkeypatch,
):
    report_path = tmp_path / "run.md"
    scope_path = tmp_path / "scope.yaml"
    profile_path = tmp_path / "profile.yaml"
    scope_path.write_text("site_key: demo\n", encoding="utf-8")
    profile_path.write_text("profile_id: demo\n", encoding="utf-8")
    plan = SimpleNamespace(scope_id=5, site_key="demo", seed_url="https://example.com/")
    run_result = SimpleNamespace(
        site_key="demo",
        seed_url="https://example.com/",
        status="completed",
        scope_id=5,
        run_id=9,
        pages_seen=pages_seen,
        files_seen=files_seen,
        page_failures=page_failures,
        file_failures=file_failures,
    )
    v2 = acquisition_batch_result_v2_from_scope_run(
        CrawlRun(id=9, scope_id=5, status="completed", pages_seen=pages_seen, files_seen=files_seen),
        site_key=run_result.site_key, requested_url=run_result.seed_url, artifact_id="scope-run-9:report",
        page_failures=page_failures, file_failures=file_failures,
    )
    artifacts = SimpleNamespace(plan=plan, report_path=report_path, result=run_result, acquisition_result_v2=v2)
    persisted = []

    monkeypatch.setattr(
        "web_listening.blocks.staged_workflow.prepare_scope_execution",
        lambda **kwargs: SimpleNamespace(plan=plan),
    )
    monkeypatch.setattr(
        "web_listening.blocks.staged_workflow.run_scope", lambda **kwargs: artifacts
    )

    def fake_persist(**kwargs):
        persisted.append(kwargs)
        return Job(job_id=1, **kwargs)

    monkeypatch.setattr(
        "web_listening.blocks.job_orchestration.persist_job_result", fake_persist
    )

    args = [
        "run-scope",
        "--scope-path",
        str(scope_path),
        "--acquisition-profile-path",
        str(profile_path),
        "--report-path",
        str(report_path),
        "--json",
    ]
    first = runner.invoke(app, args)
    second = runner.invoke(app, args)

    assert first.exit_code == second.exit_code == expected_exit
    payload = json.loads(first.stdout)
    second_payload = json.loads(second.stdout)
    acquisition = payload["acquisition_result"]
    assert acquisition == second_payload["acquisition_result"]
    assert acquisition == persisted[0]["acquisition_result"]
    assert payload["acquisition_result_v2"] == persisted[0]["acquisition_result_v2"] == v2
    assert acquisition["schema_version"] == "acquisition-batch-result.v1"
    assert acquisition["authoritative_status"] == "completed"
    assert acquisition["status"] == expected_status
    assert acquisition["full_success"] is (expected_status == "succeeded")
    assert payload["job"]["status"] == (
        "completed" if expected_status == "succeeded" else "failed"
    )
    assert payload["error"]["code"] == (
        "" if expected_status == "succeeded" else "acquisition.not_full_success"
    )
    assert acquisition["counts"] == {
        "requested": 1,
        "succeeded": 1 if expected_status == "succeeded" else 0,
        "failed": 0 if expected_status == "succeeded" else 1,
        "unresolved": 0,
        "valid_snapshots": pages_seen + files_seen,
        "failed_evidence": page_failures + file_failures,
    }
    assert len(acquisition["dispositions"]) == 1
    assert persisted[0]["status"] == (
        "completed" if expected_status == "succeeded" else "failed"
    )
    assert len(persisted) == 2
    assert persisted[0]["acquisition_result"] == persisted[1]["acquisition_result"]


def test_export_manifest_writes_json_yaml_and_markdown_artifacts(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "db_path", tmp_path / "manifest.db")

    classification_path = tmp_path / "classification.yaml"
    classification_path.write_text(
        """
catalog: "dev"
sites:
  - site_key: "demo"
    display_name: "Demo"
    seed_url: "https://example.com/"
    homepage_url: "https://example.com/"
    fetch_mode: "http"
""".strip()
        + "\n",
        encoding="utf-8",
    )
    selection_path = tmp_path / "selection.yaml"
    selection_path.write_text(
        """
site_key: "demo"
generated_at: "2026-04-07T01:20:54-04:00"
selection_mode: "manual_with_agent_assist"
review_status: "recommended_draft"
business_goal: "Keep research."
selected_sections:
  - path: "/research"
    selection_reason: "Keep research."
""".strip()
        + "\n",
        encoding="utf-8",
    )
    scope_plan = build_monitor_scope(
        selection_path, classification_path=classification_path
    )
    scope_path = tmp_path / "monitor_scope.yaml"
    scope_path.write_text(render_scope_yaml_text(scope_plan), encoding="utf-8")

    storage = Storage(settings.db_path)
    try:
        site = storage.add_site(Site(url="https://example.com/", name="Demo Tree"))
        scope = storage.add_crawl_scope(
            CrawlScope(
                site_id=site.id,
                seed_url="https://example.com/",
                allowed_origin="https://example.com",
                allowed_page_prefixes=["/research"],
                allowed_file_prefixes=["/"],
                fetch_mode="http",
                is_initialized=True,
            )
        )
        run = storage.add_crawl_run(
            CrawlRun(
                scope_id=scope.id,
                run_type="bootstrap",
                status="completed",
                pages_seen=1,
                files_seen=1,
            )
        )
        storage.update_crawl_scope(
            CrawlScope(
                **{
                    **scope.model_dump(),
                    "baseline_run_id": run.id,
                    "is_initialized": True,
                }
            )
        )
        page = storage.upsert_tracked_page(
            scope_id=scope.id,
            canonical_url="https://example.com/research/page-a",
            depth=1,
            run_id=run.id,
        )
        document = storage.add_document(
            Document(
                site_id=site.id,
                title="Research Report",
                url="https://example.com/files/report.pdf",
                download_url="https://example.com/files/report.pdf",
                page_url="https://example.com/research/page-a",
                downloaded_at=datetime(2026, 4, 8, 12, 2, 0, tzinfo=timezone.utc),
                local_path="data/downloads/_blobs/ab/report.pdf",
                tracked_local_path="data/downloads/_tracked/example.com/research/page-a/report--abc12345.pdf",
                sha256="abc123",
                doc_type="pdf",
            )
        )
        tracked_file = storage.upsert_tracked_file(
            scope_id=scope.id,
            canonical_url="https://example.com/files/report.pdf",
            run_id=run.id,
            latest_document_id=document.id,
            latest_sha256=document.sha256,
        )
        _add_legacy_observation(
            storage,
            FileObservation(
                scope_id=scope.id,
                run_id=run.id,
                page_id=page.id,
                file_id=tracked_file.id,
                document_id=document.id,
                discovered_url=tracked_file.canonical_url,
                download_url=tracked_file.canonical_url,
                tracked_local_path="data/downloads/_tracked/example.com/research/page-a/report--abc12345.pdf",
            ),
        )
    finally:
        storage.close()

    result = runner.invoke(
        app,
        [
            "export-manifest",
            "--scope-path",
            str(scope_path),
            "--run-id",
            str(run.id),
        ],
    )

    assert result.exit_code == 0
    assert "Saved scope manifest" in result.output
    written_json = list(
        (tmp_path / "manifests").glob("web_listening_manifest_demo-run-*.json")
    )
    written_yaml = list((tmp_path / "plans").glob("document_manifest_demo-run-*.yaml"))
    written_md = list((tmp_path / "reports").glob("document_manifest_demo-run-*.md"))
    assert len(written_json) == 1
    assert len(written_yaml) == 1
    assert len(written_md) == 1
    manifest_payload = json.loads(written_json[0].read_text(encoding="utf-8"))
    assert manifest_payload["schema_version"] == "web-listening-manifest.v1"
    assert manifest_payload["artifact_root"] == ".."
    report_hash = sha256(written_md[0].read_bytes()).hexdigest()
    assert {row["kind"]: row["sha256"] for row in manifest_payload["artifacts"]["compatibility_exports"]} == {
        "document_manifest_yaml": sha256(written_yaml[0].read_bytes()).hexdigest(),
        "document_manifest_markdown": report_hash,
    }
    assert [row["sha256"] for row in manifest_payload["artifacts"]["reports"]] == [report_hash]
    assert manifest_payload["run"]["output_paths"][0].startswith("manifests/")
    assert manifest_payload["run"]["output_paths"][1].startswith("plans/")
    assert manifest_payload["downloaded_assets"][0]["tracked_path"].endswith(
        "report--abc12345.pdf"
    )
    assert "Research Report" in written_yaml[0].read_text(encoding="utf-8")
    assert "Scope Document Manifest" in written_md[0].read_text(encoding="utf-8")

    json_result = runner.invoke(
        app,
        [
            "export-manifest",
            "--scope-path",
            str(scope_path),
            "--run-id",
            str(run.id),
            "--json",
        ],
    )

    assert json_result.exit_code == 0
    json_payload = json.loads(json_result.output)
    assert json_payload["contract_version"] == "job_delivery.v1"
    assert json_payload["job"]["job_type"] == "scope.manifest"
    assert json_payload["artifact_contract"]["primary_kind"] == "web_listening_manifest"
    assert json_payload["artifact_contract"]["path_map"]["manifest_json_path"].endswith(
        ".json"
    )
    assert json_payload["artifact_contract"]["path_map"]["yaml_path"].endswith(".yaml")


def test_export_manifest_command_passes_acquisition_paths_and_records_artifacts(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(
        settings, "db_path", tmp_path / "export-manifest-acquisition.db"
    )
    scope_path = tmp_path / "monitor_scope.yaml"
    profile_path = tmp_path / "acquisition_profile_demo.yaml"
    capture_attempt_path = tmp_path / "capture_attempt_demo.json"
    yaml_path = tmp_path / "plans" / "document_manifest_demo.yaml"
    report_path = tmp_path / "reports" / "document_manifest_demo.md"
    json_path = tmp_path / "manifests" / "web_listening_manifest_demo.json"
    profile_path.write_text(
        "schema_version: acquisition-profile.v1\n", encoding="utf-8"
    )
    capture_attempt_path.write_text(
        '{"schema_version":"capture-attempt.v1"}\n', encoding="utf-8"
    )
    scope_path.write_text(
        """
scope_fingerprint: demo
site_key: demo
display_name: Demo
catalog: dev
generated_at: 2026-04-14T00:00:00+00:00
selection_review_status: approved
selection_mode: manual
business_goal: Track research.
seed_url: https://example.com/
homepage_url: https://example.com/
fetch_mode: http
fetch_config_json: {}
tree_strategy: selected_scope
tree_budget_profile: selected_scope_default
file_scope_mode: site_root
allowed_page_prefixes:
  - /research
allowed_file_prefixes:
  - /
scope_id: 12
selected_focus_prefixes:
  - /research
excluded_page_prefixes: []
deferred_page_prefixes: []
excluded_categories: []
max_depth: 3
max_pages: 25
max_files: 10
based_on: {}
selection_summary: {}
notes: []
""".strip()
        + "\n",
        encoding="utf-8",
    )

    def fake_export_manifest(**kwargs):
        assert kwargs["acquisition_profile_path"] == str(profile_path)
        assert kwargs["capture_attempt_path"] == str(capture_attempt_path)
        yaml_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.parent.mkdir(parents=True, exist_ok=True)
        yaml_path.write_text("site_key: demo\n", encoding="utf-8")
        report_path.write_text("# Manifest\n", encoding="utf-8")
        json_path.write_text("{}\n", encoding="utf-8")
        return SimpleNamespace(
            manifest=SimpleNamespace(run_id=34),
            yaml_path=yaml_path,
            report_path=report_path,
            manifest_json={},
            manifest_json_path=json_path,
        )

    monkeypatch.setattr(
        "web_listening.blocks.staged_workflow.export_manifest", fake_export_manifest
    )

    result = runner.invoke(
        app,
        [
            "export-manifest",
            "--scope-path",
            str(scope_path),
            "--yaml-path",
            str(yaml_path),
            "--report-path",
            str(report_path),
            "--manifest-json-path",
            str(json_path),
            "--acquisition-profile-path",
            str(profile_path),
            "--capture-attempt-path",
            str(capture_attempt_path),
            "--json",
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["artifacts"]["produced"]["acquisition_profile_path"] == str(
        profile_path
    )
    assert payload["artifacts"]["produced"]["capture_attempt_path"] == str(
        capture_attempt_path
    )
