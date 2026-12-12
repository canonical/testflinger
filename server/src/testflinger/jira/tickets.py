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

"""Helpers to create Jira tickets for agents."""

import logging
import os
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum

from flask import current_app, has_request_context, request
from testflinger_common.enums import AgentMode, LogType, TestPhase

from testflinger import database
from testflinger.jira.client import JiraClient, is_configured
from testflinger.jira.exceptions import JiraError
from testflinger.job_yaml import build_job_yaml

logger = logging.getLogger(__name__)

DEFAULT_ISSUE_TYPE = "Lab Support Request"
SERVER_CLIENT_ID = "testflinger-server"
JOB_DEFINITION_FILENAME = "job_definition.yaml"
PROVISION_OUTPUT_FILENAME = "provision-output.log"

# Provision failures shown and reported when an agent is marked as broken
BROKEN_FAILURES_DAYS = 7
BROKEN_FAILURES_LIMIT = 10
BROKEN_DESCRIPTION_MAX = 2000


@dataclass(frozen=True)
class MaintenanceReport:
    """What an agent reported when it put itself into maintenance."""

    client_id: str | None
    time: str
    comment: str | None = None
    details: list[str] = field(default_factory=list)
    links: list[dict] = field(default_factory=list)
    server_url: str | None = None
    provision_failures: list[dict] = field(default_factory=list)
    provision_failures_total: int | None = None
    provision_failures_days: int | None = None
    provision_failures_truncated: bool = False


@dataclass(frozen=True)
class JobDetails:
    """The job an agent was running, as attached to its ticket."""

    job_id: str
    job_definition: str = ""
    provision_output: str = ""

    @property
    def attachments(self) -> dict[str, str]:
        """Return the non-empty files to attach, by file name."""
        files = {
            JOB_DEFINITION_FILENAME: self.job_definition,
            PROVISION_OUTPUT_FILENAME: self.provision_output,
        }
        return {name: content for name, content in files.items() if content}


def _spawn(func, *args) -> None:
    """Run a function in a background thread.

    Jira can be slow or unreachable, and agents' heartbeats must not wait
    for it.
    """
    threading.Thread(target=func, args=args, daemon=True).start()


def _comment_of(document: dict | None) -> str:
    """Return the comment stored on a mode document, if any."""
    return (document or {}).get("comment") or ""


def _mode_line(label: str, document: dict | None) -> str:
    """Describe a mode document as ``label: value (comment)``."""
    if not document or not document.get("value"):
        return f"{label}: none"
    comment = _comment_of(document)
    suffix = f" ({comment})" if comment else ""
    return f"{label}: {document['value']}{suffix}"


def _provision_output(job_id: str, job: dict) -> str:
    """Return the standard output of the provision phase of a job.

    Output is read from the log store, falling back to the result data
    of jobs whose output is stored there.
    """
    logs = database.get_job_log(
        job_id, LogType.STANDARD_OUTPUT, TestPhase.PROVISION
    )
    key = f"{TestPhase.PROVISION}_{LogType.STANDARD_OUTPUT}"
    return logs or (job.get("result_data") or {}).get(key) or ""


def _job_definition(job: dict) -> str:
    """Return the job queue and provision data of a job as YAML."""
    job_data = job.get("job_data") or {}
    definition = {
        key: job_data[key]
        for key in ("job_queue", "provision_data")
        if key in job_data
    }
    return build_job_yaml(definition) if definition else ""


def _job_details(job_id: str | None) -> JobDetails | None:
    """Fetch the definition and provision output of an agent's job.

    Failures are logged so the ticket is still created without them.
    """
    if not job_id:
        return None
    try:
        job = database.get_job_document(job_id) or {}
        return JobDetails(
            job_id=job_id,
            job_definition=_job_definition(job),
            provision_output=_provision_output(job_id, job),
        )
    except Exception:
        logger.exception("Failed to fetch details of job %s", job_id)
        return JobDetails(job_id=job_id)


def _job_link(job_id: str, server_url: str | None) -> str:
    """Return a link to a job on the server, or its id if unknown."""
    if server_url:
        return f"{server_url.rstrip('/')}/jobs/{job_id}"
    return job_id


def _failure_line(failure: dict, server_url: str | None) -> str:
    """Describe a provision log entry of a failed provision."""
    timestamp = failure.get("timestamp")
    if isinstance(timestamp, datetime):
        timestamp = timestamp.strftime("%Y-%m-%d %H:%M:%S")
    line = (
        f"- {timestamp or 'unknown time'}: "
        f"job {_job_link(failure.get('job_id') or 'unknown', server_url)}, "
        f"exit code {failure.get('exit_code')}"
    )
    detail = failure.get("detail")
    return f"{line} ({detail})" if detail else line


