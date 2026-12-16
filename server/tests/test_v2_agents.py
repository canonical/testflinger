# Copyright (C) 2026 Canonical
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
#
"""Unit tests for the agent endpoints of the Testflinger v2 API."""

import time
from datetime import datetime, timezone
from http import HTTPStatus
from unittest.mock import patch

import mongomock
import pytest
from testflinger_common.enums import ServerRoles

from testflinger import database
from testflinger.jira import tickets
from tests.utilities import get_access_token_header


@pytest.fixture(name="ticket_mock")
def ticket_mock_fixture():
    """Run maintenance ticket creation inline and capture the Jira call."""
    with (
        patch.object(tickets, "_spawn", lambda func, *args: func(*args)),
        patch.object(tickets, "is_configured", return_value=True),
        patch.object(
            tickets, "create_agent_ticket", return_value="TESTOPS-1"
        ) as mock,
    ):
        yield mock


# ---------------------------------------------------------------------------
# POST /v2/agents/{name}/data  — agent heartbeat
# ---------------------------------------------------------------------------


def test_agents_post_mode_change_is_timestamped(mongo_app, agent_auth_header):
    """Posting a mode change records its timestamp and reporting agent.

    Mode is stored as a nested document with value, changed_at, and changed_by.
    """
    app, mongo = mongo_app
    agent_name = "agent1"

    output = app.post(
        f"/v2/agents/{agent_name}/data",
        json={"mode": "offline"},
        headers=agent_auth_header,
    )

    assert HTTPStatus.OK == output.status_code
    record = mongo.agents.find_one({"name": agent_name})
    assert record["mode"]["value"] == "offline"
    assert record["mode"]["changed_at"] is not None
    assert record["mode"]["changed_by"] == "agent-id"


def test_agents_post_uses_upsert_agent_document(
    mongo_app, agent_auth_header, monkeypatch
):
    """A mode update uses upsert_agent_document directly."""
    app, _ = mongo_app
    called = False

    def set_agent_commanded_mode(*_args, **_kwargs):
        nonlocal called
        called = True

    monkeypatch.setattr(
        database, "set_agent_commanded_mode", set_agent_commanded_mode
    )

    output = app.post(
        "/v2/agents/agent1/data",
        json={"mode": "maintenance"},
        headers=agent_auth_header,
    )

    assert output.status_code == HTTPStatus.OK
    assert not called


def test_agents_post_rejects_admin_credentials(mongo_app):
    """POST /v2/agents/{name}/data is agent-only; admin gets 403."""
    app, mongo = mongo_app
    mongo.agents.insert_one({"name": "agent1", "state": "waiting"})
    admin_header = get_access_token_header("admin-id", ServerRoles.ADMIN)

    output = app.post(
        "/v2/agents/agent1/data",
        json={"mode": "offline"},
        headers=admin_header,
    )

    assert output.status_code == HTTPStatus.FORBIDDEN


def test_agents_post_rejects_manager_credentials(mongo_app):
    """POST /v2/agents/{name}/data is agent-only; manager gets 403."""
    app, mongo = mongo_app
    mongo.agents.insert_one({"name": "agent1", "state": "waiting"})
    manager_header = get_access_token_header("manager-id", ServerRoles.MANAGER)

    output = app.post(
        "/v2/agents/agent1/data",
        json={"mode": "offline"},
        headers=manager_header,
    )

    assert output.status_code == HTTPStatus.FORBIDDEN


def test_agents_post_substate_free_mode_rejects_a_state(
    mongo_app, agent_auth_header
):
    """A mode that has no sub-state cannot be given one."""
    app, _ = mongo_app

    output = app.post(
        "/v2/agents/agent1/data",
        json={"mode": "offline", "state": "waiting"},
        headers=agent_auth_header,
    )

    assert output.status_code == HTTPStatus.BAD_REQUEST


def test_agents_post_substate_free_mode_clears_stored_state(
    mongo_app, agent_auth_header
):
    """Moving to a mode without a sub-state drops the stored sub-state."""
    app, mongo = mongo_app
    mongo.agents.insert_one(
        {
            "name": "agent1",
            "mode": {"value": "online"},
            "state": {"value": "provision"},
        }
    )

    output = app.post(
        "/v2/agents/agent1/data",
        json={"mode": "offline"},
        headers=agent_auth_header,
    )

    assert output.status_code == HTTPStatus.OK
    record = mongo.agents.find_one({"name": "agent1"})
    assert record["mode"]["value"] == "offline"
    assert "state" not in record


# ---------------------------------------------------------------------------
# PATCH /v2/agents/{name}/commanded_mode  — admin-only mode command
# ---------------------------------------------------------------------------


def test_agents_patch_commanded_mode_admin(mongo_app):
    """An admin can command a mode change on an existing agent.
    Commanded mode is stored as nested: {value, changed_at, changed_by,
    comment}.
    """
    app, mongo = mongo_app
    mongo.agents.insert_one({"name": "agent1", "state": "waiting"})
    admin_header = get_access_token_header("admin-id", ServerRoles.ADMIN)

    output = app.patch(
        "/v2/agents/agent1/commanded_mode",
        json={"commanded_mode": "offline"},
        headers=admin_header,
    )

    assert output.status_code == HTTPStatus.NO_CONTENT
    record = mongo.agents.find_one({"name": "agent1"})
    assert record["commanded_mode"]["value"] == "offline"
    assert record["commanded_mode"]["changed_by"] == "admin-id"
    assert record["commanded_mode"]["changed_at"] is not None


def test_agents_patch_commanded_mode_rejects_manager_credentials(mongo_app):
    """A manager cannot command a mode change; only admins can."""
    app, mongo = mongo_app
    mongo.agents.insert_one({"name": "agent1", "state": "waiting"})
    manager_header = get_access_token_header("manager-id", ServerRoles.MANAGER)

    output = app.patch(
        "/v2/agents/agent1/commanded_mode",
        json={"commanded_mode": "offline"},
        headers=manager_header,
    )

    assert output.status_code == HTTPStatus.FORBIDDEN


