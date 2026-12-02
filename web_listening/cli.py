from __future__ import annotations

import json
import re
import sys
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import NoReturn, Optional, Protocol
from urllib.parse import urlparse

import typer
from click import UsageError as ClickUsageError
from click.exceptions import Exit as ClickExit
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from typer.core import TyperGroup

from web_listening.blocks.governed_read import (
    AccessRejectedError,
    GOVERNED_READ_RUNTIME_ERRORS,
    access_rejection_payload,
    governed_read_failure_payload,
)
from web_listening.blocks.http_budget import (
    HttpBudgetError,
    HttpBudgetSpec,
    default_http_budget_path,
    http_budget_delivery_stage,
    read_http_budget,
)
from web_listening.exploration import parser_error_result, register_exploration_commands
from web_listening.exploration_batch import register_exploration_batch_commands

try:
    from typer._click.exceptions import Exit as TyperExit
except ImportError:  # pragma: no cover - depends on Typer's Click packaging.
    TyperExit = ClickExit

try:
    from typer._click.exceptions import UsageError as TyperUsageError
except ImportError:  # pragma: no cover - depends on Typer's Click packaging.
    TyperUsageError = ClickUsageError


_SITE_SKILL_JSON_SCHEMAS = {
    "list-site-skills": ("site-skill-list.v1", "skills"),
    "inspect-site-skill": ("site-skill-inspect.v1", "skill"),
    "validate-site-skill": ("site-skill-validation.v1", "skill"),
    "preview-execution-plan": ("acquisition-execution-plan-preview.v1", "plan"),
    "bootstrap-scope": ("job_delivery.v1", "scope.bootstrap"),
    "run-scope": ("job_delivery.v1", "scope.run"),
    "export-manifest": ("job_delivery.v1", "scope.manifest"),
}
_HISTORICAL_BASELINE_COMMANDS = {"preview-historical-baseline", "import-historical-baseline"}
_ACCESS_CONTRACT_COMMAND = "validate-access-contract"
_ACQUISITION_CONTRACT_COMMAND = "validate-acquisition-contract"


def _access_contract_error_json() -> str:
    from web_listening.contracts.access_decision import AccessRejectionErrorEnvelope
    from web_listening.contracts.site_diagnostic import canonical_json

    envelope = AccessRejectionErrorEnvelope(
        schema_version="access-rejection-error.v1",
        outcome="error",
        reason_code="contract.invalid",
        message="access contract validation failed",
        retryable=False,
        evidence=None,
    )
    return canonical_json(envelope.model_dump(mode="json"))


def _emit_access_contract_error() -> None:
    typer.echo(_access_contract_error_json())


def _emit_acquisition_contract_error(reason_code: str) -> None:
    from web_listening.blocks.acquisition_contract import (
        acquisition_contract_error_result,
    )
    from web_listening.contracts.site_diagnostic import canonical_json

    typer.echo(canonical_json(acquisition_contract_error_result(reason_code)))


def _parser_failure(command: str, message: str) -> dict[str, object]:
    if command in _HISTORICAL_BASELINE_COMMANDS:
        from web_listening.blocks.historical_baseline import RESULT_SCHEMA

        return {
            "schema_version": RESULT_SCHEMA,
            "status": "rejected",
            "target_requests": 0,
            "new_discoveries": 0,
            "diagnostics": [{"code": "parser.invalid", "field": ".", "url": None, "message": message}],
        }
    schema, payload_key = _SITE_SKILL_JSON_SCHEMAS[command]
    if schema == "job_delivery.v1":
        return {
            "contract_version": schema,
            "job": {
                "job_id": None,
                "job_type": payload_key,
                "status": "failed",
                "stage": "parser",
                "stage_message": "invalid command arguments",
                "progress": 0,
                "scope_id": None,
                "run_id": None,
                "accepted_at": None,
                "started_at": None,
                "finished_at": None,
            },
            "error": {
                "message": "invalid command arguments",
                "code": "parser.invalid",
                "detail": {},
                "is_retryable": False,
            },
            "artifacts": {"produced": {}, "summary": {}},
            "artifact_contract": {
                "contract_version": "artifact_contract.v1",
                "primary_key": "",
                "primary_kind": "",
                "primary_path": "",
                "path_keys": [],
                "path_map": {},
            },
            "next_action": "inspect_job_error",
        }
    if command == "preview-execution-plan":
        return {
            "schema_version": schema,
            "ok": False,
            "plan": None,
            "error": {
                "code": "parser.invalid",
                "field": ".",
                "message": "invalid command arguments",
            },
        }
    failure = {
        "path": ".",
        "valid": False,
        "site_key": None,
        "version": None,
        "skill_id": None,
        "manifest_sha256": None,
        "package_digest_algorithm": "sha256:web-listening.site-skill-package.v1",
        "package_sha256": None,
        "script_sha256": {},
        "diagnostics": [{"code": "parser.invalid", "path": ".", "message": message}],
    }
    return {
        "schema_version": schema,
        payload_key: [failure] if payload_key == "skills" else failure,
    }


def _runtime_failure(command: str, *, http_budget_operation_id: str | None = None) -> dict[str, object]:
    schema, job_type = _SITE_SKILL_JSON_SCHEMAS[command]
    return {
        "contract_version": schema,
        "job": {
            "job_id": None,
            "job_type": job_type,
            "status": "failed",
            "stage": "runtime",
            "stage_message": "command execution failed",
            "progress": 0,
            "scope_id": None,
            "run_id": None,
            "accepted_at": None,
            "started_at": None,
            "finished_at": None,
        },
        "error": {
            "message": "command execution failed",
            "code": "runtime.failed",
            "detail": {},
            "is_retryable": False,
        },
        "artifacts": {
            "produced": {},
            "summary": (
                {"http_budget_operation_id": http_budget_operation_id}
                if http_budget_operation_id is not None else {}
            ),
        },
        "artifact_contract": {
            "contract_version": "artifact_contract.v1",
            "primary_key": "",
            "primary_kind": "",
            "primary_path": "",
            "path_keys": [],
            "path_map": {},
        },
        "next_action": "inspect_job_error",
    }


class _SiteSkillJsonGroup(TyperGroup):
    def main(
        self,
        args: list[str] | None = None,
        prog_name: str | None = None,
        complete_var: str | None = None,
        standalone_mode: bool = True,
        windows_expand_args: bool = True,
        **extra: object,
    ) -> object:
        argv = list(sys.argv[1:] if args is None else args)
        command = next((arg for arg in argv if not arg.startswith("-")), "")
        json_requested = "--json" in argv
        json_aware_command = command in (_SITE_SKILL_JSON_SCHEMAS.keys() | _HISTORICAL_BASELINE_COMMANDS) or command in {
            _ACCESS_CONTRACT_COMMAND,
            _ACQUISITION_CONTRACT_COMMAND,
            "read-page",
            "download-file",
            "extract-pdf",
            "collect",
            "list-exploration-tools",
        }
        if not json_aware_command or not json_requested:
            return super().main(
                args=args,
                prog_name=prog_name,
                complete_var=complete_var,
                standalone_mode=standalone_mode,
                windows_expand_args=windows_expand_args,
                **extra,
            )

        try:
            result = super().main(
                args=args,
                prog_name=prog_name,
                complete_var=complete_var,
                standalone_mode=False,
                windows_expand_args=windows_expand_args,
                **extra,
            )
        except (ClickExit, TyperExit) as exc:
            if standalone_mode:
                raise SystemExit(exc.exit_code) from None
            return exc.exit_code
        except (ClickUsageError, TyperUsageError) as exc:
            if command == _ACCESS_CONTRACT_COMMAND:
                _emit_access_contract_error()
            elif command == _ACQUISITION_CONTRACT_COMMAND:
                _emit_acquisition_contract_error("bundle.argument_invalid")
            elif command in {
                "read-page",
                "download-file",
                "extract-pdf",
                "collect",
                "list-exploration-tools",
            }:
                typer.echo(
                    parser_error_result(command, exc.format_message()).model_dump_json(indent=2)
                )
            else:
                _stable_json(_parser_failure(command, exc.format_message()))
            if standalone_mode:
                raise SystemExit(2) from None
            return 2
        except AccessRejectedError as exc:
            _stable_json(access_rejection_payload(exc, include_budget_operation_id=True))
            if standalone_mode:
                raise SystemExit(1) from None
            return 1
        except GOVERNED_READ_RUNTIME_ERRORS as exc:
            _stable_json(governed_read_failure_payload(exc))
            if standalone_mode:
                raise SystemExit(1) from None
            return 1
        except Exception as exc:
            operation_id = getattr(exc, "http_budget_operation_id", None)
            if command not in {"bootstrap-scope", "run-scope"} and (
                command != "export-manifest" or operation_id is None
            ):
                raise
            _stable_json(_runtime_failure(command, http_budget_operation_id=operation_id))
            if standalone_mode:
                raise SystemExit(1) from None
            return 1

        if standalone_mode and isinstance(result, int):
            raise SystemExit(result)
        return result


app = typer.Typer(
    help="Web Listening - monitor websites for changes", cls=_SiteSkillJsonGroup
)
console = Console(width=200, soft_wrap=True)
register_exploration_commands(app)
register_exploration_batch_commands(app)


def _stable_json(payload: object) -> None:
    # ASCII escaping keeps filesystem surrogate-escaped names printable on every
    # stdout encoding while retaining a deterministic, lossless JSON envelope.
    typer.echo(json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True))


def _csv_list(value: str) -> list[str]:
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def _safe_filename_component(value: str, *, fallback: str) -> str:
    component = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip(" .-_")
    component = component.replace("..", ".")[:80]
    return component or fallback