def _failures_header(report: MaintenanceReport) -> str:
    """Describe how many of the agent's provision failures are listed."""
    if report.provision_failures_total is None:
        return "Recent provision failures:"
    at_least = "at least " if report.provision_failures_truncated else ""
    counts = (
        f"{len(report.provision_failures)} of "
        f"{at_least}{report.provision_failures_total}"
    )
    if report.provision_failures_days:
        counts += f" in the last {report.provision_failures_days} days"
    return f"Recent provision failures ({counts}):"


def _ticket_description(
    agent_name: str,
    agent: dict,
    report: MaintenanceReport,
    job: JobDetails | None = None,
) -> str:
    """Build the ticket text from the agent record and its report."""
    job_link = _job_link(job.job_id, report.server_url) if job else "none"
    lines = [
        f"Agent: {agent_name}",
        f"Reported by: {report.client_id or 'N/A'}",
        f"Time: {report.time}",
        f"Location: {agent.get('location') or 'unknown'}",
        f"Queues: {', '.join(agent.get('queues') or []) or 'none'}",
        f"Provision type: {agent.get('provision_type') or 'unknown'}",
        f"Identifier: {agent.get('identifier') or 'unknown'}",
        f"Job: {job_link}",
        _mode_line("Mode", agent.get("mode")),
        _mode_line("Commanded mode", agent.get("commanded_mode")),
        f"State: {(agent.get('state') or {}).get('value') or 'none'}",
    ]
    if report.comment:
        lines.append(f"Comment: {report.comment}")
    lines.extend(report.details)
    links = report.links or agent.get("links") or []
    lines.extend(
        f"Link ({link.get('label') or 'link'}): {link['url']}"
        for link in links
        if link.get("url")
    )
    if report.provision_failures:
        lines.append(_failures_header(report))
        lines.extend(
            _failure_line(failure, report.server_url)
            for failure in report.provision_failures
        )
    return "\n".join(lines)


def _create_ticket(
    app,
    agent_name: str,
    agent: dict,
    summary: str,
    report: MaintenanceReport,
    token: str,
) -> None:
    """Create the claimed Jira ticket and add its key to the comment.

    The result is only recorded while the claim is still current, so a
    reply that arrives after the agent was back online (or started a new
    maintenance) doesn't touch the agent.
    """
    with app.app_context():
        issue_key = None
        try:
            job = _job_details(agent.get("job_id"))
            issue_key = create_agent_ticket(
                agent_name,
                summary=summary,
                description=_ticket_description(
                    agent_name, agent, report, job
                ),
                attachments=job.attachments if job else None,
            )
        except Exception:
            logger.exception(
                "Failed to create Jira ticket for agent %s", agent_name
            )
        try:
            if issue_key:
                if not database.set_agent_jira_ticket_key(
                    agent_name, token, issue_key
                ):
                    logger.warning(
                        "Agent %s was back online before Jira ticket %s "
                        "was created, not recording it",
                        agent_name,
                        issue_key,
                    )
                    return
                database.prefix_agent_comment(
                    agent_name, f"Jira ticket {issue_key}", token
                )
            else:
                database.prefix_agent_comment(
                    agent_name, "Jira ticket could not be created", token
                )
                database.release_agent_jira_ticket(agent_name, token)
        except Exception:
            logger.exception(
                "Failed to record Jira ticket for agent %s", agent_name
            )


