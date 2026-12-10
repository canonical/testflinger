# Copyright (C) 2024 Canonical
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
"""Unit tests for Testflinger views."""

import re
import uuid
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from unittest.mock import patch

import mongomock
import pytest
import yaml
from flask import template_rendered
from testflinger_common.enums import LogType, TestPhase

from testflinger.database import PROVISION_LOG_LIMIT, get_agents
from testflinger.jira import tickets
from testflinger.jira.tickets import (
    BROKEN_DESCRIPTION_MAX,
    BROKEN_FAILURES_LIMIT,
)
from testflinger.job_yaml import build_job_yaml
from testflinger.views import (
    _parse_utc_date,
    _state_duration,
    agent_detail,
    as_yaml,
    highlight,
    job_detail,
    queues_data,
)


def test_queues():
    """
    Test that the queues view gets the right data from both advertised and
    unadvertised queues.
    """
    mongo = mongomock.MongoClient()
    mongo.db.queues.insert_many(
        [
            {"name": "advertised_queue1", "description": "desc1"},
            {"name": "advertised_queue2", "description": "desc2"},
        ]
    )
    mongo.db.agents.insert_many(
        [
            {
                "name": "agent1",
                "queues": ["queue2", "queue4", "advertised_queue1"],
            },
            {
                "name": "agent2",
                "queues": ["queue2", "queue4", "advertised_queue2"],
            },
            # There's an unlikely chance that an agent has no queues
            {
                "name": "agent2",
            },
        ]
    )
    mongo.db.jobs.insert_many(
        [
            {
                "job_data": {"job_queue": "advertised_queue1"},
                "result_data": {"job_state": "waiting"},
            },
            {
                "job_data": {"job_queue": "advertised_queue1"},
                "result_data": {"job_state": "running"},
            },
            {
                "job_data": {"job_queue": "advertised_queue1"},
                "result_data": {"job_state": "waiting"},
            },
            {
                "job_data": {"job_queue": "advertised_queue2"},
                "result_data": {"job_state": "running"},
            },
            {
                "job_data": {"job_queue": "advertised_queue2"},
                "result_data": {"job_state": "waiting"},
            },
        ]
    )

    # Get the data from the function we use to generate the view
    with patch("testflinger.database.mongo", mongo):
        data = queues_data()

    # Make sure we found all the queues, not just advertised ones
    assert len(data) == 4

    # Check that advertised queues have descriptions even though they're also
    # in agent queues without one
    advertised_queue1 = [
        queue for queue in data if queue["name"] == "advertised_queue1"
    ]
    assert len(advertised_queue1) == 1
    assert advertised_queue1[0]["description"] == "desc1"
    assert advertised_queue1[0]["numjobs"] == 3
    advertised_queue2 = [
        queue for queue in data if queue["name"] == "advertised_queue2"
    ]
    assert len(advertised_queue2) == 1
    assert advertised_queue2[0]["description"] == "desc2"
    assert advertised_queue2[0]["numjobs"] == 2


def test_agent_detail_no_provision_log(testapp):
    """
    Test that the agent detail page doesn't break when
    there's no provision log.
    """
    mongo = mongomock.MongoClient()
    mongo.db.agents.insert_one(
        {"name": "agent1", "updated_at": datetime.now(tz=timezone.utc)}
    )
    with patch("testflinger.database.mongo", mongo):
        with testapp.test_request_context():
            response = agent_detail("agent1")

    pattern = r"Provision success rate for this range:</strong>\s*0%"
    assert re.search(pattern, response)


def test_agent_detail_renders_active_job(testapp):
    """Test that an agent detail page displays its active job."""
    mongo = mongomock.MongoClient()
    mongo.db.agents.insert_one(
        {
            "name": "agent1",
            "job_id": "job-1",
            "updated_at": datetime.now(tz=timezone.utc),
        }
    )
    mongo.db.jobs.insert_one(
        {
            "job_id": "job-1",
            "submitted_by": "client-A",
            "job_data": {"job_queue": "test"},
            "result_data": {"job_state": "running"},
        }
    )

    with patch("testflinger.database.mongo", mongo):
        with testapp.test_request_context():
            response = agent_detail("agent1")

    assert 'href="/jobs/job-1"' in str(response)


@pytest.mark.parametrize(
    ("base_url", "key", "shown"),
    [
        ("https://jira.example.com/", "TESTOPS-1", True),
        (None, "TESTOPS-1", False),
        ("https://jira.example.com/", None, False),
    ],
)
def test_agent_detail_jira_ticket_link(
    testapp, monkeypatch, base_url, key, shown
):
    """The Jira ticket is added to the agent's external links."""
    if base_url:
        monkeypatch.setenv("JIRA_BASE_URL", base_url)
    else:
        monkeypatch.delenv("JIRA_BASE_URL", raising=False)
    mongo = mongomock.MongoClient()
    mongo.db.agents.insert_one(
        {
            "name": "agent1",
            "jira_ticket": {"key": key, "token": "t"},
            "links": [{"label": "Docs", "url": "https://docs.example.com"}],
            "updated_at": datetime.now(tz=timezone.utc),
        }
    )

    with patch("testflinger.database.mongo", mongo):
        with testapp.test_request_context():
            response = agent_detail("agent1")

    assert 'href="https://docs.example.com"' in response
    link = 'href="https://jira.example.com/browse/TESTOPS-1"'
    assert (link in response) == shown
    assert ("Jira ticket TESTOPS-1" in response) == shown


def test_agent_not_found(testapp):
    """
    Test that the agent_detail fails gracefully when
    an agent is not found.
    """
    mongo = mongomock.MongoClient()
    with patch("testflinger.database.mongo", mongo):
        with testapp.test_request_context():
            response = agent_detail("agent1")

    assert "Agent not found: agent1" in str(response.data)
    assert response.status_code == 404


def test_agent_detail_with_restricted_to(testapp):
    """Test that the agent detail page shows restricted_to field properly."""
    mongo = mongomock.MongoClient()
    mongo.db.restricted_queues.insert_one({"queue_name": "queue1"})
    mongo.db.client_permissions.insert_one(
        {
            "client_id": "test-client-id",
            "allowed_queues": ["queue1"],
        }
    )
    mongo.db.agents.insert_one(
        {
            "name": "agent1",
            "queues": ["queue1", "queue2"],
            "updated_at": datetime.now(tz=timezone.utc),
        }
    )
    with patch("testflinger.database.mongo", mongo):
        with testapp.test_request_context():
            response = agent_detail("agent1")

    html = str(response)
    assert "(restricted to: test-client-id)" in html


def test_agent_detail_with_non_advertised_queue(testapp):
    """Test agent detail with advertised and non-advertised queues."""
    mongo = mongomock.MongoClient()
    # Insert one advertised queue
    mongo.db.queues.insert_one(
        {"name": "advertised_queue", "description": "advertised description"}
    )
    # Agent listens to both advertised and non-advertised queues
    mongo.db.agents.insert_one(
        {
            "name": "agent1",
            "queues": ["advertised_queue", "non_advertised_queue"],
            "updated_at": datetime.now(tz=timezone.utc),
        }
    )
    mongo.db.jobs.insert_many(
        [
            {
                "job_data": {"job_queue": "advertised_queue"},
                "result_data": {"job_state": "waiting"},
            },
            {
                "job_data": {"job_queue": "non_advertised_queue"},
                "result_data": {"job_state": "running"},
            },
        ]
    )

    with patch("testflinger.database.mongo", mongo):
        with testapp.test_request_context():
            response = agent_detail("agent1")

    html = str(response)
    # Should include both advertised and non-advertised queues
    assert "advertised_queue" in html
    assert "non_advertised_queue" in html
    # Non-advertised queue creates dummy data with empty description
    assert "advertised description" in html


def test_job_not_found(testapp):
    """
    Test that the job_detail fails gracefully when
    a job is not found.
    """
    mongo = mongomock.MongoClient()
    with patch("testflinger.database.mongo", mongo):
        with testapp.test_request_context():
            response = job_detail("job1")

    assert "Job not found: job1" in str(response.data)
    assert response.status_code == 404


def test_jobs_view_links_assigned_agent(mongo_app):
    """The jobs table links to the agent assigned to each job."""
    app, mongo = mongo_app
    mongo.jobs.insert_one(
        {
            "job_id": "job-1",
            "submitted_by": "client-A",
            "job_data": {"job_queue": "test"},
            "result_data": {
                "job_state": "running",
                "agent_id": "agent-1",
            },
            "created_at": datetime.now(timezone.utc),
        }
    )

    response = app.get("/jobs")
    assert response.status_code == HTTPStatus.OK
    html = response.get_data(as_text=True)
    assert ">Agent</button>" in html
    assert 'href="/agents/agent-1"' in html
    assert 'class="job-state-column"' in html
    assert ">running</span>" in html


