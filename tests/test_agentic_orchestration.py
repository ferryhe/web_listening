from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from web_listening.blocks.access_gateway import AccessGatewayTransportError
from web_listening.blocks.acquisition_execution_plan import (
    compile_acquisition_execution_plan,
)
from web_listening.blocks.acquisition_profile import (
    AcquisitionAdapterConfig,
    AcquisitionProfile,
    AcquisitionRecipeMapping,
    AcquisitionSafetyPolicy,
)
from web_listening.blocks.agentic_orchestration import (
    AgenticAuthority,
    AgenticCandidate,
    AgenticChildTask,
    AgenticOrchestrationError,
    AgenticOrchestrator,
    AgenticParentTask,
    AgenticRunResult,
    AgenticTaskRepository,
    HtmlLinkCrawlerAdapter,
    load_agentic_site_rules,
    prepare_agentic_authority,
)
from web_listening.blocks.governed_read import MockClientReadGateway
from web_listening.blocks.immutable_artifacts import ArtifactStore, ArtifactStoreError
from web_listening.blocks.monitor_scope_planner import MonitorScopePlan
from web_listening.blocks.storage import Storage
from web_listening.contracts import (
    AcquisitionBatchResult,
    RuntimeRequirement,
    SecretPolicy,
    SiteSkill,
    SiteSkillExecutor,
    SiteSkillRecipe,
    VerificationRule,
)
from web_listening.executors.registry import ExecutorMetadata, ExecutorRegistry
from web_listening.site_skill_registry import ResolvedSiteSkill

NOW = datetime(2026, 8, 21, 12, 0, tzinfo=UTC)
HTML = b"<!doctype html><html><body><a href='/child.html'>child</a></body></html>"
CHILD = b"<!doctype html><html><body>child</body></html>"


def _rules_text(
    *,
    seeds: tuple[str, ...] = ("https://example.invalid/root.html",),
    queries: str = "[]",
    max_depth: int = 1,
    max_requests: int = 8,
    max_bytes: int = 4096,
    max_files: int = 8,
    max_retries: int = 1,
    content_types: tuple[str, ...] = ("text/html",),
) -> str:
    rendered_seeds = "\n".join(f"    - {item}" for item in seeds)
    rendered_types = "\n".join(f"  - {item}" for item in content_types)
    return f"""schema_version: agentic-site-rules.v1
rule_id: example-agentic
version: 1.0.0
site_key: example
scope:
  seed_urls:
{rendered_seeds}
  allowed_origins:
    - https://example.invalid
  allow_patterns:
    - https://example.invalid/**
  queries: {queries}
budgets:
  max_depth: {max_depth}
  max_requests: {max_requests}
  max_bytes: {max_bytes}
  max_files: {max_files}
  max_concurrency: 2
  max_retries: {max_retries}
content_types:
{rendered_types}
"""


@pytest.fixture
def rules_path(tmp_path: Path) -> Path:
    path = tmp_path / "agentic-rules.yaml"
    path.write_text(_rules_text(), encoding="utf-8")
    return path


def _compiler_inputs() -> SimpleNamespace:
    script_sha256 = "2" * 64
    manifest = SiteSkill(
        skill_id="site-skill-example",
        site_key="example",
        version="1.0.0",
        status="active",
        generated_at=NOW,
        runtime_requirements=(
            RuntimeRequirement(requirement_id="python", description="Python runtime"),
        ),
        secret_policy=SecretPolicy(
            allow_secret_references=False,
            forbid_secret_values=True,
        ),
        allowed_domains=("example.invalid",),
        default_executor_id="web_http",
        default_recipe_id="http",
        executors=(SiteSkillExecutor(executor_id="web_http"),),
        recipes=(
            SiteSkillRecipe(
                recipe_id="http",
                executor_id="web_http",
                profile_ref="profiles/default.yaml",
                entrypoint="scripts/http.py",
                required_capabilities=("http_get",),
                verification_rules=(
                    VerificationRule(rule_id="status", description="2xx status"),
                ),
            ),
        ),
    )
    resolved = ResolvedSiteSkill(
        manifest=manifest,
        package_sha256="1" * 64,
        script_sha256={"scripts/http.py": script_sha256},
    )
    registry = ExecutorRegistry.preview(
        {
            "web_http": ExecutorMetadata(
                executor_id="web_http",
                version="1.0.0",
                capabilities=frozenset({"http_get"}),
                timeout_seconds=10.0,
                stdout_bytes=64 * 1024 * 1024,
                stderr_bytes=1024,
            )
        }
    )
    based_on = {
        "acquisition_profile_id": "example-profile",
        "site_skill_version": manifest.version,
        "site_skill_package_sha256": resolved.package_sha256,
        "site_skill_recipe_id": "http",
        "site_skill_script_sha256": script_sha256,
        "executor_version": "1.0.0",
    }
    scope = MonitorScopePlan(
        "legacy",
        "example",
        "Example",
        "test",
        "2026-08-21T12:00:00Z",
        "approved",
        "manual",
        "Agentic test scope",
        "https://example.invalid/root.html",
        "https://example.invalid/",
        "http",
        {},
        "selected_scope",
        "selected_scope_default",
        "site_root",
        ["/"],
        ["/"],
        max_depth=100,
        max_pages=100,
        max_files=100,
        based_on=based_on,
    )
    profile = AcquisitionProfile(
        profile_id="example-profile",
        site_key="example",
        generated_at="2026-08-21T12:00:00Z",
        default_adapter="web_http",
        safety=AcquisitionSafetyPolicy(allowed_domains=["example.invalid"]),
        adapters=[AcquisitionAdapterConfig(adapter="web_http")],
        recipe_mappings=[
            AcquisitionRecipeMapping(adapter="web_http", recipe_id="http")
        ],
    )
    plan = compile_acquisition_execution_plan(scope, profile, resolved, registry)
    derived = AgenticAuthority(
        site_skill_id=manifest.skill_id,
        site_skill_version=manifest.version,
        site_skill_package_sha256=resolved.package_sha256,
        execution_plan_id=f"acquisition-plan-{plan.acquisition_fingerprint[:24]}",
        execution_plan_version=plan.schema_version,
        execution_plan_sha256=hashlib.sha256(
            plan.to_json().encode("utf-8")
        ).hexdigest(),
        read_adapter_id=plan.executor_id or "",
        read_adapter_version=plan.executor_version or "",
    )
    return SimpleNamespace(
        scope=scope,
        profile=profile,
        executor_registry=registry,
        resolved_site_skill=resolved,
        execution_plan=plan,
        **derived.to_dict(),
    )


