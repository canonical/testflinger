# Preface

Map for device-specific provisioning and test execution. See the
[connector README](../README.md) for commands, phase behavior, and error
handling; see [HACKING.md](../HACKING.md) for development setup.
IMPORTANT: Read the `.kb/agents.md` file.


# Concepts

`../src/testflinger_device_connectors/cmd.py` is the CLI entry point;
`devices/` implements provision types, `fw_devices/` handles firmware, and
`data/` contains provisioning assets. Tests live in `../tests/`. Use
`just device-connectors::check` from the root for checks.