def test_job_results_mongo_logs(testapp):
    """Test that the job_detail view formats logs from MongoDB correctly."""
    mongo = mongomock.MongoClient()
    job_id = str(uuid.uuid4())
    mongo.db.jobs.insert_one(
        {
            "job_id": job_id,
            "created_at": datetime.now(timezone.utc),
            "job_data": {"job_queue": "queue1", "provision_data": "skip"},
            "result_data": {
                "status": {TestPhase.PROVISION: 0, TestPhase.TEST: 1},
                "device_info": {
                    "agent_name": "agent1",
                    "device_ip": "1.1.1.1",
                },
                "job_state": "complete",
            },
        }
    )
    # Insert log fragments into the logs collection
    mongo.db.logs.insert_many(
        [
            {
                "job_id": job_id,
                "log_type": LogType.STANDARD_OUTPUT,
                "phase": TestPhase.PROVISION,
                "fragment_number": 0,
                "timestamp": datetime.now(tz=timezone.utc),
                "log_data": "Provision log content",
            },
            {
                "job_id": job_id,
                "log_type": LogType.STANDARD_OUTPUT,
                "phase": TestPhase.TEST,
                "fragment_number": 0,
                "timestamp": datetime.now(tz=timezone.utc),
                "log_data": "Test log content",
            },
        ]
    )
    with patch("testflinger.database.mongo", mongo):
        with testapp.test_request_context():
            response = job_detail(job_id)

    html = str(response)
    # Check that formatted logs are present
    assert "Provision log content" in html
    assert "Test log content" in html
    # Check that phase statuses are present
    assert "Exit Status:</span> 0" in html
    assert "Exit Status:</span> 1" in html


def test_job_detail_shows_activity_events(testapp):
    """Test that job_detail renders stored events in the Activity section."""
    mongo = mongomock.MongoClient()
    job_id = str(uuid.uuid4())
    mongo.db.jobs.insert_one(
        {
            "job_id": job_id,
            "created_at": datetime.now(timezone.utc),
            "job_data": {"job_queue": "queue1"},
            "result_data": {"job_state": "complete"},
        }
    )
    mongo.db.jobs_events.insert_one(
        {
            "job_id": job_id,
            "events": [
                {
                    "event_name": "job_submitted",
                    "timestamp": datetime(
                        2026, 1, 1, 11, 0, 0, tzinfo=timezone.utc
                    ),
                    "message": "Job submitted by user bob into queue queue1.",
                    "detail": "",
                },
                {
                    "event_name": "job_phase_started",
                    "timestamp": datetime(
                        2026, 1, 1, 11, 15, 0, tzinfo=timezone.utc
                    ),
                    "message": "Phase setup started.",
                    "detail": "",
                },
                {
                    "event_name": "job_phase_completed",
                    "timestamp": datetime(
                        2026, 1, 1, 11, 30, 0, tzinfo=timezone.utc
                    ),
                    "message": "Phase setup completed with exit code 0",
                    "detail": "",
                    "exit_code": 0,
                },
                {
                    "event_name": "job_phase_started",
                    "timestamp": datetime(
                        2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc
                    ),
                    "message": "Phase provision started.",
                    "detail": "",
                },
                {
                    "event_name": "job_phase_completed",
                    "timestamp": datetime(
                        2026, 1, 1, 12, 30, 0, tzinfo=timezone.utc
                    ),
                    "message": "Phase provision completed with exit code 1",
                    "detail": "",
                    "exit_code": 1,
                },
            ],
        }
    )
    with patch("testflinger.database.mongo", mongo):
        with testapp.test_request_context():
            response = job_detail(job_id)

    html = str(response)
    assert "Activity" in html
    assert "Phase setup started." in html
    assert "Phase setup completed with exit code 0" in html
    assert "Phase provision started." in html
    assert "Phase provision completed with exit code 1" in html
    assert "2026-01-01 12:00:00" in html
    assert '<i class="p-icon--success" aria-label="Success"></i>' in html
    assert '<i class="p-icon--error" aria-label="Error"></i>' in html
    assert '<i class="p-icon--information" aria-label="Info"></i>' in html


def test_job_detail_no_events_shows_placeholder(testapp):
    """Test that the Activity section shows a placeholder with no events."""
    mongo = mongomock.MongoClient()
    job_id = str(uuid.uuid4())
    mongo.db.jobs.insert_one(
        {
            "job_id": job_id,
            "created_at": datetime.now(timezone.utc),
            "job_data": {"job_queue": "queue1"},
            "result_data": {"job_state": "complete"},
        }
    )
    with patch("testflinger.database.mongo", mongo):
        with testapp.test_request_context():
            response = job_detail(job_id)

    html = str(response)
    assert "No events available for this job." in html


def test_build_job_yaml():
    """build_job_yaml produces a submittable, ordered job definition."""
    job_data = {
        "job_queue": "queue1",
        "provision_data": {"distro": "jammy"},
        "test_data": {"test_cmds": "echo hello\nlsb_release -a\n"},
        # Runtime-only keys must not leak into the definition
        "job_id": "should-not-appear",
    }

    job_yaml = build_job_yaml(job_data)

    parsed = yaml.safe_load(job_yaml)
    assert parsed == {
        "job_queue": "queue1",
        "provision_data": {"distro": "jammy"},
        "test_data": {"test_cmds": "echo hello\nlsb_release -a\n"},
    }
    # job_queue is rendered first, multiline test_cmds use a literal block
    assert job_yaml.startswith("job_queue: queue1")
    assert "test_cmds: |" in job_yaml
    assert "should-not-appear" not in job_yaml


def test_build_job_yaml_trailing_whitespace():
    """build_job_yaml uses literal block style even with trailing whitespace.

    PyYAML silently falls back to double-quoted style when any line has
    trailing whitespace; the representer must strip it first.
    """
    job_data = {
        "job_queue": "queue1",
        "test_data": {"test_cmds": "echo hello  \nlsb_release -a \n"},
    }

    job_yaml = build_job_yaml(job_data)

    # Must still use literal block style, not double-quoted
    assert "test_cmds: |" in job_yaml
    # Round-trip value equals the stripped version (trailing spaces removed)
    parsed = yaml.safe_load(job_yaml)
    assert parsed["test_data"]["test_cmds"] == "echo hello\nlsb_release -a\n"


def test_job_definition_fields_derived_from_schema():
    """Definition fields track the Job schema minus server-managed fields.

    Deriving the list keeps new submittable fields from being silently
    dropped while still excluding fields the server assigns.
    """
    from testflinger.api.schemas import Job
    from testflinger.job_yaml import JOB_DEFINITION_FIELDS

    schema_fields = set(Job().fields)
    server_managed = {"job_id", "parent_job_id"}

    # Every submittable schema field is included; server-managed ones are not.
    assert set(JOB_DEFINITION_FIELDS) == schema_fields - server_managed
    assert server_managed.isdisjoint(JOB_DEFINITION_FIELDS)


def test_job_detail_has_copy_button(testapp):
    """The job detail view exposes a copy-job-YAML button and payload."""
    mongo = mongomock.MongoClient()
    job_id = str(uuid.uuid4())
    mongo.db.jobs.insert_one(
        {
            "job_id": job_id,
            "created_at": datetime.now(timezone.utc),
            "job_data": {
                "job_queue": "queue1",
                "provision_data": {"distro": "jammy"},
            },
            "result_data": {"job_state": "complete"},
        }
    )
    with patch("testflinger.database.mongo", mongo):
        with testapp.test_request_context():
            response = job_detail(job_id)

    html = str(response)
    assert 'data-copy-target="#job-yaml-content"' in html
    assert 'id="job-yaml-content"' in html
    assert "job_queue: queue1" in html


def test_as_yaml_filter():
    """as_yaml renders mappings as YAML and passes strings through."""
    assert as_yaml({"distro": "jammy"}) == "distro: jammy"
    # Legacy string values (e.g. provision_data: skip) are shown verbatim
    assert as_yaml("skip") == "skip"
    assert as_yaml(None) is None


def test_highlight_filter():
    """Highlight wraps code in Pygments token markup, escaping content."""
    yaml_html = highlight("distro: jammy", "yaml")
    assert "jammy" in yaml_html
    assert 'class="' in yaml_html  # Pygments token spans

    # The script content is HTML-escaped (no raw tags leak through)
    bash_html = highlight("echo '<script>'", "bash")
    assert "<script>" not in bash_html
    assert "&lt;script&gt;" in bash_html

    # Unknown languages and empty input fall back gracefully
    assert highlight("plain text", "unknown") == "plain text"
    assert highlight("", "yaml") == ""