def _validate_http_url(value: str, *, field_name: str) -> str:
    normalized_value = (value or "").strip()
    parsed = urlparse(normalized_value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise typer.BadParameter(f"{field_name} must be a valid http or https URL")
    return normalized_value


def _get_storage():
    from web_listening.blocks.storage import Storage
    from web_listening.config import settings

    return Storage(settings.db_path)


class _DeliveryPayloadJob(Protocol):
    def to_delivery_payload(self) -> dict[str, object]: ...


def _print_job_result(*, human_text: object) -> None:
    console.print(human_text)


def _emit_job(
    job: _DeliveryPayloadJob, *, json_output: bool, human_text: object
) -> None:
    if json_output:
        typer.echo(json.dumps(job.to_delivery_payload(), ensure_ascii=False, indent=2))
    else:
        _print_job_result(human_text=human_text)


def _http_budget_options(budget_id: str | None, limit: int | None) -> dict:
    if budget_id is None and limit is None:
        return {}
    if not budget_id or limit is None:
        raise HttpBudgetError("supply --http-budget-id and --http-budget-limit together")
    try:
        return {"http_budget": HttpBudgetSpec(budget_id=budget_id, limit=limit)}
    except ValueError as exc:
        raise HttpBudgetError("invalid shared HTTP allowance ID or limit") from exc


def _http_budget_delivery(artifacts) -> dict:
    receipt = getattr(artifacts, "http_budget", None)
    return {"http_budget": receipt} if receipt is not None else {}


def _reject_historical_scope(exc: ValueError, *, job_type: str, json_output: bool) -> NoReturn:
    from web_listening.models import Job

    message = str(exc)
    if json_output:
        operation_id = getattr(exc, "http_budget_operation_id", None)
        job = Job(
            job_type=job_type, status="failed", stage="validating_scope",
            stage_message=message, error=message, error_code="scope.stored_mismatch",
            artifact_summary={"http_budget_operation_id": operation_id} if operation_id is not None else {},
        )
        _stable_json(job.to_delivery_payload())
    else:
        typer.echo(message, err=True)
    raise typer.Exit(code=1) from None


@app.command("validate-access-contract")
def validate_access_contract_command(
    path: Path = typer.Option(
        ...,
        "--path",
        exists=True,
        dir_okay=False,
        readable=True,
        help=(
            "Local access-policy.v1, access-decision.v1, access-rejection-error.v1, "
            "or budgeted-access-rejection.v1 JSON artifact."
        ),
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Emit the verified contract as exact canonical JSON.",
    ),
):
    """Validate and inspect one access contract offline."""
    from web_listening.blocks.access_contract import (
        AccessContractError,
        load_access_contract,
    )
    from web_listening.contracts.site_diagnostic import canonical_json

    try:
        artifact = load_access_contract(path)
    except AccessContractError as exc:
        if json_output:
            _emit_access_contract_error()
            raise typer.Exit(code=1) from exc
        raise typer.BadParameter(str(exc)) from exc

    if json_output:
        typer.echo(canonical_json(artifact.model_dump(mode="json")))
        return
    artifact_id = getattr(artifact, "decision_id", getattr(artifact, "policy_id", ""))
    artifact_sha256 = getattr(
        artifact,
        "decision_sha256",
        getattr(artifact, "policy_sha256", ""),
    )
    details = [
        "[green]Valid access contract[/green]",
        f"Schema: {artifact.schema_version}",
    ]
    if artifact_id:
        details.append(f"ID: {artifact_id}")
    if artifact_sha256:
        details.append(f"Digest: {artifact_sha256}")
    console.print(Panel("\n".join(details)))


@app.command("validate-acquisition-contract")
def validate_acquisition_contract_command(
    bundle_path: Path = typer.Option(
        ...,
        "--bundle-path",
        help="Local acquisition-manifest.v1 contract bundle directory.",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Emit the canonical acquisition-contract-validation.v1 result.",
    ),
):
    """Validate a producer-confirmed acquisition contract bundle offline."""
    from web_listening.blocks.acquisition_contract import (
        AcquisitionContractError,
        validate_acquisition_contract_bundle,
    )
    from web_listening.contracts.site_diagnostic import canonical_json

    try:
        result = validate_acquisition_contract_bundle(bundle_path)
    except AcquisitionContractError as exc:
        if json_output:
            _emit_acquisition_contract_error(exc.reason_code)
            raise typer.Exit(code=1) from exc
        raise typer.BadParameter(str(exc)) from exc

    if json_output:
        typer.echo(canonical_json(result))
        return
    console.print(
        Panel(
            "[green]Valid acquisition contract bundle[/green]\n"
            f"Contract: {result['contract_version']}\n"
            f"Schema SHA-256: {result['schema_sha256']}\n"
            f"Fixture SHA-256: {result['fixture_sha256']}"
        )
    )


@app.command("diagnose-site")
def diagnose_site_command(
    requested_url: str = typer.Option(
        ..., "--url", help="Website URL whose normalized origin will be diagnosed."
    ),
    site_key: str = typer.Option(
        ..., "--site-key", help="Stable site identifier for the planning evidence."
    ),
    allowed_domains: list[str] = typer.Option(
        ...,
        "--allowed-domain",
        help="Operator-supplied allowed host/domain; repeat for more than one.",
    ),
    allowed_document_origins: list[str] = typer.Option(
        ...,
        "--allowed-document-origin",
        help="Exact approved HTTP(S) origin including any non-default port; repeat for more than one.",
    ),
    user_agent: str = typer.Option(
        "web-listening-bot/1.1",
        "--user-agent",
        help="Actual User-Agent used for every diagnostic request.",
    ),
    product_token: str = typer.Option(
        "web-listening-bot",
        "--product-token",
        help="RFC 9309 product token contained in the User-Agent.",
    ),
    identity_id: str = typer.Option(
        "web-listening-default",
        "--identity-id",
        help="Stable identifier for the exact diagnostic identity.",
    ),
    freshness_hours: float = typer.Option(
        24.0,
        "--freshness-hours",
        min=0.01,
        max=24.0,
        help="Evidence lifetime; may only tighten the 24-hour default.",
    ),
    output: str = typer.Option(
        "",
        "--output",
        help="New artifact path; an existing different artifact is never overwritten.",
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Also emit canonical site-diagnostic.v1 JSON to stdout."
    ),
):
    """Probe robots.txt first and produce bounded sitemap planning evidence."""
    from datetime import timedelta

    from web_listening.blocks.site_diagnostic import (
        diagnose_site,
        write_site_diagnostic,
    )
    from web_listening.config import settings
    from web_listening.contracts.site_diagnostic import canonical_json

    try:
        artifact = diagnose_site(
            requested_url=requested_url,
            site_key=site_key,
            allowed_domains=allowed_domains,
            allowed_document_origins=allowed_document_origins,
            user_agent=user_agent,
            product_token=product_token,
            identity_id=identity_id,
            freshness=timedelta(hours=freshness_hours),
        )
        safe_site_key = _safe_filename_component(site_key, fallback="site")
        safe_diagnostic_id = _safe_filename_component(
            artifact.diagnostic_id, fallback="diagnostic"
        )
        output_path = (
            Path(output)
            if output
            else (
                settings.data_dir
                / "plans"
                / f"site_diagnostic_{safe_site_key}_{safe_diagnostic_id}.json"
            )
        )
        write_site_diagnostic(artifact, output_path)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if json_output:
        typer.echo(canonical_json(artifact.model_dump(mode="json")))
    else:
        console.print(
            Panel(
                f"[green]Saved site diagnostic[/green]\n"
                f"Path: {output_path}\n"
                f"Status: {artifact.diagnostic_status}\n"
                f"Recommendation: {artifact.recommendation}\n"
                f"Digest: {artifact.artifact_sha256}"
            )
        )


@app.command("list-site-skills")
def list_site_skills_command(
    root: Optional[Path] = typer.Option(
        None, "--root", help="Optional Site Skill registry root."
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Emit stable machine-readable JSON."
    ),
):
    """List valid and invalid filesystem Site Skill candidates."""
    from web_listening.site_skill_registry import list_site_skills

    skills = list_site_skills(root)
    payload = {"schema_version": "site-skill-list.v1", "skills": skills}
    if json_output:
        _stable_json(payload)
    else:
        table = Table(title="Site Skills")
        for column in ("Site key", "Version", "Package SHA-256", "Valid", "Path"):
            table.add_column(column)
        for skill in skills:
            table.add_row(
                str(skill["site_key"] or "-"),
                str(skill["version"] or "-"),
                str(skill["package_sha256"]),
                "yes" if skill["valid"] else "no",
                str(skill["path"]),
            )
        console.print(table)
        for skill in skills:
            for diagnostic in skill["diagnostics"]:
                if diagnostic["code"] == "registry.unsupported_platform":
                    console.print(diagnostic["message"])
    if any(
        item["code"].startswith("registry.")
        for skill in skills
        for item in skill["diagnostics"]
    ):
        raise typer.Exit(1)


def _resolve_or_fail(
    site_key: str, version: str, package_sha256: str, root: Optional[Path]
) -> dict[str, object]:
    from web_listening.site_skill_registry import list_site_skills, resolve_site_skill

    candidates = list_site_skills(root)
    invalid_root = next(
        (
            candidate
            for candidate in candidates
            if any(
                diagnostic["code"].startswith("registry.")
                for diagnostic in candidate["diagnostics"]
            )
        ),
        None,
    )
    if invalid_root is not None:
        return invalid_root

    try:
        return resolve_site_skill(
            site_key=site_key,
            version=version,
            package_sha256=package_sha256,
            root=root,
            _registry_snapshot=candidates,
        )
    except (ValueError, LookupError) as exc:
        raise typer.BadParameter(str(exc)) from exc


def _selector_failure(root: Optional[Path], message: str) -> dict[str, object]:
    from web_listening.site_skill_registry import default_registry_root

    return {
        "path": str(root if root is not None else default_registry_root()),
        "valid": False,
        "site_key": None,
        "version": None,
        "skill_id": None,
        "manifest_sha256": None,
        "package_digest_algorithm": "sha256:web-listening.site-skill-package.v1",
        "package_sha256": None,
        "script_sha256": {},
        "diagnostics": [
            {
                "code": "selector.invalid",
                "path": ".",
                "message": message,
            }
        ],
    }


def _resolve_for_output(
    site_key: str,
    version: str,
    package_sha256: str,
    root: Optional[Path],
    *,
    json_output: bool,
) -> dict[str, object]:
    try:
        return _resolve_or_fail(site_key, version, package_sha256, root)
    except typer.BadParameter as exc:
        if not json_output:
            raise
        return _selector_failure(root, str(exc))


@app.command("inspect-site-skill")
def inspect_site_skill_command(
    site_key: Optional[str] = typer.Option(None, "--site-key"),
    version: Optional[str] = typer.Option(None, "--version"),
    package_sha256: Optional[str] = typer.Option(
        None, "--package-digest", "--package-sha256"
    ),
    root: Optional[Path] = typer.Option(None, "--root"),
    json_output: bool = typer.Option(False, "--json"),
):
    """Inspect one exactly selected Site Skill package."""
    if not all(value is not None for value in (site_key, version, package_sha256)):
        message = "provide all of --site-key, --version, --package-digest"
        if not json_output:
            raise typer.BadParameter(message)
        skill = _selector_failure(root, message)
    else:
        skill = _resolve_for_output(
            site_key or "",
            version or "",
            package_sha256 or "",
            root,
            json_output=json_output,
        )
    payload = {"schema_version": "site-skill-inspect.v1", "skill": skill}
    if json_output:
        _stable_json(payload)
    else:
        console.print(
            Panel(json.dumps(skill, ensure_ascii=False, indent=2, sort_keys=True))
        )
    if not skill["valid"]:
        raise typer.Exit(1)


@app.command("validate-site-skill")
def validate_site_skill_command(
    package_path: Optional[Path] = typer.Option(None, "--package-path", exists=False),
    site_key: Optional[str] = typer.Option(None, "--site-key"),
    version: Optional[str] = typer.Option(None, "--version"),
    package_sha256: Optional[str] = typer.Option(
        None, "--package-digest", "--package-sha256"
    ),
    root: Optional[Path] = typer.Option(None, "--root"),
    json_output: bool = typer.Option(False, "--json"),
):
    """Statically validate a package path or one exact registry selection."""
    from web_listening.site_skill_registry import validate_site_skill_package

    selectors = (site_key, version, package_sha256)
    if package_path is not None and any(value is not None for value in selectors):
        message = "--package-path cannot be combined with exact selectors"
        if not json_output:
            raise typer.BadParameter(message)
        skill = _selector_failure(root, message)
        _stable_json({"schema_version": "site-skill-validation.v1", "skill": skill})
        raise typer.Exit(1)
    if package_path is None and not all(value is not None for value in selectors):
        message = (
            "provide --package-path or all of --site-key, --version, --package-digest"
        )
        if not json_output:
            raise typer.BadParameter(message)
        skill = _selector_failure(root, message)
        _stable_json({"schema_version": "site-skill-validation.v1", "skill": skill})
        raise typer.Exit(1)
    skill = (
        validate_site_skill_package(package_path)
        if package_path is not None
        else _resolve_for_output(
            site_key or "",
            version or "",
            package_sha256 or "",
            root,
            json_output=json_output,
        )
    )
    payload = {"schema_version": "site-skill-validation.v1", "skill": skill}
    if json_output:
        _stable_json(payload)
    else:
        message = ("VALID" if skill["valid"] else "INVALID") + f"\n{skill['path']}"
        for diagnostic in skill["diagnostics"]:
            if diagnostic["code"] == "registry.unsupported_platform":
                message += "\n" + diagnostic["message"]
        console.print(Panel(message))
    if not skill["valid"]:
        raise typer.Exit(1)


@app.command("add-site")
def add_site(
    url: str = typer.Argument(..., help="URL to monitor"),
    name: str = typer.Option("", "--name", "-n", help="Friendly name"),
    tags: str = typer.Option("", "--tags", "-t", help="Comma-separated tags"),
    fetch_mode: str = typer.Option(
        "http", "--fetch-mode", help="Fetch mode: http, browser, auto"
    ),
    fetch_config: str = typer.Option("", "--fetch-config", help="Fetch config as JSON"),
):
    """Add a website to monitor."""
    from web_listening.models import Site

    tag_list = [t.strip() for t in tags.split(",") if t.strip()]
    if fetch_config:
        try:
            fetch_config_json = json.loads(fetch_config)
        except json.JSONDecodeError as exc:
            raise typer.BadParameter(
                f"Invalid JSON for --fetch-config: {exc.msg}"
            ) from exc
    else:
        fetch_config_json = {}
    storage = _get_storage()
    site = storage.add_site(
        Site(
            url=url,
            name=name or url,
            tags=tag_list,
            fetch_mode=fetch_mode,
            fetch_config_json=fetch_config_json,
        )
    )
    storage.close()
    console.print(
        Panel(
            f"[green]Added site:[/green] [bold]{site.name}[/bold] (id={site.id})\n"
            f"{site.url}\nmode={site.fetch_mode}"
        )
    )


@app.command("list-sites")
def list_sites(
    all_sites: bool = typer.Option(False, "--all", help="Include inactive sites"),
):
    """List all monitored sites."""
    storage = _get_storage()
    sites = storage.list_sites(active_only=not all_sites)
    storage.close()

    table = Table(title="Monitored Sites")
    table.add_column("ID", style="cyan")
    table.add_column("Name")
    table.add_column("URL", style="blue")
    table.add_column("Fetch Mode")
    table.add_column("Tags")
    table.add_column("Last Checked")
    table.add_column("Active")

    for site in sites:
        table.add_row(
            str(site.id),
            site.name,
            site.url,
            site.fetch_mode,
            ", ".join(site.tags),
            str(site.last_checked_at)[:19] if site.last_checked_at else "-",
            "yes" if site.is_active else "no",
        )
    console.print(table)


@app.command("check")
def check(
    site_id: Optional[int] = typer.Option(
        None, "--site-id", help="Check specific site"
    ),
):
    """Legacy target checking is disabled; use governed run-scope."""
    raise typer.BadParameter(
        "legacy check is disabled; use governed run-scope with complete authority"
    )
    from web_listening.blocks.crawler import Crawler
    from web_listening.blocks.diff import (
        compute_diff,
        find_document_links,
        find_new_links,
        select_compare_text,
    )
    from web_listening.models import Change

    storage = _get_storage()
    sites = [storage.get_site(site_id)] if site_id else storage.list_sites()
    sites = [s for s in sites if s is not None]

    if not sites:
        console.print("[yellow]No sites to check.[/yellow]")
        storage.close()
        return

    with Crawler() as crawler:
        for site in sites:
            console.print(f"Checking [bold]{site.name}[/bold] ({site.url})...")
            try:
                new_snap = crawler.snapshot(site)
                old_snap = storage.get_latest_snapshot(site.id)

                changes_detected = []

                if old_snap is None:
                    # First snapshot
                    storage.add_snapshot(new_snap)
                    storage.update_site_checked(site.id)
                    console.print("  [green]First snapshot captured[/green]")
                    continue

                # Check content change
                has_changed, diff_snippet = compute_diff(
                    select_compare_text(
                        fit_markdown=old_snap.fit_markdown,
                        markdown=old_snap.markdown,
                        content_text=old_snap.content_text,
                    ),
                    select_compare_text(
                        fit_markdown=new_snap.fit_markdown,
                        markdown=new_snap.markdown,
                        content_text=new_snap.content_text,
                    ),
                )
                if has_changed:
                    change = storage.add_change(
                        Change(
                            site_id=site.id,
                            detected_at=datetime.now(timezone.utc),
                            change_type="new_content",
                            summary=f"Content changed on {site.name}",
                            diff_snippet=diff_snippet,
                        )
                    )
                    changes_detected.append(change)

                # Check new links
                new_links = find_new_links(old_snap.links, new_snap.links)
                if new_links:
                    change = storage.add_change(
                        Change(
                            site_id=site.id,
                            detected_at=datetime.now(timezone.utc),
                            change_type="new_links",
                            summary=f"{len(new_links)} new links found on {site.name}",
                            diff_snippet="\n".join(new_links[:10]),
                        )
                    )
                    changes_detected.append(change)

                # Check new document links
                doc_links = find_document_links(new_links)
                if doc_links:
                    change = storage.add_change(
                        Change(
                            site_id=site.id,
                            detected_at=datetime.now(timezone.utc),
                            change_type="new_document",
                            summary=f"{len(doc_links)} new document links on {site.name}",
                            diff_snippet="\n".join(doc_links[:10]),
                        )
                    )
                    changes_detected.append(change)

                storage.add_snapshot(new_snap)
                storage.update_site_checked(site.id)

                if changes_detected:
                    console.print(
                        f"  [yellow]{len(changes_detected)} change(s) detected[/yellow]"
                    )
                else:
                    console.print("  [green]No changes[/green]")

            except Exception as e:
                console.print(f"  [red]Error: {e}[/red]")

    storage.close()


@app.command("list-changes")
def list_changes(
    site_id: Optional[int] = typer.Option(None, "--site-id"),
    since: Optional[str] = typer.Option(
        None, "--since", help="ISO date, e.g. 2024-01-01"
    ),
):
    """Show recorded changes."""
    from dateutil import parser as dtparser

    storage = _get_storage()
    since_dt = dtparser.parse(since) if since else None
    changes = storage.list_changes(site_id=site_id, since=since_dt)
    storage.close()

    table = Table(title="Changes")
    table.add_column("ID", style="cyan")
    table.add_column("Site ID")
    table.add_column("Type", style="yellow")
    table.add_column("Detected At")
    table.add_column("Summary")

    for c in changes:
        table.add_row(
            str(c.id),
            str(c.site_id),
            c.change_type,
            str(c.detected_at)[:19] if c.detected_at else "-",
            c.summary[:80],
        )
    console.print(table)


@app.command("download-docs")
def download_docs(
    site_id: int = typer.Option(..., "--site-id"),
    institution: str = typer.Option(..., "--institution"),
    url: Optional[str] = typer.Option(None, "--url", help="Specific document URL"),
):
    """Legacy direct download is disabled; use governed scoped execution."""
    raise typer.BadParameter(
        "legacy download is disabled; use governed scoped execution"
    )
    from web_listening.blocks.document import DocumentProcessor

    storage = _get_storage()
    site = storage.get_site(site_id)
    if not site:
        console.print(f"[red]Site {site_id} not found[/red]")
        storage.close()
        return

    urls_to_download = []
    if url:
        urls_to_download = [url]
    else:
        snap = storage.get_latest_snapshot(site_id)
        if snap:
            from web_listening.blocks.diff import find_document_links

            urls_to_download = find_document_links(snap.links)

    if not urls_to_download:
        console.print("[yellow]No document URLs found.[/yellow]")
        storage.close()
        return

    with DocumentProcessor(storage=storage) as proc:
        for doc_url in urls_to_download:
            console.print(f"Downloading: {doc_url}")
            try:
                doc = proc.process(
                    doc_url, site_id=site_id, institution=institution, page_url=site.url
                )
                saved = storage.add_document(doc)
                console.print(
                    f"  [green]Saved as id={saved.id}[/green] -> {saved.local_path}"
                )
            except Exception as e:
                console.print(f"  [red]Error: {e}[/red]")

    storage.close()


@app.command("list-docs")
def list_docs(institution: Optional[str] = typer.Option(None, "--institution")):
    """List downloaded documents."""
    storage = _get_storage()
    docs = storage.list_documents(institution=institution)
    storage.close()

    table = Table(title="Documents")
    table.add_column("ID", style="cyan")
    table.add_column("Institution")
    table.add_column("Title")
    table.add_column("Type")
    table.add_column("Downloaded At")
    table.add_column("URL", style="blue")

    for d in docs:
        table.add_row(
            str(d.id),
            d.institution,
            d.title[:40],
            d.doc_type,
            str(d.downloaded_at)[:19] if d.downloaded_at else "-",
            d.url[:60],
        )
    console.print(table)


@app.command("analyze")
def analyze(
    since: Optional[str] = typer.Option(
        None, "--since", help="ISO date for period start"
    ),
):
    """Run AI analysis on recent changes."""
    from web_listening.blocks.analyzer import Analyzer
    from dateutil import parser as dtparser

    storage = _get_storage()
    period_end = datetime.now(timezone.utc)
    period_start = (
        dtparser.parse(since)
        if since
        else datetime(
            period_end.year, period_end.month, period_end.day, tzinfo=timezone.utc
        )
    )
    # default to last 7 days
    if not since:
        from datetime import timedelta

        period_start = period_end - timedelta(days=7)

    changes = storage.list_changes(since=period_start)
    analyzer = Analyzer()
    report = analyzer.analyze_changes(changes, period_start, period_end)
    saved = storage.add_analysis(report)
    storage.close()

    console.print(
        Panel(
            f"[bold]Analysis Report[/bold] (id={saved.id})\n"
            f"Period: {period_start.date()} -> {period_end.date()}\n"
            f"Changes: {saved.change_count}\n\n" + saved.summary_md,
            title="Analysis",
        )
    )


@app.command("list-acquisition-tools")
def list_acquisition_tools(
    json_output: bool = typer.Option(
        False, "--json", help="Emit machine-readable JSON catalog."
    ),
):
    """List acquisition tool contracts and probe capabilities."""
    from web_listening.blocks.acquisition_tools import acquisition_tools_catalog

    payload = acquisition_tools_catalog()
    if json_output:
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    table = Table(title="Acquisition Tools")
    table.add_column("Adapter", style="cyan")
    table.add_column("Category")
    table.add_column("Built In")
    table.add_column("Probe")
    table.add_column("Purpose")
    for tool in payload["tools"]:
        table.add_row(
            tool["adapter"],
            tool["category"],
            "yes" if tool["built_in_now"] else "no",
            "yes" if tool["probe_capable"] else "no",
            tool["purpose"],
        )
    console.print(table)


@app.command("build-acquisition-profile")
def build_acquisition_profile_command(
    site_key: str = typer.Option(
        ..., "--site-key", help="Stable site key for the acquisition profile."
    ),
    allowed_domain: list[str] | None = typer.Option(
        None, "--allowed-domain", help="Allowed domain; repeat for multiple domains."
    ),
    allow_stealth_browser: bool = typer.Option(
        False,
        "--allow-stealth-browser",
        help="Permit future authorized stealth-browser use.",
    ),
    require_authorized_access: bool = typer.Option(
        False,
        "--require-authorized-access",
        help="Require explicit authorization for protected access.",
    ),
    output: str = typer.Option("", "--output", help="Optional YAML output path."),
    json_output: bool = typer.Option(
        False, "--json", help="Emit machine-readable JSON payload."
    ),
):
    """Build a default acquisition profile control artifact."""
    from web_listening.blocks.acquisition_profile import (
        AcquisitionProfile,
        render_acquisition_profile_yaml,
    )
    from web_listening.blocks.acquisition_tools import (
        build_default_acquisition_profile_payload,
    )

    output_path = Path(output) if output else None
    payload = build_default_acquisition_profile_payload(
        site_key=site_key,
        allowed_domains=allowed_domain or [],
        allow_stealth_browser=allow_stealth_browser,
        require_authorized_access=require_authorized_access,
        output_path=str(output_path) if output_path else "",
    )
    profile = AcquisitionProfile(**payload["profile"])
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            render_acquisition_profile_yaml(profile), encoding="utf-8"
        )

    if json_output:
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    if output_path is not None:
        console.print(Panel(f"[green]Saved acquisition profile:[/green] {output_path}"))
    else:
        console.print(
            Panel(
                f"Built acquisition profile for {profile.site_key}\nNo output path provided."
            )
        )