def open_maintenance_ticket(
    agent_name: str,
    summary: str,
    report: MaintenanceReport,
    agent: dict | None = None,
    *,
    keep_pending_command: bool = False,
    changed_by: str = SERVER_CLIENT_ID,
) -> bool:
    """Command an agent into maintenance and open a Jira ticket about it.

    Every reason to open a ticket ends with the agent in maintenance, so
    all triggers share this. Maintenance is commanded straight away, keeping
    the existing comment. Only one ticket is open per agent at a time; it
    is created in the background so the caller never waits on Jira, then
    its key is stored on the agent and added to the comment.

    :param agent_name: Agent the ticket is about.
    :param summary: Ticket title.
    :param report: Who reported the problem, when, and any details.
    :param agent: The agent record, if the caller already has it.
    :param keep_pending_command: If True, do nothing when a mode is
        already commanded, since someone is then handling the agent.
    :param changed_by: Who the maintenance command is recorded as.
    :return: True if a new ticket is being created.
    """
    if agent is None:
        agent = database.get_agent_info(agent_name) or {}
    comment = report.comment or _comment_of(agent.get("commanded_mode"))
    if keep_pending_command:
        if not database.set_agent_commanded_mode_if_unset(
            agent_name,
            AgentMode.MAINTENANCE.value,
            comment,
            changed_by=changed_by,
        ):
            logger.info(
                "Agent %s already has a commanded mode, skipping Jira ticket",
                agent_name,
            )
            return False
    else:
        database.set_agent_commanded_mode(
            agent_name,
            AgentMode.MAINTENANCE.value,
            comment,
            changed_by=changed_by,
        )
    return _start_ticket(agent_name, summary, report, agent)


def _start_ticket(
    agent_name: str, summary: str, report: MaintenanceReport, agent: dict
) -> bool:
    """Start creating a Jira ticket for an agent commanded into maintenance.

    :return: True if a new ticket is being created.
    """
    if not agent.get("jira_space"):
        logger.warning(
            "Agent %s has no jira_space, skipping Jira ticket", agent_name
        )
        return False
    if not is_configured():
        logger.warning(
            "Jira is not configured, skipping Jira ticket for agent %s",
            agent_name,
        )
        return False
    token = database.claim_agent_jira_ticket(agent_name)
    if token is None:
        logger.info("Agent %s already has a Jira ticket", agent_name)
        return False
    if report.server_url is None and has_request_context():
        report = replace(report, server_url=request.url_root)
    app = current_app._get_current_object()  # noqa: SLF001
    _spawn(_create_ticket, app, agent_name, agent, summary, report, token)
    return True


def create_ticket_if_agent_self_maintenance(
    agent_name: str,
    previous_mode: str | None,
    previous_commanded_mode: str | None,
    mode: str | None,
    *,
    client_id: str | None,
    comment: str | None = None,
    links: list[dict] | None = None,
) -> None:
    """Open a Jira ticket if an agent put itself into maintenance mode.

    Call this after an agent's report was stored. A ticket is only created
    when the reported mode changes to maintenance and no mode was commanded,
    since a commanded mode means someone is already handling the agent.
    Heartbeats that keep the agent in maintenance don't match.

    :param agent_name: Name of the agent that reported.
    :param previous_mode: Mode the agent was in before the report.
    :param previous_commanded_mode: Mode commanded before the report.
    :param mode: Mode in the report, if any.
    :param client_id: Client id the report was made with.
    :param comment: Comment included in the report, if any.
    :param links: Links included in the report, if any.
    """
    if (
        previous_commanded_mode
        or previous_mode == AgentMode.MAINTENANCE
        or mode != AgentMode.MAINTENANCE
    ):
        return
    agent = database.get_agent_info(agent_name) or {}
    # Without ticketing, agents keep their existing behaviour
    if not agent.get("jira_space"):
        return
    if not is_configured():
        logger.warning(
            "Jira is not configured, skipping Jira ticket for agent %s",
            agent_name,
        )
        return
    report = MaintenanceReport(
        client_id=client_id,
        time=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        comment=comment,
        links=links or [],
    )
    open_maintenance_ticket(
        agent_name,
        f"Agent {agent_name} went into maintenance on its own",
        report,
        agent=agent,
        keep_pending_command=True,
    )


DEFAULT_MAX_PROVISION_FAILURES = 10


def get_max_provision_failures() -> int | None:
    """Return the configured consecutive provision failure limit.

    The limit is read from the ``MAX_PROVISION_FAILURES`` environment
    variable, defaulting to the charm's default when unset, empty or
    invalid. A non-positive value disables it.

    :return: The limit, or ``None`` if the limit is disabled.
    """
    value = os.environ.get("MAX_PROVISION_FAILURES", "").strip()
    if not value:
        return DEFAULT_MAX_PROVISION_FAILURES
    try:
        limit = int(value)
    except ValueError:
        logger.warning(
            "Invalid MAX_PROVISION_FAILURES value: %r, using %d",
            value,
            DEFAULT_MAX_PROVISION_FAILURES,
        )
        return DEFAULT_MAX_PROVISION_FAILURES
    return limit if limit > 0 else None