def test_job_detail_renders_yaml_not_python_repr(testapp):
    """Job detail shows a default Job YAML tab and YAML-rendered sections."""
    mongo = mongomock.MongoClient()
    job_id = str(uuid.uuid4())
    mongo.db.jobs.insert_one(
        {
            "job_id": job_id,
            "created_at": datetime.now(timezone.utc),
            "job_data": {
                "job_queue": "queue1",
                "provision_data": {"distro": "jammy"},
                "test_data": {"test_cmds": "echo hello"},
            },
            "result_data": {"job_state": "complete"},
        }
    )
    with patch("testflinger.database.mongo", mongo):
        with testapp.test_request_context():
            response = job_detail(job_id)

    html = str(response)
    # The Job YAML tab exists and is selected by default
    assert 'id="job-yaml-tab"' in html
    assert 'aria-controls="job-yaml"' in html
    # Sections render as YAML, not as a Python dict repr
    assert "{'distro'" not in html
    # Highlighting is applied server-side via Pygments
    assert 'class="language-yaml pygments"' in html
    assert 'class="language-bash pygments"' in html


@pytest.mark.parametrize("endpoint", ["/agents", "/jobs", "/queues"])
def test_unauthorized_view_access(oidc_app, endpoint):
    """Test 401 error when OIDC is enabled but user is not authenticated."""
    app, _ = oidc_app
    with app.test_client() as client:
        response = client.get(endpoint)
    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert "You need to sign in to access this page." in str(response.data)


@pytest.mark.parametrize(
    "endpoint",
    ["/agents", "/jobs", "/queues", "/statistics", "/statistics/jobs"],
)
def test_authorized_view_access(oidc_app, endpoint):
    """Test views are available when OIDC is enabled and user authenticated."""
    app, _ = oidc_app
    mongo = mongomock.MongoClient()
    with (
        app.test_client() as client,
        patch("testflinger.database.mongo", mongo),
    ):
        with client.session_transaction() as sess:
            sess["user"] = "testuser"
        response = client.get(endpoint)
    assert response.status_code == HTTPStatus.OK


def test_home_accessible_without_auth_when_oidc_enabled(oidc_app):
    """Test home page is accessible even when OIDC is enabled and no user."""
    app, _ = oidc_app
    with app.test_client() as client:
        response = client.get("/")
    assert response.status_code == HTTPStatus.OK


# ---------------------------------------------------------------------------
# Tests for _state_duration
# ---------------------------------------------------------------------------


def test_state_duration_none_returns_dash():
    """_state_duration(None) returns '—'."""
    assert _state_duration(None) == "—"


def test_state_duration_future_returns_dash():
    """_state_duration with a future timestamp returns '—'."""
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    assert _state_duration(future) == "—"


def test_state_duration_zero_seconds():
    """_state_duration for a just-now timestamp returns '0m'."""
    now = datetime.now(timezone.utc)
    assert _state_duration(now) == "0m"


def test_state_duration_minutes_only():
    """_state_duration for 45 minutes ago returns '45m'."""
    ts = datetime.now(timezone.utc) - timedelta(minutes=45)
    assert _state_duration(ts) == "45m"


def test_state_duration_hours_and_minutes():
    """_state_duration for 2h30m ago returns '2h 30m'."""
    ts = datetime.now(timezone.utc) - timedelta(hours=2, minutes=30)
    assert _state_duration(ts) == "2h 30m"


def test_state_duration_days_hours_minutes():
    """_state_duration for 1d 3h 15m ago returns '1d 3h 15m'."""
    ts = datetime.now(timezone.utc) - timedelta(days=1, hours=3, minutes=15)
    assert _state_duration(ts) == "1d 3h 15m"


def test_state_duration_exact_one_hour():
    """_state_duration for exactly 1 hour returns '1h' (0 minutes omitted)."""
    ts = datetime.now(timezone.utc) - timedelta(hours=1)
    assert _state_duration(ts) == "1h"


def test_state_duration_naive_datetime():
    """_state_duration handles a naive (tz-unaware) datetime."""
    naive = datetime.utcnow() - timedelta(minutes=5)  # noqa: DTZ003
    result = _state_duration(naive)
    assert result == "5m"


# ---------------------------------------------------------------------------
# Tests for agent_state_update (POST /agents/<id>/state)
# ---------------------------------------------------------------------------


def test_agent_state_update_forbidden_without_oidc(testapp):
    """agent_state_update always returns 403 when OIDC is not configured."""
    mongo_client = mongomock.MongoClient()
    mongo_client.db.agents.insert_one(
        {
            "name": "agent1",
            "mode": {
                "value": "online",
                "changed_at": datetime.now(timezone.utc),
            },
        }
    )
    with (
        patch("testflinger.database.mongo", mongo_client),
    ):
        with testapp.test_client() as client:
            response = client.post(
                "/agents/agent1/state",
                data={"mode": "offline", "comment": "test"},
            )
    assert response.status_code == HTTPStatus.FORBIDDEN


def test_agent_state_update_unauthorized_without_session(oidc_app):
    """agent_state_update returns 401 when no OIDC subject is in session."""
    app, _ = oidc_app
    mongo_client = mongomock.MongoClient()
    with (
        app.test_client() as client,
        patch("testflinger.database.mongo", mongo_client),
    ):
        # No session set — user_sub will be absent.
        response = client.post(
            "/agents/agent1/state",
            data={"mode": "offline", "comment": "test"},
        )
    assert response.status_code == HTTPStatus.UNAUTHORIZED


def test_agent_state_update_forbidden_non_admin(oidc_app):
    """agent_state_update returns 403 when the logged-in user is not admin."""
    app, _ = oidc_app
    non_admin_email = "user@example.com"
    non_admin_sub = "non-admin-sub"
    mongo_client = mongomock.MongoClient()
    mongo_client.db.client_permissions.insert_one(
        {
            "client_id": non_admin_email,
            "sub": non_admin_sub,
            "role": "contributor",
        }
    )
    with (
        app.test_client() as client,
        patch("testflinger.database.mongo", mongo_client),
    ):
        with client.session_transaction() as sess:
            sess["user"] = "testuser"
            sess["user_email"] = non_admin_email
            sess["user_sub"] = non_admin_sub
        response = client.post(
            "/agents/agent1/state",
            data={"mode": "offline", "comment": "test"},
        )
    assert response.status_code == HTTPStatus.FORBIDDEN


def test_agent_state_update_invalid_mode(oidc_app):
    """agent_state_update returns 400 for an unrecognised mode value."""
    app, _ = oidc_app
    admin_email = "admin@example.com"
    mongo_client = mongomock.MongoClient()
    mongo_client.db.client_permissions.insert_one(
        {"client_id": admin_email, "sub": "admin-sub", "role": "admin"}
    )
    with (
        app.test_client() as client,
        patch("testflinger.database.mongo", mongo_client),
    ):
        with client.session_transaction() as sess:
            sess["user"] = "admin"
            sess["user_email"] = admin_email
            sess["user_sub"] = "admin-sub"
            sess["_csrf_token"] = "test-csrf-token"  # noqa: S105
        response = client.post(
            "/agents/agent1/state",
            data={
                "mode": "bogus",
                "comment": "test",
                "csrf_token": "test-csrf-token",
            },
        )
    assert response.status_code == HTTPStatus.BAD_REQUEST


def test_agent_state_update_rejects_missing_csrf_token(oidc_app):
    """An admin POST without the session CSRF token is rejected."""
    admin_email = "admin@example.com"
    mongo_client = mongomock.MongoClient()
    _, client = _make_oidc_admin_client(oidc_app, mongo_client, admin_email)
    mongo_client.db.agents.insert_one({"name": "agent1"})

    with patch("testflinger.database.mongo", mongo_client):
        response = client.post(
            "/agents/agent1/state", data={"mode": "offline"}
        )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert "commanded_mode" not in mongo_client.db.agents.find_one(
        {"name": "agent1"}
    )


def test_agent_state_update_offline_allows_empty_comment(oidc_app):
    """agent_state_update permits offline mode without a comment."""
    app, _ = oidc_app
    admin_email = "admin@example.com"
    mongo_client = mongomock.MongoClient()
    mongo_client.db.client_permissions.insert_one(
        {"client_id": admin_email, "sub": "admin-sub", "role": "admin"}
    )
    with (
        app.test_client() as client,
        patch("testflinger.database.mongo", mongo_client),
    ):
        with client.session_transaction() as sess:
            sess["user"] = "admin"
            sess["user_email"] = admin_email
            sess["user_sub"] = "admin-sub"
            sess["_csrf_token"] = "test-csrf-token"  # noqa: S105
        response = client.post(
            "/agents/agent1/state",
            data={"mode": "offline", "csrf_token": "test-csrf-token"},
        )
    assert response.status_code == HTTPStatus.FOUND