@app.command("inspect-browseract")
def inspect_browseract_command(
    executable: str = typer.Option(
        "", "--executable", help="Explicit absolute BrowserAct executable."
    ),
    search_path: str = typer.Option(
        "", "--path", help="Controlled caller-supplied executable search PATH."
    ),
    project_prefix: str = typer.Option(
        "",
        "--project-prefix",
        help="Project environment prefix that the tool must not reuse.",
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Emit machine-readable inspection JSON."
    ),
):
    """Inspect an optional BrowserAct CLI without browser interaction or writes."""
    from web_listening.executors.browseract import inspect_browseract

    payload = inspect_browseract(
        executable or None,
        search_path=search_path or None,
        project_prefix=project_prefix or sys.prefix,
    )
    if json_output:
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    status = "available" if payload["available"] else "unavailable"
    console.print(
        Panel(f"BrowserAct: {status}\nExecutable: {payload['resolved_executable']}")
    )


@app.command("fetch-article-content")
def fetch_article_content_command(
    url: str = typer.Option(..., "--url", help="Article URL within reviewed scope."),
    profile_path: str = typer.Option(
        "", "--profile-path", help="Reviewed acquisition profile."
    ),
    scope_path: str = typer.Option(
        "", "--scope-path", help="Reviewed scope with Site Skill bindings."
    ),
    site_key: str = typer.Option("", "--site-key", help="Stable site key."),
    goal_preset: str = typer.Option(
        "page_text", "--goal-preset", help="Content quality preset."
    ),
    output_dir: str = typer.Option(
        "", "--output-dir", help="Artifact directory inside the data root."
    ),
    inline_content_limit: int = typer.Option(
        2_000, "--inline-content-limit", help="Maximum inline UTF-8 bytes."
    ),
    http_budget_id: Optional[str] = typer.Option(
        None, "--http-budget-id", rich_help_panel="HTTP allowance", help="Shared HTTP allowance ID."
    ),
    http_budget_limit: Optional[int] = typer.Option(
        None, "--http-budget-limit", min=0, rich_help_panel="HTTP allowance", help="Fixed shared HTTP maximum."
    ),
):
    """Fetch article content and emit its JSON evidence envelope."""
    from web_listening.mcp.tools import web_listening_fetch_article_content

    try:
        budget_options = _http_budget_options(http_budget_id, http_budget_limit)
    except HttpBudgetError as error:
        _stable_json(governed_read_failure_payload(error))
        raise typer.Exit(code=2) from None
    payload = web_listening_fetch_article_content(
        url,
        profile_path=profile_path or None,
        site_key=site_key or None,
        goal_preset=goal_preset,
        output_dir=output_dir or None,
        inline_content_limit=inline_content_limit,
        scope_path=scope_path or None,
        **budget_options,
    )
    typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
    if not (payload.get("ok") or payload.get("has_data")):
        raise typer.Exit(2)


