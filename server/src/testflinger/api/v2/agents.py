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
"""Agent endpoints for the v2 API.

Adds `mode`, `commanded_mode`, and `state` to agent data.
"""

from datetime import datetime, timezone
from http import HTTPStatus

from apiflask import abort
from flask import g, jsonify
from testflinger_common.enums import AgentMode, ServerRoles

from testflinger import database, jira
from testflinger.api.auth import authenticate, require_role
from testflinger.api.v2 import schemas, v2
from testflinger.jira import tickets
from testflinger.jira.client import jira_host


def _attach_restricted_to(agents: list[dict]) -> None:
    """Annotate each agent with the owners of its restricted queues.

    :param agents: Agent records to annotate in place.
    """
    restricted_queues = database.get_restricted_queues()
    restricted_queues_owners = database.get_restricted_queues_owners()

    for agent in agents:
        agent["restricted_to"] = {
            queue: restricted_queues_owners[queue]
            for queue in agent.get("queues", [])
            if queue in restricted_queues
            and restricted_queues_owners.get(queue)
        }


def _check_mode_state(json_data: dict) -> list[str]:
    """Validate mode/state combination against v2 API contract.

    For modes that support sub-state (ONLINE, MAINTENANCE), state may be
    provided. For modes that do not (OFFLINE, RESTART), state must not
    appear. When a mode which does not support sub-state is provided, the
    state is cleared.

    :param json_data: Parsed request body; not modified.
    :return: Field names to unset (e.g., ["state"] for no-substate modes).
    :raises HTTPException: 400 if mode and state violate the v2 contract.
    """
    mode = json_data.get("mode")
    if mode is None or AgentMode(mode).has_substate:
        return []

    if json_data.get("state") is not None:
        abort(
            HTTPStatus.BAD_REQUEST,
            message=f"mode={mode} does not take a state",
        )
    # Drop any sub-state left over from the previous mode.
    return ["state"]


@v2.get("/agents/data")
@authenticate
@require_role(ServerRoles.ADMIN, ServerRoles.MANAGER, ServerRoles.CONTRIBUTOR)
@v2.output(schemas.AgentOutV2(many=True))
def agents_get_all():
    """Get all agent data."""
    agents = database.get_agents_v2()
    _attach_restricted_to(agents)
    return agents


@v2.get("/agents/<agent_name>/data")
@authenticate
@require_role(*ServerRoles)
@v2.output(schemas.AgentOutV2)
def agents_get_one(agent_name):
    """Get the information from a specified agent.

    :param agent_name:
        String with the name of the agent to retrieve information from.
    :return:
        JSON data with the specified agent information.
    """
    agent_data = database.get_agent_info(agent_name)
    if not agent_data:
        abort(HTTPStatus.NOT_FOUND, message="Agent not found")

    _attach_restricted_to([agent_data])
    return agent_data


@v2.post("/agents/<agent_name>/data")
@authenticate
@require_role(ServerRoles.AGENT)
@v2.input(schemas.AgentInV2, location="json")
def agents_post(agent_name, json_data):
    """Post agent heartbeat data to the server.

    Called by the agent on each poll cycle to report its current operating
    mode, sub-state, queues, location, and log lines.  Only agent-role
    credentials are accepted; use ``PATCH /v2/agents/{name}/commanded_mode``
    to command a mode change as an admin.

    The json sent to this endpoint may contain:
    {
        "mode": string,          # Agent's current operating mode
        "state": string,         # Sub-state within that mode, where applicable
        "queues": array[string], # Queues the device is listening on
        "location": string,      # Location of the device
        "job_id": string,        # Job ID the device is running, if any
        "log": array[string],    # push and keep only the last 100 lines
    }
    """
    unset = _check_mode_state(json_data)

    # Convert v2 REST input format (flat strings) to v2 database format
    # (nested dicts)
    # This is where the REST API schema becomes database schema
    updated_at = datetime.now(timezone.utc)

    if isinstance(json_data.get("mode"), str):
        json_data["mode"] = {
            "value": json_data["mode"],
            "changed_at": updated_at,
        }

    if isinstance(json_data.get("state"), str):
        json_data["state"] = {
            "value": json_data["state"],
            "changed_at": updated_at,
        }

    json_data["name"] = agent_name
    json_data["updated_at"] = updated_at
    # extract log from data so we can push it instead of setting it
    log = json_data.pop("log", [])

    previous_mode, previous_commanded_mode = database.get_agent_mode_snapshot(
        agent_name
    )
    mode = (json_data.get("mode") or {}).get("value")
    comment = json_data.get("comment")
    links = json_data.get("links")
    database.upsert_agent_document(
        agent_name,
        json_data,
        log,
        changed_by=g.client_id,
        upsert=True,
        unset=unset,
    )
    jira.create_ticket_if_agent_self_maintenance(
        agent_name,
        previous_mode,
        previous_commanded_mode,
        mode,
        client_id=g.client_id,
        comment=comment,
        links=links,
    )

    # Set a session cookie to identify the agent for future requests
    response = jsonify({"status": "OK"})
    response.set_cookie(
        "agent_name", agent_name, httponly=True, samesite="Strict"
    )
    return response


