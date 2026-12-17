# Copyright (C) 2016-2023 Canonical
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
"""Unit tests for Testflinger v1 API."""

import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from unittest.mock import patch

import pytest
import requests
from testflinger_common.enums import ServerRoles

from testflinger import database
from testflinger.api import v1
from testflinger.jira import tickets
from tests.utilities import get_access_token_header


class _AdvancingClock:
    """Scripted UTC clock for patching ``testflinger.database._now``.

    Each call returns a strictly-increasing naive UTC datetime, matching the
    codebase convention that timestamps are UTC-by-convention (no tzinfo on
    the wire, no tzinfo on read from Mongo). Tests can assert on timestamp
    progression without ``time.sleep``.
    """

    def __init__(
        self,
        start: datetime | None = None,
        step: timedelta = timedelta(seconds=1),
    ):
        self._current = start or datetime(2026, 1, 1, tzinfo=timezone.utc)
        self._step = step

    def __call__(self) -> datetime:
        """Return the next scripted timestamp as a naive UTC datetime.

        Callable so it can be used directly as ``side_effect`` when patching
        ``testflinger.database._now``. If constructed with a tz-aware start,
        tzinfo is dropped so callers observe the same naive shape they see
        in production (datetimes read back from Mongo).
        """
        value = self._current
        self._current = value + self._step
        if value.tzinfo is not None:
            value = value.replace(tzinfo=None)
        return value


def test_home(mongo_app):
    """Test that the homepage contains the welcome message."""
    app, _ = mongo_app
    response = app.get("/")
    assert response.status_code == HTTPStatus.OK
    assert b"Welcome to Testflinger" in response.data


def test_home_oidc_enabled(oidc_app):
    """Test homepage/header rendering when OIDC is enabled."""
    app, _ = oidc_app
    client = app.test_client()

    # Only Sign In should be visible when not authenticated
    response = client.get("/")
    assert response.status_code == HTTPStatus.OK
    assert b"Sign In" in response.data
    assert b"Agents" not in response.data
    assert b"Jobs" not in response.data
    assert b"Queues" not in response.data

    with client.session_transaction() as session:
        session["user"] = "test@example.com"
    response = client.get("/")

    # All navigation items should be visible when authenticated
    assert response.status_code == HTTPStatus.OK
    assert b"Agents" in response.data
    assert b"Jobs" in response.data
    assert b"Queues" in response.data


def test_add_job_invalid_reserve_data(mongo_app):
    """Test that a job with an invalid reserve_data field fails."""
    # Invalid ssh_keys field
    job_data = {
        "job_queue": "test",
        "reserve_data": {"ssh_keys": {"lp": "me"}},
    }
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert 422 == output.status_code
    # Invalid multiple ssh_keys
    job_data = {
        "job_queue": "test",
        "reserve_data": {"ssh_keys": ["lp:me", {"gh": "alsome"}]},
    }
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert 422 == output.status_code
    # Unsupported SSH key server field
    job_data = {
        "job_queue": "test",
        "reserve_data": {"ssh_keys": ["who:me"]},
    }
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert 422 == output.status_code
    # Invalid timeout
    job_data = {
        "job_queue": "test",
        "reserve_data": {"timeout": "invalid"},
    }
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert 422 == output.status_code
    # Invalid additional fields
    job_data = {
        "job_queue": "test",
        "reserve_data": {"invalid_field": "what am I doing here"},
    }
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert 422 == output.status_code


def test_add_job_valid_reserve_data(mongo_app):
    """Test that a job with valid reserve_data field works."""
    # Valid ssh_keys
    job_data = {
        "job_queue": "test",
        "reserve_data": {"ssh_keys": ["lp:me"]},
    }
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert 200 == output.status_code
    # Valid multiple ssh_keys
    job_data = {
        "job_queue": "test",
        "reserve_data": {"ssh_keys": ["lp:me", "gh:alsome"]},
    }
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert 200 == output.status_code
    # Valid timeout
    job_data = {
        "job_queue": "test",
        "reserve_data": {"timeout": 1200},
    }
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert 200 == output.status_code
    # All reserve_data fields defined
    job_data = {
        "job_queue": "test",
        "reserve_data": {"ssh_keys": ["lp:me"], "timeout": 1200},
    }
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert 200 == output.status_code


def test_add_job_noprovision_provision_data(mongo_app, agent_auth_header):
    """Test that a job with noprovision provision_data works."""
    app, _ = mongo_app
    # Test with blank provision_data
    job_data = {"job_queue": "test", "provision_data": None}
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code
    # Note: agents must register before they can be issued work:
    app.post(
        "/v1/agents/data/agent1",
        json={"state": "waiting", "queues": ["test"], "location": "here"},
        headers=agent_auth_header,
    )
    recovered_data = app.get(
        "/v1/job?queue=test", headers=agent_auth_header
    ).json
    assert recovered_data["provision_data"] is None
    # Test with provision_data skip=True
    provision_data = {"skip": True}
    job_data = {"job_queue": "test", "provision_data": provision_data}
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code
    recovered_data = app.get(
        "/v1/job?queue=test", headers=agent_auth_header
    ).json
    assert recovered_data["provision_data"] == provision_data
    # Test with provision_data skip=False
    provision_data = {"skip": False}
    job_data = {"job_queue": "test", "provision_data": provision_data}
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code
    recovered_data = app.get(
        "/v1/job?queue=test", headers=agent_auth_header
    ).json
    assert recovered_data["provision_data"] == provision_data


def test_add_job_cm3_provision_data(mongo_app):
    """Test that a job with cm3 provision_data works."""
    # Invalid URL fails
    provision_data = {"url": "invalid"}
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.UNPROCESSABLE_ENTITY == output.status_code
    # Valid URL works
    provision_data = {"url": "http://example.com/image.img.xz"}
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code