@app.command("probe-acquisition")
def probe_acquisition_command(
    url: str = typer.Option(
        ...,
        "--url",
        help="Candidate URL; direct target reads require governed scope authority.",
    ),
    site_key: str = typer.Option(
        "", "--site-key", help="Stable site key for a generated probe profile."
    ),
    profile_path: str = typer.Option(
        "", "--profile-path", help="Optional acquisition profile YAML path."
    ),
    adapter: str = typer.Option("web_http", "--adapter", help="Probe adapter id."),
    allowed_domain: list[str] | None = typer.Option(
        None,
        "--allowed-domain",
        help="Allowed domain for generated probe profile; repeat for multiple domains.",
    ),
    allow_stealth_browser: bool = typer.Option(
        False,
        "--allow-stealth-browser",
        help="Permit authorized stealth-browser probing for generated probe profile.",
    ),
    require_authorized_access: bool = typer.Option(
        False,
        "--require-authorized-access",
        help="Confirm explicit authorization is required for generated probe profile.",
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Emit machine-readable JSON probe payload."
    ),
):
    """Inspect candidate adapter evidence; direct target reads are disabled."""
    from web_listening.blocks.acquisition_tools import (
        AcquisitionToolError,
        probe_acquisition_url,
        validate_probe_adapter,
    )

    try:
        validate_probe_adapter(adapter)
        payload = probe_acquisition_url(
            url=url,
            site_key=site_key or None,
            adapter_id=adapter,
            profile_path=profile_path or None,
            allowed_domains=allowed_domain,
            allow_stealth_browser=allow_stealth_browser,
            require_authorized_access=require_authorized_access,
        )
    except (AcquisitionToolError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc

    if json_output:
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    attempt = payload["attempt"]
    console.print(
        f"Probe {attempt['status']}\n"
        f"adapter={attempt['adapter']} status_code={attempt['status_code']} "
        f"words={attempt['word_count']} links={attempt['link_count']}\n"
        f"next_action={payload['next_action']}"
    )


@app.command("preview-execution-plan")
def preview_execution_plan_command(
    scope_path: Path = typer.Option(
        ..., "--scope-path", exists=True, file_okay=True, dir_okay=False, readable=True
    ),
    profile_path: Optional[Path] = typer.Option(
        None,
        "--profile-path",
        exists=True,
        file_okay=True,
        dir_okay=False,
        readable=True,
    ),
    site_skill_root: Optional[Path] = typer.Option(
        None,
        "--site-skill-root",
        exists=True,
        file_okay=False,
        dir_okay=True,
        readable=True,
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Emit stable machine-readable JSON."
    ),
):
    """Compile a read-only acquisition execution preview without probing runtimes."""
    from web_listening.blocks.acquisition_execution_plan import (
        AcquisitionExecutionPlanError,
        compile_acquisition_execution_plan,
        failure_envelope,
        preview_envelope,
    )
    from web_listening.blocks.acquisition_profile import load_acquisition_profile
    from web_listening.blocks.monitor_scope_planner import load_monitor_scope_plan
    from web_listening.executors.registry import default_preview_registry
    from web_listening.site_skill_registry import UnsupportedRegistryPlatform, resolve_site_skill_contract

    try:
        scope = load_monitor_scope_plan(scope_path, strict_limits=True)
        governed = any(
            str(scope.based_on.get(key, "")).strip()
            for key in (
                "acquisition_profile_id",
                "site_skill_version",
                "site_skill_package_sha256",
                "site_skill_recipe_id",
                "site_skill_script_sha256",
                "executor_version",
            )
        )
        profile = (
            load_acquisition_profile(profile_path, strict=True)
            if profile_path
            else None
        )
        skill = None
        if governed:
            skill = resolve_site_skill_contract(
                site_key=scope.site_key,
                version=str(scope.based_on.get("site_skill_version", "")),
                package_sha256=str(scope.based_on.get("site_skill_package_sha256", "")),
                root=site_skill_root,
            )
        payload = preview_envelope(
            compile_acquisition_execution_plan(
                scope, profile, skill, default_preview_registry()
            )
        )
    except UnsupportedRegistryPlatform as exc:
        error = AcquisitionExecutionPlanError("registry.unsupported_platform", str(exc))
        if json_output:
            _stable_json(failure_envelope(error))
        else:
            raise typer.BadParameter(str(error)) from exc
        raise typer.Exit(2)
    except AcquisitionExecutionPlanError as exc:
        payload = failure_envelope(exc)
        if json_output:
            _stable_json(payload)
        else:
            raise typer.BadParameter(str(exc)) from exc
        raise typer.Exit(2)
    except (OSError, ValueError, LookupError) as exc:
        error = AcquisitionExecutionPlanError(
            "input.invalid", f"preview input is invalid: {type(exc).__name__}"
        )
        if json_output:
            _stable_json(failure_envelope(error))
        else:
            raise typer.BadParameter(str(error)) from exc
        raise typer.Exit(2)
    if json_output:
        _stable_json(payload)
    else:
        console.print(Panel(f"Execution plan preview: {payload['plan']['mode']}"))


@app.command("serve")
def serve(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8000, "--port"),
):
    """Start the FastAPI server."""
    import uvicorn

    uvicorn.run("web_listening.api.app:app", host=host, port=port, reload=False)


