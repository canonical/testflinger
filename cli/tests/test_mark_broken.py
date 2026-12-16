# Copyright (C) 2026 Canonical Ltd.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, version 3 of the License.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

"""Unit tests for the mark-broken command from testflinger-cli."""

import json
import sys
from http import HTTPStatus

import pytest
import requests

import testflinger_cli
from testflinger_cli.consts import MARK_BROKEN_DESCRIPTION_MAX
from testflinger_cli.enums import ServerRoles

from .conftest import URL

AGENT = "agent-1"
BROKEN_URL = f"{URL}/v2/agents/{AGENT}/broken"


def run_mark_broken(*args):
    """Run the mark-broken command with the given extra arguments."""
    sys.argv = ["", "mark-broken", AGENT, *args]
    testflinger_cli.TestflingerCli().run()


@pytest.mark.parametrize(
    ("jira", "ticket", "expected"),
    [
        (
            "created",
            None,
            "A Jira ticket is being created in the LAB Jira space on "
            "jira.example.com.",
        ),
        (
            "existing",
            "LAB-1",
            "It already has Jira ticket LAB-1 on jira.example.com, so no "
            "new ticket was created; please add your details there.",
        ),
        (
            "existing",
            None,
            "It already has a Jira ticket on jira.example.com, so no new "
            "ticket was created",
        ),
        (
            "no_space",
            None,
            "No Jira ticket was created because this agent has no Jira space.",
        ),
        (
            "not_configured",
            None,
            "No Jira ticket was created because Jira is not configured on "
            "this server.",
        ),
    ],
)
def test_mark_broken(
    auth_fixture, capsys, requests_mock, jira, ticket, expected
):
    """Test each Jira outcome is reported after marking an agent broken."""
    auth_fixture(ServerRoles.CONTRIBUTOR)
    requests_mock.post(
        BROKEN_URL,
        json={
            "agent": AGENT,
            "commanded_mode": "maintenance",
            "jira": jira,
            "jira_space": "LAB",
            "jira_host": "jira.example.com",
            "jira_ticket": ticket,
        },
    )

    run_mark_broken("-d", "  It does not boot  ", "--yes")

    out = capsys.readouterr().out
    assert out.startswith(f"{AGENT} was put into maintenance. {expected}")
    request = requests_mock.last_request
    assert request.json() == {"description": "It does not boot"}
    assert request.headers["Authorization"].startswith("Bearer ")


def test_mark_broken_json(auth_fixture, capsys, requests_mock):
    """Test --json prints the server response."""
    auth_fixture(ServerRoles.CONTRIBUTOR)
    response = {
        "agent": AGENT,
        "commanded_mode": "maintenance",
        "jira": "created",
        "jira_ticket": None,
    }
    requests_mock.post(BROKEN_URL, json=response)

    run_mark_broken("-d", "broken", "-y", "--json")

    assert json.loads(capsys.readouterr().out) == response


@pytest.mark.parametrize(
    ("status", "message", "expected"),
    [
        (
            HTTPStatus.NOT_FOUND,
            "Agent not found",
            f"Agent '{AGENT}' does not exist.",
        ),
        (
            HTTPStatus.CONFLICT,
            f"{AGENT} is already in maintenance.",
            f"{AGENT} is already in maintenance.",
        ),
        (HTTPStatus.BAD_REQUEST, "Bad description", "Bad description"),
        (
            HTTPStatus.FORBIDDEN,
            "Forbidden",
            "Received 403 error from server with reason: Forbidden\n"
            "The specified client credentials do not have sufficient "
            "permissions to mark an agent as broken.",
        ),
        (
            HTTPStatus.INTERNAL_SERVER_ERROR,
            "Oops",
            "Error marking agent as broken: [500] Oops",
        ),
    ],
)
def test_mark_broken_http_error(
    auth_fixture, requests_mock, status, message, expected
):
    """Test server errors exit with a helpful message."""
    auth_fixture(ServerRoles.CONTRIBUTOR)
    requests_mock.post(
        BROKEN_URL, json={"message": message}, status_code=status
    )

    with pytest.raises(SystemExit) as exc_info:
        run_mark_broken("-d", "broken", "--yes")

    assert str(exc_info.value) == expected


def test_mark_broken_preview_connection_error(
    auth_fixture, monkeypatch, requests_mock
):
    """Test a network error on the preview exits without a traceback."""
    auth_fixture(ServerRoles.CONTRIBUTOR)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("testflinger_cli.client.time.sleep", lambda _: None)
    requests_mock.get(
        BROKEN_URL, exc=requests.exceptions.ConnectionError("refused")
    )

    with pytest.raises(SystemExit) as exc_info:
        run_mark_broken("-d", "broken")

    assert str(exc_info.value) == "Error marking agent as broken: refused"


def test_mark_broken_post_connection_error(auth_fixture, requests_mock):
    """Test a network error on the POST exits with the command's prefix."""
    auth_fixture(ServerRoles.CONTRIBUTOR)
    requests_mock.post(
        BROKEN_URL, exc=requests.exceptions.ConnectionError("refused")
    )

    with pytest.raises(SystemExit) as exc_info:
        run_mark_broken("-d", "broken", "--yes")

    assert str(exc_info.value) == (
        "Error marking agent as broken: "
        "Unable to communicate with specified server."
    )