@pytest.fixture
def authority() -> SimpleNamespace:
    return _compiler_inputs()


@pytest.fixture
def stores(tmp_path: Path):
    storage = Storage(tmp_path / "web-listening.db")
    artifact_store = ArtifactStore(storage, root=tmp_path / "downloads")
    try:
        yield storage, artifact_store
    finally:
        storage.close()


class FakeReadGateway:
    def __new__(cls, responses: dict[str, tuple[bytes, str]]):
        calls: list[tuple[str, None]] = []
        failures: dict[str, list[Exception]] = {}
        transport_calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            transport_calls.append(url)
            if request.url.path == "/robots.txt":
                return httpx.Response(404, request=request)
            calls.append((url, None))
            pending = failures.get(url, [])
            if pending:
                failure = pending.pop(0)
                if isinstance(failure, AccessGatewayTransportError):
                    if failure.kind == "timeout":
                        raise TimeoutError(str(failure))
                    if failure.kind in {"network", "dns"}:
                        raise ConnectionError(str(failure))
                raise failure
            body, content_type = responses[url]
            return httpx.Response(
                200,
                headers={"content-type": content_type},
                stream=httpx.ByteStream(body),
                request=request,
            )

        client = httpx.Client(transport=httpx.MockTransport(handler))
        gateway = MockClientReadGateway(
            client,
            user_agent="web-listening-bot/2.0",
            max_body_bytes=64 * 1024 * 1024,
        )
        gateway.calls = calls
        gateway.failures = failures
        gateway.transport_calls = transport_calls
        gateway._test_client = client
        return gateway


class FailingSearchAdapter:
    adapter_id = "authorized_search"
    adapter_version = "1.0.0"
    authorized = True

    def search(self, query: str):
        del query
        raise RuntimeError("Bearer should-never-be-persisted")


class ReplaySearchAdapter:
    adapter_id = "authorized_search"
    adapter_version = "1.0.0"
    authorized = True

    def __init__(self, url: str) -> None:
        self.url = url

    def search(self, query: str):
        del query
        return (
            AgenticCandidate(
                url=self.url,
                discovery_kind="search",
                discovered_from_url="https://search.invalid/results",
                required=False,
            ),
        )


class FailingCrawlerAdapter:
    adapter_id = "failing_crawler"
    adapter_version = "1.0.0"

    def discover(self, **kwargs):
        del kwargs
        raise RuntimeError("Cookie=should-never-be-persisted")


class ManyCandidateCrawlerAdapter:
    adapter_id = "bounded_crawler"
    adapter_version = "1.0.0"

    def __init__(self) -> None:
        self.yielded = 0

    def discover(self, **kwargs):
        final_url = kwargs["final_url"]
        while self.yielded < 1000:
            self.yielded += 1
            yield AgenticCandidate(
                url=f"https://example.invalid/candidate-{self.yielded}.html",
                discovery_kind="crawler",
                discovered_from_url=final_url,
            )


def _orchestrator(
    *,
    stores,
    gateway,
    authority,
    search_adapter=None,
    cancel_requested=None,
) -> AgenticOrchestrator:
    storage, _ = stores
    prepared = _prepared(stores=stores, gateway=gateway, authority=authority)
    return AgenticOrchestrator(
        storage=storage,
        prepared_authority=prepared,
        crawler_adapter=HtmlLinkCrawlerAdapter(),
        search_adapter=search_adapter,
        cancel_requested=cancel_requested,
        clock=lambda: NOW,
    )


def _prepared(*, stores, gateway, authority):
    _, artifact_store = stores
    return prepare_agentic_authority(
        scope=authority.scope,
        profile=authority.profile,
        resolved_site_skill=authority.resolved_site_skill,
        executor_registry=authority.executor_registry,
        execution_plan=authority.execution_plan,
        read_gateway=gateway,
        artifact_store=artifact_store,
    )


def test_site_rules_are_strict_versioned_bounded_and_digest_stable(
    rules_path: Path, tmp_path: Path
) -> None:
    first = load_agentic_site_rules(rules_path)
    second = load_agentic_site_rules(rules_path)

    assert first.schema_version == "agentic-site-rules.v1"
    assert first.version == "1.0.0"
    assert first.rules_sha256 == second.rules_sha256
    assert first.matches("https://example.invalid/child.html")
    assert not first.matches("https://outside.invalid/child.html")

    duplicate = tmp_path / "duplicate.yaml"
    duplicate.write_text(_rules_text() + "site_key: replacement\n", encoding="utf-8")
    with pytest.raises(AgenticOrchestrationError) as error:
        load_agentic_site_rules(duplicate)
    assert error.value.reason_code == "rules.invalid"


def test_committed_agentic_site_rules_fixture_is_valid(tmp_path: Path) -> None:
    rules = load_agentic_site_rules(
        Path("docs/testing/fixtures/agentic-site-rules-v1.sample.yaml")
    )

    assert rules.rule_id == "example-agentic"
    assert rules.budgets.max_requests == 20
    assert rules.content_types == ("text/html", "application/pdf")

    sensitive = tmp_path / "sensitive.yaml"
    sensitive.write_text(
        _rules_text(seeds=("https://example.invalid/root.html?api_key=secret",)),
        encoding="utf-8",
    )
    with pytest.raises(AgenticOrchestrationError) as error:
        load_agentic_site_rules(sensitive)
    assert error.value.reason_code == "rules.invalid"

    boolean_budget = tmp_path / "boolean-budget.yaml"
    boolean_budget.write_text(
        _rules_text().replace("max_requests: 8", "max_requests: true"),
        encoding="utf-8",
    )
    with pytest.raises(AgenticOrchestrationError) as error:
        load_agentic_site_rules(boolean_budget)
    assert error.value.reason_code == "rules.invalid"

    encoded_query = tmp_path / "encoded-query.yaml"
    encoded_query.write_text(
        _rules_text(queries="[password%253Dhidden]"), encoding="utf-8"
    )
    with pytest.raises(AgenticOrchestrationError) as error:
        load_agentic_site_rules(encoded_query)
    assert error.value.reason_code == "rules.invalid"