@v2.patch("/agents/<agent_name>/commanded_mode")
@authenticate
@require_role(ServerRoles.ADMIN)
@v2.input(schemas.CommandedModeIn, location="json")
@v2.doc(responses={204: "No Content"})
def agents_patch_commanded_mode(agent_name, json_data):
    """Command an agent to change its operating mode.

    Sets ``commanded_mode`` and an optional ``comment`` on the agent record.
    The agent will adopt the mode on its next poll and report back via
    ``mode``.

    Returns 404 if the agent does not exist; admins cannot create agents
    through this endpoint.
    """
    if not database.get_agent_info(agent_name):
        abort(HTTPStatus.NOT_FOUND, message="Agent not found")

    database.set_agent_commanded_mode(
        agent_name,
        json_data["commanded_mode"],
        json_data.get("comment", ""),
        changed_by=g.client_id,
    )
    return "", HTTPStatus.NO_CONTENT


@v2.get("/agents/<agent_name>/broken")
@authenticate
@require_role(ServerRoles.ADMIN, ServerRoles.MANAGER, ServerRoles.CONTRIBUTOR)
@v2.output(schemas.MarkBrokenPreviewOut)
@v2.doc(responses={404: "Agent not found"})
def agents_mark_broken_preview(agent_name):
    """Preview what marking an agent as broken would do.

    Tells whether the agent is already in maintenance and, like the
    "Mark as Broken" dialog of the web UI, what would happen in Jira.

    Returns 404 if the agent does not exist.
    """
    agent = database.get_agent_info(agent_name)
    if not agent:
        abort(HTTPStatus.NOT_FOUND, message="Agent not found")

    outcome, ticket_key = tickets.broken_jira_preview(agent)
    return {
        "agent": agent_name,
        "in_maintenance": tickets.in_maintenance(agent),
        "jira": outcome.value,
        "jira_space": agent.get("jira_space"),
        "jira_host": jira_host(),
        "jira_ticket": ticket_key,
    }


@v2.post("/agents/<agent_name>/broken")
@authenticate
@require_role(ServerRoles.ADMIN, ServerRoles.MANAGER, ServerRoles.CONTRIBUTOR)
@v2.input(schemas.MarkBrokenIn, location="json")
@v2.output(schemas.MarkBrokenOut)
@v2.doc(
    responses={
        400: "Empty or too long description",
        404: "Agent not found",
        409: "Agent already in maintenance or has a pending command",
    }
)
def agents_mark_broken(agent_name, json_data):
    """Report an agent as broken.

    The agent is commanded into maintenance and, if it has a Jira space and
    Jira is configured, a ticket is opened in the background with the
    description and the agent's recent provision failures. This is the API
    counterpart of the "Mark as Broken" button of the web UI.

    Returns 400 if the stripped description is empty or too long, 404 if
    the agent does not exist and 409 if it is already in, or commanded
    into, maintenance, or has not yet applied another commanded mode.
    """
    agent = database.get_agent_info(agent_name)
    if not agent:
        abort(HTTPStatus.NOT_FOUND, message="Agent not found")

    # Without OIDC, anonymous callers have no client id
    reporter = g.client_id or "anonymous"
    try:
        outcome, ticket_key = tickets.mark_agent_broken(
            agent_name, agent, json_data["description"], reporter
        )
    except tickets.InvalidDescriptionError as error:
        abort(HTTPStatus.BAD_REQUEST, message=str(error))
    except (
        tickets.AlreadyInMaintenanceError,
        tickets.CommandPendingError,
    ) as error:
        abort(HTTPStatus.CONFLICT, message=str(error))

    return {
        "agent": agent_name,
        "commanded_mode": AgentMode.MAINTENANCE.value,
        "jira": outcome.value,
        "jira_space": agent.get("jira_space"),
        "jira_host": jira_host(),
        "jira_ticket": ticket_key,
    }
