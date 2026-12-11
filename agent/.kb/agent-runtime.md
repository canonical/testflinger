# Preface

Map for agent changes: polling the server, running jobs, and reporting results.
See the [agent README](../README.md) for usage and deployment.
IMPORTANT: Read the `.kb/agents.md` file.


# Concepts

- `../src/testflinger_agent/`: `agent.py` and `client.py` handle server
  interaction; `job.py` and `runner.py` drive execution; `config.py` holds
  configuration.
- `../tests/`: agent unit tests. Use [justfile](../justfile) for checks.
- [Host charm](../charms/testflinger-agent-host-charm/README.md) and
  [Terraform](../terraform/README.md): deployment details.