def test_acquisition_batch_result_fixture_is_strict_and_idempotent() -> None:
    fixture = (
        Path(__file__).parents[1]
        / "docs"
        / "testing"
        / "fixtures"
        / "acquisition-batch-result-v1.sample.json"
    )

    first = AcquisitionBatchResult.model_validate_json(fixture.read_bytes())
    second = AcquisitionBatchResult.model_validate_json(
        first.model_dump_json().encode("utf-8")
    )

    assert first == second
    assert first.counts.requested == len(first.dispositions)
    assert first.status == "partial"
    assert first.full_success is False

    invalid = first.model_dump(mode="json")
    invalid["counts"]["requested"] = 3
    with pytest.raises(ValueError):
        AcquisitionBatchResult.model_validate_json(json.dumps(invalid))

    unstable = first.model_dump(mode="json")
    unstable["dispositions"][1]["reason"] = "private exception message"
    with pytest.raises(ValueError):
        AcquisitionBatchResult.model_validate_json(json.dumps(unstable))


@pytest.mark.parametrize(
    ("task_status", "failure_code", "expected_reason"),
    [
        ("running", None, "task.running"),
        ("queued", None, "task.queued"),
        ("cancelled", None, "task.cancelled"),
        ("running", "task.deferred", "task.deferred"),
    ],
)
def test_nonterminal_agentic_batch_disposition_has_truthful_stable_reason(
    task_status: str,
    failure_code: str | None,
    expected_reason: str,
) -> None:
    digest = "0" * 64
    parent_status = "cancelled" if task_status == "cancelled" else "running"
    parent = AgenticParentTask(
        run_id="source-run-nonterminal",
        parent_task_id="parent-task",
        status=parent_status,
        rule_id="rule",
        rules_version="1.0.0",
        rules_sha256=digest,
        site_skill_id="skill",
        site_skill_version="1.0.0",
        site_skill_package_sha256=digest,
        execution_plan_id="plan",
        execution_plan_version="1.0.0",
        execution_plan_sha256=digest,
        read_adapter_id="adapter",
        read_adapter_version="1.0.0",
        replay_of_run_id=None,
        requests_used=0,
        bytes_used=0,
        pages_used=0,
        files_used=0,
        warnings=(),
        created_at="2026-09-04T00:00:00.000000Z",
        finished_at=None,
    )
    task = AgenticChildTask(
        task_id="seed-task",
        run_id=parent.run_id,
        task_key="read:https://example.invalid/",
        task_ordinal=0,
        kind="read",
        required=True,
        status=task_status,
        requested_url="https://example.invalid/",
        query=None,
        depth=0,
        discovery_kind="seed",
        discovered_from_url=None,
        parent_artifact_id=None,
        adapter_id="adapter",
        adapter_version="1.0.0",
        discovery_adapter_id=None,
        discovery_adapter_version=None,
        attempt_count=0,
        artifact_id=None,
        access_decision_id=None,
        failure_code=failure_code,
        replay_of_task_id=None,
        created_at="2026-09-04T00:00:00.000000Z",
        finished_at=None,
    )

    batch = AgenticRunResult(
        parent=parent,
        tasks=(task,),
        observations=(),
        artifacts=(),
    ).to_acquisition_batch_result()

    assert batch["status"] == "unresolved"
    assert batch["counts"]["unresolved"] == 1
    assert batch["dispositions"][0]["disposition"] == "unresolved"
    assert batch["dispositions"][0]["reason"] == expected_reason


def test_parent_cannot_complete_until_every_required_child_is_terminal(
    stores, rules_path: Path, authority: AgenticAuthority
) -> None:
    storage, _ = stores
    rules = load_agentic_site_rules(rules_path)
    repository = AgenticTaskRepository(storage)
    parent = repository.create_run(
        run_id="source-run-barrier",
        rules=rules,
        authority=authority,
    )
    repository.create_task(
        run_id=parent.run_id,
        task_key="required-seed",
        kind="read",
        required=True,
        requested_url=rules.scope.seed_urls[0],
        depth=0,
        discovery_kind="seed",
    )
    repository.seal_required_tasks(parent.run_id)

    with pytest.raises(AgenticOrchestrationError) as error:
        repository.finalize_run(parent.run_id, requested_status="completed")

    assert error.value.reason_code == "task.required_children_pending"


def test_complete_run_uses_gateway_stores_originals_and_traces_lineage(
    stores, rules_path: Path, authority: AgenticAuthority
) -> None:
    rules = load_agentic_site_rules(rules_path)
    gateway = FakeReadGateway(
        {
            "https://example.invalid/root.html": (HTML, "text/html; charset=utf-8"),
            "https://example.invalid/child.html": (CHILD, "text/html"),
        }
    )
    orchestrator = _orchestrator(stores=stores, gateway=gateway, authority=authority)

    result = orchestrator.run(rules=rules, run_id="source-run-complete")

    assert result.parent.status == "completed"
    assert len(result.artifacts) == 2
    assert [call[0] for call in gateway.calls] == [
        "https://example.invalid/root.html",
        "https://example.invalid/child.html",
    ]
    assert all(item.access_decision_id for item in result.observations)
    child = next(
        item
        for item in result.artifacts
        if item.observation.final_url.endswith("/child.html")
    )
    root = next(
        item
        for item in result.artifacts
        if item.observation.final_url.endswith("/root.html")
    )
    assert child.lineage[0].related_artifact_id == root.observation.artifact_id
    assert child.observation.adapter_id == authority.read_adapter_id
    assert child.observation.access_decision_id.startswith("access-decision-")
    assert result.parent.site_skill_version == authority.site_skill_version
    assert result.parent.execution_plan_sha256 == authority.execution_plan_sha256


def test_fully_successful_agentic_batch_has_explicit_terminal_counts(
    stores, tmp_path: Path, authority: AgenticAuthority
) -> None:
    path = tmp_path / "successful-batch.yaml"
    seeds = (
        "https://example.invalid/root.html",
        "https://example.invalid/second.html",
    )
    path.write_text(
        _rules_text(seeds=seeds, max_depth=0),
        encoding="utf-8",
    )
    rules = load_agentic_site_rules(path)
    gateway = FakeReadGateway(
        {
            seeds[0]: (b"<html><body>first</body></html>", "text/html"),
            seeds[1]: (b"<html><body>second</body></html>", "text/html"),
        }
    )

    result = _orchestrator(
        stores=stores, gateway=gateway, authority=authority
    ).run(rules=rules, run_id="source-run-successful-batch")
    batch = result.to_acquisition_batch_result()

    assert batch == result.to_acquisition_batch_result()
    assert batch["schema_version"] == "acquisition-batch-result.v1"
    assert batch["status"] == "succeeded"
    assert batch["full_success"] is True
    assert batch["counts"] == {
        "requested": 2,
        "succeeded": 2,
        "failed": 0,
        "unresolved": 0,
        "valid_snapshots": 2,
        "failed_evidence": 0,
    }
    assert [item["requested_url"] for item in batch["dispositions"]] == list(seeds)
    assert all(item["disposition"] == "succeeded" for item in batch["dispositions"])
    assert all(item["reason"] == "read.completed" for item in batch["dispositions"])
    assert all(item["artifact_id"] for item in batch["dispositions"])


