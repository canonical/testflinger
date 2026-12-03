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
"""Testflinger v2 OpenAPI schemas."""

from apiflask import Schema, fields
from apiflask.validators import OneOf
from testflinger_common.enums import AgentMode, AgentState

from testflinger.api.schemas import AgentJob, AgentLink
from testflinger.jira.tickets import BrokenJiraOutcome

# Valid agent modes (v2 API constraint; v1 has no validation)
ValidAgentModes = [mode.value for mode in AgentMode]

# Valid agent input states (excludes UNKNOWN which v1 can send)
# UNKNOWN is excluded because v2 agents should report determinate states.
# V1 agents can send "unknown" (the v1 API has no validation), but the
# server translates it to ONLINE mode with no sub-state when stored.
# TODO: remove unsupported states when V1 is no longer supported.
ValidAgentInputStates = [
    state.value
    for state in AgentState
    if state
    not in {
        AgentState.UNKNOWN,
        AgentState.OFFLINE,
        AgentState.MAINTENANCE,
        AgentState.RESTART,
    }
]


class AgentInV2(Schema):
    """Agent data input schema (agent-role callers only).

    ``mode`` is the agent's current operating mode (reported by the agent).
    ``state`` is the sub-state within the active mode and is only meaningful
    for :attr:`AgentMode.ONLINE` and :attr:`AgentMode.MAINTENANCE`;
    :attr:`AgentMode.OFFLINE` and :attr:`AgentMode.RESTART` carry no
    sub-state.  The mode/state combination is checked in the route handler.

    Note:
    ``commanded_mode`` and ``comment`` are intentionally absent: those are
    set by admin callers via
    ``PATCH /v2/agents/{name}/commanded_mode``.
    """

    identifier = fields.String(required=False)
    job_id = fields.String(required=False)
    location = fields.String(required=False)
    log = fields.List(fields.String(), required=False)
    provision_type = fields.String(required=False)
    queues = fields.List(fields.String(), required=False)
    mode = fields.String(required=False, validate=OneOf(ValidAgentModes))
    comment = fields.String(required=False)
    state = fields.String(
        required=False, validate=OneOf(ValidAgentInputStates)
    )
    links = fields.List(fields.Nested(AgentLink), required=False)
    jira_space = fields.String(required=False)


class CommandedModeIn(Schema):
    """Input schema for the PATCH commanded_mode endpoint.

    ``commanded_mode`` is required; ``comment`` is optional and an empty
    string clears any existing comment on the agent record.
    """

    commanded_mode = fields.String(
        required=True, validate=OneOf(ValidAgentModes)
    )
    comment = fields.String(required=False, load_default="")


class MarkBrokenIn(Schema):
    """Input schema for marking an agent as broken.

    ``description`` explains what is wrong with the agent; it is stripped
    and must then be non-empty and at most ``BROKEN_DESCRIPTION_MAX``
    characters, which the route handler checks.
    """

    description = fields.String(required=True)


class BrokenJiraOut(Schema):
    """What marking an agent as broken does, or would do, in Jira.

    ``jira`` is ``created`` when a new ticket is opened in the agent's
    ``jira_space``, ``existing`` when the agent already has a ticket whose
    key, if known yet, is in ``jira_ticket``, ``no_space`` when the agent
    has no Jira space and ``not_configured`` when Jira is not configured on
    the server. ``jira_host`` is the host name of the Jira site, if set.
    """

    agent = fields.String(required=True)
    jira = fields.String(
        required=True,
        validate=OneOf([outcome.value for outcome in BrokenJiraOutcome]),
    )
    jira_space = fields.String(required=True, allow_none=True)
    jira_host = fields.String(required=True, allow_none=True)
    jira_ticket = fields.String(required=True, allow_none=True)


class MarkBrokenPreviewOut(BrokenJiraOut):
    """Output schema for previewing marking an agent as broken.

    ``in_maintenance`` is true if the agent is already in, or commanded
    into, maintenance, in which case it cannot be marked as broken.
    """

    in_maintenance = fields.Boolean(required=True)


class MarkBrokenOut(BrokenJiraOut):
    """Output schema for marking an agent as broken.

    ``jira`` is ``created`` when a new ticket is being created in the
    background.
    """

    commanded_mode = fields.String(
        required=True, validate=OneOf(ValidAgentModes)
    )


class ModeOut(Schema):
    """Nested schema for mode information with metadata."""

    value = fields.String(required=False, validate=OneOf(ValidAgentModes))
    changed_at = fields.DateTime(required=False)
    changed_by = fields.String(required=False)
    comment = fields.String(required=False)


class CommandedModeOut(Schema):
    """Nested schema for commanded mode information with metadata."""

    value = fields.String(required=False, validate=OneOf(ValidAgentModes))
    changed_at = fields.DateTime(required=False)
    changed_by = fields.String(required=False)
    comment = fields.String(required=False)


class StateOut(Schema):
    """Nested schema for state information with metadata."""

    value = fields.String(required=False)
    changed_at = fields.DateTime(required=False)


class JiraTicketOut(Schema):
    """Nested schema for the Jira ticket open for an agent."""

    key = fields.String(required=False, allow_none=True)
    created_at = fields.DateTime(required=False)


class AgentOutV2(Schema):
    """Agent data output schema.

    The schema uses nested structures to group related fields:
    - ``mode``: Operating mode with metadata (value, changed_at, changed_by)
    - ``commanded_mode``: Commanded mode with metadata (value, changed_at,
      changed_by, comment)
    - ``state``: Sub-state within active mode with metadata (value, changed_at)
    """

    name = fields.String(required=True)
    mode = fields.Nested(ModeOut, required=False)
    commanded_mode = fields.Nested(CommandedModeOut, required=False)
    state = fields.Nested(StateOut, required=False)
    job_id = fields.String(required=False)
    queues = fields.List(fields.String(), required=False)
    location = fields.String(required=False)
    provision_type = fields.String(required=False)
    restricted_to = fields.Dict(required=False)
    job = fields.Nested(AgentJob, required=False, allow_none=True)
    links = fields.List(fields.Nested(AgentLink), required=False)
    jira_space = fields.String(required=False)
    jira_ticket = fields.Nested(JiraTicketOut, required=False)