def test_agents_patch_commanded_mode_rejects_agent_credentials(
    mongo_app, agent_auth_header
):
    """An agent cannot command its own mode via the PATCH endpoint."""
    app, mongo = mongo_app
    mongo.agents.insert_one({"name": "agent1", "state": "waiting"})

    output = app.patch(
        "/v2/agents/agent1/commanded_mode",
        json={"commanded_mode": "offline"},
        headers=agent_auth_header,
    )

    assert output.status_code == HTTPStatus.FORBIDDEN


def test_agents_patch_commanded_mode_missing_agent(mongo_app):
    """PATCH returns 404 for an unknown agent; does not create a record."""
    app, mongo = mongo_app
    admin_header = get_access_token_header("admin-id", ServerRoles.ADMIN)

    output = app.patch(
        "/v2/agents/nonexistent/commanded_mode",
        json={"commanded_mode": "offline"},
        headers=admin_header,
    )

    assert output.status_code == HTTPStatus.NOT_FOUND
    assert mongo.agents.find_one({"name": "nonexistent"}) is None


def test_agents_patch_empty_comment_clears_existing_comment(mongo_app):
    """An explicitly empty comment clears the stored comment.
    Comment is stored within the nested commanded_mode document.
    """
    app, mongo = mongo_app
    agent_name = "agent1"
    mongo.agents.insert_one(
        {
            "name": agent_name,
            "commanded_mode": {
                "value": "maintenance",
                "comment": "repair",
            },
        }
    )
    admin_header = get_access_token_header("admin-id", ServerRoles.ADMIN)

    output = app.patch(
        f"/v2/agents/{agent_name}/commanded_mode",
        json={"commanded_mode": "online", "comment": ""},
        headers=admin_header,
    )

    assert output.status_code == HTTPStatus.NO_CONTENT
    assert (
        mongo.agents.find_one({"name": agent_name})["commanded_mode"][
            "comment"
        ]
        == ""
    )


def test_agents_patch_omitted_comment_clears_existing_comment(mongo_app):
    """A PATCH with no comment field clears any existing comment.
    Comment is stored within the nested commanded_mode document.
    """
    app, mongo = mongo_app
    agent_name = "agent1"
    mongo.agents.insert_one(
        {
            "name": agent_name,
            "commanded_mode": {
                "value": "maintenance",
                "comment": "repair",
            },
        }
    )
    admin_header = get_access_token_header("admin-id", ServerRoles.ADMIN)

    output = app.patch(
        f"/v2/agents/{agent_name}/commanded_mode",
        json={"commanded_mode": "online"},
        headers=admin_header,
    )

    assert output.status_code == HTTPStatus.NO_CONTENT
    assert (
        mongo.agents.find_one({"name": agent_name})["commanded_mode"][
            "comment"
        ]
        == ""
    )


def test_agents_patch_unchanged_commanded_mode_not_restamped(mongo_app):
    """Re-patching the same commanded_mode does not update its timestamp.
    Metadata (changed_at, changed_by) is preserved in nested commanded_mode.
    """
    app, mongo = mongo_app
    agent_name = "agent1"
    original_timestamp = time.time()
    mongo.agents.insert_one(
        {
            "name": agent_name,
            "commanded_mode": {
                "value": "offline",
                "changed_by": "someone",
                "changed_at": original_timestamp,
            },
        }
    )
    admin_header = get_access_token_header("admin-id", ServerRoles.ADMIN)

    output = app.patch(
        f"/v2/agents/{agent_name}/commanded_mode",
        json={"commanded_mode": "offline"},
        headers=admin_header,
    )

    assert output.status_code == HTTPStatus.NO_CONTENT
    record = mongo.agents.find_one({"name": agent_name})
    assert record["commanded_mode"]["value"] == "offline"
    assert record["commanded_mode"]["changed_by"] == "someone"
    # Timestamp should be preserved since mode didn't change
    assert record["commanded_mode"]["changed_at"] == original_timestamp


def test_agents_patch_commanded_mode_required(mongo_app):
    """PATCH returns 422 when commanded_mode is absent from the body."""
    app, _ = mongo_app
    admin_header = get_access_token_header("admin-id", ServerRoles.ADMIN)

    output = app.patch(
        "/v2/agents/agent1/commanded_mode",
        json={"comment": "no mode supplied"},
        headers=admin_header,
    )

    assert output.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


# ---------------------------------------------------------------------------
# GET /v2/agents/{name}/data  and  GET /v2/agents/data
# ---------------------------------------------------------------------------


def test_agents_get_one_exposes_the_canonical_shape(
    mongo_app, agent_auth_header
):
    """v2 reports mode and sub-state as separate fields."""
    app, mongo = mongo_app
    mongo.agents.insert_one(
        {
            "name": "agent1",
            "mode": {"value": "maintenance"},
            "state": {"value": "waiting"},
        }
    )

    output = app.get("/v2/agents/agent1/data", headers=agent_auth_header)

    assert output.status_code == HTTPStatus.OK
    assert output.json["mode"]["value"] == "maintenance"
    assert output.json["state"]["value"] == "waiting"


def test_agents_post_and_get_keep_jira_space(mongo_app, agent_auth_header):
    """jira_space is accepted on post and returned on get."""
    app, mongo = mongo_app

    output = app.post(
        "/v2/agents/agent1/data",
        json={"mode": "online", "jira_space": "TESTOPS"},
        headers=agent_auth_header,
    )

    assert output.status_code == HTTPStatus.OK
    assert mongo.agents.find_one({"name": "agent1"})["jira_space"] == "TESTOPS"
    output = app.get("/v2/agents/agent1/data", headers=agent_auth_header)
    assert output.json["jira_space"] == "TESTOPS"


def test_agents_get_one_missing_agent(mongo_app, agent_auth_header):
    """An unknown agent is reported as not found."""
    app, _ = mongo_app

    output = app.get("/v2/agents/nonexistent/data", headers=agent_auth_header)

    assert output.status_code == HTTPStatus.NOT_FOUND