def test_agentic_batch_counts_only_external_seed_requests_and_honors_parent_status(
    stores, tmp_path: Path, authority: AgenticAuthority
) -> None:
    path = tmp_path / "external-request-batch.yaml"
    path.write_text(
        _rules_text(queries="[{text: climate report, required: false}]"),
        encoding="utf-8",
    )
    rules = load_agentic_site_rules(path)
    gateway = FakeReadGateway(
        {
            "https://example.invalid/root.html": (HTML, "text/html"),
            "https://example.invalid/child.html": (CHILD, "text/html"),
        }
    )

    result = _orchestrator(
        stores=stores,
        gateway=gateway,
        authority=authority,
        search_adapter=FailingSearchAdapter(),
    ).run(rules=rules, run_id="source-run-external-request-batch")
    batch = result.to_acquisition_batch_result()

    assert result.parent.status == "partial"
    assert batch == result.to_acquisition_batch_result()
    assert batch["authoritative_status"] == "partial"
    assert batch["status"] == "partial"
    assert batch["full_success"] is False
    assert batch["counts"] == {
        "requested": 1,
        "succeeded": 1,
        "failed": 0,
        "unresolved": 0,
        "valid_snapshots": 2,
        "failed_evidence": 0,
    }
    assert len(batch["dispositions"]) == 1
    assert batch["dispositions"][0]["requested_url"] == rules.scope.seed_urls[0]


@pytest.mark.parametrize(
    "body",
    [
        b"<html><body><main>Substantive climate research report.</main>"
        b"<script src='/cdn-cgi/rum?token=cloudflare'></script></body></html>",
        b"<html><body><main>Substantive insurance update.</main>"
        b"<script src='https://www.google.com/recaptcha/api.js'></script></body></html>",
        b"<html><body><main>Substantive actuarial update.</main>"
        b"<noscript>Enable JavaScript for interactive charts</noscript></body></html>",
        b"<html><body><main>Cloudflare is discussed in this substantive climate "
        b"infrastructure report.</main></body></html>",
        b"<html><body><main>Substantive climate results. Enable JavaScript to view "
        b"the interactive chart.</main></body></html>",
    ],
    ids=[
        "cloudflare-insights",
        "recaptcha-script",
        "chart-noscript",
        "visible-cloudflare-discussion",
        "visible-interactive-chart-ui",
    ],
)
def test_incidental_marker_mentions_keep_agentic_batch_fully_successful(
    body, stores, rules_path: Path, authority: AgenticAuthority
) -> None:
    rules = load_agentic_site_rules(rules_path)
    gateway = FakeReadGateway(
        {"https://example.invalid/root.html": (body, "text/html")}
    )

    result = _orchestrator(
        stores=stores, gateway=gateway, authority=authority
    ).run(rules=rules, run_id=f"source-run-incidental-{hashlib.sha256(body).hexdigest()[:8]}")
    batch = result.to_acquisition_batch_result()

    assert result.parent.status == "completed"
    assert batch["status"] == "succeeded"
    assert batch["full_success"] is True
    assert batch["counts"]["valid_snapshots"] == 1


def test_verify_human_page_is_failed_without_agentic_artifact(
    stores, rules_path: Path, authority: AgenticAuthority
) -> None:
    rules = load_agentic_site_rules(rules_path)
    seed = rules.scope.seed_urls[0]
    gateway = FakeReadGateway(
        {
            seed: (
                b"<html><body>Please verify you are human to continue</body></html>",
                "text/html",
            )
        }
    )

    result = _orchestrator(
        stores=stores, gateway=gateway, authority=authority
    ).run(rules=rules, run_id="source-run-verify-human")
    batch = result.to_acquisition_batch_result()

    assert result.parent.status == "failed"
    assert result.artifacts == ()
    assert batch["status"] == "failed"
    assert batch["full_success"] is False
    assert batch["counts"]["valid_snapshots"] == 0
    assert batch["counts"]["failed_evidence"] == 1
    assert batch["dispositions"][0]["reason"] == "capture.blocked"


def test_mixed_agentic_batch_separates_snapshots_failures_and_unresolved_counts(
    stores, tmp_path: Path, authority: AgenticAuthority
) -> None:
    path = tmp_path / "mixed-batch.yaml"
    seeds = (
        "https://example.invalid/root.html",
        "https://example.invalid/captcha.html",
        "https://example.invalid/error.html",
    )
    path.write_text(
        _rules_text(seeds=seeds, max_depth=0, max_retries=0),
        encoding="utf-8",
    )
    rules = load_agentic_site_rules(path)
    gateway = FakeReadGateway(
        {
            seeds[0]: (b"<html><body>good content</body></html>", "text/html"),
            seeds[1]: (
                b"<html><body>Just a moment. Complete CAPTCHA.</body></html>",
                "text/html",
            ),
            seeds[2]: (b"<html><body>unused</body></html>", "text/html"),
        }
    )
    gateway.failures[seeds[2]] = [RuntimeError("private acquisition detail")]

    result = _orchestrator(
        stores=stores, gateway=gateway, authority=authority
    ).run(rules=rules, run_id="source-run-mixed-batch")
    batch = result.to_acquisition_batch_result()

    assert batch["status"] == "partial"
    assert batch["full_success"] is False
    assert batch["counts"] == {
        "requested": 3,
        "succeeded": 1,
        "failed": 2,
        "unresolved": 0,
        "valid_snapshots": 1,
        "failed_evidence": 2,
    }
    assert len(batch["dispositions"]) == 3
    assert len({item["task_id"] for item in batch["dispositions"]}) == 3
    by_url = {item["requested_url"]: item for item in batch["dispositions"]}
    assert by_url[seeds[0]]["disposition"] == "succeeded"
    assert by_url[seeds[0]]["artifact_id"]
    assert by_url[seeds[1]] == {
        "task_id": by_url[seeds[1]]["task_id"],
        "requested_url": seeds[1],
        "disposition": "failed",
        "reason": "capture.blocked",
        "artifact_id": None,
    }
    assert by_url[seeds[2]]["disposition"] == "failed"
    assert by_url[seeds[2]]["reason"] == "gateway.transport.unclassified_transport"
    assert by_url[seeds[2]]["artifact_id"] is None
    assert "private acquisition detail" not in str(batch)
    assert len(result.artifacts) == 1


