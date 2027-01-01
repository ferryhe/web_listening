# Project Agent Boundary: web_listening

## Identity

- Project: `web_listening`
- Remote: `https://github.com/ferryhe/web_listening`
- Worker role: 数据采集/网站监听 CLI，负责 discover -> classify -> scope -> bootstrap/run -> report/export manifest。

## Project Boundary

1. Keep project changes inside the active `web_listening` checkout or its assigned worktree.
2. Do not read, edit, or infer requirements from sibling repositories unless the current task explicitly names them.
3. Do not copy secrets, local `.env` files, generated credentials, generated data artifacts, or unreviewed artifacts between projects.
4. Keep changes narrow and project-scoped. For cross-project contracts, edit only this repo's side unless the task explicitly covers multiple repos.
5. Before editing, run `git status --short --branch` and identify unrelated local changes.

## Development workflow

Follow the user's global development instructions and the locally installed `issue-to-merge` skill. Keep shared development, review and delivery rules in those sources. This file covers only repository-specific requirements.

Use the full `issue-to-merge` workflow for named GitHub Issues when the user authorizes delivery through merge. For other requests, follow the shared review policy and stop at the requested scope.

## Required Startup Routine

Every Codex worker run must:

1. Read this `AGENTS.md`.
2. Read `.hermes/project-status.md` if present.
3. Run `git status --short --branch`.
4. Restate the active repo, branch, files in scope, and whether sibling repos are off-limits.
5. Only then edit files.

## Verification Policy

- Prefer focused tests for touched code.
- For documentation/setup-only PRs, run at least lightweight checks such as `git diff --check`.
- For CLI contract changes, verify `--help`, `--json` output, schema fixtures, and idempotent reruns.
- For frontend/API work, run local service/build checks and browser smoke when UI behavior changes.
- If checks cannot run, record the exact blocker and the next command to run.

## Project status

For non-read-only runs that edit project files, also update `.hermes/project-status.md` with the latest state. Read-only inspection/review tasks should leave project status unchanged unless the task explicitly requests a status update.