def test_agents_get_all_gives_mode_to_records_written_before_modes(
    mongo_app,
):
    """A record predating modes is reported with a mode inferred from state."""
    app, mongo = mongo_app
    mongo.agents.insert_one({"name": "agent1", "state": "provision"})
    mongo.agents.insert_one({"name": "agent2", "state": "offline"})
    admin_header = get_access_token_header("admin-id", ServerRoles.ADMIN)

    output = app.get("/v2/agents/data", headers=admin_header)

    assert output.status_code == HTTPStatus.OK
    modes = {agent["name"]: agent["mode"]["value"] for agent in output.json}
    assert modes == {"agent1": "online", "agent2": "offline"}


def test_agents_get_one_legacy_offline_has_no_state(
    mongo_app, agent_auth_header
):
    """Legacy offline record has no state in v2 API response."""
    app, mongo = mongo_app
    mongo.agents.insert_one({"name": "agent1", "state": "offline"})

    output = app.get("/v2/agents/agent1/data", headers=agent_auth_header)

    assert output.status_code == HTTPStatus.OK
    data = output.get_json()
    assert data.get("mode")["value"] == "offline"
    assert "state" not in data or data.get("state") is None


def test_agents_get_one_legacy_maintenance_has_waiting_state(
    mongo_app, agent_auth_header
):
    """GET /v2/agents/{name}/data returns state='waiting' for a legacy
    maintenance record.
    """
    app, mongo = mongo_app
    mongo.agents.insert_one({"name": "agent1", "state": "maintenance"})

    output = app.get("/v2/agents/agent1/data", headers=agent_auth_header)

    assert output.status_code == HTTPStatus.OK
    data = output.get_json()
    assert data.get("mode")["value"] == "maintenance"
    assert data.get("state")["value"] == "waiting"


def test_agents_post_patch_post_sequence_preserves_commanded_mode(
    mongo_app, agent_auth_header
):
    """POST-PATCH-POST sequence: admin commanded_mode is preserved.

    Verifies that when an admin issues a PATCH to set commanded_mode,
    a subsequent agent POST does not clobber the commanded_mode field.

    Sequence:
    1. Agent POSTs mode='online', state='waiting'
    2. Admin PATCHes commanded_mode='offline'
    3. Agent POSTs again with mode='online', state='provision'
    4. Verify commanded_mode='offline' is still in DB and visible in response
    """
    app, mongo = mongo_app
    agent_name = "agent1"
    admin_header = get_access_token_header("admin-id", ServerRoles.ADMIN)

    # Step 1: Agent POSTs initial heartbeat
    response = app.post(
        f"/v2/agents/{agent_name}/data",
        json={"mode": "online", "state": "waiting"},
        headers=agent_auth_header,
    )
    assert response.status_code == HTTPStatus.OK
    record = mongo.agents.find_one({"name": agent_name})
    assert record["mode"]["value"] == "online"
    assert record["state"]["value"] == "waiting"
    assert "commanded_mode" not in record

    # Step 2: Admin PATCHes commanded_mode
    response = app.patch(
        f"/v2/agents/{agent_name}/commanded_mode",
        json={"commanded_mode": "offline", "comment": "under maintenance"},
        headers=admin_header,
    )
    assert response.status_code == HTTPStatus.NO_CONTENT
    record = mongo.agents.find_one({"name": agent_name})
    assert record["commanded_mode"]["value"] == "offline"
    assert record["commanded_mode"]["comment"] == "under maintenance"
    # Agent-reported mode should still be present
    assert record["mode"]["value"] == "online"

    # Step 3: Agent POSTs again with different state
    response = app.post(
        f"/v2/agents/{agent_name}/data",
        json={"mode": "online", "state": "provision"},
        headers=agent_auth_header,
    )
    assert response.status_code == HTTPStatus.OK

    # Step 4: Verify commanded_mode is preserved and visible
    record = mongo.agents.find_one({"name": agent_name})
    assert record["commanded_mode"]["value"] == "offline", (
        "Admin-commanded mode should be preserved after agent POST"
    )
    assert record["commanded_mode"]["comment"] == "under maintenance"
    # Agent-reported state should be updated
    assert record["state"]["value"] == "provision"
    # Agent-reported mode should still be online (agent is reporting)
    assert record["mode"]["value"] == "online"

    # Verify v2 GET response shows both fields
    response = app.get(
        f"/v2/agents/{agent_name}/data",
        headers=agent_auth_header,
    )
    assert response.status_code == HTTPStatus.OK
    data = response.get_json()
    assert data["commanded_mode"]["value"] == "offline"
    assert data["mode"]["value"] == "online"
    assert data["state"]["value"] == "provision"


def test_agents_post_restart_restores_previous_mode(
    mongo_app, agent_auth_header
):
    """A restart report preserves the previous mode for the next startup.

    The restart report changes commanded_mode from the restart instruction to
    the previous mode. Once the agent reports that restored mode, the
    restoration command is cleared.

    Sequence:
    1. Agent POSTs initial heartbeat to create record
    2. Admin PATCHes commanded_mode='restart'
    3. Agent POSTs mode='restart' and exits
    4. Verify commanded_mode now contains the previous mode
    5. Agent reports the previous mode after startup
    6. Verify the restoration command is cleared
    """
    app, mongo = mongo_app
    agent_name = "agent1"
    admin_header = get_access_token_header("admin-id", ServerRoles.ADMIN)

    # Step 1: Agent POSTs initial heartbeat to create the record
    response = app.post(
        f"/v2/agents/{agent_name}/data",
        json={"mode": "online", "state": "waiting"},
        headers=agent_auth_header,
    )
    assert response.status_code == HTTPStatus.OK

    # Step 2: Admin commands restart
    response = app.patch(
        f"/v2/agents/{agent_name}/commanded_mode",
        json={"commanded_mode": "restart", "comment": "update required"},
        headers=admin_header,
    )
    assert response.status_code == HTTPStatus.NO_CONTENT
    record = mongo.agents.find_one({"name": agent_name})
    assert record["commanded_mode"]["value"] == "restart"

    # Step 3: Agent reports it's restarting (acted on the command)
    response = app.post(
        f"/v2/agents/{agent_name}/data",
        json={"mode": "restart"},
        headers=agent_auth_header,
    )
    assert response.status_code == HTTPStatus.OK

    # Step 4: The restart request becomes the restoration target.
    record = mongo.agents.find_one({"name": agent_name})
    assert record["mode"]["value"] == "restart"
    assert record["commanded_mode"]["value"] == "online"

    # Step 5: Agent reports its restored mode after startup.
    response = app.post(
        f"/v2/agents/{agent_name}/data",
        json={"mode": "online", "state": "waiting"},
        headers=agent_auth_header,
    )
    assert response.status_code == HTTPStatus.OK

    # Step 6: The restoration command is now acknowledged and cleared.
    record = mongo.agents.find_one({"name": agent_name})
    assert record["mode"]["value"] == "online"
    assert record["state"]["value"] == "waiting"
    assert "commanded_mode" not in record

    # Verify GET response does not include a stale commanded_mode.
    response = app.get(
        f"/v2/agents/{agent_name}/data",
        headers=agent_auth_header,
    )
    assert response.status_code == HTTPStatus.OK
    data = response.get_json()
    assert "commanded_mode" not in data