@app.command("discover")
def discover(
    catalog: str = typer.Option(
        "dev", "--catalog", help="Target catalog: dev, smoke, or all."
    ),
    site_key: list[str] = typer.Option(
        None, "--site-key", help="Limit discovery to one or more site keys."
    ),
    max_depth: int = typer.Option(3, "--max-depth", help="Shallow discovery depth."),
    section_depth: int = typer.Option(
        3, "--section-depth", help="Section aggregation depth."
    ),
    max_pages: Optional[int] = typer.Option(
        None, "--max-pages", help="Optional page safety cap."
    ),
    detect_documents: bool = typer.Option(
        False, "--detect-documents", help="Also count document links during discovery."
    ),
    level3_sample_limit: int = typer.Option(
        2, "--level3-sample-limit", help="Level-3 sampling limit per level-2 branch."
    ),
    yaml_path: str = typer.Option(
        "", "--yaml-path", help="Optional section inventory YAML output path."
    ),
    report_path: str = typer.Option(
        "", "--report-path", help="Optional section inventory Markdown report path."
    ),
):
    """Discover staged workflow site sections and write inventory artifacts."""
    from web_listening.blocks.staged_workflow import discover_sections

    artifacts = discover_sections(
        catalog=catalog,
        site_keys={value.strip().lower() for value in site_key or [] if value.strip()}
        or None,
        discovery_depth=max_depth,
        section_depth=section_depth,
        max_pages=max_pages,
        detect_documents=detect_documents,
        level3_sample_limit=level3_sample_limit,
        yaml_path=yaml_path or None,
        report_path=report_path or None,
    )
    console.print(
        f"Saved section inventory\n"
        f"YAML: {artifacts.yaml_path}\n"
        f"Report: {artifacts.report_path}"
    )


@app.command("classify")
def classify(
    catalog: str = typer.Option(
        "dev", "--catalog", help="Target catalog: dev, smoke, or all."
    ),
    inventory_path: str = typer.Option(
        "", "--inventory-path", help="Optional section inventory YAML path."
    ),
    site_key: list[str] = typer.Option(
        None, "--site-key", help="Limit classification to one or more site keys."
    ),
    use_ai: bool = typer.Option(
        False, "--use-ai", help="Use AI-assisted classification when configured."
    ),
    yaml_path: str = typer.Option(
        "", "--yaml-path", help="Optional section classification YAML output path."
    ),
    report_path: str = typer.Option(
        "",
        "--report-path",
        help="Optional section classification Markdown report path.",
    ),
):
    """Classify discovered sections and write classification artifacts."""
    from web_listening.blocks.staged_workflow import classify_sections

    artifacts = classify_sections(
        catalog=catalog,
        inventory_path=inventory_path or None,
        site_keys={value.strip().lower() for value in site_key or [] if value.strip()}
        or None,
        use_ai=use_ai,
        yaml_path=yaml_path or None,
        report_path=report_path or None,
    )
    console.print(
        f"Saved section classification\n"
        f"Inventory: {artifacts.inventory_path}\n"
        f"YAML: {artifacts.yaml_path}\n"
        f"Report: {artifacts.report_path}"
    )


@app.command("select")
def select(
    selection_path: str = typer.Option(
        ..., "--selection-path", help="Path to a reviewed section selection artifact."
    ),
):
    """Inspect a reviewed selection artifact and expose the chosen path clearly."""
    from web_listening.blocks.staged_workflow import inspect_selection

    summary = inspect_selection(selection_path=selection_path)
    console.print(
        f"Selection artifact ready\n"
        f"Path: {summary.selection_path}\n"
        f"site_key={summary.site_key} selected={summary.selected_sections} rejected={summary.rejected_sections} deferred={summary.deferred_sections}\n"
        f"review_status={summary.review_status}\n"
        f"business_goal={summary.business_goal or '-'}"
    )


@app.command("plan-scope")
def plan_scope(
    selection_path: str = typer.Option(
        ..., "--selection-path", help="Path to section_selection.yaml."
    ),
    classification_path: str = typer.Option(
        "",
        "--classification-path",
        help="Optional override for section classification YAML.",
    ),
    file_scope_mode: str = typer.Option(
        "site_root",
        "--file-scope-mode",
        help="File scope mode: site_root or selected_pages.",
    ),
    max_depth: Optional[int] = typer.Option(
        None, "--max-depth", help="Optional max_depth override."
    ),
    max_pages: Optional[int] = typer.Option(
        None, "--max-pages", help="Optional max_pages override."
    ),
    max_files: Optional[int] = typer.Option(
        None, "--max-files", help="Optional max_files override."
    ),
    yaml_path: str = typer.Option(
        "", "--yaml-path", help="Optional monitor scope YAML output path."
    ),
    report_path: str = typer.Option(
        "", "--report-path", help="Optional monitor scope Markdown report path."
    ),
):
    """Compile a reviewed selection into a monitor scope artifact."""
    from web_listening.blocks.staged_workflow import plan_scope as staged_plan_scope

    artifacts = staged_plan_scope(
        selection_path=selection_path,
        classification_path=classification_path or None,
        file_scope_mode=file_scope_mode,
        max_depth=max_depth,
        max_pages=max_pages,
        max_files=max_files,
        yaml_path=yaml_path or None,
        report_path=report_path or None,
    )
    console.print(
        f"Saved monitor scope\n"
        f"Selection: {artifacts.selection_path}\n"
        f"YAML: {artifacts.yaml_path}\n"
        f"Report: {artifacts.report_path}"
    )