def test_agent_state_update_success_sets_mode(oidc_app):
    """agent_state_update persists the new mode and redirects."""
    app, _ = oidc_app
    admin_email = "admin@example.com"
    mongo_client = mongomock.MongoClient()
    mongo_client.db.client_permissions.insert_one(
        {"client_id": admin_email, "sub": "admin-sub", "role": "admin"}
    )
    mongo_client.db.agents.insert_one(
        {
            "name": "agent1",
            "mode": {
                "value": "online",
                "changed_at": datetime.now(timezone.utc),
            },
            "updated_at": datetime.now(timezone.utc),
        }
    )
    with (
        app.test_client() as client,
        patch("testflinger.database.mongo", mongo_client),
    ):
        with client.session_transaction() as sess:
            sess["user"] = "admin"
            sess["user_email"] = admin_email
            sess["user_sub"] = "admin-sub"
            sess["_csrf_token"] = "test-csrf-token"  # noqa: S105
        response = client.post(
            "/agents/agent1/state",
            data={
                "mode": "offline",
                "comment": "scheduled downtime",
                "csrf_token": "test-csrf-token",
            },
        )
    # Expect a redirect back to the agent detail page
    assert response.status_code in (
        HTTPStatus.FOUND,
        HTTPStatus.SEE_OTHER,
        HTTPStatus.MOVED_PERMANENTLY,
    )
    record = mongo_client.db.agents.find_one({"name": "agent1"})
    assert record["commanded_mode"]["value"] == "offline"
    assert record["commanded_mode"]["comment"] == "scheduled downtime"
    assert record["commanded_mode"]["changed_by"] == admin_email


def test_agent_state_update_empty_comment_clears_comment(oidc_app):
    """Submitting an empty portal comment clears the stored comment."""
    admin_email = "admin@example.com"
    mongo_client = mongomock.MongoClient()
    app, client = _make_oidc_admin_client(oidc_app, mongo_client, admin_email)
    mongo_client.db.agents.insert_one(
        {
            "name": "agent1",
            "mode": {
                "value": "maintenance",
                "changed_at": datetime.now(timezone.utc),
            },
            "commanded_mode": {
                "value": "maintenance",
                "comment": "Replacing hardware",
                "changed_at": datetime.now(timezone.utc),
                "changed_by": admin_email,
            },
        }
    )

    with patch("testflinger.database.mongo", mongo_client):
        response = client.post(
            "/agents/agent1/state",
            data={
                "mode": "online",
                "comment": "",
                "csrf_token": "test-csrf-token",
            },
        )

    assert response.status_code == HTTPStatus.FOUND
    record = mongo_client.db.agents.find_one({"name": "agent1"})
    assert record["commanded_mode"]["comment"] == ""


def _make_oidc_admin_client(oidc_app, mongo_client, admin_email):
    """Return a test client with an admin session."""
    app, _ = oidc_app
    mongo_client.db.client_permissions.insert_one(
        {
            "client_id": admin_email,
            "sub": "admin-sub",
            "role": "admin",
        }
    )
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user"] = "admin"
        sess["user_email"] = admin_email
        sess["user_sub"] = "admin-sub"
        sess["_csrf_token"] = "test-csrf-token"  # noqa: S105
    return app, client


@pytest.mark.parametrize(
    "new_mode,comment,expected_mode",
    [
        ("maintenance", "Replacing hardware", "maintenance"),
        ("restart", "", "restart"),
        ("online", "", "online"),
    ],
)
def test_agent_state_update_all_modes(
    oidc_app, new_mode, comment, expected_mode
):
    """agent_state_update persists every valid mode correctly.

    Comments are optional for every mode.
    """
    admin_email = "admin@example.com"
    mongo_client = mongomock.MongoClient()
    app, client = _make_oidc_admin_client(oidc_app, mongo_client, admin_email)

    mongo_client.db.agents.insert_one(
        {
            "name": "agent1",
            "mode": {
                "value": "online",
                "changed_at": datetime.now(timezone.utc),
            },
            "updated_at": datetime.now(timezone.utc),
        }
    )

    form_data = {"mode": new_mode, "csrf_token": "test-csrf-token"}
    if comment:
        form_data["comment"] = comment

    with (
        patch("testflinger.database.mongo", mongo_client),
    ):
        response = client.post("/agents/agent1/state", data=form_data)

    assert response.status_code in (
        HTTPStatus.FOUND,
        HTTPStatus.SEE_OTHER,
        HTTPStatus.MOVED_PERMANENTLY,
    ), f"Expected redirect for mode={new_mode!r}, got {response.status_code}"

    record = mongo_client.db.agents.find_one({"name": "agent1"})
    assert record["commanded_mode"]["value"] == expected_mode


def test_agent_state_update_maintenance_allows_empty_comment(oidc_app):
    """agent_state_update permits maintenance mode without a comment."""
    admin_email = "admin@example.com"
    mongo_client = mongomock.MongoClient()
    app, client = _make_oidc_admin_client(oidc_app, mongo_client, admin_email)

    with (
        patch("testflinger.database.mongo", mongo_client),
    ):
        response = client.post(
            "/agents/agent1/state",
            data={"mode": "maintenance", "csrf_token": "test-csrf-token"},
        )

    assert response.status_code == HTTPStatus.FOUND


def test_agents_list_admin_renders_state_modal(oidc_app):
    """The agents list renders editable chips + the shared modal for admins."""
    admin_email = "admin@example.com"
    mongo_client = mongomock.MongoClient()
    _, client = _make_oidc_admin_client(oidc_app, mongo_client, admin_email)
    mongo_client.db.agents.insert_one(
        {
            "name": "agent1",
            "mode": {
                "value": "online",
                "changed_at": datetime.now(timezone.utc),
            },
            "state": {
                "value": "waiting",
                "changed_at": datetime.now(timezone.utc),
            },
            "updated_at": datetime.now(timezone.utc),
        }
    )
    with (
        patch("testflinger.database.mongo", mongo_client),
    ):
        response = client.get("/agents")

    assert response.status_code == HTTPStatus.OK
    html = response.data.decode()
    # Chip is an editable button carrying agent-specific data-* attributes.
    assert 'aria-controls="state-modal"' in html
    assert 'data-agent="agent1"' in html
    assert 'data-action="/agents/agent1/state"' in html
    assert "p-icon--edit" in html and 'aria-hidden="true"' in html
    assert '<span class="p-chip__lead">online</span>' in html
    assert '<span class="p-chip__value">waiting</span>' in html
    # The shared modal is rendered once and returns to the list on submit.
    assert 'id="state-modal"' in html
    assert 'name="next"' in html
    assert 'value="/agents"' in html
    assert 'name="csrf_token"' in html


def test_queue_detail_admin_renders_state_modal(oidc_app):
    """The queue detail agents table renders editable chips for admins."""
    admin_email = "admin@example.com"
    mongo_client = mongomock.MongoClient()
    _, client = _make_oidc_admin_client(oidc_app, mongo_client, admin_email)
    mongo_client.db.queues.insert_one({"name": "q1", "description": "desc"})
    mongo_client.db.agents.insert_one(
        {
            "name": "agent1",
            "mode": {
                "value": "online",
                "changed_at": datetime.now(timezone.utc),
            },
            "state": {
                "value": "waiting",
                "changed_at": datetime.now(timezone.utc),
            },
            "queues": ["q1"],
            "updated_at": datetime.now(timezone.utc),
        }
    )
    with (
        patch("testflinger.database.mongo", mongo_client),
    ):
        response = client.get("/queues/q1")

    assert response.status_code == HTTPStatus.OK
    html = response.data.decode()
    # Editable chip button + shared modal are present on the queue page.
    assert 'aria-controls="state-modal"' in html
    assert 'data-action="/agents/agent1/state"' in html
    assert 'id="state-modal"' in html
    # Submitting returns to this queue page.
    assert 'name="next"' in html
    assert 'value="/queues/q1"' in html


def test_agents_list_non_admin_has_no_state_modal(oidc_app):
    """Non-admins see plain chips and no state modal on the agents list."""
    app, _ = oidc_app
    mongo_client = mongomock.MongoClient()
    mongo_client.db.client_permissions.insert_one(
        {
            "client_id": "user@example.com",
            "sub": "non-admin-sub",
            "role": "contributor",
        }
    )
    mongo_client.db.agents.insert_one(
        {
            "name": "agent1",
            "mode": {
                "value": "online",
                "changed_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
                "comment": "Awaiting scheduled work",
            },
            "state": {
                "value": "waiting",
                "changed_at": datetime(2026, 1, 2, tzinfo=timezone.utc),
            },
            "updated_at": datetime.now(timezone.utc),
        }
    )
    with (
        app.test_client() as client,
        patch("testflinger.database.mongo", mongo_client),
    ):
        with client.session_transaction() as sess:
            sess["user"] = "user"
            sess["user_email"] = "user@example.com"
            sess["user_sub"] = "non-admin-sub"
        response = client.get("/agents")

    assert response.status_code == HTTPStatus.OK
    html = response.data.decode()
    assert 'id="state-modal"' not in html
    assert 'aria-controls="state-modal"' not in html
    assert "p-icon--information" in html and 'aria-hidden="true"' in html
    assert '<span class="p-chip__lead">online</span>' in html
    assert '<span class="p-chip__value">waiting</span>' in html
    assert 'aria-describedby="state-since-tooltip-agent1"' in html
    assert 'id="state-since-tooltip-agent1"' in html
    assert "online: waiting since 2026-01-02 00:00:00 UTC" in html
    assert "Awaiting scheduled work" in html