def test_agentic_empty_extracted_content_is_failed_without_artifact(
    stores, rules_path: Path, authority: AgenticAuthority
) -> None:
    rules = load_agentic_site_rules(rules_path)
    seed = rules.scope.seed_urls[0]
    gateway = FakeReadGateway(
        {seed: (b"<!doctype html><html><body></body></html>", "text/html")}
    )

    result = _orchestrator(
        stores=stores, gateway=gateway, authority=authority
    ).run(rules=rules, run_id="source-run-empty-content")
    batch = result.to_acquisition_batch_result()

    assert result.parent.status == "failed"
    assert result.artifacts == ()
    assert batch["status"] == "failed"
    assert batch["full_success"] is False
    assert batch["counts"]["succeeded"] == 0
    assert batch["counts"]["failed"] == 1
    assert batch["dispositions"][0]["reason"] == "capture.empty_content"


def test_same_run_replay_is_stable_and_creates_no_duplicate_observations(
    stores, rules_path: Path, authority: AgenticAuthority
) -> None:
    rules = load_agentic_site_rules(rules_path)
    gateway = FakeReadGateway(
        {
            "https://example.invalid/root.html": (HTML, "text/html"),
            "https://example.invalid/child.html": (CHILD, "text/html"),
        }
    )
    orchestrator = _orchestrator(stores=stores, gateway=gateway, authority=authority)

    first = orchestrator.run(rules=rules, run_id="source-run-idempotent")
    calls_after_first = tuple(gateway.calls)
    second = orchestrator.run(rules=rules, run_id="source-run-idempotent")

    assert second == first
    assert tuple(gateway.calls) == calls_after_first
    storage, _ = stores
    count = storage.conn.execute(
        "SELECT COUNT(*) AS count FROM agentic_observations"
    ).fetchone()["count"]
    assert count == len(first.observations)


def test_optional_search_failure_makes_parent_partial_without_secret_diagnostics(
    stores, tmp_path: Path, authority: AgenticAuthority
) -> None:
    path = tmp_path / "rules.yaml"
    path.write_text(
        _rules_text(queries="[{text: climate report, required: false}]"),
        encoding="utf-8",
    )
    rules = load_agentic_site_rules(path)
    gateway = FakeReadGateway(
        {
            "https://example.invalid/root.html": (
                b"<!doctype html><html><body>root</body></html>",
                "text/html",
            )
        }
    )
    result = _orchestrator(
        stores=stores,
        gateway=gateway,
        authority=authority,
        search_adapter=FailingSearchAdapter(),
    ).run(rules=rules, run_id="source-run-optional-fail")

    assert result.parent.status == "partial"
    assert "optional_child_failed" in result.parent.warnings
    assert any(
        task.kind == "search" and task.status == "failed" for task in result.tasks
    )
    storage, _ = stores
    persisted = storage.conn.execute(
        "SELECT failure_code FROM agentic_tasks WHERE kind = 'search'"
    ).fetchone()["failure_code"]
    assert persisted == "search.adapter_error"
    assert "Bearer" not in storage.db_path.read_bytes().decode("latin-1")


def test_request_and_byte_budgets_are_hard_and_produce_partial_status(
    stores, tmp_path: Path, authority: AgenticAuthority
) -> None:
    path = tmp_path / "rules.yaml"
    path.write_text(
        _rules_text(
            seeds=(
                "https://example.invalid/root.html",
                "https://example.invalid/second.html",
            ),
            max_requests=1,
            max_bytes=len(HTML),
        ),
        encoding="utf-8",
    )
    rules = load_agentic_site_rules(path)
    gateway = FakeReadGateway(
        {
            "https://example.invalid/root.html": (HTML, "text/html"),
            "https://example.invalid/second.html": (CHILD, "text/html"),
            "https://example.invalid/child.html": (CHILD, "text/html"),
        }
    )
    result = _orchestrator(stores=stores, gateway=gateway, authority=authority).run(
        rules=rules, run_id="source-run-request-budget"
    )

    assert result.parent.status == "partial"
    assert result.parent.requests_used == 1
    assert result.parent.bytes_used == len(HTML)
    assert len(gateway.calls) == 1
    assert "budget.requests_exhausted" in result.parent.warnings


def test_content_type_reject_fail_retry_cancel_and_replay_lineage_are_offline(
    stores, tmp_path: Path, authority: AgenticAuthority
) -> None:
    reject_path = tmp_path / "reject.yaml"
    reject_path.write_text(_rules_text(max_depth=0), encoding="utf-8")
    rules = load_agentic_site_rules(reject_path)
    reject_gateway = FakeReadGateway(
        {
            "https://example.invalid/root.html": (
                b'{"not":"allowed"}',
                "application/json",
            )
        }
    )
    rejected = _orchestrator(
        stores=stores, gateway=reject_gateway, authority=authority
    ).run(rules=rules, run_id="source-run-rejected")
    assert rejected.parent.status == "rejected"
    assert rejected.tasks[0].status == "rejected"
    assert rejected.observations[0].access_decision_id
    assert rejected.artifacts == ()

    fail_gateway = FakeReadGateway(
        {
            "https://example.invalid/root.html": (
                b"<!doctype html><html></html>",
                "text/html",
            )
        }
    )
    fail_gateway.failures["https://example.invalid/root.html"] = [
        AccessGatewayTransportError("timeout", "secret diagnostic"),
        AccessGatewayTransportError("timeout", "secret diagnostic"),
    ]
    failed = _orchestrator(
        stores=stores, gateway=fail_gateway, authority=authority
    ).run(rules=rules, run_id="source-run-failed")
    assert failed.parent.status == "failed"
    assert failed.parent.requests_used == 2
    assert len(failed.observations) == 2
    assert all(
        item.reason_code == "gateway.transport.timeout" for item in failed.observations
    )
    assert failed.to_acquisition_batch_result()["counts"] == {
        "requested": 1,
        "succeeded": 0,
        "failed": 1,
        "unresolved": 0,
        "valid_snapshots": 0,
        "failed_evidence": 2,
    }

    replay_gateway = FakeReadGateway(
        {
            "https://example.invalid/root.html": (
                b"<!doctype html><html><body>recovered</body></html>",
                "text/html",
            )
        }
    )
    replayed = _orchestrator(
        stores=stores, gateway=replay_gateway, authority=authority
    ).run(
        rules=rules,
        run_id="source-run-replayed",
        replay_of_run_id="source-run-failed",
    )
    assert replayed.parent.status == "completed"
    assert replayed.tasks[0].replay_of_task_id == failed.tasks[0].task_id

    cancel_rules_path = tmp_path / "cancel.yaml"
    cancel_rules_path.write_text(_rules_text(max_depth=1), encoding="utf-8")
    cancel_rules = load_agentic_site_rules(cancel_rules_path)
    cancel_checks = iter((False, False, True))
    cancel_gateway = FakeReadGateway(
        {
            "https://example.invalid/root.html": (HTML, "text/html"),
            "https://example.invalid/child.html": (CHILD, "text/html"),
        }
    )
    cancelled = _orchestrator(
        stores=stores,
        gateway=cancel_gateway,
        authority=authority,
        cancel_requested=lambda: next(cancel_checks, True),
    ).run(rules=cancel_rules, run_id="source-run-cancelled")
    assert cancelled.parent.status == "cancelled"
    assert len(cancel_gateway.calls) == 1
    assert any(task.status == "cancelled" for task in cancelled.tasks)
    cancelled_batch = cancelled.to_acquisition_batch_result()
    assert cancelled_batch["status"] == "partial"
    assert cancelled_batch["full_success"] is False
    assert cancelled_batch["counts"] == {
        "requested": 1,
        "succeeded": 1,
        "failed": 0,
        "unresolved": 0,
        "valid_snapshots": 1,
        "failed_evidence": 0,
    }


