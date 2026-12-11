# Preface

Map for the Flask server, API, and web UI. See the
[server README](../README.md) for the API spec and deployment, and
[HACKING.md](../HACKING.md) for local development.
IMPORTANT: Read the `.kb/agents.md` file.


# Laws

## §1 - Generated API references

For API changes, regenerate and check `../schemas/openapi.json`. Changes to
endpoint roles also require refreshing the generated roles reference in
`../../docs/reference/`. Follow
[CONTRIBUTING.md](../../CONTRIBUTING.md#server-api-changes) for commands and
the hand-maintained no-authentication table.


# Concepts

`../src/testflinger/` contains `application.py` (Flask app), `api/` and
`views.py` (routes), `database.py` (MongoDB), and `oidc/` (authentication).
`../tests/` holds unit tests; `../charm/` and `../terraform/` cover deployment.
The [server justfile](../justfile) includes schema and role checks in `check`.