def test_agents_list_uses_state_time_for_stateful_modes(oidc_app):
    """Stateful chips use the sub-state time; offline uses the mode time."""
    app, _ = oidc_app
    mongo_client = mongomock.MongoClient()
    mode_changed_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    state_changed_at = datetime(2026, 1, 2, tzinfo=timezone.utc)
    mongo_client.db.agents.insert_many(
        [
            {
                "name": "reserved-agent",
                "mode": {
                    "value": "online",
                    "changed_at": mode_changed_at,
                },
                "state": {
                    "value": "reserve",
                    "changed_at": state_changed_at,
                    "comment": "Reserved for certification",
                },
                "updated_at": datetime.now(timezone.utc),
            },
            {
                "name": "offline-agent",
                "mode": {
                    "value": "offline",
                    "changed_at": mode_changed_at,
                },
                "updated_at": datetime.now(timezone.utc),
            },
        ]
    )

    with (
        app.test_client() as client,
        patch("testflinger.database.mongo", mongo_client),
    ):
        with client.session_transaction() as sess:
            sess["user"] = "user"
            sess["user_email"] = "user@example.com"
        response = client.get("/agents")

    assert response.status_code == HTTPStatus.OK
    html = response.data.decode()
    assert "online: reserve since 2026-01-02 00:00:00 UTC" in html
    assert "Reserved for certification" in html
    assert "offline since 2026-01-01 00:00:00 UTC" in html
    assert 'aria-describedby="state-since-tooltip-reserved-agent"' in html
    assert 'id="state-since-tooltip-reserved-agent"' in html
    assert 'aria-describedby="state-since-tooltip-offline-agent"' in html
    assert 'id="state-since-tooltip-offline-agent"' in html
    assert "state-comment-tooltip" not in html


def test_queue_detail_keeps_chip_tooltip(oidc_app):
    """Queue agent chips retain hover details alongside existing columns."""
    app, _ = oidc_app
    mongo_client = mongomock.MongoClient()
    timestamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    mongo_client.db.queues.insert_one({"name": "q1", "description": "desc"})
    mongo_client.db.agents.insert_one(
        {
            "name": "agent1",
            "mode": {
                "value": "online",
                "changed_at": timestamp,
                "comment": "Ready for jobs",
            },
            "state": {
                "value": "waiting",
                "changed_at": timestamp,
            },
            "queues": ["q1"],
            "updated_at": timestamp,
        }
    )

    with (
        app.test_client() as client,
        patch("testflinger.database.mongo", mongo_client),
    ):
        with client.session_transaction() as sess:
            sess["user"] = "user"
            sess["user_email"] = "user@example.com"
        response = client.get("/queues/q1")

    assert response.status_code == HTTPStatus.OK
    html = response.data.decode()
    assert "Updated At" in html
    assert 'aria-describedby="state-since-tooltip-agent1"' in html
    assert "Ready for jobs" in html


def test_agent_detail_keeps_status_timestamp_in_chip_tooltip(oidc_app):
    """Agent detail keeps the status timestamp in the chip tooltip."""
    app, _ = oidc_app
    mongo_client = mongomock.MongoClient()
    mongo_client.db.agents.insert_one(
        {
            "name": "agent1",
            "mode": {
                "value": "online",
                "changed_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
            },
            "state": {
                "value": "reserve",
                "changed_at": datetime(2026, 1, 2, tzinfo=timezone.utc),
            },
            "updated_at": datetime(2026, 1, 3, tzinfo=timezone.utc),
        }
    )

    with (
        app.test_client() as client,
        patch("testflinger.database.mongo", mongo_client),
    ):
        with client.session_transaction() as sess:
            sess["user"] = "user"
            sess["user_email"] = "user@example.com"
        response = client.get("/agents/agent1")

    assert response.status_code == HTTPStatus.OK
    html = response.data.decode()
    assert "Last updated" in html
    assert "2026-01-03 00:00:00" in html
    assert 'aria-describedby="state-chip-tooltip"' in html
    assert 'id="state-chip-tooltip"' in html
    assert "online: reserve since 2026-01-02 00:00:00 UTC" in html


def test_agent_state_update_redirects_to_safe_next(oidc_app):
    """A safe local `next` returns the admin to the originating page."""
    admin_email = "admin@example.com"
    mongo_client = mongomock.MongoClient()
    _, client = _make_oidc_admin_client(oidc_app, mongo_client, admin_email)
    mongo_client.db.agents.insert_one(
        {
            "name": "agent1",
            "mode": {
                "value": "online",
                "changed_at": datetime.now(timezone.utc),
            },
            "updated_at": datetime.now(timezone.utc),
        }
    )
    with (
        patch("testflinger.database.mongo", mongo_client),
    ):
        response = client.post(
            "/agents/agent1/state",
            data={
                "mode": "restart",
                "next": "/agents",
                "csrf_token": "test-csrf-token",
            },
        )

    assert response.status_code in (
        HTTPStatus.FOUND,
        HTTPStatus.SEE_OTHER,
        HTTPStatus.MOVED_PERMANENTLY,
    )
    assert response.headers["Location"].endswith("/agents")


@pytest.mark.parametrize(
    "bad_next",
    ["//evil.example.com", "https://evil.example.com", "javascript:alert(1)"],
)
def test_agent_state_update_ignores_unsafe_next(oidc_app, bad_next):
    """Unsafe `next` values are ignored, falling back to the detail page."""
    admin_email = "admin@example.com"
    mongo_client = mongomock.MongoClient()
    _, client = _make_oidc_admin_client(oidc_app, mongo_client, admin_email)
    mongo_client.db.agents.insert_one(
        {
            "name": "agent1",
            "mode": {
                "value": "online",
                "changed_at": datetime.now(timezone.utc),
            },
            "updated_at": datetime.now(timezone.utc),
        }
    )
    with (
        patch("testflinger.database.mongo", mongo_client),
    ):
        response = client.post(
            "/agents/agent1/state",
            data={
                "mode": "restart",
                "next": bad_next,
                "csrf_token": "test-csrf-token",
            },
        )

    assert response.status_code in (
        HTTPStatus.FOUND,
        HTTPStatus.SEE_OTHER,
        HTTPStatus.MOVED_PERMANENTLY,
    )
    assert response.headers["Location"].endswith("/agents/agent1")


def test_get_agents_active_job():
    """Test that get_agents enriches agents with a nested job object."""
    mongo = mongomock.MongoClient()
    mongo.db.agents.insert_many(
        [
            {"name": "agent1", "job_id": "job-1"},
            {"name": "agent2", "job_id": "job-2"},
            {"name": "agent3"},  # no job_id
        ]
    )
    mongo.db.jobs.insert_many(
        [
            {"job_id": "job-1", "submitted_by": "client-A"},
            {"job_id": "job-2", "submitted_by": "client-B"},
        ]
    )

    with patch("testflinger.database.mongo", mongo):
        enriched = get_agents()

    by_name = {a["name"]: a for a in enriched}
    assert by_name["agent1"]["job"]["submitted_by"] == "client-A"
    assert by_name["agent2"]["job"]["submitted_by"] == "client-B"
    assert by_name["agent3"].get("job") is None


def test_agents_view_renders_active_job_and_submitter(testapp):
    """Test the agents page uses the enriched agent query."""
    mongo = mongomock.MongoClient()
    mongo.db.agents.insert_one(
        {
            "name": "agent1",
            "job_id": "job-1",
            "state": "running",
            "updated_at": datetime.now(timezone.utc),
        }
    )
    mongo.db.jobs.insert_one({"job_id": "job-1", "submitted_by": "client-A"})

    with patch("testflinger.database.mongo", mongo):
        response = testapp.test_client().get("/agents")

    assert response.status_code == HTTPStatus.OK
    assert b"job-1" in response.data
    assert b"client-A" in response.data


def test_get_agents_no_jobs():
    """Test get_agents enrichment when no agents have a job_id."""
    mongo = mongomock.MongoClient()
    mongo.db.agents.insert_many([{"name": "agent1"}, {"name": "agent2"}])

    with patch("testflinger.database.mongo", mongo):
        enriched = get_agents()

    for agent in enriched:
        assert agent.get("job") is None


def test_get_agents_job_not_found():
    """Test get_agents enrichment when the job has been deleted."""
    mongo = mongomock.MongoClient()
    mongo.db.agents.insert_one({"name": "agent1", "job_id": "deleted-job"})

    with patch("testflinger.database.mongo", mongo):
        enriched = get_agents()

    assert enriched[0].get("job") is None