def test_mark_broken_requires_authentication(requests_mock):
    """Test the command exits when no credentials are available."""
    # OIDC not enabled on this server
    requests_mock.post(
        f"{URL}/oidc/auth-init", status_code=HTTPStatus.NOT_FOUND
    )

    with pytest.raises(SystemExit) as exc_info:
        run_mark_broken("-d", "broken", "--yes")

    assert "Authentication is required" in str(exc_info.value)
    assert all(
        request.url != BROKEN_URL for request in requests_mock.request_history
    )


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        ("   ", "A description is required"),
        (
            "x" * (MARK_BROKEN_DESCRIPTION_MAX + 1),
            f"at most {MARK_BROKEN_DESCRIPTION_MAX} characters",
        ),
    ],
)
def test_mark_broken_invalid_description(
    auth_fixture, requests_mock, description, expected
):
    """Test invalid descriptions are rejected without a request."""
    auth_fixture(ServerRoles.CONTRIBUTOR)

    with pytest.raises(SystemExit) as exc_info:
        run_mark_broken("-d", description, "--yes")

    assert expected in str(exc_info.value)
    assert not requests_mock.called


PREVIEW = {
    "agent": AGENT,
    "in_maintenance": False,
    "jira": "created",
    "jira_space": "LAB",
    "jira_host": "jira.example.com",
    "jira_ticket": None,
}


def test_mark_broken_prompt_declined(auth_fixture, monkeypatch, requests_mock):
    """Test declining the confirmation prompt doesn't mark the agent."""
    auth_fixture(ServerRoles.CONTRIBUTOR)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda: "n")
    requests_mock.get(BROKEN_URL, json=PREVIEW)
    post = requests_mock.post(BROKEN_URL, json={})

    with pytest.raises(SystemExit) as exc_info:
        run_mark_broken("-d", "broken")

    assert str(exc_info.value) == "Aborted."
    assert not post.called


def test_mark_broken_prompt_eof(auth_fixture, monkeypatch, requests_mock):
    """Test Ctrl-D at the confirmation prompt aborts cleanly."""
    auth_fixture(ServerRoles.CONTRIBUTOR)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    def eof():
        raise EOFError

    monkeypatch.setattr("builtins.input", eof)
    requests_mock.get(BROKEN_URL, json=PREVIEW)
    post = requests_mock.post(BROKEN_URL, json={})

    with pytest.raises(SystemExit) as exc_info:
        run_mark_broken("-d", "broken")

    assert str(exc_info.value) == "Aborted."
    assert not post.called


def test_mark_broken_requires_yes_without_tty(
    auth_fixture, monkeypatch, requests_mock
):
    """Test non-interactive use must confirm with --yes."""
    auth_fixture(ServerRoles.CONTRIBUTOR)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)

    with pytest.raises(SystemExit) as exc_info:
        run_mark_broken("-d", "broken")

    assert "Use --yes" in str(exc_info.value)
    assert all(
        request.url != BROKEN_URL for request in requests_mock.request_history
    )


def test_mark_broken_prompt_accepted(
    auth_fixture, capsys, monkeypatch, requests_mock
):
    """Test the prompt tells where the Jira ticket will be opened."""
    auth_fixture(ServerRoles.CONTRIBUTOR)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda: "y")
    requests_mock.get(BROKEN_URL, json=PREVIEW)
    requests_mock.post(BROKEN_URL, json={"agent": AGENT, "jira": "created"})

    run_mark_broken("-d", "broken")

    std = capsys.readouterr()
    assert (
        "A Jira ticket will be opened in the LAB Jira space on "
        "jira.example.com." in std.err
    )
    assert f"Mark {AGENT} as broken? [y/N]" in std.err
    assert "A Jira ticket is being created." in std.out


@pytest.mark.parametrize(
    ("preview", "status", "expected"),
    [
        (
            {**PREVIEW, "in_maintenance": True},
            HTTPStatus.OK,
            f"{AGENT} is already in maintenance.",
        ),
        (
            {"message": "Agent not found"},
            HTTPStatus.NOT_FOUND,
            f"Agent '{AGENT}' does not exist.",
        ),
    ],
)
def test_mark_broken_preview_stops_before_prompt(
    auth_fixture, monkeypatch, requests_mock, preview, status, expected
):
    """Test unknown or maintenance agents are rejected before the prompt."""
    auth_fixture(ServerRoles.CONTRIBUTOR)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    def fail_input():
        raise AssertionError("input() should not be called")

    monkeypatch.setattr("builtins.input", fail_input)
    requests_mock.get(BROKEN_URL, json=preview, status_code=status)
    post = requests_mock.post(BROKEN_URL, json={})

    with pytest.raises(SystemExit) as exc_info:
        run_mark_broken("-d", "broken")

    assert str(exc_info.value) == expected
    assert not post.called


def test_mark_broken_yes_skips_prompt(
    auth_fixture, monkeypatch, requests_mock
):
    """Test --yes skips the confirmation prompt on a TTY."""
    auth_fixture(ServerRoles.CONTRIBUTOR)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    def fail_input():
        raise AssertionError("input() should not be called with --yes")

    monkeypatch.setattr("builtins.input", fail_input)
    requests_mock.post(BROKEN_URL, json={"agent": AGENT, "jira": "created"})

    run_mark_broken("-d", "broken", "--yes")

    assert requests_mock.last_request.url == BROKEN_URL