def test_agents_post_restart_saves_current_mode_to_commanded_mode(
    mongo_app, agent_auth_header
):
    """When agent POSTs mode=RESTART, save current mode to commanded_mode.

    Rationale: Agent startup logic is:
      commanded_mode = read from server
      if commanded_mode:
          adopt commanded_mode
      else:
          adopt mode

    When an agent self-restarts, we save the current mode to commanded_mode
    so the agent knows to return to that mode after restart completes.

    Sequence:
    1. Agent POSTs heartbeat in ONLINE mode
    2. Agent POSTs mode='restart' (self-initiated)
    3. Verify current mode (ONLINE) is saved to commanded_mode
    4. Agent will restart and adopt commanded_mode (ONLINE) on next poll
    """
    app, mongo = mongo_app
    agent_name = "agent1"

    # Step 1: Agent POSTs initial heartbeat in ONLINE mode
    response = app.post(
        f"/v2/agents/{agent_name}/data",
        json={"mode": "online", "state": "test"},
        headers=agent_auth_header,
    )
    assert response.status_code == HTTPStatus.OK
    record = mongo.agents.find_one({"name": agent_name})
    assert record["mode"]["value"] == "online"
    assert record["state"]["value"] == "test"

    # Step 2: Agent POSTs mode='restart' (self-initiated restart)
    response = app.post(
        f"/v2/agents/{agent_name}/data",
        json={"mode": "restart"},
        headers=agent_auth_header,
    )
    assert response.status_code == HTTPStatus.OK

    # Step 3: Verify current mode is saved to commanded_mode
    record = mongo.agents.find_one({"name": agent_name})
    assert record["mode"]["value"] == "restart"
    assert record["commanded_mode"]["value"] == "online", (
        "Current mode should be saved to commanded_mode when agent "
        "self-restarts, so it knows to return to that mode after restart"
    )
    # State should be cleared (restart mode has no sub-state)
    assert "state" not in record

    # Step 4: Verify GET response shows the commanded_mode
    response = app.get(
        f"/v2/agents/{agent_name}/data",
        headers=agent_auth_header,
    )
    assert response.status_code == HTTPStatus.OK
    data = response.get_json()
    assert data["mode"]["value"] == "restart"
    assert data["commanded_mode"]["value"] == "online"


# ---------------------------------------------------------------------------
# Jira tickets when an agent puts itself into maintenance


def _command_mode(app, mode, comment=""):
    admin_header = get_access_token_header("admin-id", ServerRoles.ADMIN)
    return app.patch(
        "/v2/agents/agent1/commanded_mode",
        json={"commanded_mode": mode, "comment": comment},
        headers=admin_header,
    )


def _report(app, header, mode, **extra):
    return app.post(
        "/v2/agents/agent1/data",
        json={
            "mode": mode,
            "state": "waiting",
            "jira_space": "TESTOPS",
            **extra,
        },
        headers=header,
    )


def test_agent_self_maintenance_creates_ticket(
    mongo_app, agent_auth_header, ticket_mock
):
    """An agent going into maintenance with no command gets a ticket."""
    app, _ = mongo_app
    _report(
        app,
        agent_auth_header,
        "online",
        location="TEL-L3",
        queues=["q1", "q2"],
        provision_type="maas",
        identifier="C3-ID",
        job_id="job-123",
    )
    ticket_mock.assert_not_called()

    output = _report(
        app,
        agent_auth_header,
        "maintenance",
        comment="provision failed 5 times",
        links=[{"label": "C3", "url": "https://c3.example.com/1"}],
    )

    assert output.status_code == HTTPStatus.OK
    ticket_mock.assert_called_once()
    args, kwargs = ticket_mock.call_args
    assert args[0] == "agent1"
    assert "went into maintenance on its own" in kwargs["summary"]
    for line in (
        "Reported by: agent-id",
        "Time: 20",
        "Location: TEL-L3",
        "Queues: q1, q2",
        "Provision type: maas",
        "Identifier: C3-ID",
        "Job: http://localhost/jobs/job-123",
        "Mode: maintenance",
        "Commanded mode: none",
        "State: waiting",
        "Comment: provision failed 5 times",
        "Link (C3): https://c3.example.com/1",
    ):
        assert line in kwargs["description"]


def test_ticket_lists_links_stored_by_the_agent(
    mongo_app, agent_auth_header, ticket_mock
):
    """Links sent at startup are listed when the report has none."""
    app, _ = mongo_app
    _report(
        app,
        agent_auth_header,
        "online",
        links=[{"label": "C3", "url": "https://c3.example.com/1"}],
    )

    _report(app, agent_auth_header, "maintenance")

    description = ticket_mock.call_args.kwargs["description"]
    assert "Link (C3): https://c3.example.com/1" in description
    assert "Job: none" in description


def test_ticket_attaches_job_yaml_and_provision_output(
    mongo_app, agent_auth_header, ticket_mock
):
    """The provision data and only the provision output are attached."""
    app, mongo = mongo_app
    mongo.jobs.insert_one(
        {
            "job_id": "job-123",
            "job_data": {
                "job_queue": "q1",
                "provision_data": {"distro": "noble"},
                "test_data": {"test_cmds": "ls"},
            },
        }
    )
    mongo.logs.insert_many(
        {
            "job_id": "job-123",
            "log_type": "output",
            "phase": phase,
            "fragment_number": 0,
            "timestamp": None,
            "log_data": data,
        }
        for phase, data in (
            ("setup", "set up"),
            ("provision", "provisioned"),
            ("test", "tested"),
        )
    )

    _report(app, agent_auth_header, "maintenance", job_id="job-123")

    kwargs = ticket_mock.call_args.kwargs
    assert kwargs["attachments"] == {
        "job_definition.yaml": (
            "job_queue: q1\nprovision_data:\n  distro: noble\n"
        ),
        "provision-output.log": "provisioned",
    }
    assert "provisioned" not in kwargs["description"]
    assert "distro" not in kwargs["description"]