def test_agent_detail_provision_log_with_client_id(testapp):
    """Test that provision log entries display submitted_by."""
    mongo = mongomock.MongoClient()
    job_id_1 = str(uuid.uuid4())
    job_id_2 = str(uuid.uuid4())
    mongo.db.agents.insert_one(
        {
            "name": "agent1",
            "updated_at": datetime.now(tz=timezone.utc),
        }
    )
    provision_log = [
        {
            "job_id": job_id_1,
            "exit_code": 0,
            "timestamp": datetime.now(tz=timezone.utc),
            "submitted_by": "client-A",
        },
        {
            "job_id": job_id_2,
            "exit_code": 1,
            "timestamp": datetime.now(tz=timezone.utc),
            "submitted_by": "client-B",
        },
    ]

    with (
        patch("testflinger.database.mongo", mongo),
        patch(
            "testflinger.views.database.get_provision_log",
            return_value=provision_log,
        ),
    ):
        with testapp.test_request_context():
            response = agent_detail("agent1")

    html = str(response)
    assert "client-A" in html
    assert "client-B" in html


def test_parse_utc_date_valid():
    """Test that a valid date string parses to a tz-aware UTC datetime."""
    assert _parse_utc_date("2026-01-15") == datetime(
        2026, 1, 15, tzinfo=timezone.utc
    )


def test_parse_utc_date_invalid():
    """Test that a malformed date string raises ValueError."""
    with pytest.raises(ValueError, match="does not match format"):
        _parse_utc_date("not-a-date")


def test_statistics_hub_view(mongo_app):
    """Test the statistics hub page links to the job statistics page."""
    app, _ = mongo_app
    response = app.get("/statistics")

    assert response.status_code == HTTPStatus.OK
    html = response.data.decode()
    assert 'href="/statistics/jobs"' in html
    assert "Jobs" in html


def test_statistics_jobs_default_group_by(statistics_data, mongo_app):
    """Test the job statistics page groups by submitter by default."""
    app, _ = mongo_app
    response = app.get("/statistics/jobs?start=2026-01-01&stop=2026-01-03")

    assert response.status_code == HTTPStatus.OK
    html = response.data.decode()
    assert "<th>Client ID</th>" in html
    assert "<th>Queue</th>" not in html
    assert "user1" in html
    assert "user2" in html
    assert "2026-01-01" in html
    assert "2026-01-02" in html
    assert "queue1" not in html
    assert "queue2" not in html


def test_statistics_jobs_group_by_queue(statistics_data, mongo_app):
    """Test the job statistics page can group totals/daily counts by queue."""
    app, _ = mongo_app
    response = app.get(
        "/statistics/jobs?group_by=queue&start=2026-01-01&stop=2026-01-03"
    )

    assert response.status_code == HTTPStatus.OK
    html = response.data.decode()
    assert "<th>Queue</th>" in html
    assert "<th>Client ID</th>" not in html
    assert "queue1" in html
    assert "queue2" in html
    assert "user1" not in html
    assert "user2" not in html


def test_statistics_jobs_invalid_group_by_defaults_to_submitter(mongo_app):
    """Test an unsupported group_by value falls back to submitted_by."""
    app, _ = mongo_app
    response = app.get("/statistics/jobs?group_by=bogus")

    assert response.status_code == HTTPStatus.OK
    assert "<th>Client ID</th>" in response.data.decode()


def test_statistics_jobs_invalid_dates_render_default_range(mongo_app):
    """Test malformed dates fall back to actually querying the last 7 days."""
    app, mongo = mongo_app
    now = datetime.now(tz=timezone.utc)
    mongo.job_statistics.insert_many(
        [
            {
                "job_id": str(uuid.uuid4()),
                "queue": "recent-queue",
                "submitted_by": "recent-user",
                "created_at": now,
            },
            {
                "job_id": str(uuid.uuid4()),
                "queue": "old-queue",
                "submitted_by": "old-user",
                "created_at": now - timedelta(days=10),
            },
        ]
    )

    response = app.get("/statistics/jobs?start=not-a-date&stop=also-bad")

    assert response.status_code == HTTPStatus.OK
    html = response.data.decode()
    # Malformed params are replaced with the default start/stop dates.
    assert f'value="{now.strftime("%Y-%m-%d")}"' in html
    assert "recent-user" in html
    assert "old-user" not in html


def test_statistics_jobs_filters_by_queue(statistics_data, mongo_app):
    """Test the job statistics page filters totals/daily counts by queue."""
    app, _ = mongo_app
    response = app.get(
        "/statistics/jobs?group_by=queue&queues=queue1"
        "&start=2026-01-01&stop=2026-01-03"
    )

    assert response.status_code == HTTPStatus.OK
    html = response.data.decode()
    assert "queue1" in html
    assert "queue2" not in html
    # The selected queue should be rendered as a chip in the filter form.
    assert '<span class="p-chip__value">queue1</span>' in html


def test_statistics_jobs_lists_available_queues_and_submitters(mongo_app):
    """Test the filter form lists all known queues and submitters."""
    app, mongo = mongo_app

    # On purpose not using the statistics_data fixture so we can have
    # more control and visibility of *all* queues and client_ids.
    mongo.agents.insert_one({"name": "agent1", "queues": ["serviced-queue"]})
    mongo.queues.insert_one(
        {"name": "advertised-only-queue", "description": "desc"}
    )
    mongo.client_permissions.insert_one({"client_id": "user1"})

    response = app.get("/statistics/jobs")

    assert response.status_code == HTTPStatus.OK
    html = response.data.decode()
    assert "serviced-queue" in html
    assert "advertised-only-queue" not in html
    assert "user1" in html


def test_statistics_jobs_filters_by_submitter(statistics_data, mongo_app):
    """Test the job statistics page filters counts by submitter."""
    app, _ = mongo_app
    response = app.get(
        "/statistics/jobs?submitters=user2&start=2026-01-01&stop=2026-01-03"
    )

    assert response.status_code == HTTPStatus.OK
    html = response.data.decode()
    assert "user2" in html
    assert "user1" not in html
    assert '<span class="p-chip__value">user2</span>' in html


def test_statistics_jobs_filters_by_queue_and_submitter(
    statistics_data, mongo_app
):
    """Test that queue and submitter filters combine with AND semantics."""
    app, _ = mongo_app
    response = app.get(
        "/statistics/jobs?group_by=queue&queues=queue2&submitters=user1"
        "&start=2026-01-01&stop=2026-01-03"
    )

    assert response.status_code == HTTPStatus.OK
    html = response.data.decode()
    # Only the queue2/user1 jobs (both on 2026-01-01 and 2026-01-02) match.
    assert "2026-01-01" in html
    assert "2026-01-02" in html
    # queue1 never has a user1 job in the fixture, so it drops out.
    assert "queue1" not in html


def test_statistics_jobs_stop_date_is_inclusive(statistics_data, mongo_app):
    """Test that jobs created on the stop date itself are included."""
    app, _ = mongo_app
    response = app.get("/statistics/jobs?start=2026-01-02&stop=2026-01-02")

    assert response.status_code == HTTPStatus.OK
    html = response.data.decode()
    # user2's job was created on 2026-01-02, which is both start and stop.
    assert "user2" in html


def test_statistics_jobs_default_date_range(mongo_app):
    """Test the default range covers the last 7 days but not older jobs."""
    app, mongo = mongo_app
    now = datetime.now(tz=timezone.utc)
    mongo.job_statistics.insert_many(
        [
            {
                "job_id": str(uuid.uuid4()),
                "queue": "recent-queue",
                "submitted_by": "recent-user",
                "created_at": now,
            },
            {
                "job_id": str(uuid.uuid4()),
                "queue": "old-queue",
                "submitted_by": "old-user",
                "created_at": now - timedelta(days=10),
            },
        ]
    )

    response = app.get("/statistics/jobs")

    assert response.status_code == HTTPStatus.OK
    html = response.data.decode()
    assert "recent-user" in html
    assert "old-user" not in html


def test_statistics_jobs_no_results(mongo_app):
    """Test that an empty result set renders a zero total, not an error."""
    app, _ = mongo_app
    response = app.get("/statistics/jobs?start=2000-01-01&stop=2000-01-02")

    assert response.status_code == HTTPStatus.OK
    html = response.data.decode()
    assert "<strong>0</strong>" in html


def test_statistics_jobs_multiple_selected_values_render_chips(
    statistics_data, mongo_app
):
    """Test that multiple selected queues/submitters each render a chip."""
    app, _ = mongo_app
    response = app.get(
        "/statistics/jobs?group_by=queue&queues=queue1&queues=queue2"
        "&start=2026-01-01&stop=2026-01-03"
    )

    assert response.status_code == HTTPStatus.OK
    html = response.data.decode()
    assert '<span class="p-chip__value">queue1</span>' in html
    assert '<span class="p-chip__value">queue2</span>' in html


# ---------------------------------------------------------------------------
# Tests for agent_mark_broken (POST /agents/<id>/broken)
# ---------------------------------------------------------------------------


