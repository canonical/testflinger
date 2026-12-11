# Preface

Checklist for Copilot and other automated reviewers of Testflinger changes.
Apply it to the PR diff and affected components; report actionable findings,
not restatements of style guidance.
IMPORTANT: Read the `.kb/agents.md` file.


# Laws

## §1 - Behavior and evidence

Look for regressions in job submission, queueing, agent execution, device
recovery, and result reporting. Check boundary cases, error handling,
authorization, and tests for changed behavior. Flag missing coverage or
validation with a concrete failure scenario; do not assume checks ran.

## §2 - Documentation stays current

For every behavior, interface, configuration, or workflow change, check whether
the affected component's `.kb/*.md` and the top-level `.kb/*.md` need updates.
Check that new KB files follow [agents.md](agents.md) and appear in
[AGENTS.md](../AGENTS.md). Also check user-facing documentation under
[`docs/`](../docs/) for changed commands, APIs, schemas, configuration,
deployment, and behavior. Flag stale or missing docs with the affected path;
do not demand documentation changes when nothing documented has changed.

## §3 - Cross-component contracts

Check changes against the [component map](testflinger-architecture.md) and
the relevant component KB files. In particular, verify mirrored CLI/common
types stay in sync and server API changes update generated OpenAPI and role
references, including the hand-written no-authentication table where relevant.
See [server API changes](../CONTRIBUTING.md#server-api-changes).


# Concepts

Use [CONTRIBUTING.md](../CONTRIBUTING.md) for testing and dependency practices,
and the [docs contribution guide](../docs/CONTRIBUTING.md) for documentation
checks. Prefer precise, diff-linked findings over generic suggestions.