def test_ticket_without_job_has_no_attachments(
    mongo_app, agent_auth_header, ticket_mock
):
    """Agents that weren't running a job get no attachments."""
    app, _ = mongo_app

    _report(app, agent_auth_header, "maintenance")

    assert ticket_mock.call_args.kwargs["attachments"] is None


def test_self_maintenance_is_followed_by_commanded_maintenance(
    mongo_app, agent_auth_header, ticket_mock
):
    """The server commands maintenance and points at the ticket."""
    app, mongo = mongo_app
    _report(app, agent_auth_header, "online")

    _report(app, agent_auth_header, "maintenance", comment="PSU died")

    record = mongo.agents.find_one({"name": "agent1"})
    assert record["commanded_mode"]["value"] == "maintenance"
    assert record["commanded_mode"]["comment"] == (
        "Jira ticket TESTOPS-1: PSU died"
    )
    assert record["commanded_mode"]["changed_by"] == "testflinger-server"


def test_maintenance_is_commanded_before_the_ticket(
    mongo_app, agent_auth_header, ticket_mock
):
    """The command is in place before Jira is called."""
    app, mongo = mongo_app

    def check_commanded(*_args, **_kwargs):
        record = mongo.agents.find_one({"name": "agent1"})
        assert record["commanded_mode"]["value"] == "maintenance"
        return "TESTOPS-1"

    ticket_mock.side_effect = check_commanded
    _report(app, agent_auth_header, "maintenance")

    ticket_mock.assert_called_once()


def test_ticket_key_goes_on_mode_once_command_is_acknowledged(
    mongo_app, agent_auth_header, ticket_mock
):
    """A command acknowledged before Jira replies doesn't lose the key."""
    app, mongo = mongo_app
    spawned = []
    with patch.object(
        tickets, "_spawn", lambda func, *args: spawned.append((func, args))
    ):
        _report(app, agent_auth_header, "maintenance")
        _report(app, agent_auth_header, "maintenance")

    func, args = spawned[0]
    func(*args)

    record = mongo.agents.find_one({"name": "agent1"})
    assert "commanded_mode" not in record
    assert record["mode"]["comment"] == "Jira ticket TESTOPS-1"


def test_failed_ticket_still_commands_maintenance(
    mongo_app, agent_auth_header, ticket_mock
):
    """Without a ticket the comment says so and keeps the agent's reason."""
    app, mongo = mongo_app
    ticket_mock.return_value = None

    _report(app, agent_auth_header, "maintenance", comment="PSU died")

    record = mongo.agents.find_one({"name": "agent1"})
    assert record["commanded_mode"]["value"] == "maintenance"
    assert record["commanded_mode"]["comment"] == (
        "Jira ticket could not be created: PSU died"
    )


def test_agent_without_jira_space_is_left_alone(
    mongo_app, agent_auth_header, ticket_mock
):
    """No ticket and no commanded mode for agents with no Jira space."""
    app, mongo = mongo_app
    app.post(
        "/v2/agents/agent1/data",
        json={"mode": "maintenance", "state": "waiting"},
        headers=agent_auth_header,
    )

    ticket_mock.assert_not_called()
    assert "commanded_mode" not in mongo.agents.find_one({"name": "agent1"})


def test_open_maintenance_ticket_overrides_a_pending_command(
    mongo_app, ticket_mock
):
    """Any trigger ends with the agent commanded into maintenance."""
    app, mongo = mongo_app
    mongo.agents.insert_one(
        {"name": "agent1", "state": "waiting", "jira_space": "TESTOPS"}
    )
    _command_mode(app, "online", "back in service")
    report = tickets.MaintenanceReport(client_id="user", time="now")

    with app.application.app_context():
        tickets.open_maintenance_ticket("agent1", "Marked broken", report)

    record = mongo.agents.find_one({"name": "agent1"})
    assert record["commanded_mode"]["value"] == "maintenance"
    assert record["commanded_mode"]["comment"] == (
        "Jira ticket TESTOPS-1: back in service"
    )
    description = ticket_mock.call_args.kwargs["description"]
    assert "Commanded mode: online (back in service)" in description


def test_commanding_maintenance_creates_no_ticket(mongo_app, ticket_mock):
    """Someone commanding maintenance by hand is already handling it."""
    app, mongo = mongo_app
    mongo.agents.insert_one(
        {"name": "agent1", "state": "waiting", "jira_space": "TESTOPS"}
    )

    output = _command_mode(app, "maintenance", "bad PSU")

    assert output.status_code == HTTPStatus.NO_CONTENT
    ticket_mock.assert_not_called()


def test_agent_acknowledging_commanded_maintenance_creates_no_ticket(
    mongo_app, agent_auth_header, ticket_mock
):
    """The agent adopting a commanded maintenance is not an auto-off."""
    app, mongo = mongo_app
    mongo.agents.insert_one(
        {"name": "agent1", "state": "waiting", "jira_space": "TESTOPS"}
    )
    _command_mode(app, "maintenance")

    output = _report(app, agent_auth_header, "maintenance")

    assert output.status_code == HTTPStatus.OK
    assert "commanded_mode" not in mongo.agents.find_one({"name": "agent1"})
    ticket_mock.assert_not_called()


def test_heartbeats_after_acknowledging_create_no_ticket(
    mongo_app, agent_auth_header, ticket_mock
):
    """Commanded mode cleared and agent still in maintenance: no ticket."""
    app, mongo = mongo_app
    mongo.agents.insert_one(
        {"name": "agent1", "state": "waiting", "jira_space": "TESTOPS"}
    )
    _command_mode(app, "maintenance")

    _report(app, agent_auth_header, "maintenance")
    _report(app, agent_auth_header, "maintenance")

    ticket_mock.assert_not_called()


