# Preface

Entry points for developing and checking the Python subprojects. Full setup,
dependencies, and testing instructions live in
[CONTRIBUTING.md](../CONTRIBUTING.md).
IMPORTANT: Read the `.kb/agents.md` file.


# Concepts

Each Python component owns its `pyproject.toml`, `uv.lock`, tests, and
`justfile`. From the root, `just <component>::check` targets one component;
`just check` runs the full suite (including charm checks and workflow linting).
See the [root justfile](../justfile) and `just --list` for current recipes.

Documentation has its own [contribution guide](../docs/CONTRIBUTING.md) and
[build recipes](../docs/justfile); it is not part of the root `just check`.