def _emit_historical_baseline_result(result: dict, json_output: bool) -> None:
    if json_output:
        _stable_json(result)
    elif result["status"] == "ready":
        typer.echo(f"Verified {len(result['pages'])} archive pages. Archive SHA-256: {result['archive_sha256']}")
    elif result["status"] in {"imported", "already_imported"}:
        baseline = result["baseline"]
        status = result["status"].replace("_", " ")
        typer.echo(f"Historical baseline {status}. Scope {baseline['scope_id']}, run {baseline['run_id']}.")
    else:
        for item in result["diagnostics"]:
            location = f" ({item['url']})" if item["url"] else ""
            typer.echo(f"{item['field']}{location}: {item['message']}", err=True)
    if result["status"] == "rejected":
        raise typer.Exit(2)


@app.command("preview-historical-baseline")
def preview_historical_baseline_command(
    scope_path: Path = typer.Option(..., "--scope-path", help="Approved monitor scope YAML."),
    archive_path: Path = typer.Option(..., "--archive-path", help="Historical archive JSON descriptor."),
    json_output: bool = typer.Option(False, "--json", help="Emit a JSON result."),
):
    """Verify local archived pages and coverage without opening the tracking database."""
    from web_listening.blocks.historical_baseline import preview_historical_baseline

    _emit_historical_baseline_result(
        preview_historical_baseline(scope_path=scope_path, archive_path=archive_path), json_output
    )


@app.command("import-historical-baseline")
def import_historical_baseline_command(
    scope_path: Path = typer.Option(..., "--scope-path", help="Approved monitor scope YAML."),
    archive_path: Path = typer.Option(..., "--archive-path", help="Historical archive JSON descriptor."),
    json_output: bool = typer.Option(False, "--json", help="Emit a JSON import receipt."),
):
    """Initialize an unused scope from verified archived HTML without target requests."""
    from web_listening.blocks.historical_baseline import import_historical_baseline

    _emit_historical_baseline_result(
        import_historical_baseline(scope_path=scope_path, archive_path=archive_path), json_output
    )


@app.command("bootstrap-scope")
def bootstrap_scope(
    scope_path: str = typer.Option(
        ..., "--scope-path", help="Path to monitor_scope.yaml."
    ),
    download_files: bool = typer.Option(
        False, "--download-files", help="Download accepted files during bootstrap."
    ),
    refresh_existing: bool = typer.Option(
        False, "--refresh-existing", help="Refresh already initialized scopes."
    ),
    max_depth: Optional[int] = typer.Option(
        None, "--max-depth", help="Optional max_depth override."
    ),
    max_pages: Optional[int] = typer.Option(
        None, "--max-pages", help="Optional max_pages override."
    ),
    max_files: Optional[int] = typer.Option(
        None, "--max-files", help="Optional max_files override."
    ),
    report_path: str = typer.Option(
        "", "--report-path", help="Optional bootstrap Markdown report path."
    ),
    summary_path: str = typer.Option(
        "", "--summary-path", help="Optional bootstrap summary Markdown path."
    ),
    include_summary: bool = typer.Option(
        False, "--include-summary", help="Also export bootstrap scope summary markdown."
    ),
    acquisition_profile_path: Path = typer.Option(
        ...,
        "--acquisition-profile-path",
        exists=True,
        file_okay=True,
        dir_okay=False,
        readable=True,
        help="Required governed acquisition profile YAML.",
    ),
    site_skill_root: Optional[Path] = typer.Option(
        None,
        "--site-skill-root",
        exists=True,
        file_okay=False,
        dir_okay=True,
        readable=True,
        help="Explicit Site Skill registry root.",
    ),
    http_budget_id: Optional[str] = typer.Option(
        None, "--http-budget-id", rich_help_panel="HTTP allowance", help="Shared HTTP allowance ID, such as source/date."
    ),
    http_budget_limit: Optional[int] = typer.Option(
        None, "--http-budget-limit", min=0, rich_help_panel="HTTP allowance",
        help="Fixed total for the shared ID, including robots, redirects, retries and downloads.",
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Emit machine-readable JSON delivery payload."
    ),
):
    """Bootstrap a stored monitor scope into the tracking database."""
    from web_listening.blocks.job_orchestration import persist_job_result
    from web_listening.blocks.staged_workflow import InitialAcquisitionRejected, prepare_scope_execution
    from web_listening.blocks.staged_workflow import bootstrap_scope as staged_bootstrap_scope

    started = datetime.now(timezone.utc)
    try:
        prepared = prepare_scope_execution(
            operation="bootstrap",
            scope_path=scope_path,
            acquisition_profile_path=acquisition_profile_path,
            max_depth=max_depth,
            max_pages=max_pages,
            max_files=max_files,
            site_skill_root=site_skill_root,
            **_http_budget_options(http_budget_id, http_budget_limit),
        )
    except InitialAcquisitionRejected as exc:
        if not json_output or exc.http_budget is None:
            raise
        _stable_json(_runtime_failure(
            "bootstrap-scope", http_budget_operation_id=exc.http_budget.operation_id,
        ))
        raise typer.Exit(code=1) from None
    artifacts = staged_bootstrap_scope(
        download_files=download_files,
        refresh_existing=refresh_existing,
        report_path=report_path or None,
        summary_path=summary_path or None,
        include_summary=include_summary,
        prepared=prepared,
    )
    plan = artifacts.plan
    if any(result.status == "failed" for result in artifacts.results):
        error = RuntimeError("bootstrap scope execution failed")
        if (receipt := getattr(artifacts, "http_budget", None)) is not None:
            error.http_budget_operation_id = receipt["operation_id"]
        raise error
    first = artifacts.results[0] if artifacts.results else None
    receipt = getattr(artifacts, "http_budget", None)
    with http_budget_delivery_stage(getattr(prepared, "http_budget", None), "persisting_job"):
        job = persist_job_result(
            job_type="scope.bootstrap",
            scope_id=receipt["scope_id"] if receipt is not None else (first.scope_id if first else plan.scope_id),
            run_id=receipt["run_id"] if receipt is not None else (first.run_id if first else None),
            produced_artifacts={
                "scope_path": str(scope_path),
                "report_path": str(artifacts.report_path),
                **(
                    {"summary_path": str(artifacts.summary_path)}
                    if artifacts.summary_path
                    else {}
                ),
            },
            accepted_at=started,
            started_at=started,
            finished_at=datetime.now(timezone.utc),
            **_http_budget_delivery(artifacts),
        )
    extra_summary = (
        f"\nSummary: {artifacts.summary_path}" if artifacts.summary_path else ""
    )
    _emit_job(
        job,
        json_output=json_output,
        human_text=(
            f"Bootstrap scope finished\n"
            f"Job ID: {job.job_id}\n"
            f"Scope: {scope_path}\n"
            f"Report: {artifacts.report_path}{extra_summary}\n"
            f"status={first.status if first else '-'} scope_id={first.scope_id if first else '-'} run_id={first.run_id if first else '-'}"
        ),
    )


@app.command("run-scope")
def run_scope(
    scope_path: str = typer.Option(
        ..., "--scope-path", help="Path to monitor_scope.yaml."
    ),
    download_files: bool = typer.Option(
        False,
        "--download-files",
        help="Download accepted files during incremental run.",
    ),
    max_depth: Optional[int] = typer.Option(
        None, "--max-depth", help="Optional max_depth override."
    ),
    max_pages: Optional[int] = typer.Option(
        None, "--max-pages", help="Optional max_pages override."
    ),
    max_files: Optional[int] = typer.Option(
        None, "--max-files", help="Optional max_files override."
    ),
    report_path: str = typer.Option(
        "", "--report-path", help="Optional incremental run report path."
    ),
    acquisition_profile_path: Path = typer.Option(
        ...,
        "--acquisition-profile-path",
        exists=True,
        file_okay=True,
        dir_okay=False,
        readable=True,
        help="Required governed acquisition profile YAML.",
    ),
    site_skill_root: Optional[Path] = typer.Option(
        None,
        "--site-skill-root",
        exists=True,
        file_okay=False,
        dir_okay=True,
        readable=True,
        help="Explicit Site Skill registry root.",
    ),
    http_budget_id: Optional[str] = typer.Option(
        None, "--http-budget-id", rich_help_panel="HTTP allowance", help="Shared HTTP allowance ID, such as source/date."
    ),
    http_budget_limit: Optional[int] = typer.Option(
        None, "--http-budget-limit", min=0, rich_help_panel="HTTP allowance",
        help="Fixed total for the shared ID, including robots, redirects, retries and downloads.",
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Emit machine-readable JSON delivery payload."
    ),
):
    """Run an initialized monitor scope incrementally."""
    from web_listening.blocks.job_orchestration import persist_job_result
    from web_listening.blocks.scope_lookup import HistoricalScopeMismatchError
    from web_listening.blocks.staged_workflow import (
        ArchiveRunDeliveryError,
        InitialAcquisitionRejected,
        prepare_scope_execution,
    )
    from web_listening.blocks.staged_workflow import run_scope as staged_run_scope
    from web_listening.contracts import (
        acquisition_batch_result_from_initial_rejection,
        acquisition_batch_result_from_scope_run,
        aggregate_batch_result_v2,
    )

    started = datetime.now(timezone.utc)
    try:
        prepared = prepare_scope_execution(
            operation="run",
            scope_path=scope_path,
            acquisition_profile_path=acquisition_profile_path,
            max_depth=max_depth,
            max_pages=max_pages,
            max_files=max_files,
            site_skill_root=site_skill_root,
            **_http_budget_options(http_budget_id, http_budget_limit),
        )
    except HistoricalScopeMismatchError as exc:
        _reject_historical_scope(exc, job_type="scope.run", json_output=json_output)
    except InitialAcquisitionRejected as exc:
        with exc.http_budget.activate() if exc.http_budget is not None else nullcontext():
            acquisition_result = acquisition_batch_result_from_initial_rejection(
                site_key=exc.plan.site_key,
                requested_url=exc.plan.seed_url,
                outcome=exc.outcome,
            )
            receipt = exc.http_budget.receipt() if exc.http_budget is not None else None
            job = persist_job_result(
                job_type="scope.run",
                scope_id=receipt["scope_id"] if receipt is not None else exc.plan.scope_id,
                produced_artifacts={},
                accepted_at=started,
                started_at=started,
                finished_at=datetime.now(timezone.utc),
                status="failed",
                error="initial acquisition did not succeed",
                error_code="acquisition.not_full_success",
                error_detail={"counts": acquisition_result["counts"]},
                acquisition_result=acquisition_result,
                acquisition_result_v2=aggregate_batch_result_v2(acquisition_result),
                **({"http_budget": receipt} if receipt is not None else {}),
            )
        _emit_job(
            job,
            json_output=json_output,
            human_text=(
                f"Run scope failed initial acquisition\n"
                f"Job ID: {job.job_id}\n"
                f"Scope: {scope_path}\n"
                f"status=failed scope_id={job.scope_id}"
            ),
        )
        raise typer.Exit(code=1) from None
    artifacts = None
    try:
        artifacts = staged_run_scope(
            download_files=download_files,
            report_path=report_path or None,
            prepared=prepared,
        )
        plan = artifacts.plan
        acquisition_result = acquisition_batch_result_from_scope_run(artifacts.result)
        full_success = acquisition_result["full_success"] is True
        job = persist_job_result(
            job_type="scope.run",
            scope_id=artifacts.result.scope_id or plan.scope_id,
            run_id=artifacts.result.run_id,
            produced_artifacts={
                "scope_path": str(scope_path),
                "report_path": str(artifacts.report_path),
            },
            accepted_at=started,
            started_at=started,
            finished_at=datetime.now(timezone.utc),
            status="completed" if full_success else "failed",
            error="" if full_success else "acquisition batch did not fully succeed",
            error_code="" if full_success else "acquisition.not_full_success",
            error_detail={} if full_success else {"counts": acquisition_result["counts"]},
            acquisition_result=acquisition_result,
            acquisition_result_v2=aggregate_batch_result_v2(acquisition_result),
            **_http_budget_delivery(artifacts),
        )
    except HistoricalScopeMismatchError as exc:
        _reject_historical_scope(exc, job_type="scope.run", json_output=json_output)
    except Exception as exc:
        if isinstance(exc, ArchiveRunDeliveryError):
            failure = exc
        elif artifacts is not None and getattr(artifacts, "archive_backed", False):
            failure = artifacts.delivery_error(scope_path, "persisting_job", exc)
        else:
            if artifacts is not None and (usage := getattr(prepared, "http_budget", None)) is not None:
                usage.record_delivery_failure(exc, "persisting_job")
            raise
        _emit_job(failure, json_output=json_output, human_text=str(failure))
        raise typer.Exit(code=1) from None
    _emit_job(
        job,
        json_output=json_output,
        human_text=(
            f"Run scope finished\n"
            f"Job ID: {job.job_id}\n"
            f"Scope: {scope_path}\n"
            f"Report: {artifacts.report_path}\n"
            f"status={artifacts.result.status} scope_id={artifacts.result.scope_id} run_id={artifacts.result.run_id}"
        ),
    )
    if not full_success:
        raise typer.Exit(code=1)