def test_maintenance_heartbeats_create_one_ticket(
    mongo_app, agent_auth_header, ticket_mock
):
    """Staying in maintenance doesn't create further tickets."""
    app, _ = mongo_app
    _report(app, agent_auth_header, "online")

    _report(app, agent_auth_header, "maintenance")
    _report(app, agent_auth_header, "maintenance")

    assert ticket_mock.call_count == 1


def test_jira_failure_does_not_break_the_update(mongo_app, agent_auth_header):
    """An unexpected Jira error never fails the API call."""
    app, mongo = mongo_app

    with (
        patch.object(tickets, "_spawn", lambda func, *args: func(*args)),
        patch.object(tickets, "is_configured", return_value=True),
        patch.object(tickets, "create_agent_ticket", side_effect=KeyError),
    ):
        output = _report(app, agent_auth_header, "maintenance")

    assert output.status_code == HTTPStatus.OK
    record = mongo.agents.find_one({"name": "agent1"})
    assert record["commanded_mode"]["comment"] == (
        "Jira ticket could not be created"
    )
    assert "jira_ticket" not in record


def test_ticket_key_is_kept_until_the_agent_is_back_online(
    mongo_app, agent_auth_header, ticket_mock
):
    """The key outlives maintenance, offline and restart, not online."""
    app, mongo = mongo_app
    _report(app, agent_auth_header, "maintenance")
    _report(app, agent_auth_header, "maintenance")

    output = app.get("/v2/agents/agent1/data", headers=agent_auth_header)
    assert output.json["jira_ticket"]["key"] == "TESTOPS-1"

    for mode in ("offline", "restart"):
        _report(app, agent_auth_header, mode)
        record = mongo.agents.find_one({"name": "agent1"})
        assert record["jira_ticket"]["key"] == "TESTOPS-1"

    _report(app, agent_auth_header, "online")
    assert "jira_ticket" not in mongo.agents.find_one({"name": "agent1"})


def test_ticket_claim_kept_while_busy_v1_agent_finishes_its_job(
    mongo_app, agent_auth_header
):
    """A busy agent commanded into maintenance keeps its ticket claim.

    It reports online job phases until its job ends; the claim is only
    cleared once an online command is acknowledged.
    """
    app, mongo = mongo_app
    mongo.agents.insert_one(
        {
            "name": "agent1",
            "mode": {"value": "online"},
            "commanded_mode": {"value": "maintenance"},
            "jira_ticket": {"key": "TESTOPS-1", "token": "t"},
        }
    )

    for state in ("provision", "test", "offline"):
        app.post(
            "/v1/agents/data/agent1",
            json={"state": state},
            headers=agent_auth_header,
        )
        record = mongo.agents.find_one({"name": "agent1"})
        assert record["jira_ticket"]["key"] == "TESTOPS-1"

    _command_mode(app, "online")
    app.post(
        "/v1/agents/data/agent1",
        json={"state": "waiting"},
        headers=agent_auth_header,
    )
    record = mongo.agents.find_one({"name": "agent1"})
    assert "jira_ticket" not in record
    assert "commanded_mode" not in record


def test_claim_made_after_the_snapshot_is_kept(mongo_app, agent_auth_header):
    """Marking an agent broken while it reports online keeps the claim."""
    app, mongo = mongo_app
    mongo.agents.insert_one({"name": "agent1", "mode": {"value": "online"}})
    find_one = mongomock.collection.Collection.find_one
    upgrade = database._upgrade_db_agent_v1_to_v2
    armed = []

    def upgrade_then_arm(agent_name):
        upgrade(agent_name)
        armed.append(True)

    def find_then_mark_broken(collection, *args, **kwargs):
        agent = find_one(collection, *args, **kwargs)
        if armed == [True] and args == ({"name": "agent1"},):
            armed.append(False)
            database.set_agent_commanded_mode(
                "agent1", "maintenance", "broken", "admin"
            )
            database.claim_agent_jira_ticket("agent1")
        return agent

    # Mark the agent broken right after the heartbeat reads its record
    with (
        patch.object(database, "_upgrade_db_agent_v1_to_v2", upgrade_then_arm),
        patch.object(
            mongomock.collection.Collection,
            "find_one",
            autospec=True,
            side_effect=find_then_mark_broken,
        ),
    ):
        _report(app, agent_auth_header, "online")

    record = mongo.agents.find_one({"name": "agent1"})
    assert record["commanded_mode"]["value"] == "maintenance"
    assert "jira_ticket" in record


def test_racing_reports_create_one_ticket(mongo_app, ticket_mock):
    """Reports that all saw the agent online still open a single ticket."""
    app, mongo = mongo_app
    mongo.agents.insert_one(
        {
            "name": "agent1",
            "mode": {"value": "maintenance"},
            "jira_space": "TESTOPS",
        }
    )

    with app.application.test_request_context():
        for _ in range(3):
            tickets.create_ticket_if_agent_self_maintenance(
                "agent1", "online", None, "maintenance", client_id="agent"
            )

    assert ticket_mock.call_count == 1
    record = mongo.agents.find_one({"name": "agent1"})
    assert record["jira_ticket"]["key"] == "TESTOPS-1"


def test_command_issued_after_the_snapshot_is_kept(mongo_app, ticket_mock):
    """A command set while the heartbeat was handled is not overwritten."""
    app, mongo = mongo_app
    mongo.agents.insert_one(
        {
            "name": "agent1",
            "mode": {"value": "maintenance"},
            "jira_space": "TESTOPS",
        }
    )
    _command_mode(app, "online", "back in service")

    with app.application.test_request_context():
        tickets.create_ticket_if_agent_self_maintenance(
            "agent1", "online", None, "maintenance", client_id="agent"
        )

    ticket_mock.assert_not_called()
    record = mongo.agents.find_one({"name": "agent1"})
    assert record["commanded_mode"]["value"] == "online"
    assert record["commanded_mode"]["comment"] == "back in service"
    assert "jira_ticket" not in record