def _make_oidc_user_client(oidc_app):
    """Return a test client with a non-admin user session."""
    app, _ = oidc_app
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user"] = "user"
        sess["user_email"] = "user@example.com"
        sess["user_sub"] = "user-sub"
        sess["_csrf_token"] = "test-csrf-token"  # noqa: S105
    return client


def _insert_broken_agent(mongo_client, **fields):
    """Insert an online agent that can be marked broken.

    Also register the session user as a contributor, as OIDC login does.
    """
    now = datetime.now(timezone.utc)
    mongo_client.db.agents.insert_one(
        {
            "name": "agent1",
            "jira_space": "TESTOPS",
            "mode": {"value": "online", "changed_at": now},
            "updated_at": now,
            **fields,
        }
    )
    mongo_client.db.client_permissions.insert_one(
        {
            "sub": "user-sub",
            "client_id": "user@example.com",
            "role": "contributor",
        }
    )


def _flashes(client) -> list[tuple[str, str]]:
    """Return the (category, message) pairs flashed to the client."""
    with client.session_transaction() as sess:
        return sess.get("_flashes", [])


def _patch_provision_log():
    """Patch the provision log with a failed and a passed provision."""
    now = datetime.now(timezone.utc)
    return patch(
        "testflinger.views.database.get_provision_log",
        return_value=[
            {
                "job_id": "failed-job",
                "exit_code": 1,
                "detail": "provision_fail",
                "timestamp": now - timedelta(hours=2),
            },
            {
                "job_id": "passed-job",
                "exit_code": 0,
                "detail": "",
                "timestamp": now - timedelta(hours=1),
            },
        ],
    )


def test_agent_mark_broken_commands_maintenance_and_opens_ticket(oidc_app):
    """A logged-in contributor can mark an agent broken, opening a ticket."""
    client = _make_oidc_user_client(oidc_app)
    mongo_client = mongomock.MongoClient()
    _insert_broken_agent(mongo_client)

    with (
        patch("testflinger.database.mongo", mongo_client),
        _patch_provision_log(),
        patch.object(tickets, "_spawn", lambda func, *args: func(*args)),
        patch.object(tickets, "is_configured", return_value=True),
        patch.object(
            tickets, "create_agent_ticket", return_value="TESTOPS-1"
        ) as ticket_mock,
    ):
        response = client.post(
            "/agents/agent1/broken",
            data={
                "description": "USB stick is dead",
                "csrf_token": "test-csrf-token",
            },
        )

    assert response.status_code == HTTPStatus.FOUND
    assert response.location.endswith("/agents/agent1")
    assert _flashes(client) == [
        (
            "positive",
            "agent1 was put into maintenance. A Jira ticket is being created.",
        )
    ]
    record = mongo_client.db.agents.find_one({"name": "agent1"})
    assert record["commanded_mode"]["value"] == "maintenance"
    assert record["commanded_mode"]["comment"] == (
        "Jira ticket TESTOPS-1: Marked as broken by user@example.com: "
        "USB stick is dead"
    )
    assert record["commanded_mode"]["changed_by"] == "user@example.com"
    kwargs = ticket_mock.call_args.kwargs
    assert kwargs["summary"] == "Agent agent1 was marked as broken"
    assert "Reported by: user@example.com" in kwargs["description"]
    assert (
        "/jobs/failed-job, exit code 1 (provision_fail)"
        in (kwargs["description"])
    )
    assert "passed-job" not in kwargs["description"]
    assert (
        "Recent provision failures (1 of 1 in the last 7 days):"
        in kwargs["description"]
    )


@pytest.mark.parametrize(
    ("fields", "configured", "reason"),
    [
        ({}, False, "Jira is not configured on this server"),
        ({"jira_space": None}, True, "this agent has no Jira space"),
    ],
)
def test_agent_mark_broken_warns_without_jira(
    oidc_app, fields, configured, reason
):
    """Without Jira the agent goes into maintenance with a warning."""
    client = _make_oidc_user_client(oidc_app)
    mongo_client = mongomock.MongoClient()
    _insert_broken_agent(mongo_client, **fields)

    with (
        patch("testflinger.database.mongo", mongo_client),
        _patch_provision_log(),
        patch.object(tickets, "is_configured", return_value=configured),
        patch.object(tickets, "_spawn") as spawn_mock,
    ):
        response = client.post(
            "/agents/agent1/broken",
            data={"description": "dead", "csrf_token": "test-csrf-token"},
        )

    assert response.status_code == HTTPStatus.FOUND
    spawn_mock.assert_not_called()
    assert _flashes(client) == [
        (
            "caution",
            "agent1 was put into maintenance. No Jira ticket was created "
            f"because {reason}.",
        )
    ]
    record = mongo_client.db.agents.find_one({"name": "agent1"})
    assert record["commanded_mode"]["value"] == "maintenance"


def test_agent_mark_broken_reuses_existing_ticket(oidc_app):
    """An agent that already has a ticket gets no new one."""
    client = _make_oidc_user_client(oidc_app)
    mongo_client = mongomock.MongoClient()
    _insert_broken_agent(
        mongo_client,
        mode={"value": "offline"},
        jira_ticket={"key": "TESTOPS-7", "token": "old"},
    )

    with (
        patch("testflinger.database.mongo", mongo_client),
        _patch_provision_log(),
        patch.object(tickets, "is_configured", return_value=True),
        patch.object(tickets, "_spawn") as spawn_mock,
    ):
        client.post(
            "/agents/agent1/broken",
            data={"description": "dead", "csrf_token": "test-csrf-token"},
        )

    spawn_mock.assert_not_called()
    assert _flashes(client) == [
        (
            "caution",
            "agent1 was put into maintenance. It already has a Jira ticket "
            "(TESTOPS-7), so no new ticket was created; please add your "
            "details there.",
        )
    ]


def test_agent_mark_broken_rejects_invalid_csrf(oidc_app):
    """A missing CSRF token changes nothing."""
    client = _make_oidc_user_client(oidc_app)
    mongo_client = mongomock.MongoClient()
    _insert_broken_agent(mongo_client)

    with patch("testflinger.database.mongo", mongo_client):
        response = client.post(
            "/agents/agent1/broken", data={"description": "broken"}
        )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert "commanded_mode" not in mongo_client.db.agents.find_one(
        {"name": "agent1"}
    )


@pytest.mark.parametrize(
    ("description", "message"),
    [
        ("  ", "A description is required to mark the agent as broken."),
        (
            "x" * (BROKEN_DESCRIPTION_MAX + 1),
            f"The description must be at most {BROKEN_DESCRIPTION_MAX} "
            "characters.",
        ),
    ],
)
def test_agent_mark_broken_rejects_invalid_description(
    oidc_app, description, message
):
    """An empty or too long description is flashed and changes nothing."""
    client = _make_oidc_user_client(oidc_app)
    mongo_client = mongomock.MongoClient()
    _insert_broken_agent(mongo_client)

    with patch("testflinger.database.mongo", mongo_client):
        response = client.post(
            "/agents/agent1/broken",
            data={"description": description, "csrf_token": "test-csrf-token"},
        )

    assert response.status_code == HTTPStatus.FOUND
    assert response.location.endswith("/agents/agent1")
    assert _flashes(client) == [("negative", message)]
    assert "commanded_mode" not in mongo_client.db.agents.find_one(
        {"name": "agent1"}
    )


def test_agent_mark_broken_accepts_max_description(oidc_app):
    """A description of exactly the maximum length is accepted."""
    client = _make_oidc_user_client(oidc_app)
    mongo_client = mongomock.MongoClient()
    _insert_broken_agent(mongo_client, jira_space=None)

    with (
        patch("testflinger.database.mongo", mongo_client),
        _patch_provision_log(),
    ):
        client.post(
            "/agents/agent1/broken",
            data={
                "description": "x" * BROKEN_DESCRIPTION_MAX,
                "csrf_token": "test-csrf-token",
            },
        )

    record = mongo_client.db.agents.find_one({"name": "agent1"})
    assert record["commanded_mode"]["value"] == "maintenance"


def test_agent_mark_broken_requires_login(oidc_app):
    """Anonymous users can't mark agents broken."""
    app, _ = oidc_app
    with app.test_client() as client:
        response = client.post(
            "/agents/agent1/broken", data={"description": "broken"}
        )
    assert response.status_code == HTTPStatus.UNAUTHORIZED


def test_agent_mark_broken_forbidden_without_oidc(testapp):
    """Without OIDC there is no user to attribute the report to."""
    with testapp.test_client() as client:
        response = client.post(
            "/agents/agent1/broken", data={"description": "broken"}
        )
    assert response.status_code == HTTPStatus.FORBIDDEN


def test_agent_detail_shows_mark_broken_for_logged_in_users(oidc_app):
    """Logged-in contributors get the button and the dialog lists failures."""
    client = _make_oidc_user_client(oidc_app)
    mongo_client = mongomock.MongoClient()
    _insert_broken_agent(mongo_client)

    with (
        patch("testflinger.database.mongo", mongo_client),
        _patch_provision_log(),
    ):
        page = client.get("/agents/agent1").get_data(as_text=True)

    assert 'aria-controls="broken-modal"' in page
    assert 'action="/agents/agent1/broken"' in page
    assert "This takes the agent out of service" in page
    modal = page.split('id="broken-modal"', 1)[1]
    assert "failed-job" in modal
    assert "passed-job" not in modal


