# Preface

Cross-component map for changes that span the Testflinger monorepo. For the
component list and user-facing overview, see [README.md](../README.md).
IMPORTANT: Read the `.kb/agents.md` file.


# Concepts

The CLI (or another client) submits a job to the server's queue. An agent
polls its queues, claims the job, and invokes a device connector for the
target device. The agent reports progress and results to the server, where
clients retrieve them.

- [Server](../server/.kb/server-api.md): API, web UI, job persistence.
- [Agent](../agent/.kb/agent-runtime.md): polling and job lifecycle.
- [Device connectors](../device-connectors/.kb/connector-layout.md):
  device-specific provisioning and execution.
- [CLI](../cli/.kb/cli-client.md): client commands and output.
- [Common](../common/.kb/shared-types.md): shared types and utilities.