@pytest.mark.parametrize("issue_key", ["TESTOPS-1", None])
def test_stale_ticket_result_is_not_applied(
    mongo_app, agent_auth_header, ticket_mock, issue_key
):
    """A reply for an earlier maintenance leaves the current one alone."""
    app, mongo = mongo_app
    ticket_mock.return_value = issue_key
    spawned = []
    with patch.object(
        tickets, "_spawn", lambda func, *args: spawned.append((func, args))
    ):
        _report(app, agent_auth_header, "maintenance")
        _report(app, agent_auth_header, "maintenance")
        _report(app, agent_auth_header, "online")
        _report(app, agent_auth_header, "maintenance", comment="again")

    assert len(spawned) == 2
    func, args = spawned[0]
    func(*args)

    record = mongo.agents.find_one({"name": "agent1"})
    assert record["jira_ticket"]["key"] is None
    assert record["jira_ticket"]["token"] == spawned[1][1][-1]
    assert record["commanded_mode"]["comment"] == "again"


def test_unconfigured_jira_leaves_agent_alone(
    mongo_app, agent_auth_header, ticket_mock
):
    """Without Jira settings the server doesn't command maintenance."""
    app, mongo = mongo_app

    with patch.object(tickets, "is_configured", return_value=False):
        _report(app, agent_auth_header, "maintenance")

    ticket_mock.assert_not_called()
    assert "commanded_mode" not in mongo.agents.find_one({"name": "agent1"})


def test_link_without_label_still_creates_ticket(
    mongo_app, agent_auth_header, ticket_mock
):
    """Links stored without a label don't break the description."""
    app, mongo = mongo_app
    mongo.agents.insert_one(
        {
            "name": "agent1",
            "jira_space": "TESTOPS",
            "links": [{"url": "https://example.com"}],
        }
    )

    _report(app, agent_auth_header, "maintenance")

    description = ticket_mock.call_args.kwargs["description"]
    assert "Link (link): https://example.com" in description


# ---------------------------------------------------------------------------
# POST /v2/agents/{name}/broken  — a user reports an agent as broken
# ---------------------------------------------------------------------------


def _mark_broken(app, description="it is broken", role=None):
    header = get_access_token_header(
        "user@example.com", role or ServerRoles.CONTRIBUTOR
    )
    return app.post(
        "/v2/agents/agent1/broken",
        json={"description": description},
        headers=header,
    )


def test_mark_broken_commands_maintenance_and_opens_ticket(
    mongo_app, ticket_mock, monkeypatch
):
    """Marking an agent as broken reports who did it and recent failures."""
    app, mongo = mongo_app
    monkeypatch.setenv("JIRA_BASE_URL", "https://jira.example.com/")
    mongo.agents.insert_one({"name": "agent1", "jira_space": "TESTOPS"})
    failure = {
        "job_id": "failed-job",
        "exit_code": 1,
        "detail": "provision_fail",
        "timestamp": datetime.now(timezone.utc),
    }

    with patch.object(database, "get_provision_log", return_value=[failure]):
        output = _mark_broken(app, "  it is broken  ")

    assert output.status_code == HTTPStatus.OK
    assert output.json == {
        "agent": "agent1",
        "commanded_mode": "maintenance",
        "jira": "created",
        "jira_space": "TESTOPS",
        "jira_host": "jira.example.com",
        "jira_ticket": None,
    }
    commanded = mongo.agents.find_one({"name": "agent1"})["commanded_mode"]
    assert commanded["value"] == "maintenance"
    assert commanded["changed_by"] == "user@example.com"
    comment = "Marked as broken by user@example.com: it is broken"
    assert commanded["comment"].endswith(comment)
    kwargs = ticket_mock.call_args.kwargs
    assert kwargs["summary"] == "Agent agent1 was marked as broken"
    assert "Reported by: user@example.com" in kwargs["description"]
    assert "failed-job" in kwargs["description"]


@pytest.mark.parametrize("key", ["TESTOPS-7", None])
@pytest.mark.parametrize(
    ("space", "configured"),
    [("TESTOPS", True), (None, True), ("TESTOPS", False)],
)
def test_mark_broken_with_existing_ticket(
    mongo_app, ticket_mock, key, space, configured
):
    """An agent with a ticket gets no new one; its key is returned.

    The existing ticket is reported even if Jira can no longer be used.
    """
    app, mongo = mongo_app
    mongo.agents.insert_one(
        {"name": "agent1", "jira_space": space, "jira_ticket": {"key": key}}
    )

    with patch.object(tickets, "is_configured", return_value=configured):
        output = _mark_broken(app)

    assert output.status_code == HTTPStatus.OK
    assert output.json["jira"] == "existing"
    assert output.json["jira_ticket"] == key
    ticket_mock.assert_not_called()


@pytest.mark.parametrize(
    ("agent", "configured", "outcome"),
    [
        ({"name": "agent1"}, True, "no_space"),
        ({"name": "agent1", "jira_space": "TESTOPS"}, False, "not_configured"),
    ],
)
def test_mark_broken_without_jira(
    mongo_app, ticket_mock, agent, configured, outcome
):
    """Without Jira the agent is still put into maintenance."""
    app, mongo = mongo_app
    mongo.agents.insert_one(agent)

    with patch.object(tickets, "is_configured", return_value=configured):
        output = _mark_broken(app)

    assert output.status_code == HTTPStatus.OK
    assert output.json["jira"] == outcome
    assert output.json["jira_ticket"] is None
    ticket_mock.assert_not_called()
    record = mongo.agents.find_one({"name": "agent1"})
    assert record["commanded_mode"]["value"] == "maintenance"


@pytest.mark.parametrize(
    ("description", "message"),
    [
        ("   ", "A description is required"),
        (
            "x" * (tickets.BROKEN_DESCRIPTION_MAX + 1),
            "The description must be at most",
        ),
    ],
)
def test_mark_broken_rejects_bad_description(
    mongo_app, ticket_mock, description, message
):
    """An empty or too long description is rejected."""
    app, mongo = mongo_app
    mongo.agents.insert_one({"name": "agent1", "jira_space": "TESTOPS"})

    output = _mark_broken(app, description)

    assert output.status_code == HTTPStatus.BAD_REQUEST
    assert output.json["message"].startswith(message)
    assert "commanded_mode" not in mongo.agents.find_one({"name": "agent1"})
    ticket_mock.assert_not_called()