@pytest.mark.parametrize(
    ("fields", "configured", "notice"),
    [
        (
            {},
            True,
            "A ticket with the details below will be opened in the "
            "TESTOPS Jira space on jira.example.com.",
        ),
        (
            {"jira_ticket": {"key": "TESTOPS-7", "token": "t"}},
            True,
            "This agent already has Jira ticket TESTOPS-7 on "
            "jira.example.com, so no new ticket will be opened",
        ),
        (
            {"jira_space": None},
            True,
            "No Jira ticket will be opened because this agent has no "
            "Jira space.",
        ),
        (
            {},
            False,
            "No Jira ticket will be opened because Jira is not "
            "configured on this server.",
        ),
    ],
)
def test_agent_detail_mark_broken_states_jira_outcome(
    oidc_app, monkeypatch, fields, configured, notice
):
    """The dialog says whether and where a Jira ticket will be opened."""
    monkeypatch.setenv("JIRA_BASE_URL", "https://jira.example.com/")
    client = _make_oidc_user_client(oidc_app)
    mongo_client = mongomock.MongoClient()
    _insert_broken_agent(mongo_client, **fields)

    with (
        patch("testflinger.database.mongo", mongo_client),
        patch.object(tickets, "is_configured", return_value=configured),
        _patch_provision_log(),
    ):
        page = client.get("/agents/agent1").get_data(as_text=True)

    modal = page.split('id="broken-modal"', 1)[1]
    assert notice in " ".join(modal.split())


def test_agent_detail_counts_all_recent_provision_failures(oidc_app):
    """The dialog gets the total of failures beyond the listed ones."""
    app, _ = oidc_app
    client = _make_oidc_user_client(oidc_app)
    mongo_client = mongomock.MongoClient()
    _insert_broken_agent(mongo_client)
    now = datetime.now(timezone.utc)
    log = [
        {"job_id": f"job{i}", "exit_code": 1, "timestamp": now}
        for i in range(BROKEN_FAILURES_LIMIT + 5)
    ]
    rendered = []

    def record(sender, template, context, **extra):
        rendered.append(context)

    template_rendered.connect(record, app)
    try:
        with (
            patch("testflinger.database.mongo", mongo_client),
            patch(
                "testflinger.views.database.get_provision_log",
                return_value=log,
            ),
        ):
            client.get("/agents/agent1")
    finally:
        template_rendered.disconnect(record, app)

    context = rendered[-1]
    assert len(context["provision_failures"]) == BROKEN_FAILURES_LIMIT
    assert context["provision_failures_total"] == BROKEN_FAILURES_LIMIT + 5
    assert context["broken_description_max"] == BROKEN_DESCRIPTION_MAX


def _full_provision_log(oldest_age: timedelta) -> list[dict]:
    """Return a full provision log, oldest entry first, of failures."""
    now = datetime.now(timezone.utc)
    return [
        {
            "job_id": f"job{i}",
            "exit_code": 1,
            "timestamp": now - oldest_age + timedelta(seconds=i),
        }
        for i in range(PROVISION_LOG_LIMIT)
    ]


@pytest.mark.parametrize("full", [True, False])
def test_agent_detail_flags_truncated_failure_count(oidc_app, full):
    """A full log within the window shows the count as a lower bound."""
    client = _make_oidc_user_client(oidc_app)
    mongo_client = mongomock.MongoClient()
    _insert_broken_agent(mongo_client)
    log = _full_provision_log(timedelta(days=1))
    if not full:
        log = log[1:]

    with (
        patch("testflinger.database.mongo", mongo_client),
        patch(
            "testflinger.views.database.get_provision_log",
            return_value=log,
        ),
    ):
        page = client.get("/agents/agent1").get_data(as_text=True)

    shown = f"{BROKEN_FAILURES_LIMIT} most recent of"
    if full:
        assert f"{shown} at least {PROVISION_LOG_LIMIT} failures" in page
    else:
        assert f"{shown} {PROVISION_LOG_LIMIT - 1} failures" in page
        assert "at least" not in page


@pytest.mark.parametrize("full", [True, False])
def test_agent_mark_broken_flags_truncated_failure_count(oidc_app, full):
    """The ticket shows a lower bound when the log may be truncated."""
    client = _make_oidc_user_client(oidc_app)
    mongo_client = mongomock.MongoClient()
    _insert_broken_agent(mongo_client)
    log = _full_provision_log(timedelta(days=1))
    if not full:
        log = log[1:]

    with (
        patch("testflinger.database.mongo", mongo_client),
        patch(
            "testflinger.views.database.get_provision_log",
            return_value=log,
        ),
        patch.object(tickets, "_spawn", lambda func, *args: func(*args)),
        patch.object(tickets, "is_configured", return_value=True),
        patch.object(
            tickets, "create_agent_ticket", return_value="TESTOPS-1"
        ) as ticket_mock,
    ):
        client.post(
            "/agents/agent1/broken",
            data={"description": "dead", "csrf_token": "test-csrf-token"},
        )

    total = (
        f"at least {PROVISION_LOG_LIMIT}"
        if full
        else str(PROVISION_LOG_LIMIT - 1)
    )
    assert (
        f"Recent provision failures ({BROKEN_FAILURES_LIMIT} of {total} "
        "in the last 7 days):"
    ) in ticket_mock.call_args.kwargs["description"]


def test_agent_detail_hides_mark_broken_without_login(testapp):
    """Without a logged-in user there is no Mark as Broken button."""
    mongo_client = mongomock.MongoClient()
    _insert_broken_agent(mongo_client)

    with patch("testflinger.database.mongo", mongo_client):
        with testapp.test_client() as client:
            page = client.get("/agents/agent1").get_data(as_text=True)

    assert "Mark as Broken" not in page


@pytest.mark.parametrize("role", ["agent", "orchestrator"])
def test_mark_broken_requires_role(oidc_app, role):
    """Like the API, the UI needs the admin, manager or contributor role."""
    client = _make_oidc_user_client(oidc_app)
    mongo_client = mongomock.MongoClient()
    _insert_broken_agent(mongo_client)
    mongo_client.db.client_permissions.update_one(
        {"sub": "user-sub"}, {"$set": {"role": role}}
    )

    with (
        patch("testflinger.database.mongo", mongo_client),
        _patch_provision_log(),
    ):
        page = client.get("/agents/agent1").get_data(as_text=True)
        response = client.post(
            "/agents/agent1/broken",
            data={"description": "dead", "csrf_token": "test-csrf-token"},
        )

    assert "Mark as Broken" not in page
    assert response.status_code == HTTPStatus.FORBIDDEN
    record = mongo_client.db.agents.find_one({"name": "agent1"})
    assert "commanded_mode" not in record


MAINTENANCE_FIELDS = [
    {"mode": {"value": "maintenance"}},
    {"commanded_mode": {"value": "maintenance"}},
]


@pytest.mark.parametrize("fields", MAINTENANCE_FIELDS)
def test_agent_detail_hides_mark_broken_in_maintenance(oidc_app, fields):
    """Agents already in maintenance don't offer Mark as Broken."""
    client = _make_oidc_user_client(oidc_app)
    mongo_client = mongomock.MongoClient()
    _insert_broken_agent(mongo_client, **fields)

    with (
        patch("testflinger.database.mongo", mongo_client),
        _patch_provision_log(),
    ):
        page = client.get("/agents/agent1").get_data(as_text=True)

    assert 'aria-controls="broken-modal"' not in page


@pytest.mark.parametrize("fields", MAINTENANCE_FIELDS)
def test_agent_mark_broken_rejected_in_maintenance(oidc_app, fields):
    """Marking an agent already in maintenance broken is rejected."""
    client = _make_oidc_user_client(oidc_app)
    mongo_client = mongomock.MongoClient()
    _insert_broken_agent(mongo_client, **fields)

    with (
        patch("testflinger.database.mongo", mongo_client),
        patch.object(tickets, "_spawn", lambda func, *args: func(*args)),
        patch.object(tickets, "is_configured", return_value=True),
        patch.object(tickets, "create_agent_ticket") as ticket_mock,
    ):
        response = client.post(
            "/agents/agent1/broken",
            data={
                "description": "USB stick is dead",
                "csrf_token": "test-csrf-token",
            },
        )

    assert response.status_code == HTTPStatus.FOUND
    assert _flashes(client) == [
        ("negative", "agent1 is already in maintenance.")
    ]
    ticket_mock.assert_not_called()
    record = mongo_client.db.agents.find_one({"name": "agent1"})
    assert record.get("commanded_mode") == fields.get("commanded_mode")
