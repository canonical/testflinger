# Preface

Map for the user-facing command-line client. Start with the
[CLI README](../README.md) and [HACKING.md](../HACKING.md) for usage and setup.
IMPORTANT: Read the `.kb/agents.md` file.


# Laws

## §1 - Shared types

Do not introduce a `testflinger-common` dependency into the CLI; its Snap
packaging keeps local copies of shared types. For enum changes, follow
[shared-types.md](../../common/.kb/shared-types.md) §1.


# Concepts

`../testflinger_cli/` contains the command entry point, API client, auth,
configuration, and output helpers. Tests live in `../tests/`; Snap packaging
is in [snapcraft.yaml](../snapcraft.yaml). Check with `just cli::check` from
the repository root.