def command_maintenance_if_provision_failure_limit(
    agent_name: str,
    job_id: str | None,
    *,
    client_id: str | None,
    exit_code: int | None = None,
    detail: str | None = None,
) -> None:
    """Command maintenance if an agent failed to provision too many times.

    Call this after a failed provision was recorded. Once the agent's
    provision streak reaches the configured limit of consecutive failures
    (see :func:`get_max_provision_failures`), it is commanded into
    maintenance and a Jira ticket about the failing job is opened. Agents
    already in maintenance or with a pending command are left alone.

    :param agent_name: Name of the agent that failed to provision.
    :param job_id: The job whose provision failed last.
    :param client_id: Client id the failure was reported with.
    :param exit_code: Exit code of the last failed provision.
    :param detail: Detail reported with the last failed provision.
    """
    limit = get_max_provision_failures()
    if limit is None:
        return
    agent = database.get_agent_info(agent_name)
    if not agent or agent.get("provision_streak_type") != "fail":
        return
    failure_count = agent.get("provision_streak_count", 0)
    if failure_count < limit:
        return
    if (agent.get("mode") or {}).get("value") == AgentMode.MAINTENANCE:
        return
    report = MaintenanceReport(
        client_id=client_id,
        time=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        comment=(
            "Server commanded maintenance because the agent exceeded the "
            f"provision failure limit of {limit} "
            f"({failure_count} consecutive provision failures)"
        ),
        details=[
            f"Provision failures: {failure_count} consecutive (limit {limit})",
            f"Last exit code: {exit_code}",
            *([f"Last failure detail: {detail}"] if detail else []),
        ],
    )
    open_maintenance_ticket(
        agent_name,
        f"Agent {agent_name} exceeded the provision failure limit",
        report,
        agent={**agent, "job_id": job_id},
        keep_pending_command=True,
    )


def get_agent_space_key(agent_name: str) -> str | None:
    """Return the Jira space configured for an agent, if any.

    The space comes from the ``jira_space`` key of the agent config.
    """
    agent = database.get_agent_info(agent_name) or {}
    return agent.get("jira_space") or None


def create_agent_ticket(
    agent_name: str,
    summary: str,
    description: str,
    issue_type: str = DEFAULT_ISSUE_TYPE,
    labels: list[str] | None = None,
    client: JiraClient | None = None,
    attachments: dict[str, str] | None = None,
) -> str | None:
    """Create a ticket in the Jira space configured for the agent.

    :param agent_name: Agent the ticket is about
    :param summary: Ticket title
    :param description: Plain text ticket description
    :param issue_type: Name of the Jira issue type
    :param labels: Optional labels to set on the ticket
    :param client: Jira client, built from the environment if not given
    :param attachments: Optional text files to attach, by file name. A
        failed upload is logged and the ticket is kept without them.
    :return: The new ticket key, or None if the agent has no Jira space
        or the ticket could not be created. Jira failures are logged and
        never raised, so callers' workflows are not interrupted.
    """
    space_key = get_agent_space_key(agent_name)
    if space_key is None:
        logger.warning(
            "Agent %s has no jira_space, skipping Jira ticket: %s",
            agent_name,
            summary,
        )
        return None
    try:
        client = client or JiraClient.from_env()
        issue_key = client.create_issue(
            space_key=space_key,
            summary=summary,
            description=description,
            issue_type=issue_type,
            labels=labels,
        )
    except JiraError:
        logger.exception(
            "Failed to create Jira ticket for agent %s: %s",
            agent_name,
            summary,
        )
        return None
    logger.info("Created Jira ticket %s for agent %s", issue_key, agent_name)
    if attachments:
        try:
            client.add_attachments(issue_key, attachments)
        except JiraError:
            logger.exception(
                "Failed to attach files to Jira ticket %s", issue_key
            )
    return issue_key


class BrokenJiraOutcome(str, Enum):
    """What happened in Jira when an agent was marked as broken."""

    CREATED = "created"
    EXISTING = "existing"
    NO_SPACE = "no_space"
    NOT_CONFIGURED = "not_configured"


class MarkBrokenError(Exception):
    """An agent cannot be marked as broken."""


class InvalidDescriptionError(MarkBrokenError):
    """The description of the problem is missing or too long."""


class AlreadyInMaintenanceError(MarkBrokenError):
    """The agent is already in, or commanded into, maintenance."""


class CommandPendingError(MarkBrokenError):
    """The agent has not yet applied a mode someone else commanded."""