@app.command("report-scope")
def report_scope(
    scope_path: str = typer.Option(
        ..., "--scope-path", help="Path to monitor_scope.yaml."
    ),
    task_path: str = typer.Option(
        "", "--task-path", help="Optional monitor_task.yaml path."
    ),
    run_id: Optional[int] = typer.Option(
        None, "--run-id", help="Specific run id, defaults to baseline run."
    ),
    output: str = typer.Option("", "--output", help="Optional explicit output path."),
    output_format: str = typer.Option(
        "md", "--format", help="Output format: md or yaml."
    ),
    acquisition_profile_path: str = typer.Option(
        "",
        "--acquisition-profile-path",
        help="Optional acquisition profile YAML evidence path.",
    ),
    capture_attempt_path: str = typer.Option(
        "",
        "--capture-attempt-path",
        help="Optional capture attempt or probe evidence path.",
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Emit machine-readable JSON delivery payload."
    ),
):
    """Export a tracking report for one monitor scope."""
    from web_listening.blocks.job_orchestration import persist_job_result
    from web_listening.blocks.monitor_scope_planner import load_monitor_scope_plan
    from web_listening.blocks.scope_lookup import HistoricalScopeMismatchError
    from web_listening.blocks.staged_workflow import report_scope as staged_report_scope

    normalized_format = (output_format or "md").strip().lower()
    if normalized_format not in {"md", "yaml"}:
        raise typer.BadParameter("--format must be one of: md, yaml")

    plan = load_monitor_scope_plan(scope_path)
    started = datetime.now(timezone.utc)
    try:
        artifacts = staged_report_scope(
            scope_path=scope_path,
            task_path=task_path or None,
            run_id=run_id,
            output_path=output or None,
            output_format=normalized_format,
            acquisition_profile_path=acquisition_profile_path or None,
            capture_attempt_path=capture_attempt_path or None,
        )
    except HistoricalScopeMismatchError as exc:
        _reject_historical_scope(exc, job_type="scope.report", json_output=json_output)
    acquisition_artifacts = {
        **(
            {"acquisition_profile_path": str(acquisition_profile_path)}
            if acquisition_profile_path
            else {}
        ),
        **(
            {"capture_attempt_path": str(capture_attempt_path)}
            if capture_attempt_path
            else {}
        ),
    }
    job = persist_job_result(
        job_type="scope.report",
        scope_id=plan.scope_id,
        run_id=artifacts.report.run_id,
        produced_artifacts={
            "scope_path": str(scope_path),
            "task_path": str(task_path) if task_path else "",
            "output_path": str(artifacts.output_path),
            "output_format": artifacts.output_format,
            **acquisition_artifacts,
        },
        accepted_at=started,
        started_at=started,
        finished_at=datetime.now(timezone.utc),
    )
    _emit_job(
        job,
        json_output=json_output,
        human_text=(
            Panel(
                f"[green]Saved scope report[/green]\n"
                f"Job ID: {job.job_id}\n"
                f"Path: {artifacts.output_path}\n"
                f"Format: {artifacts.output_format}"
            )
        ),
    )


@app.command("aggregate-batch-result")
def aggregate_batch_result_command(
    input_path: Path = typer.Option(
        ..., "--input",
        help="JSON file containing v1 and/or v2 records (single record or list); the aggregator projects v1 to v2 conservatively and emits canonical v2.",
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Emit canonical aggregated v2 JSON."
    ),
):
    """Aggregate terminal site results offline, without opening Storage."""
    from web_listening.contracts import aggregate_batch_result_v2
    from web_listening.contracts.site_diagnostic import canonical_json

    try:
        records = json.loads(input_path.read_text(encoding="utf-8"))
        payload = aggregate_batch_result_v2(
            records if isinstance(records, list) else [records]
        )
    except (OSError, ValueError, TypeError) as exc:
        typer.echo(f"Invalid batch input: {exc}", err=True)
        raise typer.Exit(code=2) from None
    if json_output:
        typer.echo(canonical_json(payload))
    else:
        typer.echo(
            " ".join(f"{key}={value}" for key, value in payload["summary"].items())
        )


@app.command("export-manifest")
def export_manifest(
    scope_path: str = typer.Option(
        ..., "--scope-path", help="Path to monitor_scope.yaml."
    ),
    run_id: Optional[int] = typer.Option(
        None, "--run-id", help="Specific run id, defaults to baseline run."
    ),
    yaml_path: str = typer.Option(
        "", "--yaml-path", help="Optional manifest YAML output path."
    ),
    report_path: str = typer.Option(
        "", "--report-path", help="Optional manifest Markdown report path."
    ),
    manifest_json_path: str = typer.Option(
        "",
        "--manifest-json-path",
        help="Optional web-listening-manifest.v1 JSON output path.",
    ),
    acquisition_profile_path: str = typer.Option(
        "",
        "--acquisition-profile-path",
        help="Optional acquisition profile YAML evidence path.",
    ),
    capture_attempt_path: str = typer.Option(
        "",
        "--capture-attempt-path",
        help="Optional capture attempt or probe evidence path.",
    ),
    http_budget_id: Optional[str] = typer.Option(
        None, "--http-budget-id", rich_help_panel="HTTP allowance", help="Shared HTTP allowance ID, such as source/date."
    ),
    http_budget_limit: Optional[int] = typer.Option(
        None, "--http-budget-limit", min=0, rich_help_panel="HTTP allowance",
        help="Fixed total for the shared ID, including robots, redirects, retries and downloads.",
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Emit machine-readable JSON delivery payload."
    ),
):
    """Export scope document manifest artifacts."""
    from web_listening.blocks.job_orchestration import persist_job_result
    from web_listening.blocks.monitor_scope_planner import load_monitor_scope_plan
    from web_listening.blocks.scope_lookup import HistoricalScopeMismatchError
    from web_listening.blocks.staged_workflow import (
        export_manifest as staged_export_manifest,
    )

    plan = load_monitor_scope_plan(scope_path)
    started = datetime.now(timezone.utc)
    try:
        artifacts = staged_export_manifest(
            scope_path=scope_path,
            run_id=run_id,
            yaml_path=yaml_path or None,
            report_path=report_path or None,
            manifest_json_path=manifest_json_path or None,
            acquisition_profile_path=acquisition_profile_path or None,
            capture_attempt_path=capture_attempt_path or None,
            **_http_budget_options(http_budget_id, http_budget_limit),
        )
    except HistoricalScopeMismatchError as exc:
        _reject_historical_scope(exc, job_type="scope.manifest", json_output=json_output)
    acquisition_artifacts = {
        **(
            {"acquisition_profile_path": str(acquisition_profile_path)}
            if acquisition_profile_path
            else {}
        ),
        **(
            {"capture_attempt_path": str(capture_attempt_path)}
            if capture_attempt_path
            else {}
        ),
    }
    receipt = getattr(artifacts, "http_budget", None)
    with http_budget_delivery_stage(getattr(artifacts, "_http_budget_operation", None), "persisting_job"):
        job = persist_job_result(
            job_type="scope.manifest",
            scope_id=receipt["scope_id"] if receipt is not None else plan.scope_id,
            run_id=artifacts.manifest.run_id,
            produced_artifacts={
                "scope_path": str(scope_path),
                "manifest_json_path": str(artifacts.manifest_json_path),
                "yaml_path": str(artifacts.yaml_path),
                "report_path": str(artifacts.report_path),
                **acquisition_artifacts,
            },
            accepted_at=started,
            started_at=started,
            finished_at=datetime.now(timezone.utc),
            **({"http_budget": receipt} if receipt is not None else {}),
        )
    _emit_job(
        job,
        json_output=json_output,
        human_text=Panel(
            f"[green]Saved scope manifest[/green]\n"
            f"Job ID: {job.job_id}\n"
            f"Manifest JSON: {artifacts.manifest_json_path}\n"
            f"YAML: {artifacts.yaml_path}\n"
            f"Report: {artifacts.report_path}"
        ),
    )


