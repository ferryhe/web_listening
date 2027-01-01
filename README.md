# web_listening

`web_listening` 3.3 is a governed website-monitoring platform for human operators and AI agents. It discovers site structure, turns reviewed monitoring intent into bounded scopes, captures repeatable evidence, detects later changes, and exports stable machine and human handoff artifacts. Version 3.3.0 also adds five explicit one-off exploration commands for reading pages, downloading files, extracting PDF text, collecting URL lists, and listing the exploration tools.

## Version and release status

The source version is `3.3.0`. Check the canonical [GitHub v3.3.0 Release page](https://github.com/ferryhe/web_listening/releases/tag/v3.3.0) for the published tag and assets; source metadata alone does not establish publication or deployment. That page is the source for the wheel, source archive, and `SHA256SUMS`; PyPI publishing is not configured. The latest formal release observed on 2026-10-28 was [`v1.0.0`](https://github.com/ferryhe/web_listening/releases/tag/v1.0.0), published 2026-07-20, and its tag points to commit `570236c2aeeb239c827729115940f230c7ff9a44`. A release tag, source `pyproject.toml`, built wheel, installed distribution metadata, imported package, FastAPI app, and OpenAPI document are separate version sources; verify the installed sources together in one process before diagnosing a deployment.

The 2026-10-28 runtime qualification baseline is Python 3.12.14 with FastAPI 0.139.2; MCP environments use the accepted baseline MCP 1.28.1, while the base environment has no MCP package. The version-provenance check builds and installs the project wheel from the recorded source SHA and checks its exact wheel digest and PEP 610 installed-archive digest. This describes the isolated qualification environment only; it does not assert a production installation or change a release. At `2026-10-28T06:16:53Z`, the exact PyPI JSON endpoint `https://pypi.org/pypi/web-listening/json` returned HTTP 404. That endpoint was not found at that time; this observation does not establish whether the project was published earlier or through another channel.

The repository has a CI workflow and no automated release-publishing workflow. Passing CI or building a wheel does not publish a release. Check the [v3.3.0 GitHub Release page](https://github.com/ferryhe/web_listening/releases/tag/v3.3.0) for its release notes and artifacts.

For the current checkout, follow [Install](#install). The archived release below has a different Python requirement.

### Install from the v3.3.0 GitHub Release

Download and verify both release archives before installing the wheel in a new Python 3.12 environment. These commands do not migrate an existing installation or modify cron, configuration, or production data:

```bash
release=https://github.com/ferryhe/web_listening/releases/download/v3.3.0
curl -fLO "$release/web_listening-3.3.0-py3-none-any.whl"
curl -fLO "$release/web_listening-3.3.0.tar.gz"
curl -fLO "$release/SHA256SUMS"
sha256sum -c SHA256SUMS
python3.12 -m venv .venv-3.3.0
source .venv-3.3.0/bin/activate
python -m pip install --upgrade pip
python -m pip install './web_listening-3.3.0-py3-none-any.whl[browser,pdf,mcp]'
python -m playwright install chromium
```

The published wheel does not include the current checkout's uv lock, so resolution can vary by environment. The install example does not claim compatibility across every platform or target site. Version 2.0 changed execution authority and 3.0 changed storage semantics; back up the database, artifact files, and configuration, review existing scopes and migrations, and do not treat installing an older wheel by itself as a data rollback. See the [v3.3.0 release notes](https://github.com/ferryhe/web_listening/releases/tag/v3.3.0) for compatibility and rollback guidance.

The historical Linux cron host could not be reached for this check and remains **unverified**. To recheck it from that host without changing its environment, run:

```bash
repo=/path/to/web_listening
cd /tmp
env -u PYTHONPATH "$repo/.venv/bin/python" - <<'PY'
import importlib.metadata
import json
import pathlib
import sys

import web_listening
from web_listening.api.app import app

try:
    distribution = importlib.metadata.distribution("web-listening")
except importlib.metadata.PackageNotFoundError:
    distribution = None
print(json.dumps({
    "executable": sys.executable,
    "import_path": str(pathlib.Path(web_listening.__file__).resolve()),
    "distribution_version": distribution.version if distribution else None,
    "distribution_path": str(pathlib.Path(distribution.locate_file("web_listening")).resolve()) if distribution else None,
    "package_version": web_listening.__version__,
    "app_version": app.version,
    "openapi_version": app.openapi()["info"]["version"],
}, indent=2))
PY
env -u PYTHONPATH "$repo/.venv/bin/python" -m pip show web-listening
env -u PYTHONPATH "$repo/.venv/bin/web-listening" --help
```

Run the probe from `/tmp` with the deployed virtual environment's absolute executable and without `PYTHONPATH`, so the checkout cannot shadow the installed package. This command only inspects the environment; it does not install, uninstall, restart, or modify cron. If versions differ or the import path points at an unexpected checkout, first preserve the current environment details and identify the intended wheel. Repair only that environment using the authorized wheel and its established dependency lock:

```bash
repo=/path/to/web_listening
cd /tmp
env -u PYTHONPATH "$repo/.venv/bin/python" -m pip install --no-deps --force-reinstall /path/to/web_listening-3.3.0-py3-none-any.whl
```

For rollback, use the previously recorded known-good wheel with this self-contained command, substituting its exact path, and repeat the checks:

```bash
repo=/path/to/web_listening
cd /tmp
env -u PYTHONPATH "$repo/.venv/bin/python" -m pip install --no-deps --force-reinstall /path/to/known-good-web_listening.whl
```

Do not use an unpinned dependency upgrade or assume the PyPI endpoint above can supply an artifact.

### Formal release checklist

Version checks do not publish a release. A formally authorized release requires:

1. Select and record the exact target commit SHA and intended release version; confirm the version in project metadata and explain the SemVer decision.
2. Review schema/data migrations and compatibility impact; prepare release notes that describe changes and rollback limits.
3. Obtain an independent code/document review and require applicable CI for the exact target commit to pass. Evaluate and resolve accepted, in-scope non-Copilot feedback; leave zero unresolved review threads and satisfy repository protections before merge. Copilot review is disabled by maintainer preference; do not request or wait for it, and do not claim it ran.
4. Build the wheel and source archive from that SHA, record artifact SHA-256 digests, and verify installed metadata, package, app, OpenAPI, and CLI from the built artifact.
5. Confirm the intended publication channels and release authorization before publishing or creating a tag. Record the published artifact locations and digests.
6. Record the previous known-good artifact and exact rollback install/check commands. Treat rollback of database migrations or persisted data as a separate reviewed plan.

The supported 1.0 scope is complete and stable. Future changes follow the semantic-version policy below. The canonical product flow is:

```text
discover -> classify -> select -> plan-scope -> bootstrap/run -> report/export
```

The packaged `web-listening` CLI is the canonical operator and agent interface. The REST API provides site-level, acquisition, job, execution, report, document, and analysis surfaces, but it does **not** provide full REST parity for the discover/classify/select/plan-scope planning flow.

For a one-time data question, start by reading one representative page or file with the exploration CLI below, then expand only to the pages/documents the task needs. Use the canonical scope flow when the target needs recurring monitoring or persisted change history. Exploration results are local evidence files; they do not create a monitor scope, run, job, or `ArtifactStore` record.

Version 1.1 adds a producer-only, robots-first diagnostic command for new Agentic planning paths. It does not change the supported 1.0 `discover -> classify -> select -> plan-scope` behavior or grant acquisition authority.

Version 1.2 adds strict, offline `access-policy.v1` and `access-decision.v1` contracts for future read-path migration. It does not migrate or change any current network, crawler, sitemap, download, REST, or MCP execution path.

Version 1.3 publishes the producer-confirmed `acquisition-manifest.v1` contract bundle and its strict offline validator. It freezes a future producer/consumer handoff without implementing acquisition runtime, immutable storage, retention, or manifest production.

Version 1.4 adds the shared governed access gateway core that enforces the frozen access contracts around pinned HTTP transport, robots caching, manual redirects, and atomic per-origin pacing/budgets. It is a pure caller-independent core; current crawler, search, sitemap, file, CLI, API, and MCP paths are not migrated by this release.

Version 2.0 migrates the supported target-content execution surface to that gateway. A reviewed scope, acquisition profile, resolved Site Skill, and non-empty compiled execution plan are now the only formal execution authority. One sealed preparation loads that authority, applies only non-enlarging runtime limits, compiles once, and admits the exact seed before opening writable Storage or changing any job, run, site, scope, report, temporary file, or content. The unchanged exact seed URL—not its canonical dedupe form—is carried with that admitted response into the first tree acquisition, so it is rebound to persisted IDs without a second target request or budget unit. All current-execution database and content-file changes remain in one transaction and creation journal until the traversal completes; a propagated robots rejection/error, gateway transport/origin/redirect/policy/budget failure, or bounded-body failure at the seed, a later page, or a later file rolls them back while preserving preexisting rows, bytes, reports, downloads, and job state. File rollback first atomically renames each lexical name into an exclusive same-parent transaction quarantine while its inode is pinned, then deletes only an identity match or restores a mismatch without clobbering; a restore collision preserves both the replacement and quarantined candidate and surfaces a rollback failure. Directory cleanup has separate explicit provenance: preexisting empty parents and ancestors are never pruned, while only no-follow directories first created by the current execution are held by exact live identity and processed deepest-first after file rollback. Each empty lexical directory is atomically no-clobber renamed under its pinned parent to an exclusive transaction-private quarantine name before identity verification and removal; a mismatch is restored without clobbering, and a restore or quarantine-name collision preserves every victim and surfaces cleanup failure. Missing or partial authority, request-identity overrides, attempts to enlarge reviewed limits, legacy tree execution, and direct browser/subprocess target reads fail before opening writable Storage or changing target state. This incompatible authority change is the Major release required by the semantic-version rubric below.

Version 3.0 establishes `immutable-artifact-store.v1`, the durable storage contract for the frozen `acquisition-manifest.v1` identity. Canonical response entity bytes now enter one MIME-validated SHA-256 CAS path for HTML, PDF, and explicitly supported attachments. Blob, logical source version, run observation, and lineage identities are separate; equal bytes from different URLs share only the blob, while same-source changed bytes create a new version without updating history. The frozen `artifact_id` remains the run-observation identity, and portable `artifact:sha256:<digest>` URIs—not local absolute paths—identify content. Deterministic at-rest gzip preserves exact decompression replay and the entity-byte digest. Publication and metadata use the existing atomic execution transaction and exact-file ownership journal, and retention rechecks reachability across new and legacy references before deletion. Existing document/blob tables remain readable and are not destructively migrated. Issue #52 does not produce the final acquisition manifest or add crawler/search orchestration; those remain separately gated.

Version 3.1 adds `agentic-site-rules.v1` and `agentic-orchestration.v1` as an additive Agentic exploration core. Strict versioned YAML binds exact origins, allow globs, optional/required search queries, depth/request/decoded-byte/file/concurrency/retry budgets, and allowed content types. Crawler and explicitly authorized search adapters can only propose inert candidates; the orchestrator performs every target-content read through the unified gateway and persists every successful original through `ArtifactStore`. Deterministic parent/child tasks, read observations, and replay links preserve rule, Site Skill, execution-plan, adapter, discovery, access-decision, redirect, artifact, and run lineage. Issue #53 does not create the final acquisition manifest, classification/knowledge-base/chunk/index/ready outputs, a second network authority, or a new live-site default.

Version 3.2 adopts the qualified Playwright 1.62.0 runtime as an optional governed reader for compiled `browser_rendered` recipe steps. The shared gateway still performs the main-document read and every redirect under the frozen origin, robots, SSRF, request-count, and byte boundaries. Playwright receives only the admitted final response through route fulfillment and aborts every other browser request, so scripts can render the supplied DOM without creating a direct-browser network path. Bare URLs, fetch modes, profiles, probes, and legacy browser wrappers remain unable to grant **formal scoped execution authority**.

Version 3.3.0 adds five explicit one-off exploration commands: `read-page`, `download-file`, `extract-pdf`, serial URL-list `collect`, and `list-exploration-tools`. This is additive to 3.2.0 and does not change formal scope execution or its authority. Collection supports serial pacing and jitter, writes an append-only manifest, and exposes failed URLs for explicit retries; PDF extraction is local text extraction without OCR. Exploration HTTP and browser requests connect directly to the target and do not inherit `AccessGateway` robots checks, DNS validation, pinned peers, or request accounting. Browser host and request limits apply to requests Playwright routes observe; a direct HTTP 302 chain exposes only its first hop to that route ledger, so exploration does not provide per-hop transport enforcement. See the [v3.3.0 GitHub Release page](https://github.com/ferryhe/web_listening/releases/tag/v3.3.0) for full limits and installation details.

## Supported interfaces and target-read paths

This inventory describes formal execution paths in version 3.3.0 plus its one-off exploration CLI. All five exploration commands are a separate, explicit one-off evidence mode and are not formal scope execution. Version 3.3.0 preserves the governed scope authority and immutable 3.0 storage semantics while adding one-off exploration capabilities to the 3.2.0 baseline.

| Path | 3.3.0 status | Execution rule |
|---|---|---|
| Canonical `discover` section inventory | Supported planning read through a per-target gateway | Each reviewed catalog target is digest-bound to its own planning `AccessGateway`; robots rejection/error and every gateway or bounded-body failure propagate before inventory directories, YAML, or report creation, and successful planning reads grant no later execution authority. |
| Crawler HTML, XML, feed, and sitemap content | Supported through scoped `web_http` execution | Every URL, including a discovered candidate and every redirect hop, enters `AccessGateway`; redirects are never followed automatically. |
| PDF, attachment, and other document bytes | Supported through scoped `web_http` execution | One bounded gateway read supplies the exact bytes and SHA-256; rejection occurs before temporary files, blob writes, or document rows. |
| Search, fallback, and rescue candidates | Discovery/planning only until re-admitted | Candidate discovery does not grant read authority. A selected URL must re-enter a complete compiled scoped plan and the gateway before content is read. |
| Agentic crawler/search exploration | Additive bounded orchestration core | A strict `agentic-site-rules.v1`, exact Site Skill/execution-plan authority, and versioned adapters create deterministic candidate tasks. Adapters return URLs only; every content read uses the unified gateway, and every successful original uses the immutable artifact store. |
| Tree bootstrap and incremental crawling | Supported only from the governed staged scope flow | The supplied sealed authority, gateway, and accepted exact-URL seed are mandatory. Initial admission occurs before constructing writable `Storage`; the accepted response is consumed once at its unchanged URL, while a seed or later page/file rejection/error rolls back the entire current execution and its deferred API job. Rollback never removes a preexisting artifact directory; exact current-execution directory ownership is journaled separately. Canonical URLs are dedupe keys only. Direct bootstrap without an admitted seed rejects, and the legacy incremental wrapper is disabled in favor of `PreparedScopeExecution`. |
| Browser-rendered article content | Supported only through scoped `browser_rendered` execution | One prepared adapter is sealed to the exact compiled plan step and exact governed gateway. The gateway reads the main document and redirects; Playwright 1.62.0 receives only the final admitted bytes, runs inline JavaScript, and blocks all other requests. BrowserAct, CloakBrowser, direct `BrowserCrawler`, stdio wrapper, one-off probe, and fetch-mode navigation remain disabled. |
| Exploration `read-page` | Explicit one-page evidence read (`--method http` or `--method browser`) | Reads the supplied URL directly; Playwright checks routed document navigations against the starting host plus explicit `--allowed-domain` values. Route-observed request counts and policy checks do not establish per-hop enforcement across direct HTTP 302 chains. Browser subresources load normally and may use other hosts. No `AccessGateway`, robots, DNS pinning, persistent browser state, or `ArtifactStore` is used. |
| Exploration `download-file` | Explicit one-file evidence download | Streams complete response bytes up to 128 MiB by default, hashes the file, and writes a source sidecar. It does not use formal-scope `ArtifactStore` or the old 4 MiB executor limit. |
| Exploration `extract-pdf` | Local PDF text extraction | Uses optional `pypdf==6.21.3`, records page numbers, metadata, empty-page and extraction-error counts, and reports partial extraction honestly. It does not perform OCR. |
| Exploration `collect` | Explicit serial URL-list evidence collection | Reads one URL per nonblank line, continues after per-item failures, saves each result and an append-only JSONL manifest, and writes failed URLs for another explicit method attempt. Browser actions may be applied to each page URL. |
| Exploration `list-exploration-tools` | One-off tool catalog | Lists the versioned exploration evidence commands; it remains separate from the formal acquisition-tool catalog. |
| Legacy `Crawler`/`DocumentProcessor` direct-client construction | Disabled in production | A gateway is required. The `httpx.MockTransport` compatibility seam is offline-test-only and itself wraps `AccessGateway`; it is not a production transport option. |
| `diagnose-site` robots/sitemap reads | Explicitly isolated planning producer | It uses its separate bounded, pinned, robots-first diagnostic transport, never fetches page candidates, mutates no execution scope, and grants no acquisition authority. |

The supported execution interfaces are deliberately aligned:

| Interface | Formal target-read entrypoint | Required authority | Reject/error result |
|---|---|---|---|
| CLI | `bootstrap-scope`, `run-scope` | Explicit scope path and acquisition-profile path; scope bindings resolve the Site Skill and compiled plan | Robots-policy reject/error uses `access-rejection-error.v1` directly or inside a budgeted delivery envelope; later gateway/body failure uses separate stable `governed-read-error.v1`; JSON mode exits nonzero. |
| REST API | `POST /api/v1/monitor-scopes/{scope_id}/bootstrap` and `/run` | Request body supplies `scope_path` and `acquisition_profile_path`; the one sealed authority is admitted before job/Storage mutation and handed unchanged into execution | HTTP 403/502 with the applicable exact robots envelope, or HTTP 502 with the separate governed-read error; neither creates a job row. |
| MCP | `web_listening_bootstrap_scope`, `web_listening_run_scope` | Explicit `scope_path` and required `acquisition_profile_path` | The same exact robots envelope/reason code or separate governed-read error payload as CLI/API. |

The site-level `check`/`download-docs`, one-off acquisition probe/fallback/rescue, legacy tree wrappers, and their REST/MCP compatibility surfaces do not form a second **formal scope execution** authority. They may inspect stored/planning evidence or report that governed authority is required. The exploration commands are intentionally separate: they are an explicit operator/agent choice for one-off evidence and do not create formal runs. Use `list-exploration-tools --json` to choose from the one-off evidence tools; `list-acquisition-tools --json` remains the formal planning/probe picker and is not replaced. CLI remains canonical for `discover -> classify -> select -> plan-scope`; REST does not add planning authority.

## One-off exploration CLI

Use these commands to collect representative data first, then broaden only to the pages or files needed for the task. `list-exploration-tools --json` returns the versioned `exploration-tools.v1` one-off catalog; `list-acquisition-tools --json` remains the separate formal picker. Each read command emits the shared `web-listening-tool-result.v1` envelope with `ok`, `data_status`, `data_quality`, `data`, `artifacts`, `attempts`, `next_action`, and `stop_reason`. A nonzero exit means the command failed. Check `data_quality.passed` (not a `quality.passed` field) alongside `data_status`: a classified 200 challenge page is `blocked` with `data_quality.passed: false`, and a 403 applies to that request without establishing that every URL on the site is inaccessible. Plain page text that only mentions Cloudflare is not itself classified as a challenge. For `extract-pdf`, `data_status: partial` means some PDF pages failed extraction and must not be treated as a complete parse. For `collect`, `partial` means at least one URL was incomplete alongside successful items; all-incomplete batches use `failed_quality_gate`. Use each result's `next_action` for the specific recovery; collection summaries retain per-item error codes and actions.

`read-page` uses HTTP by default. Use `--method browser` for JavaScript-rendered pages, FAQ expansion, scrolling, or AJAX pagination. If an HTTP request fails (including 403), keep that result and explicitly try browser mode only for URLs already within the task's authorized target. A 403 describes that request and is not evidence that the whole site is inaccessible. HTTP mode's `--timeout-seconds` is one overall wall-clock deadline across redirects and body reading, not an idle timeout that restarts when a chunk arrives. Browser actions are a JSON array with only `click`, `scroll`, `wait-selector`, `wait-text`, and bounded `wait` actions. One run accepts at most 20 actions in a 64 KiB JSON array; individual waits are at most 10 seconds. There is no arbitrary JavaScript, login, form submission, CAPTCHA interaction, or session-persistence interface. Browser navigation defaults to `domcontentloaded`; the initial DOM may precede client rendering or challenge scripts. Use an explicit bounded wait/action condition when the evidence needs the completed render, and inspect the returned status, classification, action log, and request ledger before accepting it. Waiting alone does not establish that a challenge passed. The command opens one explicit page and applies allowed-host checks to document navigations intercepted by Playwright, including public iframe navigations observed by the route. It records the requests observed by that route with URL, method, resource type, status, timing, and policy-block reason, along with action parameters/results, final URL, rendered DOM, normalized text, links, and SHA-256. HTTP mode also records the exact `User-Agent` it sent in each request attempt and the result; browser mode keeps the selected browser's normal identity. On the current Playwright build, a direct HTTP 302 chain exposes only its first hop to the route ledger. Therefore `request_count`, the `--max-requests` cap, and route-based allowed-host checks do not guarantee per-hop enforcement across redirects; this exploration mode is not the formal `AccessGateway`. If a required public iframe/navigation is blocked, inspect the request ledger and explicitly allow that public host when appropriate for the task. Browser defaults allow up to 100 route-observed requests; the maximum is 200. If that budget is hit, `next_action` directs the caller to retry one `read-page` with an adjusted `--max-requests` value or reduce page load; no automatic budget increase occurs. The final serialized DOM is capped at 10 MiB; that is not a total browser network-transfer limit and does not cap subresource bytes. Browser `--timeout-seconds` is one wall-clock budget shared across Playwright startup, browser launch, initial navigation, and actions, up to 180 seconds. Launch and navigation receive only the time remaining; if a requested wait cannot fit in that budget, the action is recorded as timed out rather than completed. Normal public scripts, stylesheets, images, and fetch/XHR resources load without a per-CDN allowlist. These browser requests are direct network traffic and do not inherit the formal reader's DNS/peer pinning or robots behavior.

HTTPX exploration requests use the application identity `web-listening/<installed package version>` by default, not HTTPX's library label. `--user-agent` overrides that value for HTTP reads, file downloads, and HTTP collection. Supply a nonempty, printable one-line ASCII value; invalid values fail before target requests with `next_action: correct_user_agent`. Browser mode uses its selected browser's normal identity and rejects this override instead of sending a custom HTTPX header. The actual HTTP identity appears in request attempts and results; download source sidecars and collect item/manifest records also retain it. This option describes the client request and does not alter the formal `AccessGateway` identity or catalog.

```powershell
$actions = '[{"type":"click","selector":"button.faq"},{"type":"wait-selector","selector":".faq-answer"},{"type":"click","selector":"button.next"},{"type":"wait-text","text":"Page 2"}]'
web-listening read-page --url https://example.gov/reports --method browser --actions-json $actions --allowed-domain example.gov --output-dir evidence --timeout-seconds 60 --max-requests 100 --json
```

The result's `artifacts.page_html` points to the saved final DOM and `artifacts.page_result` to JSON containing text, links, DOM-derived interaction candidates, action steps, and per-request observations. Candidates prioritize buttons, inputs, expanders, and link controls, and include a CSS selector and name. They are derived from DOM attributes/text: computed visibility, viewport location, and actual interactability are not verified. Use `--actions-file path.json` when the action list is easier to maintain as a file; it accepts UTF-8 JSON with an optional UTF-8 BOM, while undecodable bytes fail as `actions.invalid` before target requests. A page read must receive a complete HTML/XHTML response: explicit non-HTML MIME types, PDF signatures, HTTP 206, and responses with `Content-Range` fail with no HTML artifact. HTTP mode does not execute JavaScript; its candidates come from static HTML and it still records the final URL, text, links, status, and redirect attempts.

Browser mode uses the bundled Playwright browser by default. `--browser-channel chromium` selects Playwright's installed full Chromium build; `--browser-channel chrome` or `msedge` selects an installed branded browser. `--headed` shows the browser window; otherwise the selected channel runs headless. Browser-mode results, including import, input, navigation, action, and output errors, retain the requested channel and headless state. They include the actual browser version when available and `null` if no browser was created. These are ordinary Playwright launch options only: they do not use a saved profile, copied cookies, stealth patches, or challenge solving. Keep `--browser-channel bundled` (the default) to use Playwright's bundled headless shell.

`collect` applies the same read/download/PDF functions serially to a UTF-8 URL list, one URL per nonblank line. It validates all URLs and browser actions before the first target request, preserves list order and duplicates, continues after item failures, and appends rows to `manifest.jsonl` by default. Each invocation gets its own result files and invocation ID; reruns append history instead of replacing prior rows. A failed run exposes `artifacts.failed_urls` and a plaintext `failed_urls.txt` for the next explicit attempt. Each item retains its stages, error, `next_action`, and HTTP `User-Agent` when used; mixed results return nonzero with `data_status: partial`. For browser page collection, `--max-requests` sets the Playwright-route-observed request budget per page (default 100, maximum 200); it is not a per-hop redirect enforcement limit. When the budget is hit, retry the returned failed URL list with a chosen higher value or reduce page load. HTTPX collection uses `--user-agent` or the default application identity in the result, stages, and manifest. Browser collection retains the normal browser identity and rejects a custom `--user-agent`. File and HTTP page collection keep the default request-budget value and do not use this browser budget. For page collection, an optional actions file or JSON array is applied to every listed page. For file collection, `--parse-pdf` parses each successfully downloaded PDF and carries its source URL from the download sidecar.

```powershell
web-listening list-exploration-tools --json
$first = web-listening collect --urls-file urls.txt --kind page --method browser --actions-file actions.json --browser-channel msedge --headed --allowed-domain example.gov --output-dir evidence --manifest evidence\manifest.jsonl --pacing-seconds 0.5 --jitter-seconds 0.5 --timeout-seconds 60 --json | ConvertFrom-Json
if ($first.artifacts.failed_urls) { $retry = web-listening collect --urls-file $first.artifacts.failed_urls --kind page --method browser --actions-file actions.json --max-requests 200 --output-dir evidence --manifest evidence\manifest.jsonl --timeout-seconds 60 --json | ConvertFrom-Json }
```

`download-file` uses HTTPX streaming, a 128 MiB default limit, and an overall wall-clock timeout of at most 180 seconds that includes pacing, redirects, and response body reads. It is a single deadline, not a per-chunk idle timeout. It waits a short serial delay plus jitter before each request (including redirects). The `request_started_at` timestamp is recorded after the delay. Successful files are content-addressed by SHA-256 under `downloads/`, with a source sidecar containing requested/final URL, MIME type, size, hash, response metadata, request time, and the exact HTTP `User-Agent`. The default identity is `web-listening/<installed package version>`; `--user-agent` selects another printable one-line ASCII value and the same identity is used on each redirect. Repeating the same URL and bytes reuses the same content file. A valid `%PDF-` signature takes precedence over a misleading HTML MIME label, but the downloaded PDF must still contain its end marker. An HTML response without a PDF signature, a PDF without its signature, or a truncated PDF fails with a stable error and leaves no `.part` file. This output is not a formal run artifact.

```powershell
web-listening download-file --url https://example.gov/report.pdf --allowed-domain example.gov --output-dir evidence --timeout-seconds 180 --max-bytes 134217728 --pacing-seconds 0.5 --jitter-seconds 0.5 --json
```

`extract-pdf` reads a local PDF up to 128 MiB by default, extracts text page by page, records PDF metadata, counts empty pages and page errors, and writes deterministic JSON keyed by source-byte SHA-256, parser version, and source URL binding. It inherits `source_url` from the download sidecar when available; use `--source-url` to select or override provenance, which writes a separate parsed-result record while reusing the same original PDF bytes. It performs no OCR, so scanned pages may have empty text even when extraction succeeded.

```powershell
web-listening extract-pdf --input evidence\downloads\ACTUAL-SHA256.pdf --output-dir evidence --json
```

To pass the downloaded file directly from the JSON result to the parser without a Python wrapper:

```powershell
$download = web-listening download-file --url https://example.gov/report.pdf --allowed-domain example.gov --output-dir evidence --json | ConvertFrom-Json
if (-not $download.ok) { throw "download-file failed: $($download.stop_reason)" }
web-listening extract-pdf --input $download.artifacts.file --output-dir evidence --json
```

### Exploration dependencies and browser cache

Add the browser and PDF extras to the existing environment. `--inexact` keeps other installed tools such as MCP and pytest:

```powershell
uv sync --locked --inexact --extra browser --extra pdf
$env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $env:LOCALAPPDATA 'web-listening\exploration-playwright'
uv run --no-sync playwright install chromium
```

`browser` pins `playwright==1.62.0`; `pdf` pins `pypdf==6.21.3`. Playwright's Python package and bundled Chromium binary are separate installs. Set `PLAYWRIGHT_BROWSERS_PATH` before installing Chromium and in the same shell before using default browser mode, so exploration uses this explicit cache rather than the default shared Playwright cache. `--browser-channel chromium` asks Playwright for its full Chromium channel rather than the bundled headless shell; `chrome` and `msedge` use installed branded channels. Install those browser applications separately if absent. `--headed` shows the browser window. On Linux, install any system libraries required by the selected browser using the platform's normal package manager; the Python extra does not install OS libraries. HTTP mode and file download do not require Playwright or a browser; PDF extraction requires the `pdf` extra.

## Robots and sitemap diagnosis

Before a new Agentic planning path proposes discovery or acquisition, run a bounded diagnosis with exact operator-supplied network boundaries:

```bash
web-listening diagnose-site \
  --url https://example.com/news \
  --site-key example \
  --allowed-domain example.com \
  --allowed-document-origin https://example.com \
  --output data/plans/site_diagnostic_example_2026-08-08.json \
  --json
```

`diagnose-site` always normalizes the requested origin and makes its first HTTP request to that canonical origin's `/robots.txt`. It then evaluates declared sitemap locations, or the single same-origin `/sitemap.xml` fallback when robots is absent or declares none. Sitemap indexes are processed FIFO. A cross-origin sitemap document is fetched only when its exact scheme/host/effective port was supplied in `--allowed-document-origin` and that exact origin has first passed its own robots preflight with the same identity. Page `<loc>` values are planning seeds only: the command never fetches them, accepts only canonical-origin page seeds, and records cross-origin pages as requiring a separate diagnosis.

The production transport is browser-free, proxy-free, credential-free, and fail-closed. Every robots, retry, redirect, and sitemap request repeats exact-origin gating and all-address public DNS validation, connects only to the validated address set, preserves the normalized `Host` and HTTPS SNI/certificate hostname, and verifies the actual public peer before sending HTTP request bytes. Canonical public IPv4/IPv6 literals are supported as allowed hosts (IPv6 URL and `Host` authorities remain bracketed); private, loopback, link-local, reserved, multicast, and unspecified literals are rejected before the first HTTP byte. Redirects cannot expand authority or downgrade HTTPS. Governed non-2xx status outcomes—including authority, empty, redirect, retryable, and terminal classes—are decided before body reads. Only 2xx response bodies are streamed under wire and decoded limits with bounded single-member gzip handling; unsafe XML constructs and non-sitemap roots are rejected.

The resulting `site-diagnostic.v1` is planning evidence, not permission, operator review, or an execution profile. Each origin policy includes the selected ordered `Allow`/`Disallow` rules, source line numbers, robots digest, and identity digest; `policy_id` and `policy_sha256` are recomputed from that visible evidence so consumers can verify and replay the exact matching policy. Accepted page seeds carry their source sitemap queue ordinal, parent document digest, and source entry ordinal. Rejected scheduled sitemap documents likewise retain a normalized URL or raw rejected value, reason, queue ordinal, parent digest, and source entry ordinal; rejected scheduling consumes a bounded request slot without opening the network. Request-slot ordinals and non-secret counted-occurrence lineage let readers recompute the HTTP request, sitemap-document, and URL occurrence usage rather than trusting aggregate counters. Each accepted redirect attempt records its canonical, approved `redirect_target_url`; the next attempt and any redirect-policy rejection are bound to that exact target rather than merely its origin. The contract validates FIFO sitemap evidence, robots-to-root and index-to-child digest lineage, and requires a sitemap-seeded recommendation to contain matching accepted evidence. The artifact's canonical SHA-256 excludes only `artifact_sha256`; readers must verify that digest and freshness. Writes are atomic and idempotent, and refuse to replace a different existing artifact. A malformed sitemap location can block formal discovery planning from that sitemap evidence, but it does not by itself establish that every explicit public URL is inaccessible; for a user-authorized one-off request, preserve the diagnostic outcome and use the separate exploration route for the supplied URL. Diagnosis remains separate from `discover`, REST, MCP, and scope/profile/Site Skill execution authority.

When `--output` is omitted, the CLI derives a safe filename component from `site_key` and includes the generated `diagnostic_id`, so separate same-day diagnoses do not collide. An explicit `--output` remains no-overwrite and may be repeated only for the byte-identical artifact.

## Access policy and decision contracts

`access-policy.v1` freezes one canonical-origin robots observation for one transparent identity. The identity contains `identity_id`, the actual `user_agent`, the RFC 9309 `product_token`, and a recomputable SHA-256 over exactly those three visible fields. The policy embeds and revalidates the existing strict `site-diagnostic.v1` `OriginPolicyEvidence` model for valid 200 and 404 observations; it does not copy or reinterpret the diagnostic rule model. The embedded evidence must match origin, identity, robots digest, observation time, expiry, policy ID, and policy digest. Other observations require that field to be JSON `null`. Before an access artifact can be serialized, every access URL—including declared sitemap URLs inside the embedded evidence—is checked for NFKC-normalized delimiter, compact, and camel-case secret-key forms. Every frozen compact exact credential name also remains secret-like when appended to a namespace, including `privatekey`, `proxyauth`, `proxyuser`, and `proxyusername`. Query inspection covers raw plus two percent-decoding passes; each inspection copy is NFKC-normalized before treating `?`, `&`, `;`, and `=` as key boundaries, so encoded or raw fullwidth delimiters and nested decoded URL queries cannot hide credential keys. Identity/evidence free-text inspection likewise covers the raw, once-percent-decoded, and twice-percent-decoded NFKC copies. It rejects header assignments and credential-key/value pairs separated by `:`, `=`, whitespace, or true punctuation boundaries, including a credential token nested after an earlier non-secret assignment; token inspection has no arbitrary key-length cutoff and scans each complete token in a fixed linear pass. URI-userinfo inspection checks the same three NFKC copies for every HTTP(S), SOCKS/SOCKS4/SOCKS4a/SOCKS5/SOCKS5h, and boundary-qualified `//` network-path authority. Network paths may begin after governed assignment/separator/text punctuation or RFC-invalid text punctuation such as `|`, `^`, and backtick, but not in the middle of a path or scheme token. Those RFC-invalid characters are paired as both candidate-start boundaries and authority terminators, so an invalid separator inside the candidate cannot expose a later `@`. RFC-valid userinfo characters such as `(`, `)`, and `'` do not prematurely end an authority inspection; only genuine authority terminators, whitespace/control, or invalid text URI boundaries do. The work is fixed bounded linear scanning, with backslash and special-scheme normalization, rather than recursive decoding. This access-layer validation does not change the diagnostic producer contract.

Access query canonicalization preserves parameter order and reserved percent-encoding semantics. A canonical query contains only visible ASCII RFC 3986 query characters or well-formed percent triplets; percent hex digits are uppercase, percent-encoded unreserved bytes are written literally, and percent-encoded reserved/non-unreserved bytes remain encoded. Raw whitespace, controls, non-ASCII, malformed escapes, and other non-query ASCII characters fail closed. The submitted URL must already equal this complete canonical representation; validation never silently rewrites a signed artifact.

The access-policy cache-key digest is SHA-256 over canonical JSON containing exactly `canonical_origin` as its canonical origin URL string, `identity_sha256`, and fixed `policy_version: access-policy.v1`. The policy SHA-256 covers every policy field except `policy_id` and `policy_sha256`; `policy_id` is `access-policy-` plus the first 16 digest characters. Diagnostic artifact digest and origin-policy references are evidence bindings only: `site-diagnostic.v1` remains planning evidence and never becomes execution authority by itself.

`access-decision.v1` evaluates one canonical URL under an embedded, fully revalidated `access-policy.v1`. Its decision SHA-256 covers every decision field except `decision_id` and `decision_sha256`; `decision_id` is `access-decision-` plus the first 16 digest characters. A decision is fresh only from the policy observation time through its expiry. It records the decision time, exact rule source, longest matching source-line numbers, and non-sensitive digest/origin/freshness/robots-observation evidence. Each consumed redirect request contains a finite, digest-bound `access-decision-proof.v1` allow proof with its exact canonical source URL/origin, complete revalidated policy and evidence, decision time, disposition, request-slot reservation, and per-origin pacing/budget reservation. The hop separately binds request start, response observation, redirect status, and canonical target URL/origin. Every allow reservation's earliest execution time (`not_before`) must remain within its bound policy authority through `expires_at`. Every consumed redirect request must start at or after `not_before`, inside that reservation's half-open budget window, and no later than the bound policy expiry. Proof decision/reservation, request, response, the next proof decision, and the final decision must form a strictly causal sequence; source/target continuity and contiguous request-slot ordinals are mandatory, and HTTPS downgrade redirects fail validation. Proofs do not embed prior redirect history, so the artifact remains finite and deterministic.

The robots matrix is fixed as follows. Every reject or error fails closed; retryability is part of the contract rather than caller policy.

| Observation | Required policy evidence | Outcome | Reason code | Retryable | Rule source |
|---|---|---|---|---|---|
| Valid 200, selected rules allow | available `OriginPolicyEvidence` | `allow` | `robots.allowed` | no | `origin_policy_evidence` |
| Valid 200, selected rules disallow | available `OriginPolicyEvidence` | `reject` | `robots.disallowed` | no | `origin_policy_evidence` |
| 404 | `OriginPolicyEvidence` with `robots_status: absent` | `allow` | `robots.absent` | no | `robots_absent` |
| 401 | JSON `null` | `reject` | `robots.auth_required` | no | `http_status` |
| 403 | JSON `null` | `reject` | `robots.forbidden` | no | `http_status` |
| Timeout | JSON `null` | `error` | `robots.timeout` | yes | `transport` |
| DNS failure | JSON `null` | `error` | `robots.dns_error` | yes | `transport` |
| Network failure | JSON `null` | `error` | `robots.network_error` | yes | `transport` |
| Parse failure | JSON `null` | `error` | `robots.parse_error` | no | `parser` |

Only `allow` decisions may reserve the target request. They require both a final `request_slot_reservation` and a matching `origin_reservation`; reject and error decisions require both fields to be JSON `null`. The origin reservation freezes reservation/pacing times, pacing interval, budget window, limit, prior usage, one reserved unit, and its per-origin budget ordinal. Its active budget window is half-open: `budget_window_started_at <= reserved_at < window_end`, and `not_before` must also remain inside that window. Pacing lineage is tracked by canonical origin independently of budget-window identity: every later same-origin reservation preserves the pacing interval and schedules `not_before` no earlier than the prior same-origin request start plus that interval. Exact budget windows preserve their limit and monotonically advance prior usage. Same-origin windows with different shapes must not overlap; only a genuinely later non-overlapping window may begin an independently proven budget lineage. Different origins still require independent complete proofs.

Reservation arithmetic has fixed portable maxima: timestamps are no later than `9998-12-31T23:59:59.999999Z`, request/hop/budget ordinals are at most `1,000,000`, pacing is at most `86,400,000` milliseconds, a budget window is at most `86,400` seconds, and the budget limit and prior usage are each at most `1,000,000`. Arithmetic outside those bounds is a governed validation error and the offline CLI emits the shared canonical error envelope. Version 1.2 froze these fields, version 1.4 added the shared gateway core, and version 2.0 applies them to supported target reads without changing their semantics. Reject and error decisions carry the same strict `access-rejection-error.v1` envelope consumed by CLI/API/MCP, and that envelope is also a standalone loadable access contract. Its evidence independently requires typed non-sensitive IDs derived from their policy digests, a cache key recomputed from canonical origin + identity digest + fixed policy version, zero-to-24-hour ordered freshness, an all-null or all-present origin-policy ID/digest/robots-digest trio, and the exact reason/outcome/retryability/robots-observation/evidence-nullability matrix. `contract.invalid` alone requires null evidence.

### Shared governed access gateway core

`web_listening.blocks.access_gateway.AccessGateway` is the runtime core for every supported 2.0 target-content read. Its configuration binds one transparent identity, a non-empty set of exact allowed origins, the compiled-authority digest, policy TTL, redirect-hop cap, pacing interval, and hard budget window/limit. The default transport is the existing browser-free, proxy-free `SafePinnedTransport`; clients cannot auto-follow redirects. Every content request—including each consumed redirect source—therefore performs fresh all-address public DNS validation, connects only to the pinned set, preserves HTTPS SNI and the normalized `Host`, and verifies the actual public peer before HTTP bytes.

Robots policies are cached under exactly the frozen SHA-256 of canonical origin + transparent identity digest + `access-policy.v1`. Cache entries obey their contract expiry, support exact-origin or complete explicit invalidation, and use per-key concurrent single-flight; an invalidation racing an in-flight fetch prevents the stale result from repopulating the cache. Valid 200, 404, 401, 403, timeout, DNS/network, and parse outcomes are built only through the frozen access-policy and access-decision constructors. Redirect targets repeat canonical URL, exact-origin, HTTPS downgrade, cached robots-policy, reservation, and pinned-transport checks before their request; the explicit hop cap counts consumed redirect responses exactly. The gateway carries the canonical final-hop URL into the bounded body consumer, so suffix-based compression checks apply to the admitted final response rather than the original pre-redirect URL.

An allow atomically reserves one irreversible budget unit and its per-origin pacing slot before opening the target content request. Same-origin request starts are serialized through the reservation/start boundary, while different origins use independent locks and budgets. Once reserved, a unit remains consumed after cancellation, timeout, transport failure, redirect rejection, or consumer error so retries cannot amplify the hard budget; every path still releases the origin lock and closes any returned response. The core itself creates no files or temporary artifacts and invokes the caller's response consumer only after an allow decision. Robots reject/error decisions return strict `access-decision.v1` with no target request. Origin, SSRF/peer, downgrade, redirect-cap, and hard-budget failures remain typed fail-closed gateway errors because version 1.2 defines no valid decision reason code for them; the gateway does not misuse `contract.invalid` or invent parallel semantics.

Validate or inspect either committed or producer-generated contract without network access:

```bash
web-listening validate-access-contract --path docs/testing/fixtures/access-decision-v1.sample.json --json
```

With `--json`, contract validation failures and command-parser/path failures (including a missing, nonexistent, directory, or unreadable `--path`) emit exactly one compact canonical `access-rejection-error.v1` envelope with `contract.invalid`; human mode retains the usual Typer diagnostics.

Parsing is strict and fail-closed: unknown fields, duplicate JSON keys, excessive JSON nesting, wrong required/null fields or enums, non-canonical URLs/origins/queries, stale evidence, raw/encoded/nested/fullwidth-delimiter secret-key URLs, namespaced NFKC/compact/camel secret-key forms, raw/once/twice-percent-encoded header or credential-key free text (including long HTTP tokens), nested delimiter- or whitespace-shaped secret-bearing evidence/identity text, raw/percent/double-percent HTTP/SOCKS/network-path userinfo (including pipe/text-punctuation-delimited network paths), sensitive or matrix-conflicting standalone envelope evidence, missing or tampered per-hop proofs, out-of-authority or out-of-window request timing, overlapping/redefined budget windows, broken origin pacing or reservation lineage, extreme numeric/time arithmetic, and identity/cache/policy/decision digest tampering are rejected. Repeated validation is idempotent and does not mutate the input. Model pre-parsing and the offline loader convert parser recursion into governed validation errors; JSON CLI mode still emits exactly one canonical `contract.invalid` envelope.

## Acquisition manifest contract bundle

The producer authority for the future cross-repository handoff is the exact three-file bundle under `contracts/acquisition-manifest.v1/`: `schema.json`, `fixture.json`, and `producer-confirmation.json`. The schema identifies `acquisition-manifest.v1`, uses JSON Schema draft 2020-12, closes every normative object shape, and uses `source_run_id` consistently. The confirmation binds the exact repository, Issues #46 and #48, producer-confirmed scope, and SHA-256 digests of the committed UTF-8 LF schema and fixture bytes.

The contract separates blob identity from observation identity. `retrieval.sha256` identifies content bytes and may therefore be shared by different URLs. A stable `artifact_id` is `artifact-` plus the first 24 hexadecimal characters of SHA-256 over canonical JSON containing exactly `manifest_version`, `source_run_id`, `normalized_source_identity`, and the nullable retrieval `sha256`. Consequently, a later body at the same normalized source and identical bytes at different normalized sources remain distinct observations. Stable artifact IDs bind parent, source, discovered-from, and derived lineage. Portable content locations use `artifact:sha256:<digest>` URIs rather than machine paths.

Each observation records requested, source, and final URLs; the complete ordered redirect chain; a stable `access_decision_id` reference to the 1.2 access contract; acquisition adapter/version; discovery and lineage; retrieval time, HTTP status, MIME type, size, SHA-256, wire/content encoding, and portable artifact URI. Run and artifact status enums independently support `completed`, `partial`, `rejected`, and `failed`. The producer-confirmed fixture covers HTML, PDF, derived Markdown, parent/child lineage, allowed and rejected redirects, same-URL new content, different-URL identical bytes, shared blob URIs, and idempotent no-mutation replay. It contains no production data or credential material.

Validate the canonical bundle or an exact vendored copy without network or runtime activity:

```bash
web-listening validate-acquisition-contract \
  --bundle-path contracts/acquisition-manifest.v1 \
  --json
```

The command emits canonical `acquisition-contract-validation.v1` JSON. Missing, unreadable, corrupt, non-LF, digest-mismatched, identity-mismatched, unknown-file, unknown-shape, sample-only, old-version, sensitive, broken-lineage, and invalid-replay bundles fail closed with stable reason codes. Validation verifies the schema meta-contract, fixture, producer identity, exact byte hashes, artifact identities, redirect continuity, lineage, portable blob URIs, coverage assertions, and repeatability without modifying any bundle byte. The existing `web-listening-manifest.v1` is a separate compatibility export and cannot substitute for this contract.

## Product model and authority

The system separates three kinds of input:

- **Monitoring intent and scope**: section inventories, classifications, reviewed selections, monitor tasks, and compiled monitor scopes define what to observe.
- **Acquisition authority**: an `acquisition-profile.v1` defines quality gates, allowed domains, adapter availability, and safety approvals.
- **Site-specific authority**: a versioned `site-skill.v1` package defines governed domains, recipes, executor bindings, scripts, capabilities, and verification rules.

Formal `bootstrap-scope` and `run-scope` execution requires an acquisition profile and the complete six-field Site Skill binding in `monitor_scope.yaml`:

1. `acquisition_profile_id`
2. `site_skill_version`
3. `site_skill_package_sha256`
4. `site_skill_recipe_id`
5. `site_skill_script_sha256`
6. `executor_version`

The package resolves and validates the exact Site Skill, applies requested runtime limits without allowing them to enlarge the reviewed scope, compiles one non-empty `acquisition-execution-plan.v1`, verifies executor capability and runtime policy, and constructs the gateway **before opening writable Storage or mutating state**. Gateway-backed `web_http` and `browser_rendered` steps supply their sealed `stdout_bytes` and `timeout_seconds`: the shared transport uses ceilings large enough for the largest declared timeout and response body, while every executor read reapplies its own exact timeout and byte limit. A per-read timeout may narrow but cannot enlarge the shared transport ceiling. Missing or invalid limits fail closed before a target consumer or write. That same sealed preparation owns the compiled plan, gateway, exact target, and admitted seed from initial admission through execution; scope/profile files are not reloaded and authority is not recompiled after bookkeeping begins. CLI bootstrap/run prepare once and use `artifacts.plan` after execution rather than performing a preliminary scope load. The compiled plan—not picker metadata, a probe result, `fetch_mode`, or `fetch_config_json`—is formal executor authority. Partial governed bindings fail closed. Legacy fetch fields retain compatibility and lineage meaning only.

Incremental runs may read scope identity metadata before compilation. A read-only SQLite probe checks for an archive receipt in an existing tracking database. A full read-only scope lookup runs when an archive receipt exists or when an API request supplies the scope ID for an unbound plan. These checks do not create a database, migrate its schema, record a run or job, or contact the target. In an ordinary run without either condition, compiler and runtime checks still precede construction of `Storage`.

Packaged Site Skills are discovered and validated statically: registry inspection does not import scripts, execute code, access the network, or resolve DNS. Package versions and SHA-256 digests make the selected authority reproducible.

### Agentic exploration rules and task state

`load_agentic_site_rules` accepts only strict, duplicate-key-free UTF-8 YAML with `schema_version: agentic-site-rules.v1`. Its semantic SHA-256 binds the rule ID/version, site key, exact seed URLs and origins, URL/path allow globs, required/optional query declarations, all six hard budgets, and the MIME allowlist. URLs use the same canonical credential-free validation as the access contracts. The committed sample is [agentic-site-rules-v1.sample.yaml](docs/testing/fixtures/agentic-site-rules-v1.sample.yaml).

`prepare_agentic_authority` recompiles the complete canonical acquisition plan from the trusted scope, profile, resolved `SiteSkill`, and executor-registry capability, verifies every provenance algorithm, fingerprint, step, recipe, entrypoint, script, limit, capability, and top-to-first-step binding, and admits only an exact `web_http`/`http_get` execution before sealing it to one concrete `AccessGateway` and `ArtifactStore`. Browser-rendered, cloaking, browser-action, and shaped executor plans cannot enter Agentic storage or I/O. Production preparation accepts only the exact `SafePinnedTransport` type and seals its identity, timeout/chunk configuration, gateway callables, class request behavior, and address resolver; its timeout must equal the compiled step timeout and its positive chunk size is capped by both the body ceiling and the implementation safety ceiling. Instance-shadowed or changed class methods fail before I/O. The offline seam separately seals the exact mock wrapper, client, `httpx.MockTransport`, handler identity/call behavior, and every inner gateway. Its legacy direct-use mode retains the historical synthetic `/robots.txt` 404 without invoking the target-only handler; Agentic preparation performs a one-way switch to handler-driven robots and seals that exact mode before any read. The seal also retains the exact semantic monitor scope (seed, homepage, origins, page/file prefixes, and budgets) and immutable-store Storage identity, resolved root, encoding, MIME policy, and store/read call paths; each run and read revalidates them before I/O or a write. `AgenticOrchestrator` accepts only that non-replaceable prepared capability; caller-supplied identities, forged plan dataclasses, subclasses, post-prepare swaps, and reader/store-shaped substitutes fail closed. Rules, seeds, allow patterns, candidates, and final URLs may only narrow the compiled scope predicate, resolved skill origins, plan budgets, gateway ceiling, and immutable store MIME policy. Immediately before every target send, including a same-origin redirect, the current URL must still satisfy both the site rules and the compiled page-or-file scope; the final governed URL is then classified from its admitted MIME type and checked against the corresponding page or file prefix. Successful pages and files use separate durable counters and their respective plan/rule ceilings. The crawler adapter is a pure post-read candidate extractor. A search adapter must carry explicit authorization plus a stable identity/SemVer and may return only typed candidate URLs and discovery provenance. Adapter invocation and bounded candidate materialization are the only ordinary-`Exception` boundary: call- or iteration-time adapter faults become stable search/crawler results, while `BaseException` and repository scheduling failures still propagate. The orchestrator snapshots each adapter object, identity/version, authorization, and exact bound callable before invocation and revalidates it after call and lazy materialization, before persistence or scheduling. Candidate type validation and sorting remain bounded; malformed or identity-drifting crawler output becomes a stable partial warning without gaining read authority. Candidates outside the exact origin/glob/depth boundary are rejected before a target request. The scheduler is deterministic and currently executes one child at a time. A persisted monotonic lease epoch fences every run mutation and atomic compare-and-reserve counter, hard-bounding concurrency, decoded response bytes, successful originals, retries, and depth; an expired owner cannot send, write, or clear its successor's lease. The run request budget is consumed atomically immediately before every target-content transport send, including redirect hops and retry attempts; robots-policy fetches are gateway authority work and are explicitly excluded from this run-level target counter. A caller-specific per-read limit narrows, but never enlarges, the sealed gateway body ceiling.

The versioned durable `agentic_runs`, `agentic_tasks`, and `agentic_observations` ledger is currently `agentic-ledger.v2`. A read-only version/shape preflight runs before any schema, index, or trigger statement and verifies every current column's order, name, type, null/default/primary-key flags plus the exact table, index, uniqueness, and trigger object kinds: only an object-free bootstrap, exact v2, or structurally valid v1 may enter one atomic schema transaction. Unknown/future markers, malformed or renamed metadata, alien layouts, and missing required legacy columns fail with zero schema mutation. The migration then backfills genuine terminal v1 rows from immutable artifact evidence and validates every parent, task, replay, contiguous attempt, terminal result, and artifact reference before changing the marker or replacing guards; running v1 runs are explicitly rejected as non-migratable. The ledger uses stable digest-derived parent, child, and observation IDs and performs the same strict identity/reference validation on load. Observations may be inserted only while both their run and task are running. Terminal finalization and replay revalidate coherent exactly-derived outcomes, the exact final completed observation, matching task artifact/access evidence, and an existing immutable artifact with the same run, requested identity, final URL, adapter, and access decision. Every read observation binds its run, parent task, child task, discovery kind/source/parent artifact, adapter, requested/current/final URL, response status when present, a closed canonical redirect chain, stable access-decision ID when the gateway produced one, result reason, and immutable artifact ID when successful. Before an access decision exists, only a finite set of initial global-budget, pre-reservation policy/budget, or robots safety/transport failures may carry a null decision; unknown transport kinds collapse to the single safe `gateway.transport.unclassified_transport` reason, while known retryable connect/disconnect failures retain bounded attempt accounting. Decisionless failures retain the exact current/final endpoint and accepted-hop proof IDs and release any active read reservation. Body, response-metadata, redirect, and post-reservation policy failures likewise retain their original governed decision, endpoint, response status when present, and redirect context. Governed reads preserve truthful wire/decoded byte and content-encoding evidence plus a bounded safe `Content-Disposition` filename; artifact, usage, observation, and terminal task state commit together or roll back together. Required and optional children are atomically created and sealed before execution. A parent cannot become `completed` until every required child is terminal and successful; optional failure yields `partial` with `optional_child_failed`. Terminal run/task outcomes are `completed`, `partial`, `rejected`, `failed`, and `cancelled`, and a terminal row cannot be mutated. Post-artifact cancellation or another `BaseException` records a deterministic global parent outcome even when all children are already terminal; lease recovery atomically clears stale active-read reservations, and a secondary SQLite bookkeeping error never masks the original interruption. Budget exhaustion, cancellation, retry attempts, crawler/search/store failure, and cross-run replay retain bounded stable evidence without exception messages, credentials, host paths, or response bodies in the task ledger. Repeating an already-terminal run with the same exact authority is read-free and observation-idempotent; a new run may name a terminal, rules/Site-Skill/plan/authority-compatible `replay_of_run_id`, and each replay link must bind the same task kind/key inside that exact source run.

`acquisition-batch-result.v1` emits exactly one terminal disposition with a stable non-empty reason per externally requested site/seed. Agentic link/search discoveries and retries remain snapshot/failure evidence rather than becoming extra requested-site dispositions. Its requested/succeeded/failed/unresolved counts are therefore independent from valid-snapshot and failed-evidence counts, and `authoritative_status` prevents a partial/cancelled/failed parent run from being projected as full success. Successful dispositions may carry immutable artifact IDs; failed or unresolved dispositions never do. HTTP failures, high-confidence block/CAPTCHA phrases, explicit same-origin block endpoints, empty extracted pages, and acquisition exceptions remain failed evidence without successful content. Generic brand/UI text and ordinary topic paths such as `/research/challenge/...` do not by themselves turn substantive content into failed evidence.

`AgenticRunResult.to_acquisition_batch_result()` is the read-only projection of the Agentic ledger. The supported governed `run-scope --json` path also includes the same strict result in its existing persisted `job_delivery.v1` record. A rejected initial governed seed or a later page/file acquisition failure persists the job as failed, emits the canonical counts and disposition, and exits nonzero; only a fully successful requested site keeps the completed job and zero exit. Arbitrary runtime and rollback-required authority failures remain their existing generic or governed command errors rather than being mislabeled as site acquisition results. This result is directly consumable by a later manifest producer but is not itself the Issue #54 exporter, a second source of truth, a new batch command, or new network authority. Legacy `check` stays disabled for direct reads; direct browser target reads remain disabled in formal scope execution, with the separate one-off exploration command documented below.

`run-scope --json` also delivers `acquisition_result_v2` from the saved run's page and file observations and change counters. The same result is available at `GET /api/v1/jobs/{job_id}/payload`. Use `job.finished_at` in your reporting time zone for the day or week, `dispositions[].site_key` for the site, and the numeric `job.run_id` with `export-manifest --run-id` for that run's links. `summary.checked` includes terminal failures and `summary.succeeded` counts `updated` plus `unchanged`. A run with zero usable snapshots or an acquisition quality failure has zero successes. Incomplete runs and unconfirmed pagination coverage can have snapshots and still be `unresolved`. A robots rejection uses the governed access error envelope. The v1 result and command exit behavior remain compatible. Aggregating v1 alone still leaves a legacy success `unresolved` because it supplies no change evidence. For archive-backed comparisons, older runs without persisted v2 completion and coverage evidence are not treated as complete baselines.

This excerpt is from a local CLI replay of the SOA historical fixtures using separate CLI processes and an offline fixture gateway. Run 3 also returned `unchanged`. Run 4 returned `updated`, and its exported manifest listed the life underwriting report link as `new`.

```json
{
  "job": {"run_id": 2, "finished_at": "2026-12-03T14:01:10.505151+00:00"},
  "acquisition_result_v2": {
    "schema_version": "acquisition-batch-result.v2",
    "run_id": "scope-run-2",
    "authoritative_status": "completed",
    "status": "succeeded",
    "full_success": true,
    "counts": {
      "requested": 1, "updated": 0, "unchanged": 1, "blocked": 0,
      "failed": 0, "unresolved": 0, "valid_snapshots": 1,
      "failed_evidence": 0, "succeeded": 1
    },
    "dispositions": [
      {
        "task_id": "soa",
        "site_key": "soa",
        "requested_url": "https://www.soa.org/research/topics/artificial-intelligence-res-report-list/",
        "disposition": "unchanged",
        "reason": "scope.unchanged",
        "artifact_id": "scope-run-2:report"
      }
    ],
    "summary": {"checked": 1, "succeeded": 1, "failed": 0}
  }
}
```

## Install

The minimum supported Python is **3.13**. Use **3.14** for daily development. The checkout pins 3.14 in `.python-version` and CI builds and tests both versions. Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and run these commands from the repository root on Linux, macOS or Windows.

```bash
uv sync --locked --extra dev
uv run --no-sync python --version
uv run --no-sync web-listening --help
uv run --no-sync python -m pytest -q
```

To test the minimum version, use `uv sync --locked --python 3.13 --extra dev` in a separate checkout. Activate the synced environment with `source .venv/bin/activate` on POSIX or `.venv\Scripts\Activate.ps1` in PowerShell for the bare commands below. Commit `uv.lock` alongside dependency changes. The dev group installs Ruff and packaging tools. The existing `dev` extra supplies the test dependencies, MCP and PDF support.

Use `uv run --no-sync ruff check <files>` and `uv run --no-sync ruff format <files>` on edited Python files. CI checks those files with Ruff and `ruff format --check`, and runs `ruff check --select E9,F63,F7,F82 .` across the repository.

By default, `uv sync` makes the environment match the selected extras and removes unselected packages. Use `--inexact` for a one-time add-on that should keep tools already installed. To select both the test dependencies and Playwright in an exact sync, run

```bash
uv sync --locked --extra dev --extra browser
uv run --no-sync playwright install chromium
```

Use `uv sync --locked --no-dev` for the base package and add `--extra mcp` for the MCP server. There is no `core` extra. BrowserAct uses its own Python 3.12 environment outside the project. See [Version and Runtime Compatibility](#version-and-runtime-compatibility).

### Production qualification

Target Python **3.14** only after both CI jobs pass and the exact production dependencies pass validation on the deployment platform. In a fresh staging checkout, use the same extras as the target environment. The example includes the browser, PDF and MCP extras. Add or omit extras to match the enabled integrations. Omit all `--extra` flags for a base-only deployment.

```bash
uv sync --locked --python 3.14 --no-dev --no-editable --extra browser --extra pdf --extra mcp
uv pip check --python .venv
uv run --no-sync web-listening --help
uv run --no-sync web-listening list-acquisition-tools --json
```

Check the installed CLI and each enabled integration before switching. For governed scopes, stage a separate copy of the reviewed Site Skill registry with every `__pycache__` directory excluded. Keep the original registry intact. In Python 3.14 staging, verify each required Site Skill with `inspect-site-skill --package-digest` and its original reviewed digest before the representative offline scope replay. Keep the previous interpreter, wheel, dependencies and data backup available for rollback. The historical Python 3.12 evidence below covers only those recorded builds. Existing Site Skill manifests retain their original runtime labels and reviewed package digests. No deployment runs in this workflow.

CloakBrowser is disabled: no current reader or probe workflow uses the optional `cloakbrowser` extra, and normal project use does not need it. Do not install that extra from general setup guidance. Its unqualified declaration is retained for future, separately authorized qualification work; see [CloakBrowser 0.6.4 dependency and restart assessment](#cloakbrowser-064-dependency-and-restart-assessment).

## Configuration

Copy `.env.example` to `.env` (`cp .env.example .env` on POSIX or `Copy-Item .env.example .env` in PowerShell).

| Variable | Default | Purpose |
|---|---|---|
| `WL_DATA_DIR` | `./data` | Control, report, and evidence root |
| `WL_DB_PATH` | `./data/web_listening.db` | SQLite database |
| `WL_DOWNLOADS_DIR` | `./data/downloads` | Download storage root |
| `WL_OPENAI_API_KEY` | empty | Optional OpenAI-backed explanation/summary only |
| `WL_OPENAI_MODEL` | `gpt-4o-mini` | Optional explanation model |
| `WL_OPENAI_BASE_URL` | `https://api.openai.com/v1` | OpenAI-compatible endpoint |
| `WL_USER_AGENT` | `web-listening-bot/1.0` | Default HTTP user agent |
| `WL_REQUEST_TIMEOUT` | `30` | Request timeout in seconds |

Discovery, crawling, downloads, SHA-256 deduplication, reports, and manifests do not require an OpenAI key.

### Windows collection machines: run governed Site Skills in WSL

Site Skill registry inspection and governed scope execution require the Linux directory-descriptor APIs used to enforce package and directory boundaries. Native Windows CPython cannot provide those APIs. On Windows, `list-site-skills`, `inspect-site-skill`, and `validate-site-skill` return `registry.unsupported_platform` and exit 1; a governed `preview-execution-plan` returns the same code and exits 2. The diagnostic is also present in `--json` output. Use WSL 2 with a Linux distribution and Python 3.14 for inspection, preview, bootstrap, and runs. Other platforms have not been qualified for this workflow.

From the Windows machine, open an Ubuntu WSL shell with `wsl -d Ubuntu-24.04`. Install uv in that distribution, then install an approved wheel that includes this Windows diagnostic in an isolated environment. The previously released 3.3.0 wheel does not include this fix. Replace the wheel placeholder with the exact path and filename of the approved fixed build, and replace the reviewed input paths with your actual paths. Windows drive `C:\` is available as `/mnt/c/`; keep the state directory on the WSL Linux filesystem and use the same `WL_DATA_DIR` for every command. Obtain an archive of the already reviewed registry from its authoritative source without text conversion. For example, on the Linux system holding that registry, run `tar --exclude='__pycache__' -czf approved-sites.tar.gz -C /path/to/reviewed/sites .`, then transfer that archive as a binary file to the Windows machine. This excludes bytecode caches from earlier Python versions while preserving the original reviewed registry. The archive root must contain the site-key directories. Do not use a Windows Git checkout with automatic line-ending conversion as the archive source: it can change package digests. The exact inspect command below checks the extracted package against the original reviewed digest; stop on a mismatch rather than replacing that digest.

Save the following as `monitor.sh` with LF line endings and replace the placeholders. If it was saved with Windows CRLF endings, open WSL and run `sed -i 's/\r$//' monitor.sh` first; then run `bash monitor.sh`. The script stops at the first failed prerequisite. It leaves your existing Python 3.12 environment available and installs the specified wheel again each time, including for a revised wheel with the same version.

```bash
set -euo pipefail
uv venv --allow-existing --python 3.14 "$HOME/web-listening-venv-3.14"
. "$HOME/web-listening-venv-3.14/bin/activate"
WHEEL_PATH="/mnt/c/path/to/<approved-fixed-wheel-filename>.whl"
uv pip install --reinstall-package web-listening "$WHEEL_PATH"
uv pip check
export WL_DATA_DIR="$HOME/web-listening-state"
export WL_DB_PATH="$WL_DATA_DIR/web_listening.db"
export WL_DOWNLOADS_DIR="$WL_DATA_DIR/downloads"
SCOPE_PATH="/mnt/c/path/to/monitor_scope.yaml"
PROFILE_PATH="/mnt/c/path/to/acquisition_profile.yaml"
REGISTRY_ARCHIVE="/mnt/c/path/to/approved-sites.tar.gz"
REGISTRY_ROOT=$(mktemp -d "$HOME/site-registry.XXXXXXXX")
tar -xzf "$REGISTRY_ARCHIVE" -C "$REGISTRY_ROOT"
SITE_KEY=example-news
VERSION=1.0.0
PACKAGE_DIGEST=replace_with_reviewed_lowercase_sha256

web-listening list-site-skills --root "$REGISTRY_ROOT" --json
web-listening inspect-site-skill --root "$REGISTRY_ROOT" --site-key "$SITE_KEY" --version "$VERSION" --package-digest "$PACKAGE_DIGEST" --json
web-listening preview-execution-plan --scope-path "$SCOPE_PATH" --profile-path "$PROFILE_PATH" --site-skill-root "$REGISTRY_ROOT" --json
web-listening bootstrap-scope --scope-path "$SCOPE_PATH" --acquisition-profile-path "$PROFILE_PATH" --site-skill-root "$REGISTRY_ROOT" --json
if web-listening run-scope --scope-path "$SCOPE_PATH" --acquisition-profile-path "$PROFILE_PATH" --site-skill-root "$REGISTRY_ROOT" --json > run.json; then
  cat run.json
  RUN_ID=$(python -c 'import json; print(json.load(open("run.json"))["job"]["run_id"])') &&
    web-listening export-manifest --scope-path "$SCOPE_PATH" --run-id "$RUN_ID" --acquisition-profile-path "$PROFILE_PATH" --json
else
  cat run.json
  echo "Run failed; manifest was not exported." >&2
  false
fi
```

The preview is static and makes no target request. Bootstrap and run contact the approved target and must use the reviewed scope, profile, and exact Site Skill binding. Verify each command succeeds before proceeding; `run.json` supplies the run ID for that run, rather than relying on the export default. Preserve `WL_DATA_DIR`, `WL_DB_PATH`, and `WL_DOWNLOADS_DIR` between bootstrap, run, and export so the same database and downloaded artifacts are reused. The explicit database and download paths also override values from a local `.env` file.

## Quick start

A new catalog must be initialized through review rather than sent directly to production acquisition:

1. Run broad smoke/tree validation to identify reachable, blocked, thin-HTML, or section-seed-sensitive sites.
2. Run discovery and classification.
3. Generate draft selections and scopes, using profiles such as `blocked_hold`, `thin_html_watch`, `section_news`, `section_documents`, or `homepage_standard` where useful.
4. Have an operator review and confirm the monitoring boundary.
5. Bind the confirmed scope to the exact acquisition profile and Site Skill authority.
6. Preview the execution plan, then bootstrap the baseline.
7. Run incremental checks and export reports/manifests.

Draft selection and scope files are review artifacts, not implicit production approval.

After discovery, classification, and operator review have produced a selection, scope, and acquisition profile, use their actual paths in the canonical flow below:

```bash
SITE_KEY=example
RUN_DATE="$(date +%F)"
SELECTION_PATH="data/plans/section_selection_${SITE_KEY}_${RUN_DATE}.yaml"
SCOPE_PATH="data/plans/monitor_scope_${SITE_KEY}_${RUN_DATE}.yaml"
PROFILE_PATH="data/plans/acquisition_profile_${SITE_KEY}_${RUN_DATE}.yaml"

web-listening discover --catalog dev
web-listening classify --catalog dev
web-listening select --selection-path "$SELECTION_PATH"
web-listening plan-scope --selection-path "$SELECTION_PATH" --yaml-path "$SCOPE_PATH"
web-listening preview-execution-plan \
  --scope-path "$SCOPE_PATH" \
  --profile-path "$PROFILE_PATH" \
  --json
web-listening bootstrap-scope \
  --scope-path "$SCOPE_PATH" \
  --acquisition-profile-path "$PROFILE_PATH" \
  --download-files --include-summary
web-listening run-scope \
  --scope-path "$SCOPE_PATH" \
  --acquisition-profile-path "$PROFILE_PATH" \
  --download-files
web-listening report-scope --scope-path "$SCOPE_PATH"
web-listening export-manifest --scope-path "$SCOPE_PATH"
```

`SITE_KEY`, `RUN_DATE`, and all three paths above are templates: replace them with the artifacts generated and approved for the target site. Use `build-acquisition-profile --site-key ... --allowed-domain ... --output "$PROFILE_PATH"` to create the draft profile before review and Site Skill binding.

Use `web-listening COMMAND --help` for complete options. The lower-level `tools/*.py` programs remain compatibility/developer wrappers, not a second product authority.

### Initialize from archived directory HTML

Use this optional workflow when you already have a complete set of original directory pages for an approved monitor scope. Choose a scope whose seed is itself an archived page. In the archive JSON, copy the approved plan's semantic fingerprint from `preview-execution-plan --json` at `plan.scope_fingerprint`. Give the archive a stable source reference, explain how you verified the pagination inventory, and list every expected original URL. For each page, supply its original URL, timezone-qualified observation time, local file path relative to the descriptor, and lowercase SHA-256 of the exact file bytes. Give each page a separate original file. UTF-8 is the default. Windows-1252 and ISO-8859-1 can be declared with `encoding`. Use approved public HTML files that you can retain.

```bash
web-listening preview-historical-baseline --scope-path "$SCOPE_PATH" --archive-path "$ARCHIVE_PATH" --json
web-listening import-historical-baseline --scope-path "$SCOPE_PATH" --archive-path "$ARCHIVE_PATH" --json
web-listening run-scope --scope-path "$SCOPE_PATH" --acquisition-profile-path "$PROFILE_PATH" --json
web-listening export-manifest --scope-path "$SCOPE_PATH" --run-id "$RUN_ID" --json
```

The preview checks the approved scope, original files, and declared inventory without opening the database. It checks that the archive covers pages linked within the scope and that the approved depth and page budget let the governed run revisit the inventory. Store the computed `archive_sha256` with your evidence. The archive source reference and coverage notes are supplied by the operator. Use a known archived source and include how you verified completeness where navigation alone does not establish it.

Explicit import makes zero target requests. It records an initialized baseline, the original file bytes, and a receipt. `status` is `imported` on the first import and `already_imported` when the same archive is replayed. Both return the same `baseline` receipt with scope, run and snapshot IDs, `imported_at`, and each page's original digest and `observed_at`. Keep the current baseline if the scope already has history. To compare an alternative, select a separate empty tracking database and use the original approved scope file without a database-specific `scope_id`. A rejected preview or import exits 2 with per-item `diagnostics` in JSON. Correct any listed mismatch, restore incomplete or corrupt originals, and preview again.

Use the ID from the next governed `run-scope` job as `RUN_ID`. If an archive-backed run commits and delivery fails, `scope.run_delivery_failed` includes the saved `job.scope_id`, `job.run_id`, and the `export-manifest` arguments at `error.detail.recovery.argv`. Use those arguments to export the already saved run. The usual acquisition profile and Site Skill remain required. Use the approved scope from the archive import for formal runs, tracking reports, and manifest exports. The run's page budget must allow it to revisit the archived set before it can establish withdrawals. The first export of the imported run lists archive links as `existing`. A later comparison with an archived parent identifies the current and prior observations at `discovered_items[].metadata.snapshot` and `prior_snapshot`, including their origin, run and snapshot IDs, and genuine observation times. Use these stable IDs to de-duplicate run replay. The JSON manifest records SHA-256 for the YAML and Markdown files written by that export. `extensions.historical_baseline` carries the receipt when exporting the import run itself. Import time records when the archive entered this monitor. Any publication or downstream ingest time comes from its own evidence. URL withdrawal and the formal run's missing-file count require comparable HTML for the archived pages and the latest completely observed directory. Loss of a navigation link alone leaves an unvisited page's contents unconfirmed. A governed response can still confirm that a requested page is missing. Known campaign parameters do not create a second report identity. The export preserves the observed URL spelling for ordinary directory links and the archive preserves their raw HTML. A markup-free notice, feed, clearly labeled HTML error or scheduled-maintenance page, or capture with a contradictory pagination identity is retained for audit and excluded from archive-backed comparisons. The comparison uses the last comparable HTML. A genuine HTML directory can provide evidence when it has leading text or no entries. An existing archived report link can produce a newly downloaded asset while its URL stays existing. Archived HTML and XHTML use the document's first base URL to resolve relative links while keeping the original observation URL. Pagination declared in the document head also counts toward coverage. Governed runs follow approved pagination within the scope and page budget. A declared continuation that remains uncaptured leaves withdrawal unconfirmed and adds a coverage note to the export and reports. An explicit canonical query must match the archived page. A pagination destination that points to its own page invalidates archive coverage. Fragment-only controls stay local to their document. Verification or error documents are rejected as directory captures. If a file redirects, its listed URL identifies the discovery and the resolved URL identifies the downloaded asset. A withdrawal is reported when the link disappears between complete comparable directory observations. Repeating the same complete directory does not report that withdrawal again.

If a new link is found on a newly captured parent, `prior_snapshot` uses the `archive_inventory` comparison role. It references the imported run, its actual snapshot IDs and its last archived observation time. The separate `prior_snapshot_id` is null for that parent. Export the imported run to read each archive member's observation time.

The [SOA source replay](tests/fixtures/historical_baseline/soa-archive-a.json) uses the official directory URL and selects two report links for a fixed comparison. The archived page was captured at 2026-07-13 02:49:16 UTC. It links to the actuarial AI bulletin and has no link to the life underwriting report. The current official directory was checked on 2026-12-02 from 02:18:11 to 02:18:18 UTC and contains both links. [July Wayback capture](https://web.archive.org/web/20260713024916id_/https://www.soa.org/research/topics/artificial-intelligence-res-report-list/), [current directory](https://www.soa.org/research/topics/artificial-intelligence-res-report-list/).

The project authored both HTML files as a factual projection of those selected URLs and the directory's year grouping. The SOA website terms restrict public redistribution of source HTML. The verified source pages give no separate redistribution license for their original markup. The [offline replay receipt](tests/fixtures/historical_baseline/soa-receipt-example.json) records one new URL from the projected B and zero when B is repeated. It records the real July observation and the later governed replay time separately. Use these short HTML files with the offline test transport. [SOA website terms](https://www.soa.org/legal/about-terms-cond-website/).

The [pagination replay](tests/fixtures/historical_baseline/archive-a.json) uses separate project-written samples with example URLs. Its [scope](tests/fixtures/historical_baseline/scope.yaml) archives [page A](tests/fixtures/historical_baseline/a.html) and [page 2](tests/fixtures/historical_baseline/page-2.html). Serving [page B](tests/fixtures/historical_baseline/b.html) and the same page 2 to the governed run yields one new report URL. Repeating B yields zero new URLs. The [example receipt](tests/fixtures/historical_baseline/receipt-example.json) records those three runs from one offline replay. The input contract is `HistoricalBaselineArchive.model_json_schema()` in `web_listening.blocks.historical_baseline`. The same module exposes `preview_historical_baseline` and `import_historical_baseline` for Python callers.

### Share one HTTP allowance across formal runs

Supply `--http-budget-id` and `--http-budget-limit` together on `bootstrap-scope`, `run-scope`, or `export-manifest`. The ID names one allocation, such as a source and billing date. Every command in that allocation uses the same fixed total and tracking database. A new process can reopen the ID and use the remaining balance. A different limit for an existing ID is rejected. The sidecar `<tracking database>.http-budget.sqlite` keeps the allowance independent of crawl transactions. Leave the sidecar with the tracking database when moving or backing up the monitor.

A run charges one unit at each outbound HTTP send attempt. It charges cold robots, target pages, every followed redirect hop, retry attempts, and file requests. A robots cache hit and local export use zero. DNS or connection failure before HTTP sends uses zero. A failed response or an interrupted socket write after a send attempt starts uses one. A final governance check that refuses the request before any HTTP bytes yields a zero-use `not_sent` event. A process killed at the send boundary can leave a reserved unit whose send cannot be confirmed. The allowance retains that debit and reports it as unconfirmed. Page, file, and per-origin content limits still apply independently. Before assigning an existing target-content slot, the gateway holds a provisional unit from the shared allowance. If it can confirm that no HTTP send began, it releases the provisional unit. The saved allowance is shared across processes, while the robots cache keeps its existing gateway lifetime.

The JSON job receipt is under `artifacts.summary.http_budget`. Budget exhaustion returns `http_budget.exhausted`, a receipt at `http_budget`, and a blocked event identifying the next URL and request kind. A failed seed has no crawl run ID. An incremental run or bootstrap can still identify its registered scope through a read-only exact match. If registration cannot be confirmed, the receipt retains the plan fingerprint and leaves the numeric scope ID empty. A mid-run stop rolls back the unfinished crawl and retains the send evidence. Restart the operation with an available allowance when ready to continue. A new process starts with a fresh robots cache, so a cold origin needs room for both robots and its first target request. Agentic callers resume the same run ID after an allowance stop. Previously used content units and failed attempts stay with that run. An allowance pause after a redirect keeps the already-observed chain and resumes at its next hop. The new gateway uses current access checks and restores the recorded origin window where still relevant. A changed authority that cannot validate the saved redirect stops before transport. A budgeted governed transport failure such as a timeout includes its own receipt and saves that failure code as its stop reason. If a bootstrap or incremental run commits but delivery fails, the saved receipt records the failed delivery stage. Ordinary errors expose the budget operation ID in the REST header, CLI artifacts summary, or MCP metadata. A persisted REST failure job links the same operation and includes the crawl run only after verifying that the run completed under the recorded scope. Archive-backed recovery responses include it in the artifacts summary. A bootstrap with recorded child failures reports `partial` in its HTTP receipt and keeps its crawl status.

Use `http-budget-status --http-budget-id ID --json` to read saved receipts. Add `--operation-id` to select a specific attempt. Each receipt records the allocation, scope fingerprint, scope and run IDs when available, balance, and ordered events with the kind, redirect hop, and retry ordinal. `used_before` shows the units already charged when that operation began. `used_this_operation` includes its attempted and unconfirmed sends. `total_used` and `remaining` are the shared allocation at the time the receipt is read. Concurrent operations can move that balance while another operation runs. For Agentic reads, `content` means the request is within the page-or-file scope and its kind is still unknown. Approved file paths or recognizable file names give evidence before a response. An approved successful response's MIME type refines only the sent hops of that logical read attempt. Earlier failed attempts and a blocked next-hop record keep the information available at their stop. A local export is identified by `operation: local_export` and has no send events. If a local export fails, the CLI JSON, MCP, or REST error links to the zero-use receipt. Once the source scope and run are validated, their identities remain available in the receipt even if writing an output or its job record fails. The receipt format is `HttpBudgetReceipt.model_json_schema()` in `web_listening.blocks.http_budget`.

This example starts with two approved directories already initialized and an unused allowance of 30. The two directory polls use two sends each. The download run uses four sends (robots, directory, PDF URL, and its destination). That leaves 22 for the same source. The [fixed 30-request replay](tests/test_http_budget.py) also bootstraps both directories under that allowance, using four additional sends and leaving 18.

```bash
allowance="research/2026-12-02"
profile="reviewed-acquisition-profile.yaml"
web-listening run-scope --scope-path directory-a.yaml --acquisition-profile-path "$profile" \
  --http-budget-id "$allowance" --http-budget-limit 30 --json > a-result.json
web-listening run-scope --scope-path directory-b.yaml --acquisition-profile-path "$profile" \
  --http-budget-id "$allowance" --http-budget-limit 30 --json > b-result.json
web-listening run-scope --scope-path directory-b.yaml --acquisition-profile-path "$profile" \
  --download-files --http-budget-id "$allowance" --http-budget-limit 30 --json > pdf-result.json
run_id=$(jq -r '.job.run_id' pdf-result.json)
web-listening export-manifest --scope-path directory-b.yaml --run-id "$run_id" \
  --http-budget-id "$allowance" --http-budget-limit 30 --json
web-listening http-budget-status --http-budget-id "$allowance" --json
```

Each scope file and profile must authorize the planned request and download. A formal directory run can still fetch a discovered file within its file scope when `--download-files` is absent. That flag controls saving the file, so plan earlier polls with that existing acquisition behavior in mind.

The REST bootstrap and run bodies and MCP scope tools accept `http_budget: {"budget_id":"research/2026-12-02","limit":30}`. A rejected REST seed or robots request with an allowance keeps the existing response body and returns its `X-HTTP-Budget-Operation-ID` header for receipt lookup. A rejected CLI bootstrap puts the same identifier in its artifacts summary. The MCP scope tools include it at `meta.http_budget_operation_id`. For a budgeted robots rejection, CLI and MCP return the strict `budgeted-access-rejection.v1` response. Its `http_budget_operation_id` identifies the receipt, and its `rejection` field is the unchanged `access-rejection-error.v1` object. Validate the complete response with `BudgetedAccessRejectionEnvelope.model_json_schema()` or `validate-access-contract`. REST usage history is available at `GET /api/v1/http-budget-status?budget_id=research%2F2026-12-02`. Budgeted REST manifest generation uses an approved plan that matches the requested scope's seed, ranges, and fetch mode. To use the same allowance when first generating a REST manifest, supply both `http_budget_id` and `http_budget_limit` on `GET /api/v1/monitor-scopes/{scope_id}/manifest/latest`. The generation response includes the zero-use receipt at `job.artifact_summary.http_budget` and its operation ID in `X-HTTP-Budget-Operation-ID`. A later read returns the saved job as historical evidence and creates no new allowance operation. Its receipt retains the original delivery stop and balance snapshot even if the artifact becomes available later. The request still checks supplied parameters and rejects a registered ID with a different limit. Scoped article reads accept the same object through REST or MCP and the same two flags through `fetch-article-content`. Their result receipt is at `meta.http_budget`. Its numeric scope ID is filled after a read-only match against the registered seed, ranges, and fetch mode. A read without usable content records the existing stop reason, and a successful article extraction records `completed`. A successful response with a document MIME type records a download even when the URL has no file extension. The staged Python scope service accepts `HttpBudgetSpec`. Governed gateway and Agentic Python callers can use one `with HttpBudget(...).operation(...)` context for each operation and reopen the same allocation for a later step.

Formal receipts derive their scope key from the effective seed, approved page and file ranges, and fetch mode. This identifies the requested scope even before it has a registered numeric ID. Default paths for a budgeted manifest include its operation ID. Each saved job can keep its own files when the same site exports another directory or run. Explicit output paths keep their supplied names.

### Directory entry changes

The `web-listening-manifest.v1` JSON can include `extensions.directory_entries` for the selected run. Each row records a labeled HTTP(S) link from a successfully captured directory page. The URL items in `discovered_items` keep their existing identity and format. A target can have multiple directory rows with different labels, parent pages, or clearly established contexts.

An entry ID uses the parent page, target URL, anchor text, reliable `identity_heading_path`, and any local context within the stored scope. Reliable headings come from headings directly attached to a semantic region or directly followed by their own list within the same container. Ordinary wrappers provide location evidence. The `locations` array records every distinct observed heading path and its occurrence count, and `heading_path` gives the first path in that array. Whitespace in visible labels and headings is normalized, including HTML line breaks and ordinary block boundaries. The projection accounts for the `hidden` attribute and inline `display: none` and `visibility: hidden` declarations. Publication dates and translation identity can be checked separately against the original source.

For location evidence, a wrapper with one title and optional introductory paragraphs can describe its immediately following visible list. Card titles stay local to their own blocks. A linked item heading supplies labels for its individual anchors, and independent heading text can identify its other links. An explicit region or list heading retains its visible wording when a title fragment is linked. The reliable title skips same-page permalink decorations. When a heading offers several possible titles, the full wording stays in the location evidence. An existing entry can keep its reliable heading if exactly one comparable prior identity matches the current title choices. A clearly replaced title remains a change even when the heading link keeps the same URL.

For lists where an emphasized line between visible line breaks follows a group of links, the manifest includes the line's wording as optional `context_text` for those links. Links can share a line or sit on consecutive lines in the same item. Visible body text ends the group. This text distinguishes entries that otherwise have the same target, label, and reliable heading path. The comparison matches unchanged rows first, including rows without context. If a remaining row lacks context and could correspond to a remaining row with the same target and label on the other side, the comparison reports the observed entries as existing. The [SOA-style bulletin sample](tests/fixtures/directory_entries_soa_periods.html) shows how June and July can carry the same title and link.

The first comparable capture of a parent lists its entries as `existing`. Later captures compare with that parent's preceding comparable HTML or XHTML snapshot. Captured media types allow HTML with leading text and identify historical RSS and plain-text captures to skip. For legacy scopes, the URL view of XML-declared XHTML includes XML link elements, with directory evidence drawn from the page's anchors. An entry absent from the preceding capture is `new`, a continuing one is `existing`, and a removed entry is `missing`. A missing row points to the current snapshot that establishes absence and the prior snapshot containing the link. Older URL-only snapshots remain readable. Saved HTML can supply prior entry evidence when its labeled links agree with the snapshot's saved URLs. For legacy XHTML XML views, saved relative anchors also supply evidence by resolving against the captured parent URL. Ambiguous evidence starts a new baseline for that parent. The optional extension may be absent from older manifests and runs with no directory evidence.

Use the run ID from `bootstrap-scope` or `run-scope` to replay a specific comparison. The `--json` flag prints the export job result, and the manifest itself is saved at `--manifest-json-path`.

```bash
web-listening export-manifest --scope-path "$SCOPE_PATH" --run-id 3 \
  --manifest-json-path directory-run-3.json --json
jq '.extensions.directory_entries[]? | select(.item_state == "new") |
    {parent_url, target_url, anchor_text, heading_path, item_state,
     run_id, snapshot_id, prior_run_id, prior_snapshot_id}' directory-run-3.json
```

The offline replay of the [baseline](tests/fixtures/directory_entries_a.html) and [updated directory](tests/fixtures/directory_entries_b.html) yields one new row. The short samples model the SOA directory pattern with example URLs.

```json
{
  "parent_url": "https://example.com/directory",
  "target_url": "https://example.com/reports/greater-china",
  "anchor_text": "New Translation Available!",
  "heading_path": ["AI Research Reports", "July 2025"],
  "item_state": "new",
  "run_id": 3,
  "snapshot_id": 5,
  "prior_run_id": 2,
  "prior_snapshot_id": 3
}
```

## Full CLI inventory

### One-off exploration

- `read-page` — read an explicit URL over HTTP or a real JavaScript-enabled browser and save the final DOM/result evidence.
- `download-file` — stream one complete file to SHA-256-addressed local output and write a source sidecar.
- `extract-pdf` — extract page-indexed text and PDF metadata from a local file without OCR.

### Canonical staged workflow

- `discover` — inventory reachable site sections.
- `classify` — attach categories and priority hints.
- `select` — inspect a reviewed section selection.
- `plan-scope` — compile a selection into a monitor scope.
- `bootstrap-scope` — create a governed baseline for the selected scope.
- `preview-historical-baseline` — verify local archived HTML and page coverage.
- `import-historical-baseline` — initialize an unused scope from the verified archive.
- `run-scope` — perform a later governed change-detection run.
- `report-scope` — produce a scope tracking report.
- `export-manifest` — export document and `web-listening-manifest.v1` handoff artifacts.
- `http-budget-status` — read shared HTTP allowance receipts.
- `create-monitor-task` — create the monitoring-intent artifact.
- `export-tracking-report` — export tracking output from stored evidence.

### Governance and acquisition

- `diagnose-site` — probe robots.txt first and emit bounded, digest-verifiable sitemap planning evidence; it does not run discovery or grant authority.
- `validate-access-contract` — strictly validate and inspect one local access policy or decision artifact offline.
- `validate-acquisition-contract` — validate the canonical producer-confirmed acquisition manifest contract bundle offline without mutation.
- `list-site-skills`, `inspect-site-skill`, `validate-site-skill` — statically inspect governed Site Skill packages.
- `list-acquisition-tools` — return the stable acquisition picker catalog.
- `build-acquisition-profile` — create a reviewed profile input.
- `probe-acquisition` — inspect a candidate adapter/profile as planning evidence; target-content probing is disabled without formal scoped gateway authority.
- `preview-execution-plan` — compile and inspect formal authority without executing it.
- `inspect-browseract` — perform the isolated, read-only BrowserAct identity/capability handshake.

### Jobs and delivery

- `list-jobs`, `get-job` — inspect persisted job state, progress, artifacts, and delivery envelopes.

### Site-level compatibility and service

- `add-site`, `list-sites` — manage monitored sites.
- `check`, `list-changes` — inspect compatibility monitoring and stored changes; `check` is not a 2.0 target-read authority.
- `download-docs`, `list-docs` — inspect stored documents; direct acquisition is disabled without formal scoped gateway authority.
- `analyze` — generate analysis from stored evidence.
- `serve` — run the FastAPI service.

## MCP server

Install the `mcp` extra and run `web-listening-mcp` for stdio transport. The server currently exposes exactly eleven thin wrappers around shared package services:

1. `web_listening_list_acquisition_tools`
2. `web_listening_probe_tool_once`
3. `web_listening_recommend_next_tool`
4. `web_listening_fetch_article_content`
5. `web_listening_acquire_with_fallback`
6. `web_listening_bootstrap_scope`
7. `web_listening_run_scope`
8. `web_listening_report_scope`
9. `web_listening_export_manifest`
10. `web_listening_get_job`
11. `web_listening_read_artifact`

MCP tool responses use the stable `web-listening-tool-result.v1` envelope where applicable. `web_listening_bootstrap_scope` and `web_listening_run_scope` require `acquisition_profile_path`; a robots-policy rejection/error returns the frozen `access-rejection-error.v1` either directly or inside `budgeted-access-rejection.v1` with an active allowance. A non-robots gateway or bounded-body execution failure returns the independent `governed-read-error.v1` payload without inventing a frozen access-decision reason code. Acquisition fallback and recommendation surfaces can discover or rank candidates, but cannot read target content or supersede governed scope authority.

## REST API

Run `web-listening serve`; routes are under `/api/v1`. Current API groups are:

- **Acquisition**: tool catalog, default profile building, one-off probes, and execution-plan preview.
- **Sites**: create/list/get/deactivate sites, latest snapshots, rescue checks, and queued checks.
- **Jobs and delivery**: monitor-task creation, job status/payload retrieval, and a job-delivery webhook registration stub.
- **Scoped execution and artifacts**: bootstrap/run require explicit scope/profile paths and validate complete authority before job persistence; report jobs plus latest report and manifest retrieval operate on stored evidence.
- **Evidence and analysis**: changes, documents, document-content updates/downloads, analysis creation, and analysis listing.

The CLI remains canonical for `discover`, `classify`, `select`, and `plan-scope`; do not infer full planning REST parity from the scoped execution routes.

## Stable schemas and artifacts

Stable machine contracts in the current surface include:

- `access-policy.v1` and `access-decision.v1` (frozen in 1.2 and enforced by all supported 2.0 target reads)
- `access-decision-proof.v1` (finite per-consumed-redirect authorization embedded by `access-decision.v1`)
- `access-rejection-error.v1` (shared strict reject/error envelope)
- `budgeted-access-rejection.v1` (CLI and MCP delivery of a frozen rejection with its budget operation ID)
- `site-diagnostic.v1` (additive in 1.1; producer-only planning evidence)
- `site-skill.v1`
- `capture-request.v1`
- `capture-result.v1`
- `acquisition-attempt.v2`
- `acquisition-profile.v1`
- `acquisition-tools.v1`
- `acquisition-probe.v1`
- `acquisition-execution-plan.v1` and `acquisition-execution-plan-preview.v1`
- `acquisition-evidence.v1`
- `acquisition-manifest.v1`
- `web-listening-manifest.v1`
- `web-listening-tool-result.v1`
- `artifact_contract.v1` and `job_delivery.v1`
- `immutable-artifact-store.v1` (additive tables with incompatible immutable-write semantics in 3.0)
- `agentic-site-rules.v1` and `agentic-orchestration.v1` (additive bounded exploration rules and durable task/observation state in 3.1)
- `acquisition-batch-result.v1` (read-only terminal projection of Agentic task/observation/artifact lineage)
- `site-skill-list.v1`, `site-skill-inspect.v1`, and `site-skill-validation.v1`
- `browseract-inspection.v1`

Canonical machine-readable examples remain active under `docs/testing/fixtures/`:

- The producer-confirmed [acquisition-manifest.v1 schema](contracts/acquisition-manifest.v1/schema.json), [fixture](contracts/acquisition-manifest.v1/fixture.json), and [confirmation](contracts/acquisition-manifest.v1/producer-confirmation.json) form one digest-bound canonical bundle outside the sample-fixture directory.

- [access-policy-v1.sample.json](docs/testing/fixtures/access-policy-v1.sample.json)
- [access-decision-v1.sample.json](docs/testing/fixtures/access-decision-v1.sample.json)
- [access-decision-v1.sensitive-url.invalid.json](docs/testing/fixtures/access-decision-v1.sensitive-url.invalid.json), [access-decision-v1.nested-sensitive-url.invalid.json](docs/testing/fixtures/access-decision-v1.nested-sensitive-url.invalid.json), [access-decision-v1.nfkc-query.invalid.json](docs/testing/fixtures/access-decision-v1.nfkc-query.invalid.json), [access-decision-v1.namespaced-secret.invalid.json](docs/testing/fixtures/access-decision-v1.namespaced-secret.invalid.json), [access-decision-v1.overlapping-userinfo.invalid.json](docs/testing/fixtures/access-decision-v1.overlapping-userinfo.invalid.json), [access-decision-v1.pipe-network-userinfo.invalid.json](docs/testing/fixtures/access-decision-v1.pipe-network-userinfo.invalid.json), [access-decision-v1.proxy-authority.invalid.json](docs/testing/fixtures/access-decision-v1.proxy-authority.invalid.json), [access-policy-v1.sensitive-evidence.invalid.json](docs/testing/fixtures/access-policy-v1.sensitive-evidence.invalid.json), [access-policy-v1.sensitive-identity.invalid.json](docs/testing/fixtures/access-policy-v1.sensitive-identity.invalid.json), [access-policy-v1.nested-sensitive-text.invalid.json](docs/testing/fixtures/access-policy-v1.nested-sensitive-text.invalid.json), [access-policy-v1.encoded-sensitive-text.invalid.json](docs/testing/fixtures/access-policy-v1.encoded-sensitive-text.invalid.json), [access-policy-v1.namespaced-secret.invalid.json](docs/testing/fixtures/access-policy-v1.namespaced-secret.invalid.json), [access-policy-v1.pipe-network-userinfo.invalid.json](docs/testing/fixtures/access-policy-v1.pipe-network-userinfo.invalid.json), [access-policy-v1.uri-userinfo.invalid.json](docs/testing/fixtures/access-policy-v1.uri-userinfo.invalid.json), [access-policy-v1.encoded-nested-userinfo.invalid.json](docs/testing/fixtures/access-policy-v1.encoded-nested-userinfo.invalid.json), and [access-policy-v1.network-authority.invalid.json](docs/testing/fixtures/access-policy-v1.network-authority.invalid.json) are committed fail-closed examples for encoded/nested/fullwidth query, namespaced/encoded/nested/whitespace/long-token credentials, and raw/percent/double-percent HTTP/SOCKS/network-path userinfo forms, including pipe-delimited network paths.
- [access-rejection-error-v1.sample.json](docs/testing/fixtures/access-rejection-error-v1.sample.json) is the canonical standalone shared envelope. Its tampered-ID, cache-key, freshness, matrix, and partial-origin-policy negative companions freeze independent fail-closed validation.
- [access-decision-v1.numeric-overflow.invalid.json](docs/testing/fixtures/access-decision-v1.numeric-overflow.invalid.json) freezes fail-closed extreme-number handling and the shared CLI error envelope.
- [site-skill-v1.sample.json](docs/testing/fixtures/site-skill-v1.sample.json)
- [agentic-site-rules-v1.sample.yaml](docs/testing/fixtures/agentic-site-rules-v1.sample.yaml)
- [acquisition-batch-result-v1.sample.json](docs/testing/fixtures/acquisition-batch-result-v1.sample.json)
- [capture-request-v1.sample.json](docs/testing/fixtures/capture-request-v1.sample.json)
- [capture-result-v1.sample.json](docs/testing/fixtures/capture-result-v1.sample.json)
- [acquisition-attempt-v2.sample.json](docs/testing/fixtures/acquisition-attempt-v2.sample.json)
- [acquisition-profile-v1.sample.yaml](docs/testing/fixtures/acquisition-profile-v1.sample.yaml)
- [acquisition-tools-v1.sample.json](docs/testing/fixtures/acquisition-tools-v1.sample.json)
- [acquisition-execution-plan-v1.sample.json](docs/testing/fixtures/acquisition-execution-plan-v1.sample.json)
- [web-listening-manifest-v1.sample.json](docs/testing/fixtures/web-listening-manifest-v1.sample.json)
- [site-diagnostic-v1.sample.json](docs/testing/fixtures/site-diagnostic-v1.sample.json)

Typical durable workflow artifacts are:

- control: `section_inventory_<site>_<date>.yaml`, `section_classification_<site>_<date>.yaml`, `section_selection_<site>_<date>.yaml`, `monitor_scope_<site>_<date>.yaml`, `monitor_task_<task>_<date>.yaml`, `acquisition_profile_<site>_<date>.yaml`
- evidence: SQLite page snapshots/edges, tracked files and observations, `capture-attempt.v1` compatibility records, and acquisition evidence
- reports: `tree_bootstrap_scope_<site>_<date>.md`, `bootstrap_scope_summary_<site>_<date>.md`, `tracking_report_<site>_<date>.md` or `.yaml`
- handoff: `web_listening_manifest_<site>_<date>.json`, `document_manifest_<site>_<date>.yaml` or `.md`

## Storage, safety, and initialization rules

Data is split into three planes:

- control: `data/plans/*.yaml`
- explanation: `data/reports/*.md` and report YAML
- evidence: `data/web_listening.db` and `data/downloads/`

Storage rules:

- `data/downloads/_blobs` is the canonical SHA-256-addressed deduplicated store. SHA-256 covers the exact canonical response entity bytes after transfer decoding, never the at-rest gzip bytes.
- `data/downloads/_tracked` is a source-oriented browsing view.
- `documents.local_path` points to the canonical blob; `tracked_local_path` points to the source view.
- `preferred_display_path` prefers the tracked view and falls back to the blob.
- Preserve `scope_id`, `run_id`, source/final URLs, timestamps, executor and Site Skill lineage, and SHA-256 values in agent-facing output.

The 3.0 immutable artifact model is additive at the database-schema level and deliberately separate at the identity level:

- `artifact_blobs.sha256` is content identity; its portable URI is exactly `artifact:sha256:<digest>`, and its database storage path is a portable POSIX-relative path below the configured downloads root. MIME is deliberately excluded from blob identity and blob semantics, so equal canonical bytes admitted under two different valid MIME types still share one CAS leaf.
- `artifact_versions.version_id` is SHA-256-derived from the same exact identity tuple frozen by Issue #48: `manifest_version`, `source_run_id`, `normalized_source_identity`, and the entity SHA-256. MIME remains version and observation provenance. An exact replay is idempotent, while a later run remains a distinct provenance-bearing version even when it reuses the same blob.
- `artifact_observations.artifact_id` is the exact frozen `acquisition-manifest.v1` ID derived from `manifest_version`, `source_run_id`, `normalized_source_identity`, and nullable retrieval SHA-256. A replay of the identical acquisition is idempotent; a different run or source remains a distinct observation.
- `artifact_lineage.lineage_id` is a deterministic digest of the observation, relation, related observation, and ordinal. Parent, source, and derived-from references must already exist and never collapse merely because their bytes match.

`ArtifactStore.store_observation` is the single 3.0 persistence path for completed HTML, PDF, and allowed attachment entity bytes. Before any mutation it validates the response `Content-Type`, final-URL extension and explicit filename extension independently when present, content magic, exact access-decision ID shape, lowercase adapter ID, numeric SemVer adapter version, closed and contiguous redirect evidence, and the closed discovery-kind semantics frozen by Issue #48. Explicit filename evidence is persisted with the observation, limited symmetrically to 255 characters on write and replay, and revalidated on replay; one valid extension cannot hide a contradiction in the other. The frozen write and load bounds are also enforced exactly: every URL is at most 2048 characters, adapter SemVer is at most 64 characters, each entity/stored/observation size is an exact nonnegative JSON-portable integer no greater than 9,007,199,254,740,991, and `derived_from_artifact_ids` contains at most 1000 members. Unknown or contradictory evidence fails closed with a stable reason code. Default evidence is a manifest-compatible seed record and stable access-decision reference; it is never an empty placeholder. A derived identity must name its selected `source_artifact_id` exactly, use that observation as its parent, include it in `derived_from`, and persist matching derived discovery evidence. Wire and content encodings are retained as observation metadata. Storage gzip is independent and deterministic: `mtime` is zero and the platform-dependent gzip OS header byte is normalized to 255, so Python 3.12/Windows and POSIX produce the same canonical container. Replay accepts exactly one complete gzip member with no trailing bytes and incrementally caps both stored-byte reads and decompressed output at the validated declared sizes. Stored bytes are verified byte-for-byte as well as by bounded decompression and entity re-hash before publication; replay repeats size and digest verification. Exclusive publication never replaces an existing CAS leaf, and a hard-link operation which takes effect before raising is reconciled, journaled, and removed on rollback rather than becoming an orphan. A replay compares the complete lineage set even when either set is empty, so lineage cannot be appended to a frozen observation. Loaded rows revalidate the exact manifest/run identity, canonical retrieval time, completed 2xx status, MIME and content magic, wire/content/storage encodings, deterministic identity, reference existence, relation cardinality and contiguous ordinals, source/derived role semantics, global lineage DAG acyclicity, frozen provenance, and the exact canonical `_blobs/<prefix>/<digest>[.gz]` portable path. A conflicting replay rolls back without mutating the frozen observation, and `BaseException`/cancellation removes only the invocation-owned file and database rows through the execution journal. Every public operation on one `Storage` waits while a different thread owns a governed transaction and remains reentrant for the owner; only the explicit #51 cross-thread rollback/cleanup handoff bypasses that wait. Store, get, replay, resolve, read, and retention each hold their complete Storage turn, so legacy methods cannot join or overlap any artifact lifecycle.

CAS publication and reads pin both the configured root and target parent. Native directory-relative no-follow operations keep temporary creation, verification, exclusive hard-link publication, readback, and exact-identity cleanup anchored to those descriptors; the Windows fallback holds directory handles, retains the opened leaf's actual path through the parent postcheck, and closes plus identity-cleans only that owned context on failure. Parent replacement, symlink escape, temporary collision, and cleanup replacement therefore fail without clobbering a victim or leaving an owned partial. Retention may remove only a new-store blob with no `artifact_versions`, `artifact_observations`, legacy `documents`/`document_blobs`, `tracked_files`, or `acquisition_artifacts` reference at the deletion boundary. In the same SQLite write transaction which deletes the blob row it commits a durable `artifact_blob_retirements` marker. Insert/update triggers prevent independent Storage processes from committing any new legacy reference to that digest after the retirement lock is released; a later immutable-store resurrection publishes bytes and removes the marker atomically with its new row/references. Retention pins the no-follow leaf below the configured root, atomically moves the exact identity into an exclusive same-parent quarantine with a platform no-replace primitive, revalidates its bytes and lexical ancestor chain immediately before commit, and reconciles both rolled-back/durable database commits and secure/fallback transfers which take effect before raising. A candidate-name or post-effect target race never overwrites either victim; the primary interruption remains authoritative while the original is restored to the canonical name. Post-commit compensation restores and verifies the exact canonical leaf before re-inserting its row and clearing retirement; a collision instead keeps the delete and retirement durable and preserves both the primary error and quarantined original. Candidate unlink is the irreversible byte-deletion boundary: if later removal of the already-empty quarantine directory fails or is interrupted, the durable blob-row deletion is retained rather than re-inserting a row that points to missing bytes. New-table-only integrity triggers reject dangling inserts and referenced deletes without enabling legacy-wide SQLite foreign-key enforcement. Existing document and `document_blobs` rows remain compatibility-readable, including their historical local paths; startup creates the new tables, indexes, retirement guards, and integrity triggers without destructively copying or rewriting legacy document state. A pre-release artifact schema that stored MIME on the blob remains readable only when its artifact evidence is valid under the frozen contract: the extra blob column is ignored for identity, a newly added version MIME field is backfilled from its existing observation, and the additive filename-evidence field defaults empty, while malformed migrated provenance or lineage fails stably on load. No legacy content bytes, paths, or observations are automatically moved. New-store outputs expose the portable artifact URI and relative storage path, not an absolute machine path. The existing `_tracked` view remains a non-canonical browsing aid.

Safety rules:

- Keep scopes bounded with explicit/effective `max_depth`, `max_pages`, and `max_files`; never expand a whole site blindly.
- Profile domains must be a non-empty subset of the governed Site Skill domains.
- Browser rendering is available only inside one compiled `browser_rendered` step prepared with its exact governed gateway. Direct Playwright, BrowserCrawler, BrowserAct, CloakBrowser, fetch-mode, and probe navigation remains disabled; optional-runtime inspection and qualification evidence grant no read authority.
- Treat acquisition picker/probe results as planning evidence, never as permission to bypass the reviewed scope, profile, Site Skill, or compiled plan.
- A bootstrap creates the baseline; a later run performs change detection.
- Agentic discovery adapters propose candidates only. They cannot supply target bodies, enlarge the rule/plan/Site Skill boundary, bypass the gateway, or bypass immutable original storage.

## Version and Runtime Compatibility

Compatibility inventory last broadly reviewed on **2026-09-05**; MCP qualification updated on **2026-10-28**.

| Component | Compatibility policy / observation |
|---|---|
| `web-listening` | `3.3.0` |
| Python | Declared `>=3.13,<3.15`. CI covers 3.13 and 3.14. Development defaults to 3.14. See [Production qualification](#production-qualification). |
| FastAPI | Project environment verified at 0.139.2 |
| MCP | Declared `>=1.28.1,<2.0.0`; 1.28.1 baseline and 1.30.0 compatibility qualified for Linux/amd64 Python 3.12.14 with FastAPI 0.139.2; 2.x not qualified |
| BrowserAct | Supported inspection contract is exact isolated `browser-act-cli==1.0.6`; 1.4.5 and 1.5.0 are observed upstream releases but remain unqualified |
| Playwright | Optional extra pinned to `==1.62.0`; governed reader adopted from the Windows AMD64/Python 3.12.14 qualification; other platforms require their own evidence |
| CloakBrowser | Declared `>=0.3.26`; exact 0.5.8 Windows AMD64/Python 3.12.14 Stable/Preview qualification deferred because keyed binaries and a task-scoped paid license were unavailable |

External-host and latest-version observations are inventory signals, **not compatibility certification**. Do not raise lower bounds or upgrade deployed runtimes from those observations alone. Every upgrade requires qualification in an isolated environment, focused adapter/contract tests, the full project suite, and a rollback decision.

### FastAPI 0.139.2 to 0.162.0 qualification

**Conclusion: defer adoption.** The isolated Linux/amd64 comparison on Python 3.12.14 found identical API routes, complete OpenAPI, validation/error payloads, TestClient lifespan, and MCP tool names for FastAPI 0.139.2 and 0.162.0 with MCP fixed at 1.28.1. Both environments used the same project wheel. This is evidence for that exact pair only; it does not change the declared dependency range or authorize a runtime upgrade.

The resolved sets contain 71 packages for the baseline and 72 for the candidate. FastAPI changes from `0.139.2` to `0.162.0`; candidate resolution adds only `opentelemetry-api==1.45.1`. Starlette `1.10.0`, Pydantic `2.14.1`, AnyIO `4.15.1`, HTTPX `0.28.1`, and MCP `1.28.1` are identical. The complete Python 3.12.14/Linux AMD64 hash locks and captured snapshots are [baseline](docs/testing/fixtures/fastapi-0.139.2-linux-amd64-py3.12.14.json), [candidate](docs/testing/fixtures/fastapi-0.162.0-linux-amd64-py3.12.14.json), and [comparison](docs/testing/fixtures/fastapi-0.139.2-to-0.162.0-comparison.json). Each `.lock` lists every resolved runtime, development, and test distribution with the selected wheel SHA-256.

The evidence was built from source commit `fd541f07942d7cdcb6a554225bbcbfec2f20147f` in Docker image `python:3.12.14-slim` (`sha256:f77ac9e44ae96ef2c90b8053ea08c31f8be030f824196b0ae4db6d462c84e51f`), Linux/x86_64. The wheel builder was `pip==25.0.1`, `setuptools==80.9.0`, and `wheel==0.45.1`; the same `web_listening-3.2.0-py3-none-any.whl` (SHA-256 `5e2687175f8d02ee9336fa7f882179ef7427326038964881cdf72e85ef73fc16`) was installed in both fresh matrices. The harness requires the installed distribution METADATA version, imported `web_listening.__version__`, and OpenAPI `info.version` to agree, then verifies the wheel SHA-256 against the installed distribution's PEP 610 `direct_url.json` archive hash. The installed extras were the project's `dev` dependency set plus exactly `mcp==1.28.1`; the hash locks freeze the resulting runtime, development, and test distributions. A second empty environment per matrix was installed offline from the same lock and wheel, and its full resolved set matched the first generation. `pip check` passed in all four environments.

Replay the pinned baseline or candidate installation in a fresh Python 3.12.14 Linux/amd64 environment with the selected wheels available from the configured package index:

```sh
python -m pip install --require-hashes -r docs/testing/fixtures/fastapi-0.139.2-linux-amd64-py3.12.14.lock
python -m pip install --no-deps ./web_listening-3.2.0-py3-none-any.whl
python -m pip check
python tools/qualify_fastapi_0_139_2_to_0_162_0.py capture --matrix baseline --wheel ./web_listening-3.2.0-py3-none-any.whl --write /tmp/baseline.json
```

Use the `0.162.0` lock and `--matrix candidate` for the candidate. Build the common project wheel from the recorded source commit with `python -m pip wheel --no-build-isolation --no-deps --wheel-dir /tmp/wheelhouse .`. For the complete test suite, run from the clean checkout with the installed wheel environment. Create a small `PYTHONPATH` support directory containing only a `tools` symlink to the checkout so test utilities import without putting the source project package ahead of site-packages. Set the temporary path to an ext4 mount because existing unnamed-temporary-file tests need `O_TMPFILE`:

```sh
mkdir -p /tmp/pytest-support
ln -s "$PWD/tools" /tmp/pytest-support/tools
PYTHONPATH=/tmp/pytest-support python -P -m pytest tests -q --import-mode=importlib --basetemp=/path/on/ext4/pytest
```

The compared API suite also exercises persisted completed jobs for monitor-task creation, scope bootstrap/run and report jobs, job retrieval, and preservation of a stored failed acquisition result through the delivery payload. These tests passed against both FastAPI matrices.

The pre-provenance full offline suite run produced `1 failed, 3,084 passed, 7 skipped` in each matrix. The sole failure was the same existing same-inode Site Skill registry race test in both environments; repeated isolated runs on an ext4 named volume were mixed for both versions. The skipped checks were opt-in live canaries, a non-root permission case, the optional CloakBrowser probe, an unavailable writable delegated cgroup, and an uninstalled Playwright runtime. The provenance-only follow-up did not rerun the full suite; focused API, version/package, MCP, qualification-harness, CLI, and catalog tests passed `180/180` in both matrices. The candidate is therefore **deferred** until the shared flaky test has a deterministic result and a fresh full-suite run is clean.

The wheel also records an existing packaging limitation: `load_dev_tree_targets()` and `load_smoke_tree_targets()` derive their default config paths from the installed module, but the wheel does not include the repository's `config/` directory. Under both installed-wheel matrices those defaults point to missing `site-packages/config/*.json` files. The full-suite tests pass explicit repository fixture paths so they exercise catalog parsing without adding pseudo-config files to the wheel; this does not qualify the default lookup for an installed wheel. The CLI/API/MCP route comparison does not call those loaders. Resolve that packaging contract separately before using those catalog workflows from a wheel-only install.

FastAPI release changes reviewed against code actually used here: the app constructs `FastAPI(title=..., description=..., version=...)` and includes its routers. The request surface uses Pydantic JSON models and declares no FastAPI `Form`, `File`, `UploadFile`, `Query`, `Header`, `Cookie`, or `Body` parameter factories, and no `root_path`/`openapi_prefix`. Thus the 0.146 `root_path` constructor deprecation, 0.155 removal of deprecated `**extra` from parameter factories, and 0.162 omitted-boolean form behavior do not touch current declarations. The 0.151 JSON omitted-versus-null distinction is exercised by the captured preview request pair; the project's response and status are identical for omitted and explicit-null `profile_path` in both versions. The OpenAPI comparison normalizes only JSON object-key order; it removes and ignores no fields or arrays.

For a future authorized adoption, resolve and audit the full runtime plus `dev`/test set on every supported Python/platform target, keep MCP fixed during the FastAPI-only change, review the complete transitive changes, regenerate hash locks, then rerun the API/OpenAPI, job persistence/background lifecycle, CLI, MCP, and full-suite matrix. Only after a clean result should the project add an approved constraints/lock strategy and make a separate production dependency change. A constraints file would cap the current broad resolver range; a complete lock would be required for reproducible deployment. Do not treat the current declared lower/upper bounds as a certified version range. Under the SemVer rubric above, a future compatible dependency update may be patch-level only after qualification; a changed API contract, consumer migration, or persistence behavior requires the appropriate minor/major decision. FastAPI 0.162.0 is not adopted by this Issue.

The `dev` and `mcp` extras both declare `mcp>=1.28.1,<2.0.0`. The stdio server uses the qualified MCP 1.x `FastMCP` API; MCP 2.x must not be installed until it is separately qualified.

### MCP 1.28.1 to 1.30.0 qualification

**Conclusion: defer MCP `1.30.0` adoption** with FastAPI fixed at `0.139.2`: the latest R3 candidate full-suite run failed only `tests/test_site_skill_registry.py::test_cache_source_same_inode_rewrite_after_package_hash_fails_closed`; the executor-gateway failure was from R2, passed isolated baseline and candidate controls, was not reproduced in R3, and remains unattributed to MCP. Keep the result at defer until the registry test is deterministic, the earlier gateway failure is attributed and resolved, and a candidate full-suite replay passes. This records qualification evidence only; it does not change the project version, default runtime, or either extra's dependency bounds.

The qualification uses source commit `c119453726be53c0bfd30ca9f98e19567069fde8`, Python `3.12.14`, Linux/amd64, and `python:3.12.14-slim` digest `sha256:f77ac9e44ae96ef2c90b8053ea08c31f8be030f824196b0ae4db6d462c84e51f`. The build tools were `pip==25.0.1`, `setuptools==80.9.0`, and `wheel==0.45.1`. One source-built `web_listening-3.2.0-py3-none-any.whl` (SHA-256 `cd3bf730e3dbf0db5c565cf384e50012404d5805c87ccc192be8e15c3de6421e`) was installed in all six seed matrices and independently rebuilt environments; installed distribution metadata, imported `web_listening.__version__`, OpenAPI `info.version`, and PEP 610 `direct_url.json` archive hashes were checked. Rebuilding the source tree again produced byte-identical wheel entries but a different archive digest because the generated `.dist-info` ZIP timestamps changed; the qualification therefore records and reuses the one exact wheel artifact rather than claiming bit-for-bit wheel rebuilds.

The six complete third-party hash locks and seed snapshots cover baseline/candidate MCP versions across three install combinations: [1.28.1 base](docs/testing/fixtures/mcp-1.28.1-base-linux-amd64-py3.12.14.json), [1.28.1 dev](docs/testing/fixtures/mcp-1.28.1-dev-linux-amd64-py3.12.14.json), [1.28.1 mcp](docs/testing/fixtures/mcp-1.28.1-mcp-linux-amd64-py3.12.14.json), [1.30.0 base](docs/testing/fixtures/mcp-1.30.0-base-linux-amd64-py3.12.14.json), [1.30.0 dev](docs/testing/fixtures/mcp-1.30.0-dev-linux-amd64-py3.12.14.json), and [1.30.0 mcp](docs/testing/fixtures/mcp-1.30.0-mcp-linux-amd64-py3.12.14.json). Their `.lock` files pin every resolved third-party distribution to the selected wheel SHA-256. The separately built project wheel is identified by the hash above and installed with `--no-deps`, matching the existing FastAPI qualification method. To restore the qualified baseline, install `mcp-1.28.1-dev-linux-amd64-py3.12.14.lock` offline with `--require-hashes`, install the same `web_listening-3.2.0` wheel by its recorded SHA-256 with `--no-deps`, run `pip check`, then capture `--matrix baseline --combination dev` with the harness; that repeats API, CLI, and stdio smoke.

Here, `base` means the plain project wheel with no extras and contains no MCP package; it covers dependency metadata, API, and CLI only. The `dev` extra includes MCP plus test dependencies, while `mcp` includes the MCP runtime extra. Both installed wheel metadata records preserve `mcp>=1.28.1,<2.0.0`; `1.30.0` resolves in each, and no `2.x` package is present. For the same extra, the only package version difference between the two locks is MCP itself; in particular `pytest==9.2.0` and every non-MCP dependency match. The complete comparisons are [base](docs/testing/fixtures/mcp-1.28.1-to-1.30.0-base-comparison.json), [dev](docs/testing/fixtures/mcp-1.28.1-to-1.30.0-dev-comparison.json), and [mcp](docs/testing/fixtures/mcp-1.28.1-to-1.30.0-mcp-comparison.json). Each of the six locks was installed into a fresh environment and an independent second empty environment from its matching local wheelhouse. Every `pip check` passed and each second install reproduced the complete locked package set. The baseline `dev` rebuild is also the rollback check: its full MCP `1.28.1` lock passed `pip check` and repeated API, CLI, and stdio smoke.

The stdio harness uses the MCP SDK client and the installed `web-listening-mcp` server subprocess. It compares the full 11-tool inventory, input/output schemas, valid result envelopes, and invalid error envelopes; it also checks initialize/list-tools, EOF, exit code zero, and subprocess cleanup. For both MCP pins, the cancellation probe emits only `notifications/initialized`: after the local client task is cancelled, the original long-running `get_job(99999999)` handler remains running until transport EOF, when its `CancelledError` and completion markers are recorded. A separate follow-up call returns a structured response before EOF; that response is not treated as cancellation evidence. All 11 tools received a valid representative call and an invalid call. The child process itself records and verifies that `web_listening`, `web_listening.mcp.server`, `web_listening.mcp.tools`, and `web_listening.blocks.article_content` load from its venv `site-packages`, and that its installed `web-listening==3.2.0` PEP 610 wheel SHA matches the qualified wheel. Target-like operations use injected fixed offline service results or nonexistent local scope files; no public target request is made. The client negotiated MCP protocol `2025-11-25`; the server's reported version correctly follows the installed MCP package (`1.28.1` or `1.30.0`). A separate raw stdio request with a non-object `arguments` value returned JSON-RPC `-32602` for the no-argument catalog tool.

Across both MCP versions, all 27 API operations, the complete OpenAPI document, validation/error responses, and TestClient lifespan matched. CLI `--help` and `list-acquisition-tools --json` output matched, and repeated JSON output was byte-identical. The candidate focused suite passed `282` tests, including MCP server, package/version, API, CLI, contract/schema, and qualification fixtures.

Two initial full-suite attempts used a runner without Docker init and reported `3 failed, 3,092 passed, 7 skipped`; the two descendant-reaping tests passed in both MCP matrices when rerun with `--init`. An earlier init-enabled candidate run used an init-enabled runner, Python `3.12.14`, pytest `9.2.0`, MCP `1.30.0`, FastAPI `0.139.2`, and the exact installed project wheel; it completed with `1 failed, 3,096 passed, 7 skipped` and exit code 1. Its only failure was `tests/test_site_skill_registry.py::test_cache_source_same_inode_rewrite_after_package_hash_fails_closed`. An isolated run of that node failed in both candidate and baseline dev environments under the same source, pytest `9.2.0`, tools-only `PYTHONPATH`, init-enabled container, and ext4 volume. That run's preflight manifest binds it to source commit `c119453726be53c0bfd30ca9f98e19567069fde8`, installed-wheel SHA, package pins, 175 test/fixture input hashes, and the fresh runner ID. Product imports were verified in installed `site-packages` before and after focused validation. A prior init run that put the repository root on `PYTHONPATH` was discarded. The seven skips were: offline-by-default authorized live canary; opt-in BrowserAct runtime smoke; opt-in catalog canary; non-root POSIX unreadable-file capability; isolated CloakBrowser 0.5.8 runtime unavailable; delegated cgroup not writable; and Playwright 1.62.0 not installed. A still earlier 3,096-pass run predates the final cancellation capture and self-check update and is historical only. Full-suite results, exact failure, baseline node control, skip reasons, and preflight hashes are recorded in [the candidate suite fixture](docs/testing/fixtures/mcp-1.30.0-dev-full-suite.json). Requalify only after the same-inode test is deterministic, the executor-gateway interruption failure is attributed and resolved, and a clean candidate full-suite replay passes. This does not bump project version `3.2.0` or change the installed runtime or bounds.

The R2 corrected candidate replay used its frozen test/fixture inputs and exited 1: `2 failed, 3,095 passed, 7 skipped`. The failures were `tests/test_site_skill_registry.py::test_cache_source_same_inode_rewrite_after_package_hash_fails_closed` and `tests/test_executor_gateway.py::test_keyboard_interrupt_reaps_helper_and_target_before_reraising`. The executor-gateway node passed once in isolated candidate and baseline controls, but the full-run failure was not reproduced there; its attribution is pending and is not assigned to MCP. Evidence is in the external Issue #84 run directory: `r2-candidate-full-suite-corrected.log` (SHA-256 `a0a3733a9af1556b8cee6b329c012c3682d2d9c88b4ce861babd33b06f651ae8`), `r2-preflight-corrected-manifest.json` (`63385c55501a4c801e419d713df8fc74fad9ede33b2b783a72cefe9cff19e848`), and `r2-candidate-full-suite-result.json` (`b4766b9f37f861b716a75f47338bb9dc32a637606cf388a42be6b5737bef93b6`). The earlier single-failure, 3,096-pass run and its same-inode controls remain preserved as historical evidence.

The R3 wheel-provenance follow-up requires every seed and independent rebuild snapshot to record project version `3.2.0`, a well-formed selected wheel SHA-256, and the installed PEP 610 archive SHA-256. Compatibility now requires the selected and installed hashes to match and rebuilds to use the exact seed wheel identity. The focused Linux qualification suite passed `12` tests. Its single final candidate full-suite run used 561 preflight-hashed inputs and exited 1: `1 failed, 3,101 passed, 7 skipped`. The only failure was `tests/test_site_skill_registry.py::test_cache_source_same_inode_rewrite_after_package_hash_fails_closed`. The seven skip reasons remain the previously captured offline canaries, non-root permission check, optional CloakBrowser probe, unwritable delegated cgroup, and absent Playwright runtime. The R2 executor-gateway failure was not reproduced in this run; attribution remains pending. Keep DEFER until the same-inode test is deterministic, the prior gateway failure is attributed and resolved, and a clean candidate full-suite replay passes. External R3 evidence is under `C:\Users\ferry\AppData\Local\issue-to-merge\runs\web-listening-84-88-quick-20261027\issue-84\r3-wheel-provenance\`: full log SHA-256 `e0b289b48fa3d38fa2acb89d6c999f1802cc5550ea0600c391e53b5dc4fe87a7`, preflight manifest `1af39e81cba145c11d958fe292f21697c3d45c761e71f0011accfcd0736d036a`, and result manifest `84809c267b1fec0de10f19bd7e23ef3767ec21a277000f2544badaddc34143d5`. The post-run audit confirmed all 561 inputs were unchanged during the suite. No project dependency, production runtime, tool registration, or project version changed.

BrowserAct has an exact isolated inspection contract: it must run from a separate Python 3.12 tool environment, must not be added to project dependencies, and must pass `web-listening inspect-browseract --json` as version 1.0.6 with the expected advertised capabilities. Inspection executes only bounded version/runtime/help probes; the production executor and wrapper reject every target request before spawning BrowserAct. BrowserAct and CloakBrowser remain unsupported target-content readers. Playwright is supported only through the prepared governed path described below.

### BrowserAct 1.4.5 and 1.5.0 assessment

**Recommendation: observe.** Official [PyPI metadata for 1.0.6](https://pypi.org/project/browser-act-cli/1.0.6/), [1.4.5](https://pypi.org/project/browser-act-cli/1.4.5/), and [1.5.0](https://pypi.org/project/browser-act-cli/1.5.0/) requires exactly Python `==3.12.*` and lists the same four CPython 3.12 wheel platforms: macOS arm64, manylinux 2.17 x86_64/aarch64, and Windows x86_64. None publishes an sdist or PyPI provenance. Relative to 1.0.6, 1.4.5 adds `certifi>=2026.10.19`, replaces `opencv-python>=4.8.0,<4.11` with `opencv-python-headless==4.10.0.84`, raises `portalocker>=2.8.0` to `>=4.4.0`, and removes `structlog>=24.0.0`; all remaining declared requirements are unchanged. Version 1.5.0's declared dependency set matches 1.4.5, including the `structlog` omission. The PyPI descriptions are empty and provide no release-specific notes. These are packaging facts only: they establish no change to `--version`, the executable/shebang or isolated interpreter identity, help tokens, advertised capabilities, inspection JSON, or timeout and cleanup behavior. The existing fake-runtime offline tests check the current 1.0.6 contract and do not qualify either candidate.

There is no known defect in the current 1.0.6 inspection handshake and no evidenced gain tied to its probes, so a newer package version alone does not justify qualification. Reassess if the current 1.0.6 handshake reproducibly fails, official candidate-specific evidence ties a change to that failure or a concrete supported-platform need, or a separately authorized product request names a tool-only candidate. Until then, keep the exact 1.0.6 inspection contract; do not add a dual-version branch.

If a trigger warrants later qualification, create a separate task for one exact candidate and explicitly scoped platform(s). Use an isolated Python 3.12 tool environment with exact hashed wheel and dependency locks, outside project dependencies. Record and prove package, interpreter, module origin, executable/shebang or launcher, command, and `sys.prefix` identity in both the inspecting parent and actual stdio child. Exercise the real `inspect-browseract --json` command, exact help tokens, and the exact current capability set `{interactive_read, stealth_extract}`; candidate `--version` output must match the exact version pinned by the project inspection contract under evaluation (currently `1.0.6`). Verify stable `browseract-inspection.v1` JSON, unavailable/error outputs, bounded timeouts, nonzero or invalid output, and process-group cleanup. Verify every target URL request still fails closed before spawn and is never supplied to BrowserAct. Upgrade and rollback must restore the tool environment and its matching exact project inspection-version contract as a pair. These are future gates, not evidence that 1.4.5 or 1.5.0 has been tested or qualified.

### Playwright 1.64.1 candidate qualification

**Conclusion: defer.** The [candidate evidence](docs/testing/fixtures/playwright-1.64.1-qualification.win32-x86_64.json) records isolated research; the production browser extra, reader constant, catalog, and capture fixtures still require `1.62.0`. The existing 1.62 harness and evidence are retained. No public canary or shared/production browser-cache change was made.

The Windows AMD64 interpreter was exact CPython `3.12.14`, conda-forge build `hb12b558_1_cpython`, interpreter-package SHA-256 `2377e88d35f8da0d18d705d5deee08ab4e288d3d21013b15908e831ea9939c28`. This was a task-owned conda-forge build, not a python.org Windows installer: the official 3.12.14 release provides source archives only. The [complete interpreter runtime manifest](docs/testing/fixtures/playwright-1.64.1-python-conda-win-64.json) fixes every conda package URL/build/hash. Separate baseline and candidate venvs used that same interpreter and separate initially empty browser caches; no activation, host PATH, registry, or system long-path setting was changed.

The candidate is `playwright-1.64.1-py3-none-win_amd64.whl`, SHA-256 `5e240a79464434c9260957b9ef59a5808e02e96e3fcabdc717fd7485260b9730`, with `greenlet==3.5.6`, `pyee==14.0.0`, and `typing-extensions==4.16.0`. Chromium revision `1248`, build `156.0.8078.4`, was actually launched both headed (`chromium-1248/chrome-win64/chrome.exe`, SHA-256 `7f08161bbeb2853ffe1780a9ded4985087f52efb9725d7d8207aabdd42f7cfb9`) and headless (`chromium_headless_shell-1248/chrome-headless-shell-win64/chrome-headless-shell.exe`, SHA-256 `f77d8e27c8db1e4ac0399459a00e0c97bb9417adc393474cabaffebe2314ecb0`). Runtime build, observed process executable paths, installed wheel bytes, and PEP 610 archive hashes were verified. Full third-party wheel locks are supplied for [Windows baseline](docs/testing/fixtures/playwright-1.64.1-baseline-windows-amd64-py3.12.14.lock), [Windows candidate](docs/testing/fixtures/playwright-1.64.1-candidate-windows-amd64-py3.12.14.lock), and the [Linux candidate suite](docs/testing/fixtures/playwright-1.64.1-candidate-linux-amd64-py3.12.14.lock).

The [relative candidate patch](docs/testing/fixtures/playwright-1.64.1-candidate.patch), SHA-256 `d80ad4671005b538f643554225fbf389226e3137f1ed4598c89efac0de7aec0d`, changes only a separate snapshot's strict reader version check and its adapted reader tests. Baseline source is `7813d43a3810a160a3eb3f4c9cabcbd6cb3dd2a7`. Snapshot manifests hash every copied input and reject reader/patch drift. Each platform's candidate project wheel was built from that snapshot and installed by wheel with its own recorded SHA-256/PEP 610 identity; candidate and baseline project wheels are separate artifacts.

On Windows, the final adapted reader plus candidate harness suite passed `86` tests with **zero skips**. Ordinary governed main-document/redirect bytes, inline JavaScript, blocked external subresources, all three supported `wait_until` modes, and real empty/blocked DOM were exercised. Separate real headed/headless lifecycle probes covered navigation/startup timeout, cancellation, missing/corrupt binary and launch failures; teardown recorded page/context/browser close events, driver stop, owned temporary removal, and zero remaining owned processes. Injected close-failure tests independently exercised later cleanup attempts. These passing harness assertions do not mean every real browser case completed: the required governed WebSocket case exceeded an external 25-second deadline on **both** 1.62.0 and 1.64.1. Its independent loopback server observed zero WebSocket target reads, but reader cleanup did not finish. Only the exact child process tree was terminated. The harness classifies that observed failure as `defer`; it never counts forced termination as natural reader cleanup or adoption. The shared failure does not establish a candidate-only regression.

The Windows access/staged/article-content/CLI/API/MCP regression selection was not clean: both pins produced the same `68 failed, 530 passed, 1 skipped`, with no candidate-only failing node IDs. Representative shared failures use unavailable Windows `os.O_DIRECTORY`/`os.O_NOFOLLOW`; the skip was the non-root POSIX unreadable-file check, not a required browser case. Matching failures do not make that regression set pass. Separately, both installed environments passed `pip check`, CLI help, and byte-identical repeated catalog JSON. Switching back to the baseline code wheel, exact `playwright==1.62.0`, and its revision `1234` cache passed the actual governed-reader smoke and regenerated the unchanged old canonical qualification result.

Linux/amd64 was used for offline regression, **not added as a browser-qualified platform**. The exact `python:3.12.14-slim` image digest was `sha256:f77ac9e44ae96ef2c90b8053ea08c31f8be030f824196b0ae4db6d462c84e51f`, with `docker --init`, a unique ext4 named volume, a baseline Git-bundle clone plus frozen candidate overlay, explicit pytest basetemp, `python -P`, `--import-mode=importlib`, and cleared pytest `pythonpath`. Only the development `tools` namespace was given a source lookup path. The same pytest process verified the installed project/Playwright wheel bytes, import under `site-packages`, exact versions and PEP 610 hashes before running; it retained the installed project import afterward. It did not persist a hook-time `sys.path`/configuration observation after pytest configuration/collection, so that temporal provenance check remains an evidence limit.

Linux focused regression passed `725` tests with one non-root permissions skip. The initial frozen full offline suite exited `1`: **1 failed, 3,133 passed, 6 skipped**. Its sole failure was `tests/test_site_skill_registry.py::test_cache_source_same_inode_rewrite_after_package_hash_fails_closed`; it was neither fixed nor retried to obtain a green result. The six skips were the existing opt-in live canaries, non-root permission check, optional CloakBrowser probe, and unwritable delegated cgroup. No required Playwright case was skipped. All `569` frozen input hashes stayed unchanged. The full-run project wheel SHA-256 was `e25146f309610efdf29eda3015b2a0e74e87a18d4cf7ee749af6286e60db44d8`; preflight manifest SHA-256 `0ad3b77d0dc65b56a0aa18898684cbc64522604fb39f0dbf685ceb1c069f98e2`; full log SHA-256 `927c112e1ee9f9eb9c099f2d4db15979d5808342d832f82c1b928ff12577ff70`. The registry module and failing test are unchanged from the prior #84 baseline/candidate exact-node controls (Git blobs `3fb52ce8d419dca2d10390b272cc638ce3c1087f` and `8f020f29d70777a8297e49511fee7291b283f611`); both earlier controls also failed this node. This run adds no candidate-specific attribution. Raw commands, failures, wheel provenance, process observations, frozen manifests, and cleanup evidence are retained under `C:\Users\ferry\AppData\Local\issue-to-merge\runs\web-listening-84-88-quick-20261027\issue-86\evidence\worker\`.

A scoped `.gitattributes` rule now forces LF for the checksum-bound candidate result JSON on normal Windows checkout. A real Git `core.autocrlf=true` checkout-filter replay reproduced the former CRLF checksum failure (validator exit 2), then preserved the original result SHA-256 `4f9a08cc6b9230e375ac39746320c2b75a9f56c28a0a9da50384b0c160559335` with the rule (validator exit 0; focused fixture test passed). No fixture/harness/test/patch byte changed. Because `.gitattributes` was a frozen input, a separate authorized candidate full run was performed after a new 569-input preflight: only `.gitattributes` differed from the initial run; all 569 inputs stayed unchanged during the rerun. It again exited 1 with **1 failed, 3,133 passed, 6 skipped**, the same registry test as its sole failure. No baseline full or extra standalone WebSocket probe was run; the complete suite included its unchanged bounded WebSocket case, again recording DEFER. New full log SHA-256 `39c2f4c2d4ea10bff0f6e202b663a11bdb36ceb1dfdd0e216ae7748e94bda964`, preflight SHA-256 `b75c8eefbe5852f9c08ba8702d294d7e714ea9406e576c7aebd9dae4ed72f650`; old evidence is retained. Details are under the external evidence root's `r1-f1/`.

The frozen execution copies of the three lock files and interpreter manifest use CRLF line endings; their raw-file digests identify those preserved execution inputs. Git text normalization may yield LF checkout bytes while retaining every package/wheel pin and SHA. Keep the archived raw inputs when reproducing a file-level digest.

For a repeat, download and SHA-verify the interpreter packages from the manifest into a new owned prefix, create two fresh venvs, and install the corresponding complete third-party hash lock. Then reinstall each selected local Playwright wheel with `--no-deps --force-reinstall` so its PEP 610 archive digest is available. Keep the old code wheel/cache for baseline; build a separate project wheel from the candidate snapshot and install it with `--no-deps`. Use a short task-owned path/junction for Windows browser/profile files; the long evidence path caused recorded `spawn UNKNOWN`/`ENAMETOOLONG` setup failures before the corrected run. Never resolve this by changing shared caches or system policy. From the unmodified source checkout:

```powershell
python tools/qualify_playwright_1_64.py --validate-result docs/testing/fixtures/playwright-1.64.1-qualification.win32-x86_64.json
python tools/qualify_playwright_1_64.py --snapshot C:/owned/new-candidate-source --manifest C:/owned/candidate-source.json
python tools/qualify_playwright_1_64.py --wheel C:/owned/wheels/playwright-1.64.1-py3-none-win_amd64.whl --browser-cache C:/owned/candidate-cache --probe-output C:/owned/lifecycle.json
# In the separately installed candidate environment/snapshot, run all required cases:
python -m pytest tests/test_governed_browser_reader.py tests/test_playwright_1_64_qualification.py
```

Resume adoption only after the shared WebSocket completion/cleanup limitation is resolved through a separately scoped reader change or attributed with new evidence, the registry full-suite failure has a deterministic result, the provenance observation is complete, and a fresh independently reviewed matrix is clean. macOS, Windows ARM64, Linux browser qualification, and other Python builds remain unqualified. A future adoption must keep the pyproject browser pin, reader runtime constant, tool catalog/fixtures, and documentation consistent. A compatible dependency-only adoption may be patch-level after those gates pass; this research changes no release/version. Rollback binds the old project code wheel, package/dependency lock, revision `1234` owned cache, and reviewed profile together. For behavioral rollback select a reviewed `web_http` recipe and re-plan scope; remove only the exact qualification environment/cache/junction whose ownership is recorded.

### Playwright 1.62.0 qualification

**Conclusion: adopt.** The committed, canonical [Windows AMD64 evidence](docs/testing/fixtures/playwright-1.62.0-qualification.win32-x86_64.json) was produced in an isolated Python 3.12.14 environment, matching the project's supported Python range at that time. The evidence qualifies only the exact package/browser pair for that platform; it does not itself grant runtime read authority or authorize a production cache install. Version 3.2 separately adopts that pair behind the compiled-plan gateway boundary. No public live canary was run.

The exact evidence is Playwright `1.62.0`, wheel `playwright-1.62.0-py3-none-win_amd64.whl` (`92c0d98ed04eb35af557b709875edba415b1f548bdb22ddb5bb3e1e6c835c2f1`), resolved `greenlet==3.5.5`, `pyee==13.0.1`, and `typing-extensions==4.16.0`. Its matching Chromium artifacts are Playwright revision `1234`, Chrome for Testing `151.0.7922.34` at `chromium-1234/chrome-win64/chrome.exe` (SHA-256 `409805a16d6416087e6b2f778df1cf8f7bbb267d6b99f6b5bb0a618eace234f2`), and the headless runtime actually launched by the harness at `chromium_headless_shell-1234/chrome-headless-shell-win64/chrome-headless-shell.exe` (SHA-256 `ce4635cd0e5dc0e21494542a701f347e91c1f1d821970578d97ed8df4ced50ef`). The fixture carries its own canonical SHA-256 and rejects identity tampering in the focused tests.

The qualification harness starts only a loopback HTTP server. It records launch, context/page creation, a redirect, JavaScript-rendered HTML, status, navigation timeout, asyncio cancellation, missing/corrupt-binary and launch-failure handling, close-failure handling, and post-close process/temp checks. Re-run the committed-result validator without a browser:

```powershell
py -3.12 tools\qualify_playwright_1_62.py --validate-result docs\testing\fixtures\playwright-1.62.0-qualification.win32-x86_64.json
```

For a real repeat of the named evidence scope, create a new temporary root, install exactly `playwright==1.62.0` into an isolated Python 3.12.14 environment, set `PLAYWRIGHT_BROWSERS_PATH` to that root's `browsers` directory for browser installation, and supply the downloaded wheel with `--wheel` (the harness binds its selected `--browser-cache` itself):

```powershell
$qualRoot = Join-Path $env:TEMP "web-listening-pw162-repeat"
$hadPlaywrightBrowsersPath = Test-Path Env:PLAYWRIGHT_BROWSERS_PATH
$previousPlaywrightBrowsersPath = $env:PLAYWRIGHT_BROWSERS_PATH
py -3.12 -m venv $qualRoot\venv
& $qualRoot\venv\Scripts\python.exe -m pip download --no-deps --no-cache-dir --only-binary=:all: playwright==1.62.0 --dest $qualRoot\wheel
& $qualRoot\venv\Scripts\python.exe -m pip install --no-cache-dir $qualRoot\wheel\playwright-1.62.0-py3-none-win_amd64.whl "greenlet==3.5.5" "pyee==13.0.1" "typing-extensions==4.16.0"
$env:PLAYWRIGHT_BROWSERS_PATH = "$qualRoot\browsers"
& $qualRoot\venv\Scripts\python.exe -m playwright install chromium
& $qualRoot\venv\Scripts\python.exe tools\qualify_playwright_1_62.py --wheel $qualRoot\wheel\playwright-1.62.0-py3-none-win_amd64.whl --browser-cache $env:PLAYWRIGHT_BROWSERS_PATH --write $qualRoot\result.json
Compare-Object (Get-Content -Raw $qualRoot\result.json) (Get-Content -Raw docs\testing\fixtures\playwright-1.62.0-qualification.win32-x86_64.json)
```

`Compare-Object` must produce no output for this exact Windows AMD64/Python 3.12.14 scope. Every additional platform needs its own platform-specific evidence. Never point either command at the production Playwright cache.

The upstream 1.62 release pairs this browser build and adds JavaScript/Node `AbortSignal` cancellation. The Python 1.62 `Page.goto` signature still exposes timeout/wait-until/referer rather than `signal`, so the 3.2 adapter defines its own stable Python cancellation boundary. It keeps the package and browser artifacts together, closes page/context/browser/driver and its owned temporary directory on every path, consumes only governed gateway bytes, and preserves the disabled wrapper/direct-reader behavior. The 1.62 release notes also confirm that headless execution uses Chrome Headless Shell while headed execution uses Chrome for Testing. See the [upstream 1.62 release notes](https://playwright.dev/docs/release-notes).

### Governed browser reader enablement and rollback

Add the browser extra in the intended project environment. `--inexact` keeps other installed tools such as MCP and pytest. Install the browser binary separately:

```powershell
uv sync --locked --inexact --extra browser
uv run --no-sync playwright install chromium
```

The second command is an explicit operator action and must use the cache chosen for that environment. A capture is enabled only when a reviewed scope resolves a Site Skill recipe whose compiled executor is `browser_rendered`. The staged compiler then seals the exact plan step and gateway into the adapter. A URL, `fetch_mode`, ordinary config, acquisition probe, qualification fixture, or installed browser cannot prepare that authority. The browser never follows the target network itself: the gateway performs the main-document request and all redirects, then the adapter fulfills the final navigation from those bounded bytes and aborts subresources.

For immediate behavioral rollback, change the reviewed Site Skill/profile selection back to a `web_http` recipe and rerun scope planning; direct and fallback browser paths remain disabled. To remove the optional runtime, uninstall `playwright` only from the environment where it was added. Remove a browser cache only when its exact path and ownership are known; do not delete a shared or production cache.

If a later isolated qualification must be rolled back, remove only the isolated environment and its paired browser cache:

```powershell
& $qualRoot\venv\Scripts\python.exe -m pip uninstall -y playwright pyee greenlet typing-extensions
Remove-Item -LiteralPath $qualRoot\browsers -Recurse -Force
Remove-Item -LiteralPath $qualRoot\venv -Recurse -Force
if ($hadPlaywrightBrowsersPath) {
    $env:PLAYWRIGHT_BROWSERS_PATH = $previousPlaywrightBrowsersPath
} else {
    Remove-Item Env:PLAYWRIGHT_BROWSERS_PATH -ErrorAction SilentlyContinue
}
```

`$qualRoot` must be the exact temporary qualification root, never `%LOCALAPPDATA%\ms-playwright` or another production cache.

### CloakBrowser 0.5.8 qualification

**Conclusion: defer.** The canonical [Windows AMD64 evidence](docs/testing/fixtures/cloakbrowser-0.5.8-qualification.win32-x86_64.json) was produced in an isolated Python 3.12.14 environment without a license environment variable or cache key file. It records wheel `cloakbrowser-0.5.8-py3-none-any.whl` (SHA-256 `408e360962298757ef5cce4b0dcda91cee0da8387c9e2b92aab33504eaa4dce6`) and the exact resolved set `anyio==4.15.0`, `certifi==2026.7.22`, `cffi==2.1.1`, `cryptography==50.0.1`, `greenlet==3.5.5`, `h11==0.16.0`, `httpcore==1.0.9`, `httpx==0.28.1`, `idna==3.19`, `playwright==1.62.0`, `pycparser==3.0`, `pyee==13.0.1`, and `typing-extensions==4.16.0`. The package identity is also available from [PyPI](https://pypi.org/project/cloakbrowser/0.5.8/) and the wrapper surface from the [upstream v0.5.8 release](https://github.com/CloakHQ/CloakBrowser/releases/tag/v0.5.8).

Stable and Preview remain separate evidence. On 2026-09-05, the vendor channel resolver returned Stable `151.0.7922.108.3` and Preview `151.0.7922.108.6` for `windows-x64`; that date-stamped observation is distinct from the fixture's fixed `browser_version` pins. Offline validation uses the fixed pins and embedded signed-manifest snapshots, so later resolver drift cannot change the result. The Stable archive is `cloakbrowser-windows-x64.zip` with signed SHA-256 `5e03b7abab14d44f2f55368a888378ddca9eefadb08c08b6c28610aec580ab3a`, expected executable `chromium-151.0.7922.108.3-pro/chrome.exe`; Preview uses archive SHA-256 `5bd3951f470fff79998a437a139e3e8d68478bc2663402aca1666faf4eadac37`, expected executable `chromium-151.0.7922.108.6-pro/chrome.exe`. The paid archives returned no authorized bytes without a key, so neither executable was present and no honest executable SHA-256 could be recorded.

The harness proves that a missing key uses the hard-coded unlicensed/free build `146.0.7680.177.5`, a synthetic invalid key falls through to an unlicensed path, and the free-plan branch deliberately drops a requested exact version before binary resolution. None of those paths qualifies the keyed Stable/Preview pair. It also deterministically covers missing, corrupt, and directory binary paths, prevents canonical first-run download, maps launch failure, rejects a challenge page as content success, continues teardown after close failure, preserves cancellation and `BaseException`, and verifies task-owned temporary/process cleanup. No license value is read into the result, printed, or persisted.

The required real loopback lifecycle—launch, `new_page`, `goto`, rendered content, status, final URL, content access, close, navigation timeout, and cancellation—was not run because no task-scoped paid license or keyed executable was available. No public canary was authorized or used. The minimum future qualification surface is exactly `headless=true`, `locale=en-US`, `timezone=America/New_York`, and `humanize=true`. Proxy, geo-IP, frames, extensions, CAPTCHA bypass, login, and session persistence remain boundary-only. This qualification neither implements #68 nor enables any production reader; the existing fallback order, HTTP reader, ordinary Playwright reader, dependency bounds, caches, CLI/API/MCP contracts, and scheduled work remain unchanged.

Validate the self-digesting, recursively closed fixture offline (no CloakBrowser install or browser is required):

```powershell
py -3.12 tools\qualify_cloakbrowser_0_5_8.py --validate-result docs\testing\fixtures\cloakbrowser-0.5.8-qualification.win32-x86_64.json
```

To reproduce this exact `defer` evidence, use a new isolated root and a clean cache. This deliberately does not download a browser or point at `%USERPROFILE%\.cloakbrowser`:

```powershell
$qualRoot = Join-Path $env:TEMP "web-listening-cloakbrowser-058-repeat"
$hadCloakLicense = Test-Path Env:CLOAKBROWSER_LICENSE_KEY
$previousCloakLicense = $null
if ($hadCloakLicense) {
    throw "Use a fresh shell without CLOAKBROWSER_LICENSE_KEY; the qualification will not read it."
}
py -3.12 -m venv $qualRoot\venv
& $qualRoot\venv\Scripts\python.exe -m pip download --no-deps --no-cache-dir --only-binary=:all: cloakbrowser==0.5.8 --dest $qualRoot\wheel
& $qualRoot\venv\Scripts\python.exe -m pip install --no-cache-dir $qualRoot\wheel\cloakbrowser-0.5.8-py3-none-any.whl "anyio==4.15.0" "certifi==2026.7.22" "cffi==2.1.1" "cryptography==50.0.1" "greenlet==3.5.5" "h11==0.16.0" "httpcore==1.0.9" "httpx==0.28.1" "idna==3.19" "playwright==1.62.0" "pycparser==3.0" "pyee==13.0.1" "typing-extensions==4.16.0"
New-Item -ItemType Directory -Path $qualRoot\browser-cache
Remove-Item Env:CLOAKBROWSER_LICENSE_KEY -ErrorAction SilentlyContinue
& $qualRoot\venv\Scripts\python.exe tools\qualify_cloakbrowser_0_5_8.py --wheel $qualRoot\wheel\cloakbrowser-0.5.8-py3-none-any.whl --browser-cache $qualRoot\browser-cache --write $qualRoot\result.json
Compare-Object (Get-Content -Raw $qualRoot\result.json) (Get-Content -Raw docs\testing\fixtures\cloakbrowser-0.5.8-qualification.win32-x86_64.json)
```

`Compare-Object` must produce no output for this exact platform. A future `adopt` decision requires a separately authorized paid-key run, both exact pinned executables preinstalled in the isolated cache, their executable SHA-256 values, the complete loopback lifecycle and failure paths, and clean teardown for each channel. Each additional platform needs its own evidence.

For any future authorized paid-key run, capture the caller's process-level license-variable state before the workflow sets, replaces, or removes it. Keep the saved value only in the same PowerShell process and never print or persist it:

```powershell
$hadCloakLicense = Test-Path Env:CLOAKBROWSER_LICENSE_KEY
$previousCloakLicense = if ($hadCloakLicense) {
    $env:CLOAKBROWSER_LICENSE_KEY
} else {
    $null
}
```

Rollback is paired to wrapper, channel, and binary. For the current deferred run, uninstall the exact wrapper/dependencies and remove only `$qualRoot\browser-cache` and `$qualRoot\venv`. If a future authorized run installs the named keyed builds, first remove exactly `$qualRoot\browser-cache\chromium-151.0.7922.108.3-pro` and `$qualRoot\browser-cache\chromium-151.0.7922.108.6-pro`, then uninstall the same pinned wrapper/dependencies and remove the isolated environment. Finally restore the caller's license-variable state without printing it:

```powershell
& $qualRoot\venv\Scripts\python.exe -m pip uninstall -y cloakbrowser anyio certifi cffi cryptography greenlet h11 httpcore httpx idna playwright pycparser pyee typing-extensions
Remove-Item -LiteralPath $qualRoot\browser-cache -Recurse -Force
Remove-Item -LiteralPath $qualRoot\venv -Recurse -Force
if ($hadCloakLicense) {
    $env:CLOAKBROWSER_LICENSE_KEY = $previousCloakLicense
} else {
    Remove-Item Env:CLOAKBROWSER_LICENSE_KEY -ErrorAction SilentlyContinue
}
```

Never use the production CloakBrowser cache for qualification or rollback. The fixture supports exactly one conclusion, `defer`, with SHA-256 `a5b8256b3f797395048f0fd107f60c73b489983dbc9bbcae95ea6c4857ccdd72`.

### CloakBrowser 0.6.4 dependency and restart assessment

**Recommendation: keep the optional `cloakbrowser` extra declaration at `cloakbrowser>=0.3.26` as unqualified metadata for a future, separately authorized task; it enables no current CloakBrowser target-read or probe workflow.** The disabled reader does not require or use the extra, and normal project use does not require it. Installing the Python extra does not itself download or run the browser. The [upstream wrapper README](https://github.com/CloakHQ/CloakBrowser/blob/main/README.md) says the binary may be downloaded on first launch, so any future probe/launch requires a separate authorization and applicable license. The production CloakBrowser reader remains disabled and rejects before importing the optional package. The independent `browser` extra pins `playwright==1.62.0`; CloakBrowser 0.6.4 declares `playwright>=1.53`, which does not qualify any Playwright version for this project. Keeping the declaration leaves current metadata unchanged; removing it would remove only the named install option, since no current target-read or probe workflow uses it. Pinning it would imply a qualification decision not supported here. The broad lower bound still permits resolver drift; this documentation change does not prevent it. The prior 0.5.8 qualification remains **defer** as recorded above.

The following public observations were recorded on **2026-10-28 09:40 UTC**. They do not identify a project-qualified package/browser pair.

| Evidence | Observation | Limits |
|---|---|---|
| Wrapper source/package | [PyPI 0.6.4 JSON](https://pypi.org/pypi/cloakbrowser/0.6.4/json) identifies CloakHQ, upload time `2026-10-23T20:06:59Z`, wrapper MIT, Python `>=3.9`, and declared dependencies `cryptography>=41.0`, `httpx>=0.24`, `playwright>=1.53`. | Wheel `cloakbrowser-0.6.4-py3-none-any.whl`, SHA-256 `d6d0f988275f20acb1bdc1efa2d4779f46cbcf591269046a28a9b25769cb004f`; PyPI reports `has_sig=false`. Source archive `cloakbrowser-0.6.4.tar.gz`, SHA-256 `88773949a1df8a51dd2eb4da79105cd8c76279646fc26233ed820133bdbbb29f`. These identify wrapper distributions, not a browser executable. |
| Resolver Stable, Windows host | At 09:40 UTC, the no-credential resolver returned `150.0.7871.114.3`. | The response did not identify platform, executable path/hash, archive, wrapper pairing, signature, or license. Do not generalize this result to another platform. |
| Resolver Preview, Windows host | At 09:40 UTC, Preview returned `150.0.7871.114.3`, with `requested_channel=preview`, `resolved_channel=stable`, and `fallback=true`. | Preview fell back to Stable; no distinct Preview build was observed. The response supplied no platform or executable identity. |
| Published Stable release inventory | The [official releases page](https://github.com/CloakHQ/CloakBrowser/releases), inspected 2026-10-28, describes wrapper 0.6.4 as current and lists these Stable builds and archives. | These page observations are not a downloaded or independently verified binary pairing. Published hashes/signature files have not been independently checked here; executable hashes are unknown. |

| Platform | Published Stable build | Stable archive and published SHA-256 | Preview build/archive/hash |
|---|---|---|---|
| Linux x64 | Chromium `155.0.8059.39.2` | `cloakbrowser-linux-x64.tar.gz` — `d54521088fd2ca0a6584c490c7ce43d02d6e1190013a759517632d9b7d0a1c0d` | Unknown; no platform-specific Preview release identified |
| Linux ARM64 | Chromium `155.0.8059.39.2` | `cloakbrowser-linux-arm64.tar.gz` — `f9a2e4666de97f98e3bfdb5d96f9c3c32ae2aa09573b811226a3ddbad1f08430` | Unknown; no platform-specific Preview release identified |
| Windows x64 | Chromium `155.0.8059.39.1` | `cloakbrowser-windows-x64.zip` — `3cd304226e0c75699368144428d07b3bff1c2b387951310f3f94b6e7dfd650b0` | Unknown; no platform-specific Preview release identified |
| macOS ARM64 | Chromium `155.0.8059.39.1` | `cloakbrowser-darwin-arm64.tar.gz` — `d13481c2d69e188e5f2ef12cd0a5403fe1634fe78f94b3c7b3e0086f79ae8473` | Unknown; no platform-specific Preview release identified |
| macOS x64 | Chromium `155.0.8059.39.1` | `cloakbrowser-darwin-x64.tar.gz` — `ebc078e492ad2d730cbad368e8ef0185b98aa2185998cf1b4c77a3f288231dac` | Unknown; no platform-specific Preview release identified |

No channel-specific Preview build was identified for any listed platform. The generic no-credential Windows-host Preview resolver observation above is not mapped to Windows x64 or any other platform. The release page reports signed tags and `SHA256SUMS`/`SHA256SUMS.sig`, but no signature verification was performed. Exact resolver-to-platform/build pairing, verified package/build pairing, executable identity/hash, and task-specific license entitlement remain unknown. The upstream README says its latest build is free with a GitHub sign-in for one concurrent session, while the [Binary License](https://github.com/CloakHQ/CloakBrowser/blob/main/BINARY-LICENSE.md) says downloading and using the currently listed latest-major binary requires an active paid subscription. These public statements coexist; this assessment cannot determine entitlement for a fixed qualification build and does not assume a free key covers it. The wrapper's MIT metadata does not grant rights to the separately licensed browser. No archive, executable, license secret, or browser was downloaded or used for these observations.

#### Restart gate and handoff

A future qualification needs a separate, explicitly authorized task and must record all of the following before any reader change:

1. Confirm a task-specific license that applies to the exact build, channel, platform, identity, and intended use; do not read or print a pre-existing license secret as part of this documentation workflow.
2. Record exact wrapper version/wheel filename/hash, requested and resolved channel, platform/architecture, browser build and executable path/identity, and independently verifiable archive and executable hashes plus signature verification. If any identity or verification is unavailable, keep it unknown and stop qualification.
3. Use a task-owned isolated environment and cache. Do not use or delete a shared or production cache.
4. With separate authorization, run loopback-only success, timeout, cancellation, close-failure, and cleanup cases; record each result independently. No public target is needed.
5. Prove that the disabled production reader still rejects before package import or launch and that any future supported reader routes every target read through the exact governed gateway. A successful probe alone does not grant reader authority.
6. Only after evidence and independent review, decide whether to change the dependency/reader contract in a separate implementation task. Pair any adoption rollback across project code/configuration and the exact wrapper, channel, browser build, and task-owned environment/cache.

To prepare a later, separately authorized qualification workspace on Windows, use a unique task-owned directory and inspect it before installing anything:

```powershell
$taskId = [guid]::NewGuid().ToString('N')
$qualRoot = Join-Path $env:TEMP "web-listening-cloakbrowser-064-$taskId"
if (Test-Path -LiteralPath $qualRoot) {
    throw "Task workspace already exists; choose a new task ID."
}
New-Item -ItemType Directory -Path $qualRoot -ErrorAction Stop
py -3.12 -m venv (Join-Path $qualRoot 'venv')
New-Item -ItemType Directory -Path (Join-Path $qualRoot 'browser-cache')
Set-Content -LiteralPath (Join-Path $qualRoot 'workspace-path.txt') -Value $qualRoot
Get-Item -LiteralPath $qualRoot
```

The generated UUID makes the directory name valid on Windows; `New-Item -ErrorAction Stop` fails on a collision instead of reusing existing state. Keep `workspace-path.txt` and copy its exact value into the later task's evidence report so rollback targets the same owned root. The later task must first confirm license scope and independently verify exact package/archive/signature evidence before adding explicit pinned artifacts to this environment and cache. Then run its loopback-only qualification and gateway-boundary checks. Rollback may remove only that task's `browser-cache` and `venv` after confirming their exact paths; never remove a shared cache. For a future adoption, revert the paired project code/config and wrapper/build in the same rollback record. This assessment preserves the disabled reader and does not qualify 0.6.4 or prevent dependency resolution drift.

### Semantic-version decision rubric

- **Patch (`1.0.x`)**: backward-compatible bug, security, documentation, or packaging correction; no intended contract or workflow expansion.
- **Minor (`1.x.0`)**: backward-compatible capability, command/field/tool addition, optional integration, or additive schema evolution.
- **Major (`x.0.0`)**: incompatible CLI/API/MCP/schema/artifact/storage behavior, changed authority semantics, removed supported behavior, or a runtime/dependency change that requires consumer migration.

Dependency qualification can trigger any level: use patch only when the supported contract is unchanged, minor for additive newly supported runtime capability, and major when consumers or persisted artifacts must migrate.

Issue #49 was an additive contract and offline-CLI capability, advancing the project from 1.1.0 to **1.2.0** while deliberately leaving execution authority unchanged. It established that the complete runtime migration changes authority semantics and therefore requires **2.0.0** under this rubric.

Issue #48 is another additive contract and offline-CLI capability, so it advances the project from 1.2.0 to **1.3.0**. It publishes canonical producer bytes only; the later runtime/storage producer work remains separately gated under Issues #52–#54.

Issue #50 added a shared caller-independent gateway core without migrating supported read paths or changing execution authority, advancing the project from 1.3.0 to **1.4.0** and reserving the runtime migration for a Major release.

Issue #51 migrates supported crawler, sitemap/feed, document/attachment, candidate re-entry, scoped CLI/API/MCP, and legacy execution boundaries to the unified gateway or explicitly disables them. It changes execution authority and removes supported direct-read behavior, so the project advances from 1.4.0 to **2.0.0**. No acquisition-manifest storage, AI InfoSearch database, or default/admin override is included.

Issue #52 changes durable content behavior from mutable same-URL document state to an immutable blob/version/observation/lineage contract. Although its tables are added without destructively migrating legacy rows, consumers adopting the new store must use portable URIs, distinguish blob/version/observation identities, and stop relying on same-URL overwrite semantics. That is incompatible artifact/storage behavior under the rubric, so the project advances from 2.0.0 to **3.0.0**. Crawler/search orchestration and acquisition-manifest production remain out of scope.

Issue #53 adds versioned Agentic rules, candidate exploration, and durable parent/child/read-observation state without changing the existing staged CLI, access authority, immutable identity, or storage contract. It is a backward-compatible capability and additive schema evolution, so the project advances from 3.0.0 to **3.1.0**. Final acquisition-manifest production and downstream classification/index/ready work remain separately gated.

Issue #69 adds an optional, compiled-plan-bound `browser_rendered` reader without changing the HTTP reader, storage contract, fallback order, or direct-reader boundary. It is a backward-compatible optional capability under the rubric, so the project advances from 3.1.0 to **3.2.0**.

PR #96 adds five explicit one-off exploration commands without changing the formal scope authority or the immutable storage contract. It is an additive capability to 3.2.0 under this rubric, so the project advances to **3.3.0**.

### Weekly review policy

Once each week, maintainers review the project version, supported Python range, resolved project-environment versions, optional-runtime observations, upstream security/release notes, and available latest versions. Record whether each change is **observe**, **qualify**, **adopt**, **defer**, or **reject**. Adoption requires the qualification gates above and an explicit SemVer decision; the weekly review does not automatically modify dependency bounds.

## Validation

From the project environment:

```bash
python -m pytest tests -q
python tools/validate_real_sites.py
python tools/run_dev_regression.py
python tools/run_smoke_site_catalog.py --report-only
python tools/run_tree_catalog_validation.py
python tools/run_agent_rescue_validation.py
web-listening --help
```

Network/live catalog commands should be run only in an authorized environment. Contract and package checks should use the committed fixtures and offline test suite first.

## Documentation and archive policy

This root `README.md` is the sole active human-facing product document. Executable Markdown assets (`AGENTS.md`, `.codex/**/SKILL.md`, `skills/**/SKILL.md`, and packaged Site Skill `SKILL.md` files) remain active as runtime/agent instructions, not parallel product documentation. Machine-readable fixtures under `docs/testing/fixtures/` remain active contracts/examples.

Historical designs, plans, reports, contract prose, and operations notes are retained under `docs/archive/` for provenance only. They may contain superseded paths, versions, limitations, or future-phase language and are not current authority. The prior April roadmap history remains unchanged under `docs/archive/2026-04-roadmap-history/`; the final consolidation snapshot is under `docs/archive/2026-07-readme-consolidation/`. New product guidance must update this README rather than create another active prose document under `docs/`.