def in_maintenance(agent: dict) -> bool:
    """Return True if the agent is, or is commanded into, maintenance."""
    return AgentMode.MAINTENANCE.value in (
        (agent.get("mode") or {}).get("value"),
        (agent.get("commanded_mode") or {}).get("value"),
    )


def recent_provision_failures(
    agent_name: str,
) -> tuple[list[dict], int, bool]:
    """Return the agent's latest failed provisions, newest first.

    Also return how many provisions failed in the whole time window, and
    whether that count may be too low: if every retained provision log
    entry is within the window, older ones in it may have been dropped.
    """
    now = datetime.now(tz=timezone.utc)
    log = database.get_provision_log(
        agent_name,
        start_datetime=now - timedelta(days=BROKEN_FAILURES_DAYS),
        stop_datetime=now,
    )
    failures = [entry for entry in log if entry.get("exit_code") != 0]
    truncated = len(log) >= database.PROVISION_LOG_LIMIT
    return failures[::-1][:BROKEN_FAILURES_LIMIT], len(failures), truncated


def mark_agent_broken(
    agent_name: str, agent: dict, description: str, reporter: str | None
) -> tuple[BrokenJiraOutcome, str | None]:
    """Command an agent into maintenance on a user's report it is broken.

    A Jira ticket is opened with the description and the agent's recent
    provision failures, unless one is already open or Jira can't be used.

    :param agent_name: Agent reported as broken.
    :param agent: The agent record.
    :param description: The user's description of the problem.
    :param reporter: Who reported the agent as broken.
    :return: What happened in Jira, and the key of the agent's existing
        ticket, if any.
    :raises InvalidDescriptionError: If the description is empty or too
        long.
    :raises AlreadyInMaintenanceError: If the agent is already in, or
        commanded into, maintenance.
    :raises CommandPendingError: If the agent has not yet applied another
        commanded mode.
    """
    description = description.strip()
    if not description:
        raise InvalidDescriptionError(
            "A description is required to mark the agent as broken."
        )
    if len(description) > BROKEN_DESCRIPTION_MAX:
        raise InvalidDescriptionError(
            "The description must be at most "
            f"{BROKEN_DESCRIPTION_MAX} characters."
        )
    if in_maintenance(agent):
        raise AlreadyInMaintenanceError(
            f"{agent_name} is already in maintenance."
        )

    failures, failures_total, failures_truncated = recent_provision_failures(
        agent_name
    )
    report = MaintenanceReport(
        client_id=reporter,
        time=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        comment=f"Marked as broken by {reporter}: {description}",
        provision_failures=failures,
        provision_failures_total=failures_total,
        provision_failures_days=BROKEN_FAILURES_DAYS,
        provision_failures_truncated=failures_truncated,
    )
    # Set atomically so a command issued meanwhile is never overwritten
    if not database.set_agent_commanded_mode_if_unset(
        agent_name,
        AgentMode.MAINTENANCE.value,
        report.comment,
        changed_by=reporter,
    ):
        if in_maintenance(database.get_agent_info(agent_name) or {}):
            raise AlreadyInMaintenanceError(
                f"{agent_name} is already in maintenance."
            )
        raise CommandPendingError(
            f"{agent_name} has a pending command that it has not applied "
            "yet; try again once it has."
        )
    if _start_ticket(
        agent_name,
        f"Agent {agent_name} was marked as broken",
        report,
        agent,
    ):
        return BrokenJiraOutcome.CREATED, None
    # An existing ticket is reported even if Jira is no longer usable
    if agent.get("jira_ticket"):
        return BrokenJiraOutcome.EXISTING, agent["jira_ticket"].get("key")
    if not agent.get("jira_space"):
        return BrokenJiraOutcome.NO_SPACE, None
    if not is_configured():
        return BrokenJiraOutcome.NOT_CONFIGURED, None
    # Another request claimed the ticket after the agent was read
    return BrokenJiraOutcome.EXISTING, None


def broken_jira_preview(
    agent: dict,
) -> tuple[BrokenJiraOutcome, str | None]:
    """Return what marking the agent as broken would do in Jira.

    :param agent: The agent record.
    :return: The expected outcome, and the key of the agent's existing
        ticket, if any.
    """
    if agent.get("jira_ticket"):
        return BrokenJiraOutcome.EXISTING, agent["jira_ticket"].get("key")
    if not agent.get("jira_space"):
        return BrokenJiraOutcome.NO_SPACE, None
    if not is_configured():
        return BrokenJiraOutcome.NOT_CONFIGURED, None
    return BrokenJiraOutcome.CREATED, None