def test_add_job_maas_provision_data(mongo_app):
    """Test that a job with maas provision_data works."""
    # Empty provision_data works
    provision_data = {}
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code
    # distro field works
    provision_data = {"distro": "noble"}
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code
    # kernel field works
    provision_data = {"kernel": "test"}
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code
    # user_data field works
    provision_data = {
        "kernel": "#cloud-config\npackages:\n- python3-pip\n- jq"
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code
    # disks field works
    provision_data = {
        "disks": [
            {"id": "disk0", "disk": 0, "type": "disk", "ptable": "gpt"},
            {
                "id": "disk0-part1",
                "device": "disk0",
                "type": "partition",
                "number": 1,
                "size": "2G",
                "alloc_pct": 80,
            },
            {
                "id": "disk0-part1-format",
                "type": "format",
                "volume": "disk0-part1",
                "fstype": "ext4",
                "label": "nova-ephemeral",
            },
            {
                "id": "disk0-part1-mount",
                "device": "disk0-part1-format",
                "path": "/",
                "type": "mount",
            },
        ],
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code


def test_add_job_multi_provision_data(mongo_app):
    """Test that a job with multi provision_data works."""
    # Empty jobs fails
    provision_data = {"jobs": []}
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.UNPROCESSABLE_ENTITY == output.status_code
    # [TODO] Once jobs nested schema is defined, add validation here


def test_add_job_muxpi_provision_data(mongo_app):
    """Test that a job with muxpi provision_data works."""
    # Either url or use_attachment required
    provision_data = {"url": "", "use_attachment": "", "create_user": False}
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.UNPROCESSABLE_ENTITY == output.status_code
    # Valid URL works
    provision_data = {
        "url": "http://example.com/image.img.xz",
        "create_user": False,
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code


def test_add_job_oem_autoinstall_provision_data(mongo_app):
    """Test that a job with oem_autoinstall provision_data works."""
    # Invalid URL fails
    provision_data = {"url": "invalid", "token_file": "file"}
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.UNPROCESSABLE_ENTITY == output.status_code
    # Attachments works
    provision_data = {
        "url": "http://example.com/image.img.xz",
        "token_file": "file",
        "attachments": [{"agent": "filename"}],
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code
    # Valid URL works
    provision_data = {
        "url": "http://example.com/image.img.xz",
        "token_file": "file",
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code


def test_add_job_oem_script_provision_data(mongo_app):
    """Test that a job with oem_script provision_data works."""
    # Invalid URL fails
    provision_data = {"url": "invalid"}
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.UNPROCESSABLE_ENTITY == output.status_code
    # Valid URL fails
    provision_data = {"url": "http://example.com/image.img.xz"}
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code


def test_add_job_control_host_iot_preset_provision_data(mongo_app):
    """Test that a job with control_host_iot_preset provision_data works."""
    # Empty URLs fails
    provision_data = {"urls": [], "preset": ""}
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.UNPROCESSABLE_ENTITY == output.status_code
    # Invalid URLs fails
    provision_data = {"urls": ["invalid"], "preset": ""}
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.UNPROCESSABLE_ENTITY == output.status_code
    # Valid provision_data works
    provision_data = {
        "urls": ["http://example.com/image.img.xz"],
        "preset": "fake",
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code


def test_add_job_control_host_iot_preset_provision_data_single_url(mongo_app):
    """Test that a job with control_host_iot_preset using `url` (str) works."""
    provision_data = {
        "url": "http://example.com/image.img.xz",
        "preset": "fake",
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code


def test_add_job_control_host_iot_preset_provision_data_both_url_and_urls(
    mongo_app,
):
    """Test that providing both `url` and `urls` fails."""
    provision_data = {
        "url": "http://example.com/image.img.xz",
        "urls": ["http://example.com/other.img.xz"],
        "preset": "fake",
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.UNPROCESSABLE_ENTITY == output.status_code


def test_add_job_control_host_iot_custom_provision_data(mongo_app):
    """Test that a job with control_host_iot_custom provision_data works."""
    # Empty URLs fails
    provision_data = {
        "urls": [],
        "provision_plan": {},
        "ubuntu_sso_email": "test@example.com",
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.UNPROCESSABLE_ENTITY == output.status_code
    # [TODO] Add validation for provision_plan
    # Valid job works
    provision_data = {
        "urls": ["http://example.com/image.img.xz"],
        "provision_plan": {},
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code


def test_add_job_control_host_iot_custom_provision_data_single_url(mongo_app):
    """Test that a job with control_host_iot_custom using `url` (str) works."""
    provision_data = {
        "url": "http://example.com/image.img.xz",
        "provision_plan": {},
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code


def test_add_job_control_host_iot_preset_provision_data_attachment(mongo_app):
    """Test control_host_iot_preset with an attachment."""
    provision_data = {
        "attachments": [{"agent": "provision/image.img"}],
        "preset": "fake",
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code


def test_add_job_control_host_iot_custom_provision_data_attachment(mongo_app):
    """Test control_host_iot_custom with an attachment."""
    provision_data = {
        "attachments": [{"agent": "provision/image.img"}],
        "provision_plan": {},
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code


def test_add_job_control_host_iot_custom_provision_data_neither(mongo_app):
    """Test that providing neither url/urls nor attachments fails."""
    provision_data = {"provision_plan": {}}
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.UNPROCESSABLE_ENTITY == output.status_code


def test_add_job_control_host_iot_custom_provision_data_url_and_attachment(
    mongo_app,
):
    """Test that providing both `url` and an attachment fails."""
    provision_data = {
        "url": "http://example.com/image.img.xz",
        "attachments": [{"agent": "provision/image.img"}],
        "provision_plan": {},
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.UNPROCESSABLE_ENTITY == output.status_code


def test_add_job_control_host_iot_custom_provision_data_urls_and_attachment(
    mongo_app,
):
    """Test that providing both `urls` and an attachment fails."""
    provision_data = {
        "urls": ["http://example.com/image.img.xz"],
        "attachments": [{"agent": "provision/image.img"}],
        "provision_plan": {},
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.UNPROCESSABLE_ENTITY == output.status_code


def test_add_job_control_host_iot_custom_provision_data_multiple_attachments(
    mongo_app,
):
    """Test that providing more than one attachment fails."""
    provision_data = {
        "attachments": [
            {"agent": "provision/image.img"},
            {"agent": "provision/extra.img"},
        ],
        "provision_plan": {},
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.UNPROCESSABLE_ENTITY == output.status_code


def test_add_job_control_host_kvm_autoinstall_provision_data(mongo_app):
    """Test control_host_kvm_autoinstall provision_data."""
    # Invalid URL fails
    provision_data = {
        "url": "invalid",
        "robot_tasks": ["task"],
        "autoinstall_storage_layout": "lvm",
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.UNPROCESSABLE_ENTITY == output.status_code
    # Valid provision_data works
    provision_data = {
        "url": "http://example.com/image.img.xz",
        "robot_tasks": ["task"],
        "autoinstall_storage_layout": "lvm",
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code


def test_add_job_control_host_kvm_oem_2204_provision_data(mongo_app):
    """Test that a job with control_host_kvm_oem_2204 provision_data works."""
    # Invalid URL fails
    provision_data = {
        "alloem_url": "invalid",
        "robot_tasks": ["task"],
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.UNPROCESSABLE_ENTITY == output.status_code
    # oem field works
    provision_data = {
        "alloem_url": "http://example.com/image.img.xz",
        "robot_tasks": ["task"],
        "oem": "dell",
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code


def test_add_job_control_host_kvm_generic_provision_data(mongo_app):
    """Test that a job with control_host_kvm_generic provision_data works."""
    # Invalid URL fails
    provision_data = {
        "url": "invalid",
        "robot_tasks": ["task"],
        "live_image": False,
        "wait_until_ssh": False,
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.UNPROCESSABLE_ENTITY == output.status_code
    # Valid provision_data works
    provision_data = {
        "url": "http://example.com/image.img.xz",
        "robot_tasks": ["task"],
        "live_image": False,
        "wait_until_ssh": False,
    }
    job_data = {"job_queue": "test", "provision_data": provision_data}
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert HTTPStatus.OK == output.status_code


def test_add_job_good(mongo_app, agent_auth_header):
    """Test that adding a new job works."""
    job_data = {"job_queue": "test", "tags": ["foo", "bar"]}
    # Place a job on the queue
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    job_id = output.json.get("job_id")
    assert v1.check_valid_uuid(job_id)
    # Note: agents must register before they can be issued work:
    app.post(
        "/v1/agents/data/agent1",
        json={"state": "waiting", "queues": ["test"], "location": "here"},
        headers=agent_auth_header,
    )
    # Now get the job and confirm it matches
    output = app.get("/v1/job?queue=test", headers=agent_auth_header)
    # Ensure everything we submitted is in the job_data we got back
    expected_data = set(job_data)
    actual_data = set(output.json)
    assert expected_data.issubset(actual_data)


def test_add_job_good_with_attachments(mongo_app, tmp_path, agent_auth_header):
    """Test that adding a new job with attachments works."""
    job_data = {
        "job_queue": "test",
        "test_data": {"attachments": [{"agent": "filename"}]},
    }
    # place a job on the queue
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    job_id = output.json.get("job_id")
    assert v1.check_valid_uuid(job_id)

    # Note: agents must register before they can be issued work:
    app.post(
        "/v1/agents/data/agent1",
        json={"state": "waiting", "queues": ["test"], "location": "here"},
        headers=agent_auth_header,
    )

    # confirm that the job cannot be processed yet (attachments pending)
    output = app.get("/v1/job?queue=test", headers=agent_auth_header)
    assert 204 == output.status_code

    # create a mock attachments archive containing random data
    # (for the purpose of testing the server endpoints, the archive doesn't
    # need to match the attachments specified in the job)
    filename = tmp_path / "attachments.tar.gz"
    with open(filename, "wb") as attachments:
        attachments.write(os.urandom(8000))

    # submit the attachments archive for the job
    attachments_endpoint = f"/v1/job/{job_id}/attachments"
    with open(filename, "rb") as attachments:
        file_data = {"file": (attachments, filename.name)}
        output = app.post(
            attachments_endpoint,
            data=file_data,
            content_type="multipart/form-data",
        )
    assert 200 == output.status_code
    # check that the submitted attachments can be retrieved and
    # that they match the original data
    output = app.get(attachments_endpoint, headers=agent_auth_header)
    with open(filename, "rb") as attachments:
        assert output.data == attachments.read()

    # ask for a job from the queue and confirm the match
    recovered_data = app.get(
        "/v1/job?queue=test", headers=agent_auth_header
    ).json
    assert recovered_data["job_id"] == job_id
    assert set(job_data).issubset(recovered_data)


def test_submit_attachment_without_job(mongo_app, tmp_path):
    """Test for error when submitting attachments for a non-job."""
    app, _ = mongo_app
    nonexistent_id = "77777777-7777-7777-7777-777777777777"

    # create a mock attachments archive containing random data
    filename = tmp_path / "attachments.tar.gz"
    with open(filename, "wb") as attachments:
        attachments.write(os.urandom(8000))

    # submit the attachments archive for the job
    attachments_endpoint = f"/v1/job/{nonexistent_id}/attachments"
    with open(filename, "rb") as attachments:
        file_data = {"file": (attachments, filename.name)}
        output = app.post(
            attachments_endpoint,
            data=file_data,
            content_type="multipart/form-data",
        )
    assert 422 == output.status_code


def test_submit_attachment_payload_too_large(mongo_app, tmp_path):
    """Test that oversized attachment uploads are rejected."""
    job_data = {
        "job_queue": "test",
        "test_data": {"attachments": [{"agent": "filename"}]},
    }

    # place the job on the queue
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    job_id = output.json.get("job_id")

    # Patch the app config to set a small max content length for testing
    app.application.config["MAX_CONTENT_LENGTH"] = 1024 * 1024

    # create a mock attachments archive larger than the configured limit
    filename = tmp_path / "attachments.tar.gz"
    with open(filename, "wb") as attachments:
        attachments.write(os.urandom(2 * 1024 * 1024))

    # submit the attachments archive for the job
    attachments_endpoint = f"/v1/job/{job_id}/attachments"
    with open(filename, "rb") as attachments:
        file_data = {"file": (attachments, filename.name)}
        output = app.post(
            attachments_endpoint,
            data=file_data,
            content_type="multipart/form-data",
        )
    assert HTTPStatus.REQUEST_ENTITY_TOO_LARGE == output.status_code
    assert "maximum allowed size is 1 MB" in output.text


def test_retrieve_attachments_nonexistent_job(mongo_app, agent_auth_header):
    """Test for error when requesting non-existent attachments."""
    app, _ = mongo_app
    nonexistent_id = "77777777-7777-7777-7777-777777777777"

    # request the attachments archive for the job
    attachments_endpoint = f"/v1/job/{nonexistent_id}/attachments"
    output = app.get(attachments_endpoint, headers=agent_auth_header)
    assert 204 == output.status_code


def test_retrieve_attachments_nonexistent_attachment(
    mongo_app, agent_auth_header
):
    """Test for error when requesting non-existent attachments."""
    job_data = {"job_queue": "test", "tags": ["foo", "bar"]}
    # place a job on the queue
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    job_id = output.json.get("job_id")
    assert v1.check_valid_uuid(job_id)

    # request the attachments archive for the job
    attachments_endpoint = f"/v1/job/{job_id}/attachments"
    output = app.get(attachments_endpoint, headers=agent_auth_header)
    assert 204 == output.status_code


def test_add_job_good_with_jobid(mongo_app):
    """Test that adding a job with job ID works."""
    my_id = "77777777-7777-7777-7777-777777777777"
    job_data = {"job_id": my_id, "job_queue": "test"}
    # Place a job on the queue
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    job_id = output.json.get("job_id")
    assert my_id == job_id


def test_initial_job_state(mongo_app):
    """Ensure initial job state is set to 'waiting'."""
    app, _ = mongo_app
    job_data = {"job_queue": "test"}
    # Place a job on the queue
    output = app.post("/v1/job", json=job_data)
    job_id = output.json.get("job_id")
    result_url = f"/v1/result/{job_id}"
    response = app.get(result_url)
    assert "waiting" == response.json.get("job_state")


def test_resubmit_job_state(mongo_app):
    """Ensure initial job state is set to 'waiting'."""
    app, _ = mongo_app
    job_data = {"job_queue": "test"}
    # Place a job on the queue
    output = app.post("/v1/job", json=job_data)
    # insert the job_id into a job to resubmit
    job_id = output.json.get("job_id")
    job_data["job_id"] = job_id
    output = app.post("/v1/job", json=job_data)
    result_url = f"/v1/result/{job_id}"
    updated_data = app.get(result_url).json
    assert "waiting" == updated_data.get("job_state")


def test_job_post_stores_submitted_by(mongo_app):
    """Test that submitting a job stores submitted_by at top level.

    When OIDC is not enabled, submitted_by can be None (anonymous), but
    the key should still be present on the job document.
    """
    app, mongo = mongo_app
    job_data = {"job_queue": "test"}
    output = app.post("/v1/job", json=job_data)
    job_id = output.json.get("job_id")
    job = mongo.jobs.find_one({"job_id": job_id})
    assert "submitted_by" in job
    assert job["submitted_by"] is None


def test_job_builder_stores_submitted_by(testapp):
    """Test that job_builder stores g.client_id as submitted_by on the job."""
    from unittest.mock import patch

    data = {"job_queue": "test"}
    with (
        testapp.test_request_context(),
        patch("testflinger.api.v1.g") as mock_g,
        patch("testflinger.api.v1.auth.check_permissions"),
    ):
        mock_g.client_id = "test-client-123"
        mock_g.permissions = {}
        job = v1.job_builder(data)
    assert job["submitted_by"] == "test-client-123"


def test_get_nonexistant_job(mongo_app, agent_auth_header):
    """Test for 204 when getting from a nonexistent queue."""
    app, _ = mongo_app
    # Note: agents must register before they can be issued work:
    app.post(
        "/v1/agents/data/agent1",
        json={"state": "waiting", "queues": ["test"], "location": "here"},
        headers=agent_auth_header,
    )
    output = app.get("/v1/job?queue=BAD_QUEUE_NAME", headers=agent_auth_header)
    assert 204 == output.status_code


def test_get_job_no_queue(mongo_app, agent_auth_header):
    """Test for error when getting a job without the ID."""
    app, _ = mongo_app
    output = app.get("/v1/job", headers=agent_auth_header)
    assert 400 == output.status_code


def test_add_job_bad(mongo_app):
    """Test for error when posting an empty job."""
    app, _ = mongo_app
    output = app.post("/v1/job", json={})
    assert 422 == output.status_code


def test_add_job_bad_job_id(mongo_app):
    """Test for error when posting a job with a bad ID."""
    app, _ = mongo_app
    output = app.post("/v1/job", json={"job_id": "bad", "job_queue": "test"})
    assert "Invalid job_id specified" in output.text
    assert 400 == output.status_code


def test_add_job_bad_job_queue(mongo_app):
    """Test for error when adding a job without a queue."""
    app, _ = mongo_app
    output = app.post("/v1/job", json={"foo": "test"})
    assert "Validation error" in output.text
    assert 422 == output.status_code


def test_add_job_empty_queue(mongo_app):
    """Test for error when adding a job with an empty queue."""
    app, _ = mongo_app
    output = app.post("/v1/job", json={"job_queue": ""})
    assert "Shorter than minimum length" in output.text
    assert 422 == output.status_code


def test_job_get_id_with_data(mongo_app):
    """Test getting the json for a job that has been submitted."""
    app, _ = mongo_app
    job_data = {
        "job_queue": "test",
        "provision_data": {"url": "https://example.com/image.img.xz"},
    }
    # Place a job on the queue
    output = app.post("/v1/job", json=job_data)
    job_id = output.json.get("job_id")
    job_url = f"/v1/job/{job_id}"
    # Request the original json for the job
    app.get(job_url)
    output = app.get(job_url)
    assert 200 == output.status_code
    # Inject the job_id into the expected job, since it will have that
    # added to it
    job_data["job_id"] = job_id
    # The response may include exclude_agents field, verify submitted data
    for key, value in job_data.items():
        assert output.json[key] == value


def test_job_get_id_includes_submitter(mongo_app):
    """Test retrieving a job preserves its server-owned submitter metadata."""
    app, _ = mongo_app
    headers = get_access_token_header("test-client", ServerRoles.CONTRIBUTOR)
    job_response = app.post(
        "/v1/job", json={"job_queue": "test"}, headers=headers
    )

    response = app.get(
        f"/v1/job/{job_response.json['job_id']}", headers=headers
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json["submitted_by"] == "test-client"


def test_job_position(mongo_app, agent_auth_header):
    """Ensure initial job state is set to 'waiting'."""
    app, _ = mongo_app
    job_data = {"job_queue": "test"}
    # Place 3 jobs on the queue
    job_id = []
    for pos in range(3):
        output = app.post("/v1/job", json=job_data)
        job_id.append(output.json.get("job_id"))
        output = app.get(f"/v1/job/{job_id[pos]}/position")
        # Initial position should increment for each job as we add them
        assert output.text == str(pos)

    # Note: agents must register before they can be issued work:
    app.post(
        "/v1/agents/data/agent1",
        json={"state": "waiting", "queues": ["test"], "location": "here"},
        headers=agent_auth_header,
    )

    # Request a job from the queue to remove one
    output = app.get("/v1/job?queue=test", headers=agent_auth_header)
    # The job we get should be the first one that was added
    assert output.json.get("job_id") == job_id[0]
    # The position of the remaining jobs should decrement
    assert app.get(f"/v1/job/{job_id[2]}/position").text == "1"
    # Cancel the next job in the queue
    output = app.post(f"/v1/job/{job_id[1]}/action", json={"action": "cancel"})
    # The position of the remaining job should decrement again
    assert app.get(f"/v1/job/{job_id[2]}/position").text == "0"


def test_action_post(mongo_app):
    """Test getting 422 code for an unsupported action."""
    app, _ = mongo_app
    action_url = "/v1/job/00000000-0000-0000-0000-000000000000/action"
    action_data = {"action": "foo"}
    output = app.post(action_url, json=action_data)
    assert 422 == output.status_code


def test_queues_post(mongo_app, agent_auth_header):
    """Test posting advertised queues."""
    app, _ = mongo_app
    queue_data = {"qfoo": "this is a test queue"}
    app.post("/v1/agents/queues", json=queue_data, headers=agent_auth_header)
    output = app.get("/v1/agents/queues")
    assert output.json == queue_data


@pytest.mark.parametrize(
    "queue_data",
    [
        "INVALID_TYPE_SHOULD_BE_OBJECT",
        {"qfoo": 123},
        {"qfoo": None},
        {"myqueue": {"$ne": None}},
    ],
)
def test_queues_post_invalid_data(mongo_app, agent_auth_header, queue_data):
    """Test posting advertised queues with invalid data."""
    app, _ = mongo_app
    output = app.post(
        "/v1/agents/queues", json=queue_data, headers=agent_auth_header
    )

    # Request aborted by schema validation, returns 422 Unprocessable Entity
    assert output.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


def test_images_post(mongo_app, agent_auth_header):
    """Test posting advertised images for a queue."""
    app, _ = mongo_app
    image_data = {
        "myqueue": {
            "image1": "url: http://path/to/image1",
            "image2": "url: http://path/to/image2",
        }
    }
    app.post("/v1/agents/images", json=image_data, headers=agent_auth_header)
    output = app.get("/v1/agents/images/myqueue")
    assert json.loads(output.data.decode()) == image_data.get("myqueue")


@pytest.mark.parametrize(
    "image_data",
    [
        "INVALID_TYPE_SHOULD_BE_OBJECT",
        {"myqueue": "not-a-dict"},
        {"myqueue": 123},
        {"myqueue": {"image1": None}},
        {"myqueue": {"image1": {"$ne": None}}},
    ],
)
def test_images_post_invalid_data(mongo_app, agent_auth_header, image_data):
    """Test posting advertised images with invalid data."""
    app, _ = mongo_app
    output = app.post(
        "/v1/agents/images", json=image_data, headers=agent_auth_header
    )

    # Request aborted by schema validation, returns 422 Unprocessable Entity
    assert output.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


def test_get_invalid(mongo_app):
    """Get a nonexistent URL and confirm we get 404."""
    app, _ = mongo_app
    output = app.get("/v1/something")
    assert 404 == output.status_code


def test_cancel_job_completed(mongo_app, agent_auth_header):
    """Test that a job can't be cancelled if completed or cancelled already."""
    app, _ = mongo_app
    job_data = {"job_queue": "test"}
    job_output = app.post("/v1/job", json=job_data)
    job_id = job_output.json.get("job_id")
    result_url = f"/v1/result/{job_id}"

    # Set the job to cancelled and completed to ensure we get an error when
    # trying to cancel it in that state
    for state in ["cancelled", "complete", "completed"]:
        data = {"job_state": state}
        output = app.post(result_url, json=data, headers=agent_auth_header)
        output = app.post(
            f"/v1/job/{job_id}/action", json={"action": "cancel"}
        )
        assert "The job is already completed or cancelled" == output.text
        assert 400 == output.status_code


def test_cancel_job_good(mongo_app):
    """Test if a valid job with waiting status can be cancelled."""
    app, mongo = mongo_app
    job_data = {"job_queue": "test"}
    job_output = app.post("/v1/job", json=job_data)
    job_id = job_output.json.get("job_id")

    # Make sure the job exists
    job = mongo.jobs.find_one({"job_id": job_id})
    assert job is not None
    assert job["result_data"]["job_state"] == "waiting"

    # Cancel the job
    output = app.post(f"/v1/job/{job_id}/action", json={"action": "cancel"})
    assert "OK" == output.text
    job = mongo.jobs.find_one({"job_id": job_id})
    assert job["result_data"]["job_state"] == "cancelled"


def test_agents_post(mongo_app, agent_auth_header):
    """Test posting agent data and updating it."""
    app, mongo = mongo_app
    agent_name = "agent1"
    logdata = [f"Log line {i}" for i in range(60)]
    agent_data = {
        "state": "provision",
        "queues": ["q1", "q2"],
        "location": "here",
        "log": logdata,
    }
    output = app.post(
        f"/v1/agents/data/{agent_name}",
        json=agent_data,
        headers=agent_auth_header,
    )

    assert 200 == output.status_code
    assert "OK" == output.json.get("status")

    # Verify that agent_name cookie is set with correct attributes
    assert "Set-Cookie" in output.headers
    cookie_header = output.headers.get("Set-Cookie", "")
    assert "agent_name=" in cookie_header
    assert "HttpOnly" in cookie_header
    assert "SameSite=Strict" in cookie_header

    # Test that the expected data was stored
    agent_record = mongo.agents.find_one({"name": agent_name})
    # Database stores state in nested v2 format, so we check fields
    # individually
    assert agent_record["queues"] == agent_data["queues"]
    assert agent_record["location"] == agent_data["location"]
    # State is stored in nested format in database
    assert agent_record["state"]["value"] == agent_data["state"]
    assert (
        agent_record["mode"]["value"] == "online"
    )  # provision implies online mode
    assert agent_record["log"] == agent_data["log"]

    # Update the agent data again
    output = app.post(
        f"/v1/agents/data/{agent_name}",
        json=agent_data,
        headers=agent_auth_header,
    )

    # Test that the log data was appended and truncated
    agent_record = mongo.agents.find_one({"name": agent_name})
    assert agent_record["log"] == (logdata + logdata)[-100:]


def test_agents_post_bad(mongo_app, agent_auth_header):
    """Test posting agent data with bad data."""
    app, _ = mongo_app
    agent_name = "agent1"
    agent_data = "BAD_DATA_SHOULD_BE_JSON"
    output = app.post(
        f"/v1/agents/data/{agent_name}",
        json=agent_data,
        headers=agent_auth_header,
    )

    assert 422 == output.status_code
    assert "Validation error" in output.text


def test_agents_provision_logs_post(mongo_app, agent_auth_header):
    """Test posting provision logs for an agent."""
    app, mongo = mongo_app
    agent_name = "agent1"
    provision_log = {
        "job_id": "00000000-0000-0000-0000-00000000000",
        "exit_code": 1,
        "detail": "provision_failed",
    }

    # Ensure that agent data for this agent exists
    agent_data = {"state": "waiting"}
    result = app.post(
        f"/v1/agents/data/{agent_name}",
        json=agent_data,
        headers=agent_auth_header,
    )
    assert 200 == result.status_code

    # Test that the post is successful
    result = app.post(
        f"/v1/agents/provision_logs/{agent_name}",
        json=provision_log,
        headers=agent_auth_header,
    )
    assert 200 == result.status_code
    assert "OK" == result.text

    # Test that the expected data was stored
    provision_log_records = mongo.provision_logs.find_one({"name": agent_name})
    assert (
        provision_log.items()
        <= provision_log_records["provision_log"][0].items()
    )

    # Test failed provision streak is reflected in the agent data
    agent_data = mongo.agents.find_one({"name": agent_name})
    assert agent_data["provision_streak_type"] == "fail"
    assert agent_data["provision_streak_count"] == 1

    # Now we should have two provision log entries
    provision_log["exit_code"] = 0
    app.post(
        f"/v1/agents/provision_logs/{agent_name}",
        json=provision_log,
        headers=agent_auth_header,
    )
    provision_log_records = mongo.provision_logs.find_one({"name": agent_name})
    assert len(provision_log_records["provision_log"]) == 2

    # Test that provision streak is now changed to pass
    agent_data = mongo.agents.find_one({"name": agent_name})
    assert agent_data["provision_streak_type"] == "pass"
    assert agent_data["provision_streak_count"] == 1


@pytest.fixture(name="ticket_mock")
def ticket_mock_fixture(monkeypatch):
    """Run maintenance ticket creation inline and capture the Jira call."""
    monkeypatch.setenv("MAX_PROVISION_FAILURES", "10")
    with (
        patch.object(tickets, "_spawn", lambda func, *args: func(*args)),
        patch.object(tickets, "is_configured", return_value=True),
        patch.object(
            tickets, "create_agent_ticket", return_value="TESTOPS-1"
        ) as mock,
    ):
        yield mock


def _post_provision_results(app, header, *exit_codes):
    for number, exit_code in enumerate(exit_codes):
        result = app.post(
            "/v1/agents/provision_logs/agent1",
            json={"job_id": f"job-{number}", "exit_code": exit_code},
            headers=header,
        )
        assert result.status_code == HTTPStatus.OK


def test_provision_failure_limit_commands_maintenance(
    mongo_app, agent_auth_header, ticket_mock, monkeypatch
):
    """Reaching the failure limit commands maintenance and opens a ticket."""
    monkeypatch.setenv("MAX_PROVISION_FAILURES", "3")
    app, mongo = mongo_app
    mongo.agents.insert_one(
        {"name": "agent1", "state": "waiting", "jira_space": "TESTOPS"}
    )

    _post_provision_results(app, agent_auth_header, 1, 1)
    ticket_mock.assert_not_called()
    assert "commanded_mode" not in mongo.agents.find_one({"name": "agent1"})

    app.post(
        "/v1/agents/provision_logs/agent1",
        json={"job_id": "job-3", "exit_code": 3, "detail": "boot timeout"},
        headers=agent_auth_header,
    )

    comment = (
        "Server commanded maintenance because the agent exceeded the "
        "provision failure limit of 3 (3 consecutive provision failures)"
    )
    commanded = mongo.agents.find_one({"name": "agent1"})["commanded_mode"]
    assert commanded["value"] == "maintenance"
    assert commanded["comment"] == f"Jira ticket TESTOPS-1: {comment}"
    assert commanded["changed_by"] == "testflinger-server"
    ticket_mock.assert_called_once()
    kwargs = ticket_mock.call_args.kwargs
    assert "exceeded the provision failure limit" in kwargs["summary"]
    assert "Job: http://localhost/jobs/job-3" in kwargs["description"]
    for line in (
        f"Comment: {comment}",
        "Provision failures: 3 consecutive (limit 3)",
        "Last exit code: 3",
        "Last failure detail: boot timeout",
    ):
        assert line in kwargs["description"]


def test_provision_pass_resets_failure_limit(
    mongo_app, agent_auth_header, ticket_mock
):
    """A successful provision resets the consecutive failure count."""
    app, mongo = mongo_app
    mongo.agents.insert_one(
        {"name": "agent1", "state": "waiting", "jira_space": "TESTOPS"}
    )

    _post_provision_results(app, agent_auth_header, *[1] * 9, 0, *[1] * 9)

    ticket_mock.assert_not_called()
    assert "commanded_mode" not in mongo.agents.find_one({"name": "agent1"})


def test_provision_failure_limit_defaults_when_unset(
    mongo_app, agent_auth_header, ticket_mock, monkeypatch
):
    """Without a configured limit, the default limit applies."""
    monkeypatch.delenv("MAX_PROVISION_FAILURES")
    app, mongo = mongo_app
    mongo.agents.insert_one(
        {"name": "agent1", "state": "waiting", "jira_space": "TESTOPS"}
    )

    _post_provision_results(app, agent_auth_header, *[1] * 9)
    ticket_mock.assert_not_called()

    _post_provision_results(app, agent_auth_header, 1)
    ticket_mock.assert_called_once()
    commanded = mongo.agents.find_one({"name": "agent1"})["commanded_mode"]
    assert commanded["value"] == "maintenance"


def test_provision_failure_limit_disabled_when_zero(
    mongo_app, agent_auth_header, ticket_mock, monkeypatch
):
    """A limit of 0 disables it, so failures never command maintenance."""
    monkeypatch.setenv("MAX_PROVISION_FAILURES", "0")
    app, mongo = mongo_app
    mongo.agents.insert_one(
        {"name": "agent1", "state": "waiting", "jira_space": "TESTOPS"}
    )

    _post_provision_results(app, agent_auth_header, *[1] * 20)

    ticket_mock.assert_not_called()
    assert "commanded_mode" not in mongo.agents.find_one({"name": "agent1"})


@pytest.mark.parametrize(
    "agent",
    [
        {"commanded_mode": {"value": "online", "comment": "fixing"}},
        {"mode": {"value": "maintenance"}, "state": {"value": "waiting"}},
    ],
)
def test_provision_failure_limit_leaves_handled_agents_alone(
    mongo_app, agent_auth_header, ticket_mock, agent
):
    """Pending commands and agents already in maintenance are kept."""
    app, mongo = mongo_app
    mongo.agents.insert_one(
        {"name": "agent1", "jira_space": "TESTOPS", **agent}
    )

    _post_provision_results(app, agent_auth_header, *[1] * 10)

    ticket_mock.assert_not_called()
    record = mongo.agents.find_one({"name": "agent1"})
    assert record.get("commanded_mode") == agent.get("commanded_mode")


def test_provision_failure_limit_without_jira_space(
    mongo_app, agent_auth_header, ticket_mock
):
    """Agents without a Jira space are still commanded into maintenance."""
    app, mongo = mongo_app
    mongo.agents.insert_one({"name": "agent1", "state": "waiting"})

    _post_provision_results(app, agent_auth_header, *[1] * 10)

    ticket_mock.assert_not_called()
    commanded = mongo.agents.find_one({"name": "agent1"})["commanded_mode"]
    assert commanded["value"] == "maintenance"
    assert commanded["comment"].startswith("Server commanded maintenance")


def test_agents_get_returns_provision_streak(mongo_app, agent_auth_header):
    """Agent API responses include a signed provisioning streak."""
    app, _ = mongo_app
    agent_name = "agent1"
    app.post(
        f"/v1/agents/data/{agent_name}",
        json={"state": "waiting", "queues": ["test"]},
        headers=agent_auth_header,
    )
    app.post(
        f"/v1/agents/provision_logs/{agent_name}",
        json={"job_id": "00000000-0000-0000-0000-00000000000", "exit_code": 1},
        headers=agent_auth_header,
    )

    expected_failure = {"status": "fail", "value": 1, "signed_value": -1}
    assert (
        app.get(f"/v1/agents/data/{agent_name}").json["provision_streak"]
        == expected_failure
    )
    assert app.get("/v1/agents/data").json[0]["provision_streak"] == (
        expected_failure
    )
    assert app.get("/v1/queues/test/agents").json[0]["provision_streak"] == (
        expected_failure
    )

    app.post(
        f"/v1/agents/provision_logs/{agent_name}",
        json={"job_id": "00000000-0000-0000-0000-00000000000", "exit_code": 0},
        headers=agent_auth_header,
    )

    assert app.get(f"/v1/agents/data/{agent_name}").json[
        "provision_streak"
    ] == {"status": "pass", "value": 1, "signed_value": 1}


def test_agents_get_returns_legacy_fields(mongo_app, agent_auth_header):
    """Agent API responses keep the legacy fields for compatibility."""
    app, _ = mongo_app
    agent_name = "agent1"
    app.post(
        f"/v1/agents/data/{agent_name}",
        json={
            "state": "waiting",
            "queues": ["test"],
            "identifier": "202409-35407",
        },
        headers=agent_auth_header,
    )
    app.post(
        f"/v1/agents/provision_logs/{agent_name}",
        json={"job_id": "00000000-0000-0000-0000-00000000000", "exit_code": 1},
        headers=agent_auth_header,
    )

    for agent in (
        app.get(f"/v1/agents/data/{agent_name}").json,
        app.get("/v1/agents/data").json[0],
        app.get("/v1/queues/test/agents").json[0],
    ):
        assert agent["identifier"] == "202409-35407"
        assert agent["provision_streak_type"] == "fail"
        assert agent["provision_streak_count"] == 1
        updated_at = agent["updated_at"]
        assert isinstance(updated_at, str), repr(updated_at)
        parsed = datetime.fromisoformat(updated_at)
        assert parsed.utcoffset() == timedelta(0), repr(updated_at)


@pytest.mark.parametrize(
    "streak_type, streak_count",
    [("unknown", 1), ("pass", 0)],
)
def test_agents_get_omits_invalid_provision_streak(
    mongo_app, agent_auth_header, streak_type, streak_count
):
    """Agent API omits invalid provisioning streak data."""
    app, mongo = mongo_app
    agent_name = "agent1"
    mongo.agents.insert_one(
        {
            "name": agent_name,
            "state": "waiting",
            "provision_streak_type": streak_type,
            "provision_streak_count": streak_count,
        }
    )

    agent = app.get(f"/v1/agents/data/{agent_name}").json

    assert "provision_streak" not in agent


def test_provision_log_submitted_by_copied_from_job(
    mongo_app, agent_auth_header, role_clients_factory
):
    """Test that submitted_by is copied from the job onto the provision log.

    When an agent posts a provision log, the server looks up the job to find
    who submitted it and stores that on the provision log entry.
    """
    app, mongo = mongo_app
    contributor = role_clients_factory[ServerRoles.CONTRIBUTOR]
    agent_name = "agent1"

    # Register the agent
    app.post(
        f"/v1/agents/data/{agent_name}",
        json={"state": "waiting", "queues": ["test"], "location": "here"},
        headers=agent_auth_header,
    )

    # Submit a job as a known client
    result = app.post(
        "/v1/job",
        json={"job_queue": "test"},
        headers=contributor["bearer_header"],
    )
    assert result.status_code == 200
    job_id = result.json["job_id"]

    # Confirm submitted_by was stored on the job
    job = mongo.jobs.find_one({"job_id": job_id})
    assert job["submitted_by"] == contributor["id"]

    # Agent posts a provision log for that job
    result = app.post(
        f"/v1/agents/provision_logs/{agent_name}",
        json={"job_id": job_id, "exit_code": 0, "detail": "provision_success"},
        headers=agent_auth_header,
    )
    assert result.status_code == 200

    # submitted_by should be copied from the job onto the provision log entry
    provision_log_records = mongo.provision_logs.find_one({"name": agent_name})
    entry = provision_log_records["provision_log"][0]
    assert entry["submitted_by"] == contributor["id"]


def test_agents_status_put(mongo_app, agent_auth_header, webhook_fixture):
    """Test api to receive agent status requests."""
    app, _ = mongo_app
    job_data = {"job_queue": "test"}
    job_output = app.post("/v1/job", json=job_data)
    job_id = job_output.json.get("job_id")

    status_update_data = {
        "agent_id": "agent1",
        "job_queue": "myjobqueue",
        "job_status_webhook": webhook_fixture,
        "events": [
            {
                "event_name": "my_event",
                "timestamp": "2014-12-22T03:12:58.019077+00:00",
                "detail": "mymsg",
            }
        ],
    }
    output = app.post(
        f"/v1/job/{job_id}/events",
        json=status_update_data,
        headers=agent_auth_header,
    )
    assert output.status_code == HTTPStatus.OK


def test_agents_status_put_no_webhook_configured(
    mongo_app, monkeypatch, agent_auth_header
):
    """Test events endpoint return server error if webhook not configured."""
    app, _ = mongo_app
    job_data = {"job_queue": "test"}
    job_output = app.post("/v1/job", json=job_data)
    job_id = job_output.json.get("job_id")

    monkeypatch.delenv("WEBHOOK_URL", raising=False)

    # job specifies correct endpoint
    status_update_data = {
        "agent_id": "agent1",
        "job_queue": "myjobqueue",
        "job_status_webhook": "http://mywebhook.com/v1/test-executions/1234/status_update",
        "events": [],
    }
    output = app.post(
        f"/v1/job/{job_id}/events",
        json=status_update_data,
        headers=agent_auth_header,
    )

    # Request should fail as webhook is not configured server-side
    assert output.status_code == HTTPStatus.INTERNAL_SERVER_ERROR


def test_agents_status_put_unauthorized_webhook(mongo_app, monkeypatch):
    """Test that a webhook on an unknown host is rejected."""
    app, _ = mongo_app
    monkeypatch.setenv("WEBHOOK_URL", "http://mywebhook.com/")
    job_data = {"job_queue": "test"}
    job_output = app.post("/v1/job", json=job_data)
    job_id = job_output.json.get("job_id")

    # Reject any path manipulated webhook url
    status_update_data = {
        "agent_id": "agent1",
        "job_queue": "myjobqueue",
        "job_status_webhook": "http://mywebhook.com.fake/v1/test-executions/1234/status_update",
        "events": [],
    }
    output = app.post(f"/v1/job/{job_id}/events", json=status_update_data)
    assert output.status_code == HTTPStatus.FORBIDDEN


def test_agents_status_put_with_auth_header(
    mongo_app, requests_mock, monkeypatch, agent_auth_header
):
    """Test that WEBHOOK_AUTH is forwarded as a Bearer token."""
    app, _ = mongo_app
    monkeypatch.setenv("WEBHOOK_URL", "http://mywebhook.com/")
    monkeypatch.setenv("WEBHOOK_AUTH", "fake_token")
    job_data = {"job_queue": "test"}
    job_output = app.post("/v1/job", json=job_data)
    job_id = job_output.json.get("job_id")

    webhook = "http://mywebhook.com/v1/test-executions/5678/status_update"
    requests_mock.put(webhook, status_code=HTTPStatus.OK)
    status_update_data = {
        "agent_id": "agent1",
        "job_queue": "myjobqueue",
        "job_status_webhook": webhook,
        "events": [],
    }
    output = app.post(
        f"/v1/job/{job_id}/events",
        json=status_update_data,
        headers=agent_auth_header,
    )
    assert output.status_code == HTTPStatus.OK
    assert requests_mock.last_request.headers["Authorization"] == (
        "Bearer fake_token"
    )


def test_agents_status_put_invalid_job_id(
    mongo_app, monkeypatch, agent_auth_header
):
    """Test events endpoint rejects invalid job_id format."""
    app, _ = mongo_app
    monkeypatch.setenv("WEBHOOK_URL", "http://mywebhook.com/")

    # Test with invalid (non-UUID) job_id
    status_update_data = {
        "agent_id": "agent1",
        "job_queue": "myjobqueue",
        "job_status_webhook": "http://mywebhook.com/v1/test-executions/1234/status_update",
        "events": [],
    }
    output = app.post(
        "/v1/job/invalid/events",
        json=status_update_data,
        headers=agent_auth_header,
    )
    assert output.status_code == HTTPStatus.BAD_REQUEST


def test_agents_status_put_nonexistent_job(
    mongo_app, monkeypatch, agent_auth_header
):
    """Test events endpoint rejects requests for nonexistent jobs."""
    app, _ = mongo_app
    monkeypatch.setenv("WEBHOOK_URL", "http://mywebhook.com/")

    # Test with valid UUID format but job does not exist
    nonexistent_job_id = str(uuid.uuid4())
    status_update_data = {
        "agent_id": "agent1",
        "job_queue": "myjobqueue",
        "job_status_webhook": "http://mywebhook.com/v1/test-executions/1234/status_update",
        "events": [],
    }
    output = app.post(
        f"/v1/job/{nonexistent_job_id}/events",
        json=status_update_data,
        headers=agent_auth_header,
    )
    assert output.status_code == HTTPStatus.NOT_FOUND


def test_agents_status_put_webhook_timeout(
    mongo_app, requests_mock, monkeypatch, agent_auth_header
):
    """Test that webhook timeout is handled with GATEWAY_TIMEOUT."""
    app, _ = mongo_app
    monkeypatch.setenv("WEBHOOK_URL", "http://mywebhook.com/")
    job_data = {"job_queue": "test"}
    job_output = app.post("/v1/job", json=job_data)
    job_id = job_output.json.get("job_id")

    webhook = "http://mywebhook.com/v1/test-executions/1234/status_update"
    requests_mock.put(webhook, exc=requests.exceptions.Timeout)

    status_update_data = {
        "agent_id": "agent1",
        "job_queue": "myjobqueue",
        "job_status_webhook": webhook,
        "events": [],
    }
    output = app.post(
        f"/v1/job/{job_id}/events",
        json=status_update_data,
        headers=agent_auth_header,
    )
    assert output.status_code == HTTPStatus.GATEWAY_TIMEOUT


def test_agents_status_put_webhook_unreachable(
    mongo_app, requests_mock, monkeypatch, agent_auth_header
):
    """Test that webhook connection error is handled with BAD_GATEWAY."""
    app, _ = mongo_app
    monkeypatch.setenv("WEBHOOK_URL", "http://mywebhook.com/")
    job_data = {"job_queue": "test"}
    job_output = app.post("/v1/job", json=job_data)
    job_id = job_output.json.get("job_id")

    webhook = "http://mywebhook.com/v1/test-executions/1234/status_update"
    requests_mock.put(webhook, exc=requests.exceptions.ConnectionError)

    status_update_data = {
        "agent_id": "agent1",
        "job_queue": "myjobqueue",
        "job_status_webhook": webhook,
        "events": [],
    }
    output = app.post(
        f"/v1/job/{job_id}/events",
        json=status_update_data,
        headers=agent_auth_header,
    )
    assert output.status_code == HTTPStatus.BAD_GATEWAY


@pytest.mark.parametrize(
    "webhook_status", [HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN]
)
def test_agents_status_put_webhook_auth_failure(
    mongo_app, requests_mock, monkeypatch, webhook_status, agent_auth_header
):
    """Test that auth errors from the webhook server results in 500 error."""
    app, _ = mongo_app
    monkeypatch.setenv("WEBHOOK_URL", "http://mywebhook.com/")
    monkeypatch.setenv("WEBHOOK_AUTH", "fake_token")
    job_data = {"job_queue": "test"}
    job_output = app.post("/v1/job", json=job_data)
    job_id = job_output.json.get("job_id")

    webhook = "http://mywebhook.com/v1/test-executions/1234/status_update"
    requests_mock.put(webhook, status_code=webhook_status)

    status_update_data = {
        "agent_id": "agent1",
        "job_queue": "myjobqueue",
        "job_status_webhook": webhook,
        "events": [],
    }
    output = app.post(
        f"/v1/job/{job_id}/events",
        json=status_update_data,
        headers=agent_auth_header,
    )

    # Testflinger server should return 500 error if the webhook server
    # responds with an auth error, as this indicates a misconfiguration
    # that needs to be fixed at charm level by an admin.
    assert output.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert "Webhook authentication failed" in output.get_data(as_text=True)


def test_get_agents_data(mongo_app, agent_auth_header):
    """Test api to retrieve agent data."""
    app, _ = mongo_app
    agent_name = "agent1"
    agent_data = {
        "state": "provision",
        "queues": ["q1", "q2"],
        "location": "here",
    }
    output = app.post(
        f"/v1/agents/data/{agent_name}",
        json=agent_data,
        headers=agent_auth_header,
    )
    assert 200 == output.status_code

    # Get the agent data
    output = app.get("/v1/agents/data")
    assert 200 == output.status_code
    assert len(output.json) == 1
    for key, value in agent_data.items():
        assert output.json[0][key] == value


def test_get_agents_data_single(mongo_app):
    """Test getting agent data from a specified agent."""
    app, _ = mongo_app
    agent_name1 = "agent1"
    agent_name2 = "agent2"
    agent_data1 = {
        "state": "provision",
        "queues": ["q1", "q2"],
        "location": "here",
    }
    agent_data2 = {
        "state": "waiting",
        "queues": ["q3", "q4"],
        "location": "here",
    }

    # Set the data for agent1
    output = app.post(
        f"/v1/agents/data/{agent_name1}",
        json=agent_data1,
        headers=get_access_token_header(agent_name1, ServerRoles.AGENT),
    )
    assert output.status_code == HTTPStatus.OK

    # Set the data for agent2
    output = app.post(
        f"/v1/agents/data/{agent_name2}",
        json=agent_data2,
        headers=get_access_token_header(agent_name2, ServerRoles.AGENT),
    )
    assert output.status_code == HTTPStatus.OK

    # Get the data from agent2
    output = app.get(f"/v1/agents/data/{agent_name2}")
    assert output.status_code == HTTPStatus.OK

    # Compare retrieved data with expected data
    assert all(output.json[key] == value for key, value in agent_data2.items())


def test_search_jobs_by_tags(mongo_app):
    """Test search_jobs by tags."""
    app, _ = mongo_app

    # Create some test jobs
    job1 = {
        "job_queue": "test",
        "tags": ["tag1", "tag2"],
    }
    job2 = {
        "job_queue": "test",
        "tags": ["tag2", "tag3"],
    }
    job3 = {
        "job_queue": "test",
        "tags": ["tag3", "tag4"],
    }
    app.post("/v1/job", json=job1)
    app.post("/v1/job", json=job2)
    app.post("/v1/job", json=job3)

    # Match any of the specified tags
    output = app.get("/v1/job/search?tags=tag1&tags=tag2")
    assert 200 == output.status_code
    assert len(output.json) == 2

    # Match all of the specified tags
    output = app.get("/v1/job/search?tags=tag2&tags=tag3&match=all")
    assert 200 == output.status_code
    assert len(output.json) == 1


def test_search_jobs_invalid_match(mongo_app):
    """Test search_jobs with invalid match."""
    app, _ = mongo_app

    output = app.get("/v1/job/search?match=foo")
    assert 422 == output.status_code
    assert "Must be one of" in output.text


def test_search_jobs_by_state(mongo_app, agent_auth_header):
    """Test search jobs by state."""
    app, _ = mongo_app

    job = {
        "job_queue": "test",
        "tags": ["foo"],
    }
    # Two jobs that will stay in waiting state
    app.post("/v1/job", json=job)
    app.post("/v1/job", json=job)

    # One job that will be cancelled
    job_response = app.post("/v1/job", json=job)
    job_id = job_response.json.get("job_id")
    result_url = f"/v1/result/{job_id}"
    data = {"job_state": "cancelled"}
    app.post(result_url, json=data, headers=agent_auth_header)

    # One job that will be completed
    job_response = app.post("/v1/job", json=job)
    job_id = job_response.json.get("job_id")
    result_url = f"/v1/result/{job_id}"
    data = {"job_state": "completed"}
    app.post(result_url, json=data, headers=agent_auth_header)

    # By default, all jobs are included if we don't specify the state
    output = app.get("/v1/job/search?tags=foo")
    assert 200 == output.status_code
    assert len(output.json) == 4

    # We can restrict this to active jobs
    output = app.get("/v1/job/search?tags=foo&state=active")
    assert 200 == output.status_code
    assert len(output.json) == 2

    # But we can specify searching for one in any state
    output = app.get("/v1/job/search?state=cancelled")
    assert 200 == output.status_code
    assert len(output.json) == 1


def test_search_jobs_invalid_state(mongo_app):
    """Test search jobs with invalid state."""
    app, _ = mongo_app

    output = app.get("/v1/job/search?state=foo")
    assert 422 == output.status_code
    assert "Must be one of" in output.text


def test_search_jobs_datetime_iso8601(mongo_app):
    """Test that the created_at field is returned in ISO8601 format."""
    app, mongo = mongo_app

    job = {
        "job_queue": "test",
        "tags": ["foo"],
    }
    job_response = app.post("/v1/job", json=job)
    job_id = job_response.json.get("job_id")
    mongo.jobs.update_one(
        {"job_id": job_id},
        {"$set": {"created_at": datetime(2020, 1, 1, tzinfo=timezone.utc)}},
    )
    output = app.get("/v1/job/search?tags=foo")
    assert 200 == output.status_code
    assert output.json[0]["created_at"] == "2020-01-01T00:00:00+00:00"


def test_get_queue_wait_times(mongo_app):
    """Test that the wait times for a queue are returned."""
    app, mongo = mongo_app

    # Add some fake wait times to the queue_wait_times collection
    mongo.queue_wait_times.insert_many(
        [
            {"name": "queue1", "wait_times": [1, 2, 3, 4, 5]},
            {"name": "queue2", "wait_times": [10, 20, 30, 40, 50]},
        ]
    )

    # Get the wait times for a specific queue
    output = app.get("/v1/queues/wait_times?queue=queue1")
    assert 200 == output.status_code
    assert len(output.json) == 1
    assert output.json["queue1"]["50"] == 3.0

    # Get the wait times for all queues
    output = app.get("/v1/queues/wait_times")
    assert 200 == output.status_code
    assert len(output.json) == 2
    assert output.json["queue1"]["50"] == 3.0
    assert output.json["queue2"]["50"] == 30.0


def test_get_agents_on_queue(mongo_app, agent_auth_header):
    """Test api to get agents on a queue."""
    app, _ = mongo_app
    agent_name = "agent1"
    agent_data = {"state": "provision", "queues": ["q1", "q2"]}
    output = app.post(
        f"/v1/agents/data/{agent_name}",
        json=agent_data,
        headers=agent_auth_header,
    )
    assert output.status_code == HTTPStatus.OK

    # Get the agents on the queue
    output = app.get("/v1/queues/q1/agents")
    assert output.status_code == HTTPStatus.OK
    assert len(output.json) == 1
    assert output.json[0]["name"] == agent_name

    # Should be aborted by the server if queue does not exist
    output = app.get("/v1/queues/q3/agents")
    assert output.status_code == HTTPStatus.NOT_FOUND
    assert "Queue 'q3' does not exist." in output.json["message"]


def test_agents_data_restricted_to(mongo_app, agent_auth_header):
    """Test restricted_to field in agents data."""
    app, mongo = mongo_app
    mongo.restricted_queues.insert_one({"queue_name": "q1"})

    mongo.client_permissions.insert_one(
        {
            "client_id": "test-client-id",
            "allowed_queues": ["q1"],
        }
    )

    agent_name = "agent1"
    agent_data = {
        "state": "provision",
        "queues": ["q1", "q2"],
        "location": "here",
    }

    output = app.post(
        f"/v1/agents/data/{agent_name}",
        json=agent_data,
        headers=agent_auth_header,
    )
    assert output.status_code == HTTPStatus.OK

    output = app.get("/v1/agents/data")
    assert output.status_code == HTTPStatus.OK

    result = output.json[0]
    expected_restricted_to = {
        "q1": ["test-client-id"],
    }
    assert result["restricted_to"] == expected_restricted_to


def test_get_jobs_on_queue(mongo_app):
    """Test api to get jobs on a queue."""
    app, _ = mongo_app
    job = {
        "job_queue": "test",
        "tags": ["foo"],
    }
    # Two jobs that will stay in waiting state
    app.post("/v1/job", json=job)
    app.post("/v1/job", json=job)

    # Validate the number of jobs on the queue is accurate
    output = app.get("/v1/queues/test/jobs")
    assert output.status_code == HTTPStatus.OK
    assert len(output.json) == 2

    # Confirm  the status code returned if there are no jobs in queue
    output = app.get("/v1/queues/test2/jobs")
    assert output.status_code == HTTPStatus.NO_CONTENT


@pytest.mark.parametrize("timeout", [1800, "1800", "30m", "1800s"])
def test_reserve_data_with_human_readable_timeout(
    mongo_app, timeout, agent_auth_header
):
    """Test that a job with valid human readable timeout field works."""
    job_data = {
        "job_queue": "test",
        "reserve_data": {"timeout": timeout},
    }
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert output.status_code == HTTPStatus.OK
    # Note: agents must register before they can be issued work:
    app.post(
        "/v1/agents/data/agent1",
        json={"state": "waiting", "queues": ["test"], "location": "here"},
        headers=agent_auth_header,
    )
    submitted_job = app.get(
        "/v1/job?queue=test", headers=agent_auth_header
    ).json
    assert submitted_job["reserve_data"]["timeout"] == 1800


@pytest.mark.parametrize("timeout", ["invalid", "30x", "-30m", ""])
def test_reserve_data_with_invalid_timeout(mongo_app, timeout):
    """Test that a job with invalid timeout field is rejected."""
    job_data = {
        "job_queue": "test",
        "reserve_data": {"timeout": timeout},
    }
    app, _ = mongo_app
    output = app.post("/v1/job", json=job_data)
    assert output.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


def test_job_post_exclude_agents_empty(mongo_app):
    """Test that a job with an empty exclude_agents list works."""
    app, mongo = mongo_app
    # Setup agents on the queue
    mongo.agents.insert_many(
        [
            {"name": "agent1", "queues": ["test"]},
            {"name": "agent2", "queues": ["test"]},
        ]
    )

    job_data = {
        "job_queue": "test",
        "exclude_agents": [],
    }
    output = app.post("/v1/job", json=job_data)
    assert output.status_code == HTTPStatus.OK
    assert output.json.get("job_id")


def test_job_post_exclude_agents_valid(mongo_app):
    """Test that a job with valid exclude_agents field works."""
    app, mongo = mongo_app
    # Setup agents on the queue
    mongo.agents.insert_many(
        [
            {"name": "agent1", "queues": ["test"]},
            {"name": "agent2", "queues": ["test"]},
        ]
    )

    job_data = {
        "job_queue": "test",
        "exclude_agents": ["agent1"],
    }
    output = app.post("/v1/job", json=job_data)
    assert output.status_code == HTTPStatus.OK
    assert output.json.get("job_id")


def test_job_post_without_exclude_agents(mongo_app):
    """Test job without exclude_agents field works (backward compatibility)."""
    app, mongo = mongo_app
    # Setup agents on the queue
    mongo.agents.insert_many(
        [
            {"name": "agent1", "queues": ["test"]},
            {"name": "agent2", "queues": ["test"]},
        ]
    )

    # Submit job without exclude_agents field at all
    job_data = {
        "job_queue": "test",
    }
    output = app.post("/v1/job", json=job_data)
    assert output.status_code == HTTPStatus.OK
    job_id = output.json.get("job_id")
    assert job_id

    # Verify job was created with default empty exclude_agents
    mongo_job = mongo.jobs.find_one({"job_id": job_id})
    assert "exclude_agents" in mongo_job["job_data"]
    assert mongo_job["job_data"]["exclude_agents"] == []


def test_job_post_exclude_agents_not_list(mongo_app):
    """Test that exclude_agents must be a list."""
    app, mongo = mongo_app
    mongo.agents.insert_one({"name": "agent1", "queues": ["test"]})

    job_data = {
        "job_queue": "test",
        "exclude_agents": "agent1",  # Invalid: should be a list
    }
    output = app.post("/v1/job", json=job_data)
    assert output.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert "Validation error" in str(output.json)
    assert "Not a valid list." in str(output.json)


def test_job_post_exclude_agents_all_excluded(mongo_app):
    """Test that job submission fails if all agents are excluded."""
    app, mongo = mongo_app
    mongo.agents.insert_many(
        [
            {"name": "agent1", "queues": ["test"]},
            {"name": "agent2", "queues": ["test"]},
        ]
    )

    job_data = {
        "job_queue": "test",
        "exclude_agents": ["agent1", "agent2"],
    }
    output = app.post("/v1/job", json=job_data)
    assert output.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    msg = output.json.get("message", "").lower()
    assert "no agents" in msg
    assert "agent" in str(output.json).lower()


def test_pop_job_respects_exclude_agents(mongo_app, agent_auth_header):
    """Test that pop_job filters excluded agents correctly."""
    app, mongo = mongo_app

    # Setup agents in database (there must be available agents to post jobs).
    mongo.agents.insert_many(
        [
            {"name": "agent1", "queues": ["test"]},
            {"name": "agent2", "queues": ["test"]},
        ]
    )

    # Submit a job that excludes agent1
    job_data = {"job_queue": "test", "exclude_agents": ["agent1"]}
    resp = app.post("/v1/job", json=job_data)
    assert resp.status_code == HTTPStatus.OK
    job_id = resp.json["job_id"]

    # Register as agent1 - should NOT get the job (204 No Content)
    app.post(
        "/v1/agents/data/agent1",
        json={"state": "waiting", "queues": ["test"], "location": "here"},
        headers=agent_auth_header,
    )
    output = app.get("/v1/job?queue=test", headers=agent_auth_header)
    assert output.status_code == HTTPStatus.NO_CONTENT

    # Register as agent2 - should get the job
    app.post(
        "/v1/agents/data/agent2",
        json={"state": "waiting", "queues": ["test"], "location": "here"},
        headers=agent_auth_header,
    )
    output = app.get("/v1/job?queue=test", headers=agent_auth_header)
    assert output.status_code == HTTPStatus.OK
    assert output.json["job_id"] == job_id


def test_pop_job_records_agent_id_in_result_data(mongo_app, agent_auth_header):
    """Test that agent_id is stored in result_data when a job is picked up."""
    app, mongo = mongo_app

    # Setup agent in database
    agent_name = "agent1"
    app.post(
        f"/v1/agents/data/{agent_name}",
        json={"state": "waiting", "queues": ["test"], "location": "here"},
        headers=agent_auth_header,
    )

    # Submit a job
    job_data = {"job_queue": "test"}
    resp = app.post("/v1/job", json=job_data)
    assert resp.status_code == HTTPStatus.OK
    job_id = resp.json["job_id"]

    # Agent picks up the job
    output = app.get("/v1/job?queue=test", headers=agent_auth_header)
    assert output.status_code == HTTPStatus.OK
    assert output.json["job_id"] == job_id

    # Verify agent_id is recorded in the job's result_data
    job_record = mongo.jobs.find_one({"job_id": job_id})
    assert job_record["result_data"]["agent_id"] == agent_name
    assert job_record["result_data"]["job_state"] == "running"


def test_job_dispatch_sets_job_id_on_agent(mongo_app, agent_auth_header):
    """Test that dispatching a job sets job_id on the agent record."""
    app, mongo = mongo_app

    agent_name = "agent1"
    app.post(
        f"/v1/agents/data/{agent_name}",
        json={"state": "waiting", "queues": ["test"], "location": "here"},
        headers=agent_auth_header,
    )

    # Confirm no job_id on agent before dispatch
    agent_record = mongo.agents.find_one({"name": agent_name})
    assert not agent_record.get("job_id")

    # Submit and dispatch a job
    job_data = {"job_queue": "test"}
    resp = app.post("/v1/job", json=job_data)
    job_id = resp.json["job_id"]

    app.get("/v1/job?queue=test", headers=agent_auth_header)

    # Verify the server set job_id on the agent record at dispatch time
    agent_record = mongo.agents.find_one({"name": agent_name})
    assert agent_record["job_id"] == job_id


def test_get_job_without_agent_id_fails(mongo_app, agent_auth_header):
    """Test that getting a job without agent_id cookie fails."""
    app, mongo = mongo_app

    # Create a job
    job_data = {"job_queue": "test"}
    app.post("/v1/job", json=job_data)

    # Try to get job without agent_id (test client won't have cookie)
    # Make a raw request without any cookies but with agent auth
    with app.application.test_client() as raw_client:
        output = raw_client.get(
            "/v1/job?queue=test", headers=agent_auth_header
        )
        assert output.status_code == HTTPStatus.UNAUTHORIZED


def test_job_get_without_agent_cookie_fails(mongo_app, agent_auth_header):
    """Test that getting a job without agent authentication is rejected."""
    app, _ = mongo_app

    # Create a job
    job_data = {"job_queue": "test"}
    app.post("/v1/job", json=job_data)

    # Register agent (sets agent_name cookie)
    app.post(
        "/v1/agents/data/agent1",
        json={"state": "waiting", "queues": ["test"], "location": "here"},
        headers=agent_auth_header,
    )

    # Try to get job without JWT auth - should be rejected
    output = app.get("/v1/job?queue=test")
    assert output.status_code == HTTPStatus.FORBIDDEN  # AGENT role expected


def test_job_get_no_auth_headers(mongo_app):
    """Test that getting a job without authentication headers is rejected."""
    app, _ = mongo_app

    # Create a job
    job_data = {"job_queue": "test"}
    app.post("/v1/job", json=job_data)

    output = app.get("/v1/job?queue=test")
    assert output.status_code == HTTPStatus.FORBIDDEN  # AGENT role expected


def test_initial_job_state_changed_at(mongo_app):
    """Ensure job_state_changed_at is set when a job is created (waiting)."""
    app, _ = mongo_app
    job_data = {"job_queue": "test"}
    output = app.post("/v1/job", json=job_data)
    job_id = output.json.get("job_id")

    result = app.get(f"/v1/result/{job_id}").json
    assert result.get("job_state") == "waiting"
    assert "job_state_changed_at" in result
    # Testflinger stores all timestamps as UTC by convention and emits them
    # as naive ISO strings; consumers are expected to interpret them as UTC.
    # Assert the value round-trips cleanly through ``fromisoformat`` (i.e.
    # is a syntactically valid ISO datetime) without prescribing a wire-format
    # timezone suffix.
    changed_at = datetime.fromisoformat(result["job_state_changed_at"])
    assert isinstance(changed_at, datetime)
    assert changed_at.tzinfo is None


def test_job_state_changed_at_on_result_post(
    mongo_app, agent_auth_header, mocker
):
    """Ensure job_state_changed_at is updated when job_state is posted."""
    app, _ = mongo_app
    job_data = {"job_queue": "test"}
    output = app.post("/v1/job", json=job_data)
    job_id = output.json.get("job_id")

    # Record the initial timestamp
    initial_result = app.get(f"/v1/result/{job_id}").json
    initial_changed_at = datetime.fromisoformat(
        initial_result["job_state_changed_at"]
    )

    # Scripted clock so the post-transition timestamp is strictly later
    # than the creation timestamp regardless of wall-clock resolution.
    mocker.patch(
        "testflinger.database._now",
        side_effect=_AdvancingClock(
            start=initial_changed_at + timedelta(seconds=1)
        ),
    )

    # Post a new job_state
    app.post(
        f"/v1/result/{job_id}",
        json={"job_state": "provision"},
        headers=agent_auth_header,
    )

    updated_result = app.get(f"/v1/result/{job_id}").json
    assert updated_result.get("job_state") == "provision"
    assert "job_state_changed_at" in updated_result
    # Timestamp must be a valid ISO datetime
    updated_changed_at = datetime.fromisoformat(
        updated_result["job_state_changed_at"]
    )
    assert isinstance(updated_changed_at, datetime)
    # A real transition must strictly advance the timestamp.
    assert updated_changed_at > initial_changed_at


def test_job_state_changed_at_not_updated_without_state(
    mongo_app, agent_auth_header
):
    """Ensure job_state_changed_at is NOT updated when job_state is absent."""
    app, _ = mongo_app
    job_data = {"job_queue": "test"}
    output = app.post("/v1/job", json=job_data)
    job_id = output.json.get("job_id")

    initial_result = app.get(f"/v1/result/{job_id}").json
    initial_changed_at = initial_result["job_state_changed_at"]

    # Post a result without job_state
    app.post(
        f"/v1/result/{job_id}",
        json={"device_info": {"serial": "abc123"}},
        headers=agent_auth_header,
    )

    updated_result = app.get(f"/v1/result/{job_id}").json
    assert updated_result["job_state_changed_at"] == initial_changed_at


def test_job_state_changed_at_not_updated_without_state_change(
    mongo_app, agent_auth_header
):
    """Ensure job_state_changed_at is not updated for the current state."""
    app, _ = mongo_app
    output = app.post("/v1/job", json={"job_queue": "test"})
    job_id = output.json.get("job_id")
    initial_result = app.get(f"/v1/result/{job_id}").json

    app.post(
        f"/v1/result/{job_id}",
        json={"job_state": "waiting"},
        headers=agent_auth_header,
    )

    updated_result = app.get(f"/v1/result/{job_id}").json
    assert (
        updated_result["job_state_changed_at"]
        == initial_result["job_state_changed_at"]
    )


def test_other_result_fields_persist_when_state_unchanged(
    mongo_app, agent_auth_header
):
    """Non-state result fields must be written when state is unchanged."""
    app, _ = mongo_app
    output = app.post("/v1/job", json={"job_queue": "test"})
    job_id = output.json.get("job_id")
    initial_result = app.get(f"/v1/result/{job_id}").json

    # Post a redundant state along with other result_data fields.
    app.post(
        f"/v1/result/{job_id}",
        json={
            "job_state": "waiting",
            "device_info": {"serial": "abc123"},
        },
        headers=agent_auth_header,
    )

    updated_result = app.get(f"/v1/result/{job_id}").json
    # Timestamp must remain unchanged (no state transition).
    assert (
        updated_result["job_state_changed_at"]
        == initial_result["job_state_changed_at"]
    )
    # But the sibling result_data field must have been written.
    assert updated_result.get("device_info") == {"serial": "abc123"}


def test_client_supplied_job_state_changed_at_is_ignored(
    mongo_app, agent_auth_header, mocker
):
    """A client cannot spoof job_state_changed_at via the result POST.

    The ``ResultPost`` schema rejects unknown fields at the API layer, and
    ``update_job_results`` additionally strips the field before writing to the
    database as defense in depth.
    """
    app, mongo = mongo_app
    output = app.post("/v1/job", json={"job_queue": "test"})
    job_id = output.json.get("job_id")
    initial_result = app.get(f"/v1/result/{job_id}").json
    # Naive ISO string: testflinger emits UTC timestamps without a tz suffix.
    spoofed = "1970-01-01T00:00:00"

    # API-level rejection: schema validation must refuse unknown fields.
    rejected = app.post(
        f"/v1/result/{job_id}",
        json={"job_state_changed_at": spoofed},
        headers=agent_auth_header,
    )
    assert rejected.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    # Deterministically advance the clock the database module observes so
    # any subsequent write lands at a distinct, later timestamp without
    # relying on wall-clock sleeps.
    mocker.patch("testflinger.database._now", side_effect=_AdvancingClock())

    # Defense in depth: even if the field reaches update_job_results (e.g. via
    # a future schema change), the server value must win.
    database.update_job_results(
        job_id,
        {
            "job_state": "provision",
            "job_state_changed_at": spoofed,
        },
    )
    stored = mongo.jobs.find_one({"job_id": job_id})["result_data"]
    assert stored["job_state"] == "provision"
    assert isinstance(stored["job_state_changed_at"], datetime)
    # The spoofed 1970 value must not have been persisted.
    assert stored["job_state_changed_at"].year > 1970
    # And the API response must not surface the spoofed value.
    result = app.get(f"/v1/result/{job_id}").json
    assert result["job_state_changed_at"] != spoofed
    assert (
        result["job_state_changed_at"]
        != initial_result["job_state_changed_at"]
    )


def test_job_state_changed_at_updates_across_transitions(
    mongo_app, agent_auth_header, mocker
):
    """Every real state transition must bump job_state_changed_at."""
    app, _ = mongo_app
    output = app.post("/v1/job", json={"job_queue": "test"})
    job_id = output.json.get("job_id")

    previous_ts = datetime.fromisoformat(
        app.get(f"/v1/result/{job_id}").json["job_state_changed_at"]
    )

    # Scripted clock so each transition lands at a strictly later time
    # regardless of wall-clock resolution. Anchor well past the wall-clock
    # timestamp captured on job creation so ordering assertions hold.
    mocker.patch(
        "testflinger.database._now",
        side_effect=_AdvancingClock(start=previous_ts + timedelta(seconds=1)),
    )

    for state in ("provision", "test", "complete"):
        app.post(
            f"/v1/result/{job_id}",
            json={"job_state": state},
            headers=agent_auth_header,
        )
        current = app.get(f"/v1/result/{job_id}").json
        assert current["job_state"] == state
        current_ts = datetime.fromisoformat(current["job_state_changed_at"])
        # Each transition must strictly advance the timestamp.
        assert current_ts > previous_ts
        previous_ts = current_ts


def test_result_events_and_timestamp_on_repeated_post(
    mongo_app, agent_auth_header, mocker
):
    """Repeated results preserve timestamps and do not duplicate events."""
    app, mongo = mongo_app
    job_id = app.post("/v1/job", json={"job_queue": "test"}).json["job_id"]
    mocker.patch("testflinger.database._now", side_effect=_AdvancingClock())
    payload = {"job_state": "provision", "status": {"setup": 0}}
    for _ in range(2):
        response = app.post(
            f"/v1/result/{job_id}", json=payload, headers=agent_auth_header
        )
        assert response.status_code == HTTPStatus.OK
        result = app.get(f"/v1/result/{job_id}").json
        assert datetime.fromisoformat(result["job_state_changed_at"]) == (
            datetime(2026, 1, 1, tzinfo=timezone.utc).replace(tzinfo=None)
        )

    event_names = [
        event["event_name"]
        for event in mongo.jobs_events.find_one({"job_id": job_id})["events"]
    ]
    assert event_names.count("job_phase_started") == 1
    assert event_names.count("job_phase_completed") == 1


def test_job_state_changed_at_on_pop_job(mongo_app, agent_auth_header):
    """Ensure job_state_changed_at is set when an agent picks up a job."""
    app, mongo = mongo_app
    job_data = {"job_queue": "test"}
    output = app.post("/v1/job", json=job_data)
    job_id = output.json.get("job_id")

    # Register the agent and pop the job
    app.post(
        "/v1/agents/data/agent1",
        json={"state": "waiting", "queues": ["test"], "location": "here"},
        headers=agent_auth_header,
    )
    app.get("/v1/job?queue=test", headers=agent_auth_header)

    job = mongo.jobs.find_one({"job_id": job_id})
    assert job["result_data"]["job_state"] == "running"
    assert "job_state_changed_at" in job["result_data"]
    assert isinstance(job["result_data"]["job_state_changed_at"], datetime)


def test_job_state_changed_at_on_cancel(mongo_app):
    """Ensure job_state_changed_at is set when a job is cancelled."""
    app, mongo = mongo_app
    job_data = {"job_queue": "test"}
    output = app.post("/v1/job", json=job_data)
    job_id = output.json.get("job_id")

    app.post(f"/v1/job/{job_id}/action", json={"action": "cancel"})

    job = mongo.jobs.find_one({"job_id": job_id})
    assert job["result_data"]["job_state"] == "cancelled"
    assert "job_state_changed_at" in job["result_data"]
    assert isinstance(job["result_data"]["job_state_changed_at"], datetime)


def test_agent_job_id_cleared_on_job_completion(mongo_app, agent_auth_header):
    """Test that posting a terminal job state clears job_id from the agent
    record.
    """
    app, mongo = mongo_app
    agent_name = "agent1"

    # Register agent, submit a job, and have the agent pick it up
    app.post(
        f"/v1/agents/data/{agent_name}",
        json={"state": "waiting", "queues": ["test"], "location": "here"},
        headers=agent_auth_header,
    )
    resp = app.post("/v1/job", json={"job_queue": "test"})
    job_id = resp.json["job_id"]
    app.get("/v1/job?queue=test", headers=agent_auth_header)

    agent_record = mongo.agents.find_one({"name": agent_name})
    assert agent_record["job_id"] == job_id

    # Agent posts a terminal result
    result = app.post(
        f"/v1/result/{job_id}",
        json={"job_state": "complete"},
        headers=agent_auth_header,
    )
    assert result.status_code == HTTPStatus.OK

    # job_id must be cleared from the agent record immediately
    agent_record = mongo.agents.find_one({"name": agent_name})
    assert "job_id" not in agent_record


def test_agent_job_id_cleared_on_job_cancelled(mongo_app, agent_auth_header):
    """Test that posting a cancelled state also clears job_id from the agent
    record.
    """
    app, mongo = mongo_app
    agent_name = "agent1"

    app.post(
        f"/v1/agents/data/{agent_name}",
        json={"state": "waiting", "queues": ["test"], "location": "here"},
        headers=agent_auth_header,
    )
    resp = app.post("/v1/job", json={"job_queue": "test"})
    job_id = resp.json["job_id"]
    app.get("/v1/job?queue=test", headers=agent_auth_header)

    app.post(
        f"/v1/result/{job_id}",
        json={"job_state": "cancelled"},
        headers=agent_auth_header,
    )

    agent_record = mongo.agents.find_one({"name": agent_name})
    assert "job_id" not in agent_record


def test_agent_job_id_not_cleared_for_nonterminal_state(
    mongo_app, agent_auth_header
):
    """Test that posting a non-terminal state (e.g. running) does not clear
    job_id.
    """
    app, mongo = mongo_app
    agent_name = "agent1"

    app.post(
        f"/v1/agents/data/{agent_name}",
        json={"state": "waiting", "queues": ["test"], "location": "here"},
        headers=agent_auth_header,
    )
    resp = app.post("/v1/job", json={"job_queue": "test"})
    job_id = resp.json["job_id"]
    app.get("/v1/job?queue=test", headers=agent_auth_header)

    # Post an intermediate result (e.g. a phase update)
    app.post(
        f"/v1/result/{job_id}",
        json={"job_state": "running"},
        headers=agent_auth_header,
    )

    agent_record = mongo.agents.find_one({"name": agent_name})
    assert agent_record.get("job_id") == job_id


def test_get_job_events(mongo_app, agent_auth_header):
    """Test that job events can be retrieved for a given job."""
    app, _ = mongo_app
    job_data = {"job_queue": "test"}

    # Submitting a job automatically fires a job_submitted event
    output = app.post("/v1/job", json=job_data)
    assert output.status_code == HTTPStatus.OK
    job_id = output.json.get("job_id")

    # Post a result transitioning the job into its first phase, which fires
    # job_started and job_phase_started events
    output = app.post(
        f"/v1/result/{job_id}",
        json={"job_state": "setup"},
        headers=agent_auth_header,
    )
    assert output.status_code == HTTPStatus.OK

    # Post a phase exit code, which fires a job_phase_completed event
    output = app.post(
        f"/v1/result/{job_id}",
        json={"status": {"setup": 0}},
        headers=agent_auth_header,
    )
    assert output.status_code == HTTPStatus.OK

    output = app.get(f"/v1/events/job/{job_id}")
    assert output.status_code == HTTPStatus.OK
    assert output.json["job_id"] == job_id

    events = output.json["events"]
    event_names = {event["event_name"] for event in events}
    assert event_names == {
        "job_submitted",
        "job_phase_started",
        "job_phase_completed",
    }

    phase_completed = next(
        event
        for event in events
        if event["event_name"] == "job_phase_completed"
    )
    assert phase_completed["exit_code"] == 0
    assert phase_completed["phase"] == "setup"


def test_add_job_statistics_on_job_post(mongo_app):
    """Test that job statistics are added when a job is posted."""
    app, mongo = mongo_app
    job_data = {
        "job_queue": "test",
        "tags": ["foo"],
    }
    output = app.post("/v1/job", json=job_data)
    assert output.status_code == HTTPStatus.OK
    job_id = output.json.get("job_id")

    # Verify that the job statistics are added as a document in job_statistics
    job_statistics = mongo.job_statistics.find_one({"job_id": job_id})

    assert job_statistics is not None
    assert job_statistics["job_id"] == job_id
    assert job_statistics["queue"] == "test"
    assert "submitted_by" in job_statistics
    assert "created_at" in job_statistics


def test_get_job_statistics_totals_defaults(statistics_data, mongo_app):
    """Test job statistics totals are grouped by submitter without filters."""
    app, _ = mongo_app
    output = app.get("/v1/statistics/jobs/totals")
    assert output.status_code == HTTPStatus.OK

    # Expected totals from the statistics_data fixture
    expected_totals = [
        {"count": 3, "key": "user1"},
        {"count": 1, "key": "user2"},
    ]

    assert output.json["totals"] == expected_totals


def test_get_job_statistics_daily_defaults(statistics_data, mongo_app):
    """Test job statistics daily counts are grouped by submitter."""
    app, _ = mongo_app
    output = app.get("/v1/statistics/jobs/daily")
    assert output.status_code == HTTPStatus.OK

    # Expected daily counts from the statistics_data fixture
    expected_daily = [
        {"date": "2026-01-01", "count": 2, "key": "user1"},
        {"date": "2026-01-02", "count": 1, "key": "user1"},
        {"date": "2026-01-02", "count": 1, "key": "user2"},
    ]

    assert output.json["daily"] == expected_daily


@pytest.mark.parametrize(
    "start_at",
    [
        "2026-01-02T00:00:00Z",
        "2026-01-02T02:00:00+02:00",
        "2026-01-02T00:00:00",
    ],
    ids=["z_suffix", "numeric_offset", "naive"],
)
def test_get_job_statistics_totals_start_at_is_utc(
    start_at, statistics_data, mongo_app
):
    """Test start_at filter work identically regardless of ISO 8601 tz form."""
    app, _ = mongo_app
    output = app.get(
        "/v1/statistics/jobs/totals", query_string={"start_at": start_at}
    )
    assert output.status_code == HTTPStatus.OK

    # Only the two jobs created on 2026-01-02 should be included
    expected_totals = [
        {"count": 1, "key": "user1"},
        {"count": 1, "key": "user2"},
    ]

    assert output.json["totals"] == expected_totals


@pytest.mark.parametrize(
    "start_at",
    [
        "2026-01-02T00:00:00Z",
        "2026-01-02T02:00:00+02:00",
        "2026-01-02T00:00:00",
    ],
    ids=["z_suffix", "numeric_offset", "naive"],
)
def test_get_job_statistics_daily_start_at_is_utc(
    start_at, statistics_data, mongo_app
):
    """Test daily time filter work identically regardless of tz form."""
    app, _ = mongo_app
    output = app.get(
        "/v1/statistics/jobs/daily", query_string={"start_at": start_at}
    )
    assert output.status_code == HTTPStatus.OK

    # Only the two jobs created on 2026-01-02 should be included
    expected_daily = [
        {"date": "2026-01-02", "count": 1, "key": "user1"},
        {"date": "2026-01-02", "count": 1, "key": "user2"},
    ]

    assert output.json["daily"] == expected_daily


@pytest.mark.parametrize(
    "end_at",
    [
        "2026-01-02T00:00:00Z",
        "2026-01-02T02:00:00+02:00",
        "2026-01-02T00:00:00",
    ],
    ids=["z_suffix", "numeric_offset", "naive"],
)
def test_get_job_statistics_totals_end_at_is_utc(
    end_at, statistics_data, mongo_app
):
    """Test end_at filter work identically regardless of ISO 8601 tz form."""
    app, _ = mongo_app
    output = app.get(
        "/v1/statistics/jobs/totals", query_string={"end_at": end_at}
    )
    assert output.status_code == HTTPStatus.OK

    # end_at is exclusive, so only the 2026-01-01 jobs should be included
    expected_totals = [
        {"count": 2, "key": "user1"},
    ]

    assert output.json["totals"] == expected_totals


@pytest.mark.parametrize(
    "end_at",
    [
        "2026-01-02T00:00:00Z",
        "2026-01-02T02:00:00+02:00",
        "2026-01-02T00:00:00",
    ],
    ids=["z_suffix", "numeric_offset", "naive"],
)
def test_get_job_statistics_daily_end_at_is_utc(
    end_at, statistics_data, mongo_app
):
    """Test daily end_at filter work identically regardless of tz form."""
    app, _ = mongo_app
    output = app.get(
        "/v1/statistics/jobs/daily", query_string={"end_at": end_at}
    )
    assert output.status_code == HTTPStatus.OK

    # end_at is exclusive, so only the 2026-01-01 jobs should be included
    expected_daily = [
        {"date": "2026-01-01", "count": 2, "key": "user1"},
    ]

    assert output.json["daily"] == expected_daily


@pytest.mark.parametrize(
    "path", ["/v1/statistics/jobs/totals", "/v1/statistics/jobs/daily"]
)
def test_get_job_statistics_invalid_group_by(path, mongo_app):
    """Test that an invalid group_by parameter returns a 422 error."""
    app, _ = mongo_app
    output = app.get(f"{path}?group_by=invalid")
    assert output.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert "Validation error" in output.json["message"]


def test_get_job_statistics_totals_by_queue(statistics_data, mongo_app):
    """Test job statistics totals are grouped by queue."""
    app, _ = mongo_app
    output = app.get("/v1/statistics/jobs/totals?group_by=queue")
    assert output.status_code == HTTPStatus.OK

    # Expected totals from the statistics_data fixture
    expected_totals = [
        {"count": 2, "key": "queue1"},
        {"count": 2, "key": "queue2"},
    ]

    assert output.json["totals"] == expected_totals


def test_get_job_statistics_daily_by_queue(statistics_data, mongo_app):
    """Test job statistics daily counts are grouped by queue."""
    app, _ = mongo_app
    output = app.get("/v1/statistics/jobs/daily?group_by=queue")
    assert output.status_code == HTTPStatus.OK

    # Expected daily counts (per-day) from the statistics_data fixture
    expected_daily = [
        {"date": "2026-01-01", "count": 1, "key": "queue1"},
        {"date": "2026-01-01", "count": 1, "key": "queue2"},
        {"date": "2026-01-02", "count": 1, "key": "queue1"},
        {"date": "2026-01-02", "count": 1, "key": "queue2"},
    ]

    assert output.json["daily"] == expected_daily


@pytest.mark.parametrize(
    "path", ["/v1/statistics/jobs/totals", "/v1/statistics/jobs/daily"]
)
def test_get_job_statistics_not_iso8601_datetime(
    path, statistics_data, mongo_app
):
    """Test job statistics returns 422 if start_at is not a ISO8601 format."""
    app, _ = mongo_app
    output = app.get(
        f"{path}?start_at=2026-01-02",
    )
    assert output.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert "Validation error" in output.json["message"]


def test_get_job_statistics_totals_with_filters(statistics_data, mongo_app):
    """Test job statistics totals can be filtered by queue and submitter."""
    app, _ = mongo_app
    output = app.get(
        "/v1/statistics/jobs/totals?queues=queue1&submitters=user1",
    )
    assert output.status_code == HTTPStatus.OK

    # Expected totals from the statistics_data fixture with specified filters
    expected_totals = [
        {"count": 1, "key": "user1"},
    ]

    assert "user2" not in output.json
    assert "queue2" not in output.json
    assert output.json["totals"] == expected_totals


def test_get_job_statistics_daily_with_filters(statistics_data, mongo_app):
    """Test job statistics daily counts can be filtered by queue/submitter."""
    app, _ = mongo_app
    output = app.get(
        "/v1/statistics/jobs/daily?queues=queue1&submitters=user1",
    )
    assert output.status_code == HTTPStatus.OK

    # Expected counts from the statistics_data fixture with specified filters
    expected_daily = [
        {"date": "2026-01-01", "count": 1, "key": "user1"},
    ]

    assert "user2" not in output.json
    assert "queue2" not in output.json
    assert output.json["daily"] == expected_daily


def test_agents_post_links(mongo_app, agent_auth_header):
    """Test that agent links are stored and returned by the API."""
    valid_agent_links = [
        {"label": "Grafana", "url": "https://grafana.example.com/d/abc"},
        {"label": "Lab wiki", "url": "http://wiki.example.com/lab-3"},
    ]

    app, mongo = mongo_app
    agent_name = "agent1"
    agent_data = {"queues": ["q1"], "links": valid_agent_links}

    output = app.post(
        f"/v1/agents/data/{agent_name}",
        json=agent_data,
        headers=agent_auth_header,
    )
    assert output.status_code == HTTPStatus.OK

    # Links are persisted as-is on the agent document
    agent_record = mongo.agents.find_one({"name": agent_name})
    assert agent_record["links"] == valid_agent_links

    # Links are returned when retrieving a single agent
    output = app.get(f"/v1/agents/data/{agent_name}")
    assert output.status_code == HTTPStatus.OK
    assert output.json["links"] == valid_agent_links

    # Links are returned when retrieving all agents
    output = app.get("/v1/agents/data")
    assert output.status_code == HTTPStatus.OK
    assert output.json[0]["links"] == valid_agent_links


def test_agents_post_links_replaces_existing(mongo_app, agent_auth_header):
    """Test that posting links again replaces the previous list."""
    app, mongo = mongo_app
    agent_name = "agent1"
    new_links = [{"label": "Docs", "url": "https://docs.example.com"}]

    valid_agent_links = [
        {"label": "Grafana", "url": "https://grafana.example.com/d/abc"},
        {"label": "Lab wiki", "url": "http://wiki.example.com/lab-3"},
    ]

    for links in (valid_agent_links, new_links):
        output = app.post(
            f"/v1/agents/data/{agent_name}",
            json={"links": links},
            headers=agent_auth_header,
        )
        assert output.status_code == HTTPStatus.OK

    agent_record = mongo.agents.find_one({"name": agent_name})
    assert agent_record["links"] == new_links


def test_agents_post_without_links(mongo_app, agent_auth_header):
    """Test that links are optional and absent when never provided."""
    app, _ = mongo_app
    agent_name = "agent1"

    output = app.post(
        f"/v1/agents/data/{agent_name}",
        json={"queues": ["q1"], "location": "here"},
        headers=agent_auth_header,
    )
    assert output.status_code == HTTPStatus.OK

    output = app.get(f"/v1/agents/data/{agent_name}")
    assert output.status_code == HTTPStatus.OK
    assert "links" not in output.json


@pytest.mark.parametrize(
    "links",
    [
        # Dangerous URL schemes that would execute in an href
        [{"label": "xss", "url": "javascript:alert(1)"}],
        [{"label": "xss", "url": "JavaScript:alert(document.cookie)"}],
        [{"label": "xss", "url": "data:text/html,<script>alert(1)</script>"}],
        [{"label": "xss", "url": "vbscript:msgbox(1)"}],
        # Not absolute URLs
        [{"label": "relative", "url": "/agents/agent1"}],
        [{"label": "no scheme", "url": "grafana.example.com"}],
        [{"label": "empty", "url": ""}],
        [{"label": "null", "url": None}],
        # Missing required keys
        [{"label": "no url"}],
        [{"url": "https://example.com"}],
        [{}],
        # Unknown nested keys
        [{"label": "x", "url": "https://example.com", "target": "_self"}],
        # Wrong types
        [{"label": 123, "url": "https://example.com"}],
        ["https://example.com"],
        {"label": "x", "url": "https://example.com"},
        "https://example.com",
        # One bad entry rejects the whole list
        [
            {"label": "ok", "url": "https://example.com"},
            {"label": "bad", "url": "javascript:alert(1)"},
        ],
    ],
)
def test_agents_post_invalid_links(mongo_app, agent_auth_header, links):
    """Test that invalid links are rejected and nothing is stored."""
    app, mongo = mongo_app
    agent_name = "agent1"

    output = app.post(
        f"/v1/agents/data/{agent_name}",
        json={"queues": ["q1"], "links": links},
        headers=agent_auth_header,
    )

    assert output.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert "links" in output.json["detail"]["json"]
    # The whole payload is rejected, not just the links field
    assert mongo.agents.find_one({"name": agent_name}) is None


def test_provision_skipped_does_not_reset_streak(mongo_app, agent_auth_header):
    """Test that provision_skipped does not alter provision streak counts."""
    app, mongo = mongo_app
    agent_name = "agent1"
    mongo.agents.insert_one({"name": agent_name})

    resp_fail = app.post(
        f"/v1/agents/provision_logs/{agent_name}",
        json={
            "job_id": str(uuid.uuid4()),
            "exit_code": 1,
            "detail": "provision_fail",
        },
        headers=agent_auth_header,
    )
    assert resp_fail.status_code == HTTPStatus.OK

    resp_skip = app.post(
        f"/v1/agents/provision_logs/{agent_name}",
        json={
            "job_id": str(uuid.uuid4()),
            "exit_code": 0,
            "detail": "provision_skipped",
        },
        headers=agent_auth_header,
    )
    assert resp_skip.status_code == HTTPStatus.OK

    agent = mongo.agents.find_one({"name": agent_name})
    assert agent["provision_streak_type"] == "fail"
    assert agent["provision_streak_count"] == 1
    log_doc = mongo.provision_logs.find_one({"name": agent_name})
    assert len(log_doc["provision_log"]) == 2
    assert log_doc["provision_log"][1]["detail"] == "provision_skipped"
