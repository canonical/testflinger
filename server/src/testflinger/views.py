# Copyright (C) 2023-2024 Canonical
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
"""Additional views not associated with the API."""

import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from urllib.parse import urlparse

from apiflask import APIBlueprint
from flask import (
    current_app,
    flash,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from markupsafe import Markup
from pygments import highlight as pygments_highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import BashLexer, YamlLexer
from testflinger_common.enums import AgentMode, ServerRoles

from testflinger import database
from testflinger.jira import open_maintenance_ticket, tickets
from testflinger.jira.client import issue_url
from testflinger.jira.tickets import MaintenanceReport
from testflinger.job_yaml import build_job_yaml, dump_yaml
from testflinger.logs import MongoLogHandler

views = APIBlueprint("testflinger", __name__, enable_openapi=False)

# Provision failures shown and reported when an agent is marked as broken
BROKEN_FAILURES_DAYS = 7
BROKEN_FAILURES_LIMIT = 10
BROKEN_DESCRIPTION_MAX = 2000


def _get_csrf_token() -> str:
    """Return the CSRF token for the current browser session."""
    token = session.get("_csrf_token")
    if token is None:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


@views.app_context_processor
def inject_csrf_token():
    """Make the session CSRF token available to portal templates."""
    return {"csrf_token": _get_csrf_token}


def _state_duration(state_changed_at) -> str:
    """Return a human-readable duration since the agent entered the
    current state.

    :param state_changed_at: UTC datetime of the last state change, or None.
    :return: Formatted duration string such as "2d 3h 15m", "3h", "0m",
             or "—" if unknown.
    """
    if not state_changed_at:
        return "—"
    if state_changed_at.tzinfo is None:
        state_changed_at = state_changed_at.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - state_changed_at
    total_seconds = int(delta.total_seconds())
    if total_seconds < 0:
        return "—"
    days, remainder = divmod(total_seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, _ = divmod(remainder, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes or not parts:
        parts.append(f"{minutes}m")
    return " ".join(parts)


def _enrich_agent(agent: dict) -> dict:
    """Add display-only fields to an agent dict for portal rendering.

    Computes duration strings for display. The active job (if any) is
    attached by the database layer as ``agent["job"]``.

    :param agent: Agent dict in v2 nested format with:
        mode: {value, changed_at, ...}
        state: {value, changed_at, ...}
        commanded_mode: {value, changed_at, ...}
    :return: Agent dict with ``mode_duration`` and ``state_duration`` added
    """
    mode_data = agent.get("mode", {})
    state_data = agent.get("state", {})
    agent["mode_duration"] = _state_duration(mode_data.get("changed_at"))
    agent["state_duration"] = _state_duration(state_data.get("changed_at"))
    return agent


@views.before_request
def require_login():
    """Block UI views when OIDC is enabled and no user is logged in."""
    if current_app.oauth is None or request.endpoint == "testflinger.home":
        return None
    if "user" not in session:
        return make_response(
            render_template("401_unauthorized.html"),
            HTTPStatus.UNAUTHORIZED,
        )
    return None


@views.app_template_filter("as_yaml")
def as_yaml(value):
    """Render a job-data section as YAML for display in the dashboard.

    Strings (e.g. the legacy ``provision_data: skip``) are shown as-is;
    mappings and lists are dumped as YAML instead of a Python repr.
    """
    if value is None or isinstance(value, str):
        return value
    return dump_yaml(value).rstrip("\n")


# Built once and reused; nowrap emits only token <span>s (the <pre><code>
# wrapper lives in the template).
_HTML_FORMATTER = HtmlFormatter(nowrap=True)
_LEXERS = {"yaml": YamlLexer(), "bash": BashLexer()}


@views.app_template_filter("highlight")
def highlight(code, language):
    """Syntax-highlight code as safe HTML using Pygments.

    Returns Pygments token markup (content already HTML-escaped) for the
    given language; unknown languages fall back to the autoescaped string.
    """
    if not code:
        return ""
    lexer = _LEXERS.get(language)
    if lexer is None:
        return code
    rendered = pygments_highlight(code, lexer, _HTML_FORMATTER)
    # Pygments HTML-escapes the code content (only token markup is added), so
    # wrapping the result as safe markup does not introduce an XSS risk.
    return Markup(rendered.rstrip("\n"))  # noqa: S704


@views.route("/")
def home():
    """Home view."""
    return render_template("homepage.html")


def _is_admin():
    """Return True if the current session user is a logged-in admin.

    UI edits require OIDC to be configured and the logged-in user to hold
    the admin role. When OIDC is disabled there is no authenticated user,
    so no UI edits are permitted.
    """
    if current_app.oauth is None:
        return False
    sub = session.get("user_sub", "")
    if not sub:
        return False
    perms = database.get_client_permissions_by_sub(sub)
    return perms.get("role") == ServerRoles.ADMIN


def _is_logged_in() -> bool:
    """Return True if OIDC is enabled and a user is logged in."""
    return current_app.oauth is not None and bool(session.get("user_sub"))


def _can_mark_broken() -> bool:
    """Return True if the session user may mark agents as broken.

    Like the API, this requires the admin, manager or contributor role.
    """
    if not _is_logged_in():
        return False
    perms = database.get_client_permissions_by_sub(session["user_sub"])
    return perms.get("role") in (
        ServerRoles.ADMIN,
        ServerRoles.MANAGER,
        ServerRoles.CONTRIBUTOR,
    )


def _csrf_valid() -> bool:
    """Return True if the submitted form carries the session CSRF token."""
    submitted_token = request.form.get("csrf_token", "")
    session_token = session.get("_csrf_token", "")
    return bool(session_token) and hmac.compare_digest(
        submitted_token.encode("utf-8"), session_token.encode("utf-8")
    )


def _in_maintenance(agent: dict) -> bool:
    """Return True if the agent is, or is commanded into, maintenance."""
    return AgentMode.MAINTENANCE.value in (
        (agent.get("mode") or {}).get("value"),
        (agent.get("commanded_mode") or {}).get("value"),
    )


def _broken_jira_notice(agent: dict) -> str:
    """Return what marking the agent as broken will do in Jira.

    :param agent: The agent's data.
    :return: A sentence for the "Mark as Broken" dialog.
    """
    space = agent.get("jira_space")
    if not space:
        return (
            "No Jira ticket will be opened because this agent has no "
            "Jira space."
        )
    if not tickets.is_configured():
        return (
            "No Jira ticket will be opened because Jira is not "
            "configured on this server."
        )
    host = urlparse(os.environ.get("JIRA_BASE_URL", "")).netloc
    on_host = f" on {host}" if host else ""
    if agent.get("jira_ticket"):
        key = agent["jira_ticket"].get("key")
        ticket = f"Jira ticket {key}" if key else "a Jira ticket"
        return (
            f"This agent already has {ticket}{on_host}, so no new "
            "ticket will be opened; please add your details there."
        )
    return (
        f"A ticket with the details below will be opened in the {space} "
        f"Jira space{on_host}."
    )


def _recent_provision_failures(
    agent_id: str,
) -> tuple[list[dict], int, bool]:
    """Return the agent's latest failed provisions, newest first.

    Also return how many provisions failed in the whole time window, and
    whether that count may be too low: if every retained provision log
    entry is within the window, older ones in it may have been dropped.
    """
    now = datetime.now(tz=timezone.utc)
    log = database.get_provision_log(
        agent_id,
        start_datetime=now - timedelta(days=BROKEN_FAILURES_DAYS),
        stop_datetime=now,
    )
    failures = [entry for entry in log if entry.get("exit_code") != 0]
    truncated = len(log) >= database.PROVISION_LOG_LIMIT
    return failures[::-1][:BROKEN_FAILURES_LIMIT], len(failures), truncated


@views.route("/agents")
def agents():
    """Agents view."""
    agent_info = database.get_agents()
    for agent in agent_info:
        _enrich_agent(agent)
    return render_template(
        "agents.html", agents=agent_info, is_admin=_is_admin()
    )


@views.route("/agents/<agent_id>")
def agent_detail(agent_id):
    """Agent detail view."""
    default_start_date = (
        datetime.now(tz=timezone.utc) - timedelta(days=2)
    ).strftime("%Y-%m-%d")
    default_stop_date = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")

    start_date = request.args.get("start", default_start_date)
    stop_date = request.args.get("stop", default_stop_date)

    # Convert start and stop dates to datetime objects for the query
    start_datetime = datetime.strptime(start_date, "%Y-%m-%d").replace(
        tzinfo=timezone.utc
    )
    stop_datetime = datetime.strptime(stop_date, "%Y-%m-%d").replace(
        tzinfo=timezone.utc
    ) + timedelta(days=1)

    agent_info = database.get_agent_info(agent_id)
    if not agent_info:
        response = make_response(
            render_template("agent_not_found.html", agent_id=agent_id)
        )
        response.status_code = HTTPStatus.NOT_FOUND
        return response

    restricted_queues = database.get_restricted_queues()
    client_permissions = database.get_restricted_queues_owners()

    agent_info["restricted_to"] = {
        queue: client_permissions.get(queue, [])
        if queue in restricted_queues
        else []
        for queue in agent_info.get("queues", [])
    }

    queue_info = []
    for queue_name in agent_info.pop("queues", []):
        queue_data = database.get_queue_document(queue_name)
        if not queue_data:
            # If it's not an advertised queue, create some dummy data
            queue_data = {"description": ""}
        queue_data["name"] = queue_name
        queue_data["numjobs"] = database.get_num_incomplete_jobs_on_queue(
            queue_name
        )
        queue_info.append(queue_data)

    agent_info["queues"] = queue_info

    ticket_key = (agent_info.get("jira_ticket") or {}).get("key")
    if ticket_key and (ticket_url := issue_url(ticket_key)):
        agent_info["links"] = [
            *(agent_info.get("links") or []),
            {"label": f"Jira ticket {ticket_key}", "url": ticket_url},
        ]

    # We want to include the start/stop dates so that default values
    # can be filled in for the date pickers
    agent_info["start"] = start_date
    agent_info["stop"] = stop_date

    _enrich_agent(agent_info)

    agent_info["provision_log"] = database.get_provision_log(
        agent_id,
        start_datetime=start_datetime,
        stop_datetime=stop_datetime,
    )

    if agent_info["provision_log"]:
        agent_info["provision_success_rate"] = int(
            100
            * len(
                [
                    entry
                    for entry in agent_info["provision_log"]
                    if entry["exit_code"] == 0
                ]
            )
            / len(agent_info["provision_log"])
        )
    else:
        # Avoid division by zero
        agent_info["provision_success_rate"] = 0

    can_mark_broken = _can_mark_broken() and not _in_maintenance(agent_info)
    failures, failures_total, failures_truncated = (
        _recent_provision_failures(agent_id)
        if can_mark_broken
        else ([], 0, False)
    )
    return render_template(
        "agent_detail.html",
        agent=agent_info,
        is_admin=_is_admin(),
        can_mark_broken=can_mark_broken,
        provision_failures=failures,
        provision_failures_total=failures_total,
        provision_failures_truncated=failures_truncated,
        broken_failures_days=BROKEN_FAILURES_DAYS,
        broken_description_max=BROKEN_DESCRIPTION_MAX,
        broken_jira_notice=(
            _broken_jira_notice(agent_info) if can_mark_broken else ""
        ),
    )


@views.route("/agents/<agent_id>/broken", methods=["POST"])
def agent_mark_broken(agent_id):
    """UI endpoint for a user to report an agent as broken.

    The agent is commanded into maintenance and a Jira ticket is opened
    with the user's description and the agent's recent provision failures.
    """
    if current_app.oauth is None:
        return make_response("Forbidden", HTTPStatus.FORBIDDEN)
    if not _is_logged_in():
        return make_response(
            render_template("401_unauthorized.html"),
            HTTPStatus.UNAUTHORIZED,
        )
    if not _can_mark_broken():
        return make_response("Forbidden", HTTPStatus.FORBIDDEN)
    if not _csrf_valid():
        return make_response("Invalid CSRF token", HTTPStatus.BAD_REQUEST)

    agent = database.get_agent_info(agent_id)
    if not agent:
        return make_response("Agent not found", HTTPStatus.NOT_FOUND)
    detail_url = url_for("testflinger.agent_detail", agent_id=agent_id)

    description = request.form.get("description", "").strip()
    error = None
    if not description:
        error = "A description is required to mark the agent as broken."
    elif len(description) > BROKEN_DESCRIPTION_MAX:
        error = (
            "The description must be at most "
            f"{BROKEN_DESCRIPTION_MAX} characters."
        )
    elif _in_maintenance(agent):
        error = f"{agent_id} is already in maintenance."
    if error:
        flash(error, "negative")
        return redirect(detail_url)

    reporter = session.get("user_email") or session.get("user_sub")
    failures, failures_total, failures_truncated = _recent_provision_failures(
        agent_id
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
    if open_maintenance_ticket(
        agent_id,
        f"Agent {agent_id} was marked as broken",
        report,
        agent=agent,
        changed_by=reporter,
    ):
        flash(
            f"{agent_id} was put into maintenance. "
            "A Jira ticket is being created.",
            "positive",
        )
    elif agent.get("jira_space") and tickets.is_configured():
        ticket_key = (agent.get("jira_ticket") or {}).get("key")
        flash(
            f"{agent_id} was put into maintenance. It already has a Jira "
            f"ticket{f' ({ticket_key})' if ticket_key else ''}, so no new "
            "ticket was created; please add your details there.",
            "caution",
        )
    elif not agent.get("jira_space"):
        flash(
            f"{agent_id} was put into maintenance. No Jira ticket was "
            "created because this agent has no Jira space.",
            "caution",
        )
    else:
        flash(
            f"{agent_id} was put into maintenance. No Jira ticket was "
            "created because Jira is not configured on this server.",
            "caution",
        )
    return redirect(detail_url)


@views.route("/agents/<agent_id>/state", methods=["POST"])
def agent_state_update(agent_id):
    """UI endpoint for an admin to update an agent's mode."""
    if current_app.oauth is not None:
        sub = session.get("user_sub", "")
        if not sub:
            return make_response(
                render_template("401_unauthorized.html"),
                HTTPStatus.UNAUTHORIZED,
            )
        perms = database.get_client_permissions_by_sub(sub)
        if perms.get("role") != ServerRoles.ADMIN:
            return make_response("Forbidden", HTTPStatus.FORBIDDEN)
    else:
        return make_response("Forbidden", HTTPStatus.FORBIDDEN)

    if not _csrf_valid():
        return make_response("Invalid CSRF token", HTTPStatus.BAD_REQUEST)

    new_mode = request.form.get("mode", "").strip()
    comment = request.form.get("comment", "").strip()

    allowed_modes = {m.value for m in AgentMode}
    if new_mode not in allowed_modes:
        return make_response("Invalid mode", HTTPStatus.BAD_REQUEST)

    changed_by = session.get("user_email", "")
    database.set_agent_commanded_mode(agent_id, new_mode, comment, changed_by)

    # Return to the page the change was initiated from (e.g. the agents
    # list) when a safe, local `next` target is supplied; otherwise fall
    # back to the agent detail page.
    next_url = request.form.get("next", "")
    if next_url.startswith("/") and not next_url.startswith("//"):
        return redirect(next_url)
    return redirect(url_for("testflinger.agent_detail", agent_id=agent_id))


@views.route("/jobs")
def jobs():
    """Jobs view."""
    jobs_data = database.get_all_jobs_sorted()
    return render_template("jobs.html", jobs=jobs_data)


@views.route("/jobs/<job_id>")
def job_detail(job_id):
    """Job detail view."""
    job_data = database.get_job_document(job_id)
    if not job_data:
        response = make_response(
            render_template("job_not_found.html", job_id=job_id),
            HTTPStatus.NOT_FOUND,
        )
        return response

    if result_data := job_data.get("result_data"):
        if not any(
            key.endswith(("_output", "_serial")) for key in result_data.keys()
        ):
            log_handler = MongoLogHandler(database.mongo)
            log_handler.format_logs_as_results(job_id, result_data)

    job_data["agent_name"] = job_data.get("result_data", {}).get("agent_id")
    job_yaml = build_job_yaml(job_data.get("job_data", {}))
    job_data["events"] = database.get_job_events(job_id)
    return render_template("job_detail.html", job=job_data, job_yaml=job_yaml)


@views.route("/queues")
def queues():
    """
    Queues view.

    Render a view with all known queues, descriptions if known, and the number
    of jobs in each.
    """
    queue_data = queues_data()
    return render_template("queues.html", queues=queue_data)


def queues_data():
    """Generate data for the queues view, this makes testing easier."""
    # First, get all the advertised queues with descriptions
    queue_data = database.get_advertised_queues()

    # Get all the queues the agents say they are listening to from agent data
    agent_queues_set = database.get_all_agent_queue_names()
    advertised_queues_set = {queue["name"] for queue in queue_data}

    # Only keep the ones that weren't also in the advertised queues
    unique_queues_from_agents = agent_queues_set - advertised_queues_set
    for queue_name in unique_queues_from_agents:
        queue_data.append(
            {"name": queue_name, "description": "", "numjobs": 0}
        )

    # Get job counts for each queue
    for queue in queue_data:
        queue["numjobs"] = database.get_num_incomplete_jobs_on_queue(
            queue["name"]
        )
    return queue_data


@views.route("/queues/<queue_name>")
def queue_detail(queue_name):
    """Queue detailed view."""
    queue_data = database.get_queue_document(queue_name)
    if not queue_data:
        # If it's not an advertised queue, create some dummy data
        queue_data = {"name": queue_name, "description": "No description"}

    # Find all the jobs active jobs in this queue
    job_data = database.get_active_jobs_in_queue(queue_name)

    # Get the percentiles of wait times for this queue
    wait_times = database.get_queue_wait_times([queue_name])
    try:
        wait_times = wait_times[0]["wait_times"]
    except (IndexError, KeyError):
        wait_times = []
    queue_percentile_data = database.calculate_percentiles(wait_times)

    # Convert the wait times to human-readable strings
    for key, value in queue_percentile_data.items():
        queue_percentile_data[key] = seconds_to_hms(value)

    agents_data = database.get_agents(queue=queue_name)
    for agent in agents_data:
        _enrich_agent(agent)

    return render_template(
        "queue_detail.html",
        queue=queue_data,
        jobs=job_data,
        queue_percentile_data=queue_percentile_data,
        agents=agents_data,
        is_admin=_is_admin(),
    )


def seconds_to_hms(seconds: float) -> str:
    """Convert seconds to a human-readable string."""
    seconds = int(seconds)
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    seconds = seconds % 60
    return f"{hours:02d}h {minutes:02d}m {seconds:02d}s"


def _parse_utc_date(value: str) -> datetime:
    """Parse a ``%Y-%m-%d`` string into a UTC datetime.

    :param value: Date string in ``%Y-%m-%d`` format.
    :return: UTC datetime for the given date.
    :raises ValueError: If ``value`` is not a valid ``%Y-%m-%d`` date.
    """
    return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)


@views.route("/statistics")
def statistics():
    """Statistics hub view definition."""
    return render_template("statistics.html")


@views.route("/statistics/jobs")
def statistics_jobs():
    """Job statistics view definition."""
    # Get job data for the statistics view
    group_by = request.args.get("group_by", "submitted_by")
    if group_by not in ("queue", "submitted_by"):
        group_by = "submitted_by"

    # Default to the last 7 days for the statistics view
    now = datetime.now(tz=timezone.utc)
    default_start_date = (now - timedelta(days=6)).strftime("%Y-%m-%d")
    default_stop_date = now.strftime("%Y-%m-%d")

    start_date = request.args.get("start", default_start_date)
    stop_date = request.args.get("stop", default_stop_date)

    # Convert start and stop dates to datetime objects for the query,
    # falling back to the defaults if the query string value is malformed.
    try:
        start_datetime = _parse_utc_date(start_date)
    except ValueError:
        start_date = default_start_date
        start_datetime = _parse_utc_date(default_start_date)
    try:
        stop_datetime = _parse_utc_date(stop_date) + timedelta(days=1)
    except ValueError:
        stop_date = default_stop_date
        stop_datetime = _parse_utc_date(default_stop_date) + timedelta(days=1)

    selected_queues = request.args.getlist("queues")
    selected_submitters = request.args.getlist("submitters")

    job_totals = database.get_job_statistics_totals(
        group_by=group_by,
        start_at=start_datetime,
        end_at=stop_datetime,
        queues=selected_queues or None,
        submitters=selected_submitters or None,
    )
    job_daily = database.get_job_statistics_daily(
        group_by=group_by,
        start_at=start_datetime,
        end_at=stop_datetime,
        queues=selected_queues or None,
        submitters=selected_submitters or None,
    )

    # For available_queues, only list the queues that are actually being
    # serviced by an agent. An advertised queue does not necessarily have
    # an agent listening to it.
    filters = {
        "start_date": start_date,
        "stop_date": stop_date,
        "available_queues": sorted(database.get_all_agent_queue_names()),
        "available_submitters": sorted(
            {
                permissions["client_id"]
                for permissions in database.get_all_client_permissions()
            }
        ),
        "selected_queues": selected_queues,
        "selected_submitters": selected_submitters,
    }

    return render_template(
        "statistics_jobs.html",
        job_totals=job_totals,
        job_daily=job_daily,
        group_by=group_by,
        filters=filters,
    )