@app.command("http-budget-status")
def http_budget_status(
    budget_id: str = typer.Option(..., "--http-budget-id", help="Shared HTTP allowance ID."),
    operation_id: Optional[str] = typer.Option(
        None, "--operation-id", help="Limit the output to one operation's receipt."
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit the list of receipts as JSON."),
):
    """Read persisted balances and request evidence without acquiring content."""
    try:
        receipts = read_http_budget(default_http_budget_path(), budget_id, operation_id=operation_id)
    except HttpBudgetError as error:
        if json_output:
            _stable_json(governed_read_failure_payload(error))
        else:
            typer.echo(str(error), err=True)
        raise typer.Exit(code=1) from None
    if json_output:
        _stable_json(receipts)
    else:
        for receipt in receipts:
            typer.echo(
                f'{receipt["operation_id"]} {receipt["operation"]}: '
                f'{receipt["used_this_operation"]} used, {receipt["remaining"]} remaining '
                f'({receipt["stop_reason"] or "unfinished"})'
            )


@app.command("list-jobs")
def list_jobs(
    scope_id: Optional[int] = typer.Option(
        None, "--scope-id", help="Limit to one stored crawl scope."
    ),
    job_type: str = typer.Option("", "--job-type", help="Limit to one job type."),
    limit: int = typer.Option(
        20, "--limit", min=1, max=200, help="Maximum jobs to display."
    ),
):
    """List persisted staged-workflow jobs."""
    storage = _get_storage()
    try:
        jobs = storage.list_jobs(
            scope_id=scope_id, job_type=job_type or None, limit=limit
        )
    finally:
        storage.close()

    table = Table(title="Jobs")
    table.add_column("Job ID", style="cyan")
    table.add_column("Type")
    table.add_column("Status")
    table.add_column("Stage")
    table.add_column("Scope ID")
    table.add_column("Run ID")
    table.add_column("Progress")
    table.add_column("Finished")

    for job in jobs:
        table.add_row(
            str(job.job_id),
            job.job_type,
            job.status,
            job.stage,
            str(job.scope_id) if job.scope_id is not None else "-",
            str(job.run_id) if job.run_id is not None else "-",
            f"{job.progress}%",
            str(job.finished_at)[:19] if job.finished_at else "-",
        )
    console.print(table)


@app.command("get-job")
def get_job(
    job_id: int = typer.Argument(..., help="Persisted job id."),
    json_output: bool = typer.Option(
        False, "--json", help="Emit machine-readable JSON delivery payload."
    ),
):
    """Show one persisted staged-workflow job and its artifact contract."""
    from web_listening.blocks.job_artifacts import load_job_or_raise
    from web_listening.config import settings

    try:
        job = load_job_or_raise(db_path=settings.db_path, job_id=job_id)
    except LookupError:
        raise typer.BadParameter(f"Job {job_id} not found") from None

    if json_output:
        typer.echo(json.dumps(job.to_delivery_payload(), ensure_ascii=False, indent=2))
        return

    artifact_lines = [
        f"- {key}: {value}" for key, value in sorted(job.produced_artifacts.items())
    ] or ["- <none>"]
    summary_lines = [
        f"- {key}: {value}" for key, value in sorted(job.artifact_summary.items())
    ] or ["- <none>"]
    console.print(
        Panel(
            "\n".join(
                [
                    f"job_id={job.job_id}",
                    f"job_type={job.job_type}",
                    f"status={job.status}",
                    f"stage={job.stage}",
                    f"stage_message={job.stage_message or '-'}",
                    f"scope_id={job.scope_id if job.scope_id is not None else '-'}",
                    f"run_id={job.run_id if job.run_id is not None else '-'}",
                    f"progress={job.progress}",
                    f"error={job.error or '-'}",
                    f"error_code={job.error_code or '-'}",
                    f"retryable={job.is_retryable}",
                    f"next_action={job.next_recommended_action()}",
                    "artifact_summary:",
                    *summary_lines,
                    "artifacts:",
                    *artifact_lines,
                ]
            )
        )
    )


@app.command("create-monitor-task")
def create_monitor_task(
    task_name: str = typer.Option(..., "--task-name", help="Stable task name"),
    site_url: str = typer.Option(..., "--site-url", help="Target site URL"),
    task_description: str = typer.Option(
        ..., "--task-description", help="Human-readable task description"
    ),
    goal: str = typer.Option(..., "--goal", help="Primary monitoring goal"),
    focus_topics: str = typer.Option(
        "", "--focus-topics", help="Comma-separated focus topics"
    ),
    must_track_prefixes: str = typer.Option(
        "",
        "--must-track-prefixes",
        help="Comma-separated path prefixes that should be tracked",
    ),
    exclude_prefixes: str = typer.Option(
        "", "--exclude-prefixes", help="Comma-separated excluded prefixes"
    ),
    prefer_file_types: str = typer.Option(
        "", "--prefer-file-types", help="Comma-separated preferred file types"
    ),
    must_download_patterns: str = typer.Option(
        "",
        "--must-download-patterns",
        help="Comma-separated required download patterns",
    ),
    handoff_requirements: str = typer.Option(
        "",
        "--handoff-requirements",
        help="Comma-separated downstream handoff requirements",
    ),
    notes: str = typer.Option("", "--notes", help="Comma-separated task notes"),
    report_style: str = typer.Option(
        "briefing", "--report-style", help="Report style name"
    ),
    output: str = typer.Option(
        "", "--output", help="Optional explicit output YAML path"
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Emit machine-readable JSON delivery payload."
    ),
):
    """Create a first-class monitor task artifact for agent/human workflows."""
    from web_listening.blocks.job_orchestration import persist_job_result
    from web_listening.blocks.monitor_task import (
        build_default_task_path,
        build_monitor_task,
        render_yaml_text,
    )
    from web_listening.config import settings

    started = datetime.now(timezone.utc)
    normalized_site_url = _validate_http_url(site_url, field_name="site_url")
    task = build_monitor_task(
        task_name=task_name,
        site_url=normalized_site_url,
        task_description=task_description,
        goal=goal,
        focus_topics=_csv_list(focus_topics),
        must_track_prefixes=_csv_list(must_track_prefixes),
        exclude_prefixes=_csv_list(exclude_prefixes),
        prefer_file_types=_csv_list(prefer_file_types),
        must_download_patterns=_csv_list(must_download_patterns),
        handoff_requirements=_csv_list(handoff_requirements),
        notes=_csv_list(notes),
        report_style=report_style,
    )
    output_path = (
        Path(output)
        if output
        else build_default_task_path(task_name, data_dir=settings.data_dir)
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(render_yaml_text(task), encoding="utf-8")
    job = persist_job_result(
        job_type="monitor_task.create",
        produced_artifacts={
            "task_path": str(output_path),
            "task_name": task.task_name,
            "site_url": task.site_url,
        },
        accepted_at=started,
        started_at=started,
        finished_at=datetime.now(timezone.utc),
    )
    _emit_job(
        job,
        json_output=json_output,
        human_text=Panel(
            f"[green]Saved monitor task:[/green] {output_path}\nJob ID: {job.job_id}"
        ),
    )


@app.command("export-tracking-report")
def export_tracking_report(
    scope_path: str = typer.Option(
        ..., "--scope-path", help="Path to monitor_scope.yaml"
    ),
    task_path: str = typer.Option(
        "", "--task-path", help="Optional path to monitor_task.yaml"
    ),
    run_id: Optional[int] = typer.Option(
        None, "--run-id", help="Specific run id, defaults to baseline run"
    ),
    output: str = typer.Option(
        "", "--output", help="Optional explicit output report path"
    ),
    output_format: str = typer.Option(
        "md", "--format", help="Output format: md or yaml"
    ),
):
    """Export a unified tracking report from a scope run and optional task artifact."""
    from web_listening.blocks.tracking_report import (
        build_default_report_path,
        build_tracking_report,
        render_markdown as render_tracking_markdown,
        render_yaml_text as render_tracking_yaml,
    )
    from web_listening.config import settings

    normalized_format = (output_format or "md").strip().lower()
    if normalized_format not in {"md", "yaml"}:
        raise typer.BadParameter("--format must be one of: md, yaml")

    storage = _get_storage()
    try:
        report = build_tracking_report(
            scope_path,
            storage=storage,
            run_id=run_id,
            task_path=task_path or None,
        )
    finally:
        storage.close()

    output_path = (
        Path(output)
        if output
        else build_default_report_path(
            report.site_key, format=normalized_format, data_dir=settings.data_dir
        )
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    payload = (
        render_tracking_yaml(report)
        if normalized_format == "yaml"
        else render_tracking_markdown(report)
    )
    output_path.write_text(payload, encoding="utf-8")
    console.print(Panel(f"[green]Saved tracking report:[/green] {output_path}"))


if __name__ == "__main__":
    app()