def test_crawler_and_store_failures_become_stable_partial_or_failed_states(
    stores,
    rules_path: Path,
    authority: AgenticAuthority,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rules = load_agentic_site_rules(rules_path)
    gateway = FakeReadGateway(
        {"https://example.invalid/root.html": (HTML, "text/html")}
    )
    storage, artifact_store = stores
    crawler_failure = AgenticOrchestrator(
        storage=storage,
        prepared_authority=_prepared(
            stores=stores, gateway=gateway, authority=authority
        ),
        crawler_adapter=FailingCrawlerAdapter(),
        clock=lambda: NOW,
    ).run(rules=rules, run_id="source-run-crawler-failure")

    assert crawler_failure.parent.status == "partial"
    assert "crawler.discovery_failed" in crawler_failure.parent.warnings
    assert "Cookie" not in storage.db_path.read_bytes().decode("latin-1")

    def fail_store(**kwargs):
        del kwargs
        raise ArtifactStoreError("mime.magic_mismatch")

    monkeypatch.setattr(artifact_store, "_prepare", fail_store)
    store_gateway = FakeReadGateway(
        {"https://example.invalid/root.html": (HTML, "text/html")}
    )
    store_failure = _orchestrator(
        stores=stores, gateway=store_gateway, authority=authority
    ).run(rules=rules, run_id="source-run-store-failure")

    assert store_failure.parent.status == "failed"
    assert store_failure.tasks[0].failure_code == "artifact_store.mime.magic_mismatch"
    assert store_failure.observations[0].access_decision_id


def test_repository_rejects_conflicting_task_replay(
    stores, rules_path: Path, authority: AgenticAuthority
) -> None:
    storage, _ = stores
    rules = load_agentic_site_rules(rules_path)
    repository = AgenticTaskRepository(storage, clock=lambda: NOW)
    repository.create_run(
        run_id="source-run-task-conflict", rules=rules, authority=authority
    )
    repository.create_task(
        run_id="source-run-task-conflict",
        task_key="same-key",
        kind="read",
        required=True,
        requested_url="https://example.invalid/root.html",
        depth=0,
        discovery_kind="seed",
    )

    with pytest.raises(AgenticOrchestrationError) as error:
        repository.create_task(
            run_id="source-run-task-conflict",
            task_key="same-key",
            kind="read",
            required=False,
            requested_url="https://example.invalid/other.html",
            depth=1,
            discovery_kind="crawler",
        )

    assert error.value.reason_code == "task.replay_conflict"


def test_candidate_iteration_is_bounded_by_remaining_request_budget(
    stores, tmp_path: Path, authority: AgenticAuthority
) -> None:
    path = tmp_path / "bounded.yaml"
    path.write_text(_rules_text(max_requests=1), encoding="utf-8")
    rules = load_agentic_site_rules(path)
    gateway = FakeReadGateway(
        {"https://example.invalid/root.html": (HTML, "text/html")}
    )
    crawler = ManyCandidateCrawlerAdapter()
    storage, _ = stores

    result = AgenticOrchestrator(
        storage=storage,
        prepared_authority=_prepared(
            stores=stores, gateway=gateway, authority=authority
        ),
        crawler_adapter=crawler,
        clock=lambda: NOW,
    ).run(rules=rules, run_id="source-run-bounded-candidates")

    assert result.parent.status == "partial"
    assert "budget.candidates_exhausted" in result.parent.warnings
    assert len(result.tasks) == 1
    assert crawler.yielded == 1

@pytest.mark.parametrize("limit", [2, 3])
def test_shared_http_budget_counts_transport_retry_and_resumable_stop(
    stores, tmp_path: Path, authority: AgenticAuthority, limit: int,
) -> None:
    from web_listening.blocks.http_budget import HttpBudget, HttpBudgetExhausted
    from web_listening.blocks.monitor_scope_planner import compute_scope_fingerprint

    rules_path = tmp_path / "retry.yaml"
    rules_path.write_text(_rules_text(max_depth=0), encoding="utf-8")
    rules = load_agentic_site_rules(rules_path)
    root = "https://example.invalid/root.html"
    gateway = FakeReadGateway({root: (HTML, "text/html")})
    gateway.failures[root] = [AccessGatewayTransportError("timeout", "fixed transient failure")]
    orchestrator = _orchestrator(stores=stores, gateway=gateway, authority=authority)
    budget = HttpBudget(tmp_path / "allowance.db", "shared", limit)
    run_id = "source-run-shared"
    if limit == 2:
        with pytest.raises(HttpBudgetExhausted):
            with budget.operation("agentic") as usage:
                orchestrator.run(rules=rules, run_id=run_id)
        assert gateway.transport_calls == ["https://example.invalid/robots.txt", root]
        assert usage.receipt()["events"][-1]["status"] == "blocked"
        paused = orchestrator.repository.get_run(run_id)
        assert paused.status == "running" and paused.requests_used == 1
        saved, = orchestrator.repository.list_observations(run_id)
        assert (saved.attempt, saved.reason_code) == (1, "gateway.transport.timeout")
        gateway.failures[root] = [AccessGatewayTransportError("timeout", "fixed second failure")]
        with HttpBudget(tmp_path / "allowance.db", "next", 30).operation("agentic") as resumed:
            result = orchestrator.run(rules=rules, run_id=run_id)
        assert result.parent.status == "failed" and result.parent.requests_used == 2
        assert result.tasks[0].attempt_count == 2
        assert [(row.attempt, row.reason_code) for row in result.observations] == [
            (1, "gateway.transport.timeout"), (2, "gateway.transport.timeout"),
        ]
        assert gateway.transport_calls == ["https://example.invalid/robots.txt", root, root]
        assert resumed.receipt()["events"][-1]["attempt"] == 2
    else:
        with budget.operation("agentic") as usage:
            result = orchestrator.run(rules=rules, run_id=run_id)
        assert result.parent.status == "completed" and result.parent.requests_used == 2
        assert gateway.transport_calls == ["https://example.invalid/robots.txt", root, root]
        with budget.operation("agentic") as replay:
            assert orchestrator.run(rules=rules, run_id=run_id).parent == result.parent
        assert replay.receipt()["used_this_operation"] == 0

    receipt = usage.receipt()
    assert receipt["run_id"] == run_id and receipt["remaining"] == 0
    assert receipt["scope_id"] is None
    assert receipt["scope_key"] == compute_scope_fingerprint(
        seed_url=root, allowed_page_prefixes=["/"], allowed_file_prefixes=["/"], fetch_mode="http",
    )
    assert receipt["attempted_this_operation"] == limit
    assert [event["attempt"] for event in receipt["events"]] == [1, 1, 2, 2]


@pytest.mark.parametrize("matching", [False, True])
def test_agentic_budget_scope_id_matches_the_effective_scope(stores, tmp_path, authority, rules_path, matching):
    from dataclasses import replace

    from web_listening.blocks.http_budget import HttpBudget
    from web_listening.blocks.monitor_scope_planner import compute_scope_fingerprint
    from web_listening.models import CrawlScope, Site

    scope = authority.scope
    storage, _ = stores
    site = storage.add_site(Site(name="Example", url=scope.seed_url))
    registered = storage.add_crawl_scope(CrawlScope(
        site_id=site.id, seed_url=scope.seed_url,
        allowed_page_prefixes=scope.allowed_page_prefixes,
        allowed_file_prefixes=scope.allowed_file_prefixes,
        fetch_mode=scope.fetch_mode if matching else "browser",
    ))
    authority.scope = replace(scope, scope_id=registered.id)
    gateway = FakeReadGateway({scope.seed_url: (HTML, "text/html")})
    orchestrator = _orchestrator(stores=stores, gateway=gateway, authority=authority)
    budget = HttpBudget(tmp_path / "allowance.db", "daily", 30)
    rules = load_agentic_site_rules(rules_path)
    with pytest.raises(AgenticOrchestrationError, match="run.identity_invalid"):
        with budget.operation("agentic") as failed:
            orchestrator.run(rules=rules, run_id="bad id")
    with budget.operation("agentic") as captured:
        orchestrator.run(rules=rules, run_id="source-run-verified")
    key = compute_scope_fingerprint(
        seed_url=scope.seed_url, allowed_page_prefixes=scope.allowed_page_prefixes,
        allowed_file_prefixes=scope.allowed_file_prefixes, fetch_mode=scope.fetch_mode,
    )
    for operation, run_id in ((failed, None), (captured, "source-run-verified")):
        receipt = operation.receipt()
        assert (receipt["scope_key"], receipt["scope_id"], receipt["run_id"]) == (
            key, registered.id if matching else None, run_id,
        )
    assert failed.receipt()["events"] == []
    assert gateway.transport_calls[:2] == ["https://example.invalid/robots.txt", scope.seed_url]


@pytest.mark.parametrize("fresh_gateway", [False, True])
def test_agentic_resumes_same_run_after_cold_robots_allowance_stop(
    stores, tmp_path: Path, authority, fresh_gateway: bool,
):
    from web_listening.blocks.http_budget import HttpBudget, HttpBudgetExhausted

    path = tmp_path / "rules.yaml"
    path.write_text(_rules_text(max_depth=0), encoding="utf-8")
    rules = load_agentic_site_rules(path)
    root = "https://example.invalid/root.html"
    gateway = FakeReadGateway({root: (HTML, "text/html")})
    orchestrator = _orchestrator(stores=stores, gateway=gateway, authority=authority)
    ledger = tmp_path / "allowances.db"
    run_id = "source-run-later"
    with pytest.raises(HttpBudgetExhausted):
        with HttpBudget(ledger, "first", 1).operation("agentic"):
            orchestrator.run(rules=rules, run_id=run_id)
    paused = orchestrator.repository.get_run(run_id)
    assert paused.status == "running" and paused.requests_used == 0
    task, = orchestrator.repository.list_tasks(run_id)
    assert task.attempt_count == 0
    assert not orchestrator.repository.list_observations(run_id)
    lease = stores[0].conn.execute(
        "SELECT active_reads, lease_owner FROM agentic_runs WHERE run_id = ?", (run_id,)
    ).fetchone()
    assert (lease["active_reads"], lease["lease_owner"]) == (0, None)
    assert gateway.transport_calls == ["https://example.invalid/robots.txt"]
    with pytest.raises(HttpBudgetExhausted):
        with HttpBudget(ledger, "first", 1).operation("agentic") as blocked_again:
            orchestrator.run(rules=rules, run_id=run_id)
    assert gateway.transport_calls == ["https://example.invalid/robots.txt"]
    assert blocked_again.receipt()["used_this_operation"] == 0

    if fresh_gateway:
        gateway = FakeReadGateway({root: (HTML, "text/html")})
        orchestrator = _orchestrator(stores=stores, gateway=gateway, authority=authority)
    limit = 2 if fresh_gateway else 1
    with HttpBudget(ledger, "next", limit).operation("agentic") as resumed:
        result = orchestrator.run(rules=rules, run_id=run_id)
    assert result.parent.status == "completed" and result.parent.requests_used == 1
    assert result.tasks[0].task_id == task.task_id
    assert gateway.transport_calls == ["https://example.invalid/robots.txt", root]
    assert resumed.receipt()["used_this_operation"] == limit
    with HttpBudget(ledger, "next", limit).operation("agentic") as replay:
        assert orchestrator.run(rules=rules, run_id=run_id).parent == result.parent
    assert replay.receipt()["used_this_operation"] == 0
    assert replay.receipt()["stop_reason"] == "replayed"


@pytest.mark.parametrize("restart", [False, True])
def test_agentic_resumes_saved_redirect_under_original_content_limit(stores, tmp_path: Path, authority, restart):
    from contextlib import ExitStack

    from web_listening.blocks.http_budget import HttpBudget, HttpBudgetExhausted

    rule_path = tmp_path / "rules.yaml"
    rule_path.write_text(_rules_text(max_depth=0, max_requests=3, max_retries=0), encoding="utf-8")
    rules = load_agentic_site_rules(rule_path)
    base = "https://example.invalid"
    seed, middle, final = [base + suffix for suffix in ("/root.html", "/middle.html", "/final.html")]
    calls = []

    def respond(request):
        url = str(request.url)
        calls.append(url)
        if request.url.path == "/robots.txt":
            return httpx.Response(404, request=request)
        if url in {seed, middle}:
            return httpx.Response(302, headers={"Location": middle if url == seed else final}, request=request)
        assert url == final
        return httpx.Response(200, headers={"content-type": "text/html"}, stream=httpx.ByteStream(HTML), request=request)

    def orchestrator(resources, stack):
        client = stack.enter_context(httpx.Client(transport=httpx.MockTransport(respond)))
        gateway = MockClientReadGateway(client, user_agent="web-listening-bot/2.0", max_body_bytes=64 * 1024 * 1024)
        return _orchestrator(stores=resources, gateway=gateway, authority=authority)

    run_id = "source-run-redirect"
    ledger = tmp_path / "allowance.db"
    with ExitStack() as stack:
        current = orchestrator(stores, stack)
        with pytest.raises(HttpBudgetExhausted):
            with HttpBudget(ledger, "today", 3).operation("agentic") as first:
                current.run(rules=rules, run_id=run_id)
        assert current.repository.get_run(run_id).requests_used == 2
        assert first.receipt()["events"][-1]["url"] == final
        assert calls == [base + "/robots.txt", seed, middle]
        if restart:
            reopened = Storage(stores[0].db_path)
            stack.callback(reopened.close)
            current = orchestrator((reopened, ArtifactStore(reopened, root=tmp_path / "downloads")), stack)

        with HttpBudget(ledger, "later", 10).operation("agentic") as resumed:
            result = current.run(rules=rules, run_id=run_id)
        assert result.parent.status == "completed" and result.parent.requests_used == 3
        observation, = result.observations
        assert observation.attempt == 1 and observation.final_url == final
        assert len(observation.redirect_chain) == 2
        assert calls == [base + "/robots.txt", seed, middle, *([base + "/robots.txt"] if restart else []), final]
        assert resumed.receipt()["events"][-1]["redirect_hop"] == 2


@pytest.mark.parametrize("mode", [
    "pdf", "extensionless_pdf", "redirect_pdf", "known_timeout",
    "ambiguous_timeout", "redirect_stop", "html_named_pdf", "body_timeout", "extensionless_retry",
])
def test_agentic_allowance_classifies_overlapping_page_and_file_ranges(stores, tmp_path, authority, mode):
    from jsonschema import Draft202012Validator

    from web_listening.blocks.http_budget import HttpBudget, HttpBudgetExhausted, HttpBudgetReceipt

    base = "https://example.invalid"
    seed = base + "/root.html"
    item = base + ("/files/report.pdf" if mode in {"pdf", "known_timeout", "html_named_pdf"} else "/files/report")
    final = base + "/files/report-final.pdf"
    pdf = b"%PDF-1.7\nfixed PDF"
    rules_path = tmp_path / "rules.yaml"
    rules_path.write_text(
        _rules_text(
            seeds=(seed, item), max_depth=0, max_retries=int(mode == "extensionless_retry"),
            content_types=("text/html", "application/pdf"),
        ),
        encoding="utf-8",
    )
    rules = load_agentic_site_rules(rules_path)
    assert authority.scope.allowed_page_prefixes == authority.scope.allowed_file_prefixes == ["/"]
    seen = []

    class InterruptedPdf(httpx.SyncByteStream):
        def __iter__(self):
            yield pdf
            raise TimeoutError("fixed timeout after PDF headers")

    def respond(request):
        url = str(request.url)
        seen.append(url)
        if url == base + "/robots.txt":
            return httpx.Response(404, request=request)
        if url == seed or mode == "html_named_pdf":
            return httpx.Response(200, headers={"content-type": "text/html"}, stream=httpx.ByteStream(HTML), request=request)
        if url == item and mode in {"redirect_pdf", "redirect_stop"}:
            return httpx.Response(302, headers={"Location": final}, request=request)
        if mode in {"known_timeout", "ambiguous_timeout"} or (mode == "extensionless_retry" and seen.count(item) == 1):
            raise TimeoutError("fixed pre-response timeout")
        assert url in {item, final}
        stream = InterruptedPdf() if mode == "body_timeout" else httpx.ByteStream(pdf)
        return httpx.Response(200, headers={"content-type": "application/pdf"}, stream=stream, request=request)

    budget = HttpBudget(tmp_path / "budget.db", "daily", 3 if mode == "redirect_stop" else 30)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        reader = MockClientReadGateway(client, user_agent="web-listening-bot/2.0", max_body_bytes=64 * 1024 * 1024)
        orchestrator = _orchestrator(stores=stores, gateway=reader, authority=authority)
        if mode == "redirect_stop":
            with pytest.raises(HttpBudgetExhausted):
                with budget.operation("agentic") as usage:
                    orchestrator.run(rules=rules, run_id="source-run-asset")
        else:
            with budget.operation("agentic") as usage:
                result = orchestrator.run(rules=rules, run_id="source-run-asset")
            expected_files = int(mode in {"pdf", "extensionless_pdf", "redirect_pdf", "extensionless_retry"})
            assert result.parent.files_used == expected_files
            failed = "timeout" in mode or mode == "html_named_pdf"
            assert result.parent.status == ("failed" if failed else "completed")
    receipt = usage.receipt()
    Draft202012Validator(HttpBudgetReceipt.model_json_schema()).validate(receipt)
    events = receipt["events"]
    attempted = [(event["url"], event["kind"]) for event in events if event["status"] == "attempted"]
    assert [url for url, _ in attempted] == seen
    assert attempted[:2] == [(base + "/robots.txt", "robots"), (seed, "page")]
    if mode == "redirect_stop":
        assert attempted[-1] == (item, "content")
        assert (events[-1]["url"], events[-1]["kind"], events[-1]["status"]) == (final, "download", "blocked")
    elif mode == "redirect_pdf":
        assert attempted[2:] == [(item, "download"), (final, "download")]
    elif mode == "extensionless_retry":
        assert attempted[2:] == [(item, "content"), (item, "download")]
        assert [event["attempt"] for event in events if event["url"] == item] == [1, 2]
    else:
        expected_kind = {"ambiguous_timeout": "content", "html_named_pdf": "page"}.get(mode, "download")
        assert attempted[2:] == [(item, expected_kind)]
