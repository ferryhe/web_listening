import json

import pytest
from typer.testing import CliRunner

import web_listening.site_skill_registry as registry
from web_listening.cli import app


@pytest.mark.parametrize("args,key", [
    (["list-site-skills", "--root", ".", "--json"], "skills"),
    (["inspect-site-skill", "--root", ".", "--site-key", "example-news", "--version", "1.0.0", "--package-digest", "a" * 64, "--json"], "skill"),
    (["validate-site-skill", "--package-path", ".", "--json"], "skill"),
])
def test_unsupported_registry_cli_has_actionable_diagnostic(monkeypatch, args, key):
    monkeypatch.setattr(registry, "_REGISTRY_SUPPORTED", False, raising=False)
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 1
    payload = json.loads(result.stdout)[key]
    if isinstance(payload, list):
        payload = payload[0]
    diagnostic = payload["diagnostics"][0]
    assert diagnostic["code"] == "registry.unsupported_platform"
    assert "WSL" in diagnostic["message"]
    assert "Traceback" not in result.output


def test_unsupported_registry_contract_is_explicit(monkeypatch):
    monkeypatch.setattr(registry, "_REGISTRY_SUPPORTED", False, raising=False)
    with pytest.raises(LookupError, match="WSL"):
        registry.resolve_site_skill_contract(site_key="example-news", version="1.0.0", package_sha256="a" * 64)


def test_unsupported_preview_is_actionable_and_offline(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import socket
    import web_listening.blocks.monitor_scope_planner as planner

    monkeypatch.setattr(registry, "_REGISTRY_SUPPORTED", False)
    monkeypatch.setattr(socket, "create_connection", lambda *args, **kwargs: pytest.fail("unexpected network request"))
    monkeypatch.setattr(planner, "load_monitor_scope_plan", lambda *args, **kwargs: SimpleNamespace(
        site_key="example-news", based_on={"site_skill_version": "1.0.0", "site_skill_package_sha256": "a" * 64}
    ))
    scope = tmp_path / "scope.yaml"
    scope.write_text("{}", encoding="utf-8")
    result = CliRunner().invoke(app, ["preview-execution-plan", "--scope-path", str(scope), "--json"])
    assert result.exit_code == 2
    error = json.loads(result.stdout)["error"]
    assert error["code"] == "registry.unsupported_platform"
    assert "WSL" in error["message"]
    assert "Traceback" not in result.output
