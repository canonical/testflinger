# Preface

Shared Python types and utilities for the server and agent. See the
[common README](../README.md) for the package overview.
IMPORTANT: Read the `.kb/agents.md` file.


# Laws

## §1 - CLI mirror

The CLI does not depend on this package. If a type in
`../src/testflinger_common/enums.py` is mirrored in
`../../cli/testflinger_cli/enums.py`, update both copies together.


# Concepts

`../src/testflinger_common/` holds `enums.py` (states and phases) and
`duration.py`; `../tests/` covers the library. Use `just common::check` from
the root for checks.