def test_mark_broken_missing_agent(mongo_app):
    """Marking an unknown agent as broken returns 404."""
    app, mongo = mongo_app

    output = _mark_broken(app)

    assert output.status_code == HTTPStatus.NOT_FOUND
    assert output.json["message"] == "Agent not found"
    assert mongo.agents.find_one({"name": "agent1"}) is None


@pytest.mark.parametrize("field", ["mode", "commanded_mode"])
def test_mark_broken_rejects_agent_in_maintenance(
    mongo_app, ticket_mock, field
):
    """An agent already in, or commanded into, maintenance is a conflict."""
    app, mongo = mongo_app
    mongo.agents.insert_one(
        {
            "name": "agent1",
            "jira_space": "TESTOPS",
            field: {"value": "maintenance", "changed_by": "admin-id"},
        }
    )

    output = _mark_broken(app)

    assert output.status_code == HTTPStatus.CONFLICT
    assert output.json["message"] == "agent1 is already in maintenance."
    record = mongo.agents.find_one({"name": "agent1"})
    assert record[field]["changed_by"] == "admin-id"
    ticket_mock.assert_not_called()


@pytest.mark.parametrize("mode", ["offline", "restart"])
def test_mark_broken_keeps_pending_command(mongo_app, ticket_mock, mode):
    """A command the agent has not applied yet is never overwritten."""
    app, mongo = mongo_app
    mongo.agents.insert_one(
        {
            "name": "agent1",
            "jira_space": "TESTOPS",
            "mode": {"value": "online"},
            "commanded_mode": {"value": mode, "changed_by": "admin-id"},
        }
    )

    output = _mark_broken(app)

    assert output.status_code == HTTPStatus.CONFLICT
    assert output.json["message"] == (
        "agent1 has a pending command that it has not applied yet; "
        "try again once it has."
    )
    record = mongo.agents.find_one({"name": "agent1"})
    assert record["commanded_mode"] == {
        "value": mode,
        "changed_by": "admin-id",
    }
    ticket_mock.assert_not_called()


def test_mark_broken_concurrently_is_a_conflict(mongo_app, ticket_mock):
    """Losing a race to another report says the agent is in maintenance."""
    app, mongo = mongo_app
    mongo.agents.insert_one({"name": "agent1", "jira_space": "TESTOPS"})

    def other_report_wins(agent_name, *_args, **_kwargs):
        mongo.agents.update_one(
            {"name": agent_name},
            {"$set": {"commanded_mode": {"value": "maintenance"}}},
        )
        return False

    with patch(
        "testflinger.jira.tickets.database.set_agent_commanded_mode_if_unset",
        side_effect=other_report_wins,
    ):
        output = _mark_broken(app)

    assert output.status_code == HTTPStatus.CONFLICT
    assert output.json["message"] == "agent1 is already in maintenance."
    ticket_mock.assert_not_called()


def test_mark_broken_rejects_agent_credentials(mongo_app, agent_auth_header):
    """Agents cannot mark an agent as broken."""
    app, mongo = mongo_app
    mongo.agents.insert_one({"name": "agent1"})

    output = app.post(
        "/v2/agents/agent1/broken",
        json={"description": "it is broken"},
        headers=agent_auth_header,
    )

    assert output.status_code == HTTPStatus.FORBIDDEN
    assert "commanded_mode" not in mongo.agents.find_one({"name": "agent1"})


# ---------------------------------------------------------------------------
# GET /v2/agents/{name}/broken  — preview marking an agent as broken
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("agent", "configured", "outcome", "key"),
    [
        ({"jira_space": "TESTOPS"}, True, "created", None),
        (
            {"jira_space": "TESTOPS", "jira_ticket": {"key": "TESTOPS-7"}},
            True,
            "existing",
            "TESTOPS-7",
        ),
        ({}, True, "no_space", None),
        ({"jira_space": "TESTOPS"}, False, "not_configured", None),
        ({"jira_ticket": {"key": "TESTOPS-7"}}, True, "existing", "TESTOPS-7"),
        (
            {"jira_space": "TESTOPS", "jira_ticket": {"key": "TESTOPS-7"}},
            False,
            "existing",
            "TESTOPS-7",
        ),
    ],
)
def test_mark_broken_preview(
    mongo_app, monkeypatch, agent, configured, outcome, key
):
    """The preview tells what marking the agent would do in Jira."""
    app, mongo = mongo_app
    monkeypatch.setenv("JIRA_BASE_URL", "https://jira.example.com/")
    mongo.agents.insert_one({"name": "agent1", **agent})

    with patch.object(tickets, "is_configured", return_value=configured):
        output = app.get(
            "/v2/agents/agent1/broken",
            headers=get_access_token_header(
                "user@example.com", ServerRoles.CONTRIBUTOR
            ),
        )

    assert output.status_code == HTTPStatus.OK
    assert output.json == {
        "agent": "agent1",
        "in_maintenance": False,
        "jira": outcome,
        "jira_space": agent.get("jira_space"),
        "jira_host": "jira.example.com",
        "jira_ticket": key,
    }
    assert "commanded_mode" not in mongo.agents.find_one({"name": "agent1"})


def test_mark_broken_preview_agent_in_maintenance(mongo_app):
    """The preview tells if the agent is already in maintenance."""
    app, mongo = mongo_app
    mongo.agents.insert_one(
        {"name": "agent1", "commanded_mode": {"value": "maintenance"}}
    )

    output = app.get(
        "/v2/agents/agent1/broken",
        headers=get_access_token_header(
            "user@example.com", ServerRoles.CONTRIBUTOR
        ),
    )

    assert output.status_code == HTTPStatus.OK
    assert output.json["in_maintenance"] is True


def test_mark_broken_preview_missing_agent(mongo_app):
    """Previewing an unknown agent returns 404."""
    app, _ = mongo_app

    output = app.get(
        "/v2/agents/agent1/broken",
        headers=get_access_token_header(
            "user@example.com", ServerRoles.CONTRIBUTOR
        ),
    )

    assert output.status_code == HTTPStatus.NOT_FOUND
