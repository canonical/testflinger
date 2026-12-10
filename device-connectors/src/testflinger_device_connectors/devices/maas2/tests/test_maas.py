# Copyright (C) 2024 Canonical
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

"""Maas2 agent module unit tests."""

import json
import logging
import subprocess
import textwrap
from collections import namedtuple
from unittest.mock import patch

import pytest

from testflinger_device_connectors.devices import (
    ProvisioningError,
    RecoveryError,
)
from testflinger_device_connectors.devices.maas2 import Maas2
from testflinger_device_connectors.devices.maas2.maas_storage import (
    MaasStorageError,
)


def test_maas2_agent_invalid_storage(mock_maas_storage, mock_config_file):
    """Test maas2 agent raises an exception when storage init fails."""
    mock_maas_storage.side_effect = MaasStorageError

    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    with pytest.raises(MaasStorageError) as err:
        Maas2(config=mock_config_file, job_data=job_json)

    # MaasStorageError should also be a subclass of ProvisioningError
    assert isinstance(err.value, ProvisioningError)


def test_maas_cmd_retry(mock_config_file):
    """Test that maas commands get retried when the command returns an
    exit code.
    """
    Process = namedtuple("Process", ["returncode", "stdout"])

    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    with (
        patch("subprocess.run", return_value=Process(1, b"error")),
        patch("time.sleep", return_value=None) as mocked_time_sleep,
    ):
        maas2 = Maas2(config=mock_config_file, job_data=job_json)
        cmd = ["my_maas_cmd"]
        with pytest.raises(ProvisioningError) as err:
            maas2.run_maas_cmd_with_retry(cmd)

        assert "error" in str(err.value)
        assert mocked_time_sleep.call_count == 3


def test_reset_efi_prioritizes_current_boot_device(mock_config_file):
    """Test that reset_efi prioritizes the currently booted network device."""
    Process = namedtuple("Process", ["returncode", "stdout"])

    # Mock efibootmgr output with BootCurrent and multiple IPv4 devices
    efibootmgr_output = textwrap.dedent(
        """\
        BootCurrent: 0002
        BootOrder: 0000,0001,0002
        Boot0000* ubuntu
        Boot0001* Ethernet 10Gb 2-port Adapter - NIC (PXE IPv4)
        Boot0002* Ethernet 1Gb 4-port Adapter - NIC (PXE IPv4)
    """
    )

    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    with patch("subprocess.run") as mock_run:
        mock_run.side_effect = [
            Process(0, efibootmgr_output.encode()),  # _get_efi_data
            Process(0, b""),  # _set_efi_data
        ]

        maas2 = Maas2(config=mock_config_file, job_data=job_json)
        maas2.reset_efi()

        set_efi_call = mock_run.call_args_list[1]
        boot_order_arg = set_efi_call[0][0][-1]
        expected_order = "sudo efibootmgr -o 0002,0001,0000"
        assert expected_order in boot_order_arg


def test_reset_efi_handles_non_ipv4_current_boot(mock_config_file):
    """Test that reset_efi handles cases where current boot is not IPv4."""
    Process = namedtuple("Process", ["returncode", "stdout"])

    # Current boot is from hard drive, not network
    efibootmgr_output = textwrap.dedent(
        """\
        BootCurrent: 0000
        BootOrder: 0000,0001,0002
        Boot0000* ubuntu
        Boot0001* Ethernet 10Gb 2-port Adapter - NIC (PXE IPv4)
        Boot0002* Ethernet 1Gb 4-port Adapter - NIC (PXE IPv4)
    """
    )

    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    with patch("subprocess.run") as mock_run:
        mock_run.side_effect = [
            Process(0, efibootmgr_output.encode()),  # _get_efi_data
            Process(0, b""),  # _set_efi_data
        ]

        maas2 = Maas2(config=mock_config_file, job_data=job_json)
        maas2.reset_efi()

        set_efi_call = mock_run.call_args_list[1]
        boot_order_arg = set_efi_call[0][0][-1]
        expected_order = "sudo efibootmgr -o 0001,0002,0000"
        assert expected_order in boot_order_arg


@patch("subprocess.run")
def test_reset_efi_skips_when_no_boot_order(mock_run, mock_config_file):
    """Test that reset_efi does nothing if no BootOrder is set."""
    Process = namedtuple("Process", ["returncode", "stdout"])

    efibootmgr_output = b"No BootOrder is set; firmware will attempt recovery"

    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    mock_run.return_value = Process(0, efibootmgr_output)

    maas2 = Maas2(config=mock_config_file, job_data=job_json)
    maas2.reset_efi()

    # Only the call to read the EFI data, nothing to set the boot order
    assert mock_run.call_count == 1


@patch("subprocess.run")
def test_get_efi_data_times_out(mock_run, mock_config_file, caplog):
    """Test that _get_efi_data returns None and logs when ssh times out."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    mock_run.side_effect = subprocess.TimeoutExpired(cmd="ssh", timeout=60)

    maas2 = Maas2(config=mock_config_file, job_data=job_json)
    efi_data = maas2._get_efi_data()

    assert efi_data is None
    assert mock_run.call_count == 1
    assert mock_run.call_args.kwargs["timeout"] == 60
    assert "Timed out getting EFI data over SSH" in caplog.text


@patch("subprocess.run")
def test_get_efi_data_times_out_on_retry(mock_run, mock_config_file, caplog):
    """Test that _get_efi_data returns None when the retry attempt
    (after installing efitools snap) times out.
    """
    Process = namedtuple("Process", ["returncode", "stdout"])

    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    # 1: First efibootmgr fails
    # 2: Install efitools snap succeeds
    # 3: Alias efitools snap succeeds
    # 4: Second efibootmgr attempt times out
    mock_run.side_effect = [
        Process(1, b""),
        Process(0, b""),
        Process(0, b""),
        subprocess.TimeoutExpired(cmd="ssh", timeout=60),
    ]

    maas2 = Maas2(config=mock_config_file, job_data=job_json)
    efi_data = maas2._get_efi_data()

    assert efi_data is None
    assert mock_run.call_count == 4
    assert mock_run.call_args_list[0].kwargs["timeout"] == 60
    assert mock_run.call_args_list[3].kwargs["timeout"] == 60
    assert "Timed out getting EFI data over SSH" in caplog.text


@patch("subprocess.run")
def test_set_efi_data_times_out(mock_run, mock_config_file, caplog):
    """Test that _set_efi_data logs and returns when ssh times out."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    mock_run.side_effect = subprocess.TimeoutExpired(cmd="ssh", timeout=60)

    maas2 = Maas2(config=mock_config_file, job_data=job_json)
    maas2._set_efi_data("0001,0002,0000")

    assert mock_run.call_count == 1
    assert mock_run.call_args.kwargs["timeout"] == 60
    assert "Timed out setting EFI boot order over SSH" in caplog.text


@patch("subprocess.run")
def test_install_efitools_snap_install_times_out(
    mock_run, mock_config_file, caplog
):
    """Test that _install_efitools_snap returns and logs when the snap
    install command times out.
    """
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    mock_run.side_effect = subprocess.TimeoutExpired(cmd="ssh", timeout=60)

    maas2 = Maas2(config=mock_config_file, job_data=job_json)
    maas2._install_efitools_snap()

    assert mock_run.call_count == 1
    assert mock_run.call_args.kwargs["timeout"] == 60
    assert "Timed out installing efitools snap over SSH" in caplog.text


@patch("subprocess.run")
def test_install_efitools_snap_alias_times_out(
    mock_run, mock_config_file, caplog
):
    """Test that _install_efitools_snap returns and logs when the snap
    alias command times out, after the install command succeeds.
    """
    Process = namedtuple("Process", ["returncode", "stdout"])

    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    mock_run.side_effect = [
        Process(0, b""),  # install succeeds
        subprocess.TimeoutExpired(cmd="ssh", timeout=60),  # alias times out
    ]

    maas2 = Maas2(config=mock_config_file, job_data=job_json)
    maas2._install_efitools_snap()

    assert mock_run.call_count == 2
    assert mock_run.call_args.kwargs["timeout"] == 60
    assert "Timed out aliasing efitools snap over SSH" in caplog.text


def test_maas_release_succeeds(mock_config_file, mock_config, capsys, caplog):
    """Test MAAS release succeeds and don't return any output."""
    Process = namedtuple("Process", ["returncode", "stdout"])

    # Both release and read return a huge JSON object
    mock_maas_output = json.dumps(
        {
            "owner_data": {},
            "hostname": "fake",
            "system_id": "abc",
            "status_name": "Ready",
            "resource_uri": "/MAAS/api/2.0/machines/abc/",
        }
    )

    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    with patch("subprocess.run") as mock_run, patch("time.sleep"):
        mock_run.side_effect = [
            Process(0, mock_maas_output.encode()),  # maas release
            Process(0, mock_maas_output.encode()),  # maas read
        ]

        maas2 = Maas2(config=mock_config_file, job_data=job_json)
        with caplog.at_level(
            logging.INFO,
            logger="testflinger_device_connectors.devices.maas2.maas2",
        ):
            maas2.node_release()

    # Verify release and read where called
    assert mock_run.call_count == 2

    # Verify release command was called correctly
    first_call_args = mock_run.call_args_list[0][0][0]
    assert first_call_args == [
        "maas",
        mock_config["maas_user"],
        "machine",
        "release",
        mock_config["node_id"],
    ]

    # Verify release command output was captured but not printed
    captured_output = capsys.readouterr()
    assert mock_run.call_args_list[0][1]["stdout"] == subprocess.PIPE
    assert captured_output.out == ""


def test_maas_release_fails(mock_config_file, mock_config, capsys, caplog):
    """Test MAAS release fails and output is properly logged."""
    Process = namedtuple("Process", ["returncode", "stdout"])

    # Both release and read return a huge JSON object
    mock_maas_output = json.dumps(
        {
            "owner_data": {},
            "hostname": "fake",
            "system_id": "abc",
            "status_name": "Deployed",
            "resource_uri": "/MAAS/api/2.0/machines/abc/",
        }
    )

    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    power_off_output = json.dumps({"status_name": "Deployed"})

    with patch("subprocess.run") as mock_run, patch("time.sleep"):
        mock_run.side_effect = (
            [Process(0, mock_maas_output.encode())]  # maas release
            + [Process(0, mock_maas_output.encode())] * 30  # node_status ×30
            + [Process(0, b"")]  # mark-broken
            + [Process(0, b"")]  # mark-fixed
            + [Process(0, mock_maas_output.encode())] * 3  # node_status ×3
            + [Process(0, power_off_output.encode())]  # power-off
            + [Process(0, mock_maas_output.encode())] * 3  # node_status ×3
        )

        maas2 = Maas2(config=mock_config_file, job_data=job_json)
        with (
            caplog.at_level(
                logging.ERROR,
                logger="testflinger_device_connectors.devices.maas2.maas2",
            ),
            pytest.raises(RecoveryError),
        ):
            maas2.node_release()

    # Verify no output to console, this is handled by the logger
    captured_output = capsys.readouterr()
    assert captured_output.out == ""

    # Verify errors were logged
    assert (
        f'Device {mock_config["agent_name"]} still in "Deployed" state'
        in caplog.text
    )
    assert power_off_output in caplog.text


def test_set_flat_storage_layout_no_output(
    mock_config_file, mock_config, capsys
):
    """Test set_flat_storage_layout does not print any output."""
    Process = namedtuple("Process", ["returncode", "stdout"])

    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    with patch("subprocess.run") as mock_run:
        mock_run.return_value = Process(0, b"storage layout set")

        maas2 = Maas2(config=mock_config_file, job_data=job_json)
        maas2.set_flat_storage_layout()

    # Verify command was called
    assert mock_run.call_count == 1

    # Verify set-storage-layout command was called correctly
    call_args = mock_run.call_args_list[0][0][0]
    assert call_args == [
        "maas",
        mock_config["maas_user"],
        "machine",
        "set-storage-layout",
        mock_config["node_id"],
        "storage_layout=flat",
    ]

    # Verify output was captured and not printed to console
    captured_output = capsys.readouterr()
    assert mock_run.call_args_list[0][1]["stdout"] == subprocess.PIPE
    assert captured_output.out == ""


@patch.object(Maas2, "run_maas_cmd_with_retry")
def test_format_non_os_disks_formats_unused_physical_disk(
    mock_run_cmd, mock_config_file, mock_config
):
    """An unused non-OS disk gets one full-size ext4 partition."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))
    maas2 = Maas2(config=mock_config_file, job_data=job_json)

    mock_run_cmd.side_effect = [
        subprocess.CompletedProcess(
            args=["maas"],
            returncode=0,
            stdout=json.dumps({"boot_disk": {"id": 284}}).encode(),
        ),
        subprocess.CompletedProcess(
            args=["maas"],
            returncode=0,
            stdout=json.dumps(
                [
                    {
                        "id": 284,
                        "name": "nvme0n1",
                        "type": "physical",
                        "used_for": "GPT partitioned with 2 partitions",
                        "partitions": [{"id": 1}],
                        "filesystem": None,
                    },
                    {
                        "id": 285,
                        "name": "sda",
                        "type": "physical",
                        "used_for": "Unused",
                        "partitions": [],
                        "filesystem": None,
                    },
                ]
            ).encode(),
        ),
        subprocess.CompletedProcess(
            args=["maas"],
            returncode=0,
            stdout=json.dumps({"id": 122114}).encode(),
        ),
        subprocess.CompletedProcess(args=["maas"], returncode=0, stdout=b""),
    ]

    maas2.format_non_os_disks()

    assert mock_run_cmd.call_args_list[2].args[0] == [
        "maas",
        mock_config["maas_user"],
        "partitions",
        "create",
        mock_config["node_id"],
        "285",
    ]
    assert mock_run_cmd.call_args_list[3].args[0] == [
        "maas",
        mock_config["maas_user"],
        "partition",
        "format",
        mock_config["node_id"],
        "285",
        "122114",
        "fstype=ext4",
        "label=data",
    ]


@patch.object(Maas2, "run_maas_cmd_with_retry")
def test_format_non_os_disks_skips_disks_that_are_not_unused(
    mock_run_cmd, mock_config_file
):
    """The OS disk and non-OS disks with existing layouts are untouched."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))
    maas2 = Maas2(config=mock_config_file, job_data=job_json)

    mock_run_cmd.side_effect = [
        subprocess.CompletedProcess(
            args=["maas"],
            returncode=0,
            stdout=json.dumps({"boot_disk": {"id": 284}}).encode(),
        ),
        subprocess.CompletedProcess(
            args=["maas"],
            returncode=0,
            stdout=json.dumps(
                [
                    {
                        "id": 284,
                        "type": "physical",
                        "used_for": "Unused",
                        "partitions": [],
                        "filesystem": None,
                    },
                    {
                        "id": 285,
                        "type": "physical",
                        "used_for": "GPT partitioned with 1 partition",
                        "partitions": [{"id": 2}],
                        "filesystem": None,
                    },
                    {
                        "id": 286,
                        "type": "physical",
                        "used_for": "Unused",
                        "partitions": [{"id": 3}],
                        "filesystem": None,
                    },
                    {
                        "id": 287,
                        "type": "physical",
                        "used_for": "Unused",
                        "partitions": [],
                        "filesystem": {"fstype": "ext4"},
                    },
                    {"id": 99, "type": "virtual", "used_for": "Unused"},
                ]
            ).encode(),
        ),
    ]

    maas2.format_non_os_disks()

    assert mock_run_cmd.call_count == 2


@pytest.mark.parametrize(
    ("machine_response", "error_pattern"),
    [
        (b"invalid-json", "Unable to read MAAS response"),
        (b"{}", "no boot disk"),
    ],
)
@patch.object(Maas2, "run_maas_cmd_with_retry")
def test_format_non_os_disks_rejects_bad_machine_before_writing(
    mock_run_cmd, mock_config_file, machine_response, error_pattern
):
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text("{}")
    device = Maas2(mock_config_file, job_json)
    mock_run_cmd.return_value.stdout = machine_response
    with pytest.raises(ProvisioningError, match=error_pattern):
        device.format_non_os_disks()
    assert all(
        call.args[0][2] not in {"partitions", "partition", "machines"}
        for call in mock_run_cmd.call_args_list
    )


@patch.object(Maas2, "run_maas_cmd_with_retry")
def test_format_non_os_disks_rejects_invalid_block_devices_before_writing(
    mock_run_cmd, mock_config_file
):
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text("{}")
    device = Maas2(mock_config_file, job_json)
    mock_run_cmd.side_effect = [
        subprocess.CompletedProcess([], 0, b'{"boot_disk":{"id":1}}'),
        subprocess.CompletedProcess([], 0, b"invalid-json"),
    ]
    with pytest.raises(
        ProvisioningError, match="Unable to read MAAS response"
    ):
        device.format_non_os_disks()
    assert mock_run_cmd.call_count == 2


@pytest.mark.parametrize("disks", [{"id": 2}, [None]])
def test_format_non_os_disks_rejects_wrong_device_shape_before_writing(
    mock_config_file, disks
):
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text("{}")
    device = Maas2(mock_config_file, job_json)
    with patch.object(
        device,
        "run_maas_cmd_with_retry",
        side_effect=[
            subprocess.CompletedProcess([], 0, b'{"boot_disk":{"id":1}}'),
            subprocess.CompletedProcess([], 0, json.dumps(disks).encode()),
        ],
    ) as run_maas:
        with pytest.raises(
            ProvisioningError, match="Invalid MAAS block devices"
        ):
            device.format_non_os_disks()
    assert run_maas.call_count == 2


def test_format_non_os_disks_rejects_late_missing_id_before_any_write(
    mock_config_file,
):
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text("{}")
    device = Maas2(mock_config_file, job_json)
    disks = [
        {"id": 2, "type": "physical", "used_for": "Unused"},
        {"type": "physical", "used_for": "Unused"},
    ]
    with patch.object(
        device,
        "run_maas_cmd_with_retry",
        side_effect=[
            subprocess.CompletedProcess([], 0, b'{"boot_disk":{"id":1}}'),
            subprocess.CompletedProcess([], 0, json.dumps(disks).encode()),
        ],
    ) as run_maas:
        with pytest.raises(ProvisioningError, match="no ID"):
            device.format_non_os_disks()
    assert run_maas.call_count == 2


@pytest.mark.parametrize(
    ("partition_response", "error_pattern"),
    [
        (b"{}", "did not return an ID"),
        (ProvisioningError("format failed"), "format failed"),
    ],
)
@patch.object(Maas2, "run_maas_cmd_with_retry")
def test_format_non_os_disks_stops_on_partition_failure(
    mock_run_cmd, mock_config_file, partition_response, error_pattern
):
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text("{}")
    device = Maas2(mock_config_file, job_json)
    disks = [
        {"id": disk_id, "type": "physical", "used_for": "Unused"}
        for disk_id in (2, 3)
    ]
    responses = [
        subprocess.CompletedProcess([], 0, b'{"boot_disk":{"id":1}}'),
        subprocess.CompletedProcess([], 0, json.dumps(disks).encode()),
        subprocess.CompletedProcess([], 0, b'{"id":10}'),
    ]
    if isinstance(partition_response, bytes):
        responses[2] = subprocess.CompletedProcess([], 0, partition_response)
    else:
        responses.append(partition_response)
    mock_run_cmd.side_effect = responses
    with pytest.raises(ProvisioningError, match=error_pattern):
        device.format_non_os_disks()
    assert not any(
        call.args[0][2:4] == ["partitions", "create"]
        and call.args[0][5] == "3"
        for call in mock_run_cmd.call_args_list
    )


def test_deploy_does_not_allocate_when_disk_preparation_fails(
    mock_config_file,
):
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text("{}")
    device = Maas2(mock_config_file, job_json)
    with (
        patch.object(device, "recover"),
        patch.object(device, "node_status", return_value="Ready"),
        patch.object(device, "set_flat_storage_layout"),
        patch.object(
            device,
            "format_non_os_disks",
            side_effect=ProvisioningError("storage unsafe"),
        ),
        patch.object(device, "run_maas_cmd_with_retry") as run_maas,
        pytest.raises(ProvisioningError, match="storage unsafe"),
    ):
        device.deploy_node()
    run_maas.assert_not_called()


def test_provision_defaults_to_jammy(mock_config_file):
    """Test that provision defaults to jammy when no distro is specified."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({"provision_data": {}}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)

    # Mock the deploy_node method to verify it's called with jammy
    with patch.object(maas2, "deploy_node") as mock_deploy:
        maas2.provision()

        # Verify deploy_node was called with jammy as the default distro
        mock_deploy.assert_called_once_with("jammy", None, None, None, False)


@patch.object(Maas2, "run_maas_cmd_with_retry")
def test_get_maas_version(mock_run_maas_cmd, mock_config_file):
    """Test that get_maas_version returns the expected MAAS version tuple."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({"provision_data": {"ephemeral": True}}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)

    mock_run_maas_cmd.return_value = subprocess.CompletedProcess(
        args=["maas", "user", "version", "read"],
        returncode=0,
        stdout=json.dumps({"version": "3.5.0"}).encode(),
    )
    version = maas2.get_maas_version()
    assert version == (3, 5, 0)
    mock_run_maas_cmd.assert_called_once_with(
        ["maas", "user", "version", "read"],
        max_retries=3,
        backoff_start=10,
    )


@patch.object(Maas2, "run_maas_cmd_with_retry")
def test_get_maas_version_returns_none_on_empty_response(
    mock_run_maas_cmd, mock_config_file
):
    """Test that get_maas_version returns None when version key is absent."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({"provision_data": {"ephemeral": True}}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)

    mock_run_maas_cmd.return_value = subprocess.CompletedProcess(
        args=["maas", "user", "version", "read"],
        returncode=0,
        stdout=json.dumps({}).encode(),
    )
    assert maas2.get_maas_version() is None
    mock_run_maas_cmd.assert_called_once_with(
        ["maas", "user", "version", "read"],
        max_retries=3,
        backoff_start=10,
    )


@patch.object(Maas2, "run_maas_cmd_with_retry")
def test_get_maas_version_returns_none_on_provisioning_error(
    mock_run_maas_cmd, mock_config_file, caplog
):
    """Test that get_maas_version returns None on ProvisioningError."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({"provision_data": {"ephemeral": True}}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)

    mock_run_maas_cmd.side_effect = ProvisioningError("maas command failed")

    assert maas2.get_maas_version() is None
    assert "Unable to determine MAAS version" in caplog.text
    assert "Proceeding without ephemeral deployment" in caplog.text


@patch.object(Maas2, "format_non_os_disks")
@patch("time.sleep")
@patch.object(Maas2, "check_test_image_booted", return_value=True)
@patch.object(Maas2, "node_addresses", return_value=["10.10.10.10"])
@patch.object(Maas2, "node_status", return_value="Deployed")
@patch.object(Maas2, "get_current_installation_id", return_value=None)
@patch.object(Maas2, "run_maas_cmd_with_retry")
@patch.object(Maas2, "set_flat_storage_layout")
@patch.object(Maas2, "recover")
@patch.object(Maas2, "get_maas_version", return_value=(3, 5, 0))
def test_get_maas_version_called_on_ephemeral(
    mock_get_version,
    mock_recover,
    mock_flat_storage,
    mock_run_cmd,
    mock_installation_id,
    mock_node_status,
    mock_node_addresses,
    mock_check_booted,
    mock_sleep,
    mock_format_non_os_disks,
    mock_config_file,
):
    """Test get_maas_version is called when ephemeral is True in job data."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({"provision_data": {"ephemeral": True}}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)
    mock_run_cmd.return_value.stdout = b'{"osystem": "ubuntu"}'
    maas2.deploy_node(ephemeral=True)

    mock_get_version.assert_called_once()
    mock_format_non_os_disks.assert_called_once_with()


@patch.object(Maas2, "format_non_os_disks")
@patch("time.sleep")
@patch.object(Maas2, "check_test_image_booted", return_value=True)
@patch.object(Maas2, "node_addresses", return_value=["10.10.10.10"])
@patch.object(Maas2, "node_status", return_value="Deployed")
@patch.object(Maas2, "get_current_installation_id", return_value=None)
@patch.object(Maas2, "run_maas_cmd_with_retry")
@patch.object(Maas2, "set_flat_storage_layout")
@patch.object(Maas2, "recover")
@patch.object(Maas2, "get_maas_version", return_value=(3, 4, 0))
def test_ephemeral_deploy_skipped_on_old_maas_version(
    mock_get_version,
    mock_recover,
    mock_flat_storage,
    mock_run_cmd,
    mock_installation_id,
    mock_node_status,
    mock_node_addresses,
    mock_check_booted,
    mock_sleep,
    mock_format_non_os_disks,
    mock_config_file,
):
    """Test ephemeral_deploy=true is not sent when MAAS version < 3.5.0."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({"provision_data": {"ephemeral": True}}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)
    mock_run_cmd.return_value.stdout = b'{"osystem": "ubuntu"}'
    maas2.deploy_node(ephemeral=True)

    # run_maas_cmd_with_retry is called twice: allocate (0) and deploy (1)
    deploy_cmd = mock_run_cmd.call_args_list[1][0][0]
    assert "ephemeral_deploy=true" not in deploy_cmd


@patch.object(Maas2, "format_non_os_disks")
@patch("time.sleep")
@patch.object(Maas2, "check_test_image_booted", return_value=True)
@patch.object(Maas2, "node_addresses", return_value=["10.10.10.10"])
@patch.object(Maas2, "node_status", return_value="Deployed")
@patch.object(Maas2, "get_current_installation_id", return_value=None)
@patch.object(Maas2, "run_maas_cmd_with_retry")
@patch.object(Maas2, "set_flat_storage_layout")
@patch.object(Maas2, "recover")
@patch.object(Maas2, "get_maas_version", return_value=(3, 5, 0))
def test_non_ephemeral_deploy(
    mock_get_version,
    mock_recover,
    mock_flat_storage,
    mock_run_cmd,
    mock_installation_id,
    mock_node_status,
    mock_node_addresses,
    mock_check_booted,
    mock_sleep,
    mock_format_non_os_disks,
    mock_config_file,
):
    """Test ephemeral_deploy=true is not sent when ephemeral is False."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({"provision_data": {"ephemeral": False}}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)
    mock_run_cmd.return_value.stdout = b'{"osystem": "ubuntu"}'
    maas2.deploy_node(ephemeral=False)

    # run_maas_cmd_with_retry is called twice: allocate (0) and deploy (1)
    deploy_cmd = mock_run_cmd.call_args_list[1][0][0]
    assert "ephemeral_deploy=true" not in deploy_cmd


@patch.object(Maas2, "run_maas_cmd_with_retry")
def test_get_current_installation_id_returns_latest(
    mock_run_cmd, mock_config_file
):
    """Test get_current_installation_id returns id of latest result."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)

    mock_run_cmd.return_value = subprocess.CompletedProcess(
        args=["maas"],
        returncode=0,
        stdout=json.dumps([{"id": 3}, {"id": 10}, {"id": 7}]).encode(),
    )

    assert maas2.get_current_installation_id() == 10
    mock_run_cmd.assert_called_once_with(
        [
            "maas",
            maas2.maas_user,
            "node-script-results",
            "read",
            maas2.node_id,
            "type=installation",
        ]
    )


@patch.object(Maas2, "run_maas_cmd_with_retry")
def test_get_current_installation_id_returns_none_on_empty_list(
    mock_run_cmd, mock_config_file
):
    """Test get_current_installation_id returns None when list is empty."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)

    mock_run_cmd.return_value = subprocess.CompletedProcess(
        args=["maas"],
        returncode=0,
        stdout=json.dumps([]).encode(),
    )

    assert maas2.get_current_installation_id() is None


@patch.object(Maas2, "run_maas_cmd_with_retry")
def test_get_current_installation_id_returns_none_on_non_list(
    mock_run_cmd, mock_config_file
):
    """Test get_current_installation_id returns None on unexpected output."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)

    mock_run_cmd.return_value = subprocess.CompletedProcess(
        args=["maas"],
        returncode=0,
        stdout=json.dumps({"error": "not found"}).encode(),
    )

    assert maas2.get_current_installation_id() is None


@patch.object(Maas2, "run_maas_cmd_with_retry")
def test_get_current_installation_id_ignores_non_dict_entries(
    mock_run_cmd, mock_config_file
):
    """Test get_current_installation_id filters out non-dict entries."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)

    mock_run_cmd.return_value = subprocess.CompletedProcess(
        args=["maas"],
        returncode=0,
        stdout=json.dumps(["oops", {"id": 5}]).encode(),
    )

    assert maas2.get_current_installation_id() == 5


@patch.object(Maas2, "get_current_installation_id")
@patch.object(Maas2, "run_maas_cmd_with_retry")
def test_get_deployment_information_returns_none_when_no_new_install(
    mock_run_cmd, mock_get_id, mock_config_file
):
    """Test get_deployment_information returns None when id unchanged."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)
    maas2.starting_installation_id = 5
    mock_get_id.return_value = 5

    assert maas2.get_deployment_information() is None
    mock_run_cmd.assert_not_called()


@patch.object(Maas2, "get_current_installation_id")
@patch.object(Maas2, "run_maas_cmd_with_retry")
def test_get_deployment_information_downloads_log_on_new_install(
    mock_run_cmd, mock_get_id, mock_config_file
):
    """Test get_deployment_information downloads log when id differs."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)
    maas2.starting_installation_id = 5
    mock_get_id.return_value = 10

    mock_run_cmd.return_value = subprocess.CompletedProcess(
        args=["maas"],
        returncode=0,
        stdout=b"log contents",
    )

    result = maas2.get_deployment_information()
    assert result == "log contents"
    mock_run_cmd.assert_called_once_with(
        [
            "maas",
            maas2.maas_user,
            "node-script-result",
            "download",
            maas2.node_id,
            "10",
        ]
    )


@patch.object(Maas2, "get_current_installation_id")
@patch.object(Maas2, "run_maas_cmd_with_retry")
def test_get_deployment_information_returns_none_when_id_not_int(
    mock_run_cmd, mock_get_id, mock_config_file
):
    """Test get_deployment_information returns None if new id is not int."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)
    maas2.starting_installation_id = 5
    mock_get_id.return_value = None

    assert maas2.get_deployment_information() is None
    mock_run_cmd.assert_not_called()


@patch.object(Maas2, "get_deployment_information", return_value=None)
def test_check_test_image_booted_returns_false_when_no_log(
    mock_get_info, mock_config_file
):
    """Test check_test_image_booted returns False when no deployment
    information is available (no new installation detected).
    """
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)

    with patch("subprocess.run", side_effect=subprocess.SubprocessError):
        assert maas2.check_test_image_booted() is False


@patch.object(Maas2, "format_non_os_disks")
@patch("time.sleep")
@patch.object(Maas2, "check_test_image_booted", return_value=True)
@patch.object(Maas2, "node_addresses", return_value=["192.168.1.1"])
@patch.object(Maas2, "node_status", return_value="Deployed")
@patch.object(Maas2, "get_current_installation_id", return_value=None)
@patch.object(Maas2, "get_deployment_information", return_value=None)
@patch.object(Maas2, "run_maas_cmd_with_retry")
@patch.object(Maas2, "set_flat_storage_layout")
@patch.object(Maas2, "recover")
@patch.object(Maas2, "get_maas_version", return_value=(3, 5, 0))
def test_deploy_node_raises_when_ip_missing_from_addresses(
    mock_get_version,
    mock_recover,
    mock_flat_storage,
    mock_run_cmd,
    mock_get_info,
    mock_installation_id,
    mock_node_status,
    mock_node_addresses,
    mock_check_booted,
    mock_sleep,
    mock_format_non_os_disks,
    mock_config_file,
    mock_config,
    caplog,
):
    """Test deploy_node raises ProvisioningError when the expected device IP
    is not present in the addresses returned by MAAS after deployment.
    """
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)

    with (
        pytest.raises(ProvisioningError),
        caplog.at_level(
            logging.ERROR,
            logger="testflinger_device_connectors.devices.maas2.maas2",
        ),
    ):
        maas2.deploy_node()

    assert mock_config["device_ip"] in caplog.text or (
        "Wrong IP" in caplog.text
    )


@patch.object(Maas2, "get_deployment_information")
def test_check_test_image_booted_returns_false_when_ip_present(
    mock_get_info, mock_config_file, mock_config
):
    """Test check_test_image_booted returns False (not raises) when the
    expected device ip is found in the installation log, since ssh may
    just not be ready yet.
    """
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)
    mock_get_info.return_value = (
        f"log containing {mock_config['device_ip']} as expected"
    )

    with patch("subprocess.run", side_effect=subprocess.SubprocessError):
        assert maas2.check_test_image_booted() is False


def test_check_test_image_booted_returns_true_on_ssh_success(
    mock_config_file,
):
    """Test check_test_image_booted returns True when ssh succeeds."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)

    with patch("subprocess.run") as mock_run:
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0
        )
        assert maas2.check_test_image_booted() is True


def test_maas_cmd_retry_succeeds_on_first_try(mock_config_file):
    """Test that run_maas_cmd_with_retry returns immediately on success."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)

    with (
        patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=["my_cmd"], returncode=0, stdout=b"ok"
            ),
        ) as mock_run,
        patch("time.sleep") as mock_sleep,
    ):
        result = maas2.run_maas_cmd_with_retry(["my_cmd"])

    assert result.returncode == 0
    assert mock_run.call_count == 1
    mock_sleep.assert_not_called()


def test_maas_cmd_retry_custom_params(mock_config_file):
    """Test run_maas_cmd_with_retry respects custom max_retries and backoff."""
    Process = namedtuple("Process", ["returncode", "stdout"])

    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)

    with (
        patch("subprocess.run", return_value=Process(1, b"fail")),
        patch("time.sleep") as mock_sleep,
    ):
        with pytest.raises(ProvisioningError):
            maas2.run_maas_cmd_with_retry(
                ["my_cmd"], max_retries=2, backoff_start=5
            )

    # With max_retries=2, we sleep twice (after attempt 0 and 1)
    assert mock_sleep.call_count == 2
    # Backoff: 5 * 2^0 = 5, 5 * 2^1 = 10
    mock_sleep.assert_any_call(5)
    mock_sleep.assert_any_call(10)


@patch.object(Maas2, "run_maas_cmd_with_retry")
def test_get_maas_version_returns_none_on_malformed_version(
    mock_run_maas_cmd, mock_config_file, caplog
):
    """Test get_maas_version returns None when version string is malformed."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)

    mock_run_maas_cmd.return_value = subprocess.CompletedProcess(
        args=["maas", "user", "version", "read"],
        returncode=0,
        stdout=json.dumps({"version": "not.a.version.x"}).encode(),
    )

    assert maas2.get_maas_version() is None
    assert "Unable to determine MAAS version" in caplog.text


@patch.object(Maas2, "get_current_installation_id")
@patch.object(Maas2, "run_maas_cmd_with_retry")
def test_get_deployment_information_downloads_log_when_starting_id_none(
    mock_run_cmd, mock_get_id, mock_config_file
):
    """Test get_deployment_information downloads log when starting id is None
    and a new installation id is found.
    """
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)
    # starting_installation_id defaults to None in __init__
    assert maas2.starting_installation_id is None
    mock_get_id.return_value = 7

    mock_run_cmd.return_value = subprocess.CompletedProcess(
        args=["maas"],
        returncode=0,
        stdout=b"install log",
    )

    result = maas2.get_deployment_information()
    assert result == "install log"
    mock_run_cmd.assert_called_once_with(
        [
            "maas",
            maas2.maas_user,
            "node-script-result",
            "download",
            maas2.node_id,
            "7",
        ]
    )


@patch.object(Maas2, "format_non_os_disks")
@patch("time.sleep")
@patch.object(Maas2, "get_deployment_information", return_value="install log")
@patch.object(Maas2, "node_status", return_value="Failed deployment")
@patch.object(Maas2, "get_current_installation_id", return_value=None)
@patch.object(Maas2, "run_maas_cmd_with_retry")
@patch.object(Maas2, "set_flat_storage_layout")
@patch.object(Maas2, "recover")
@patch.object(Maas2, "get_maas_version", return_value=(3, 5, 0))
def test_deploy_node_raises_on_failed_deployment_status(
    mock_get_version,
    mock_recover,
    mock_flat_storage,
    mock_run_cmd,
    mock_installation_id,
    mock_node_status,
    mock_get_info,
    mock_sleep,
    mock_format_non_os_disks,
    mock_config_file,
    caplog,
):
    """Test deploy_node raises ProvisioningError on 'Failed deployment'."""
    job_json = mock_config_file.parent / "job.json"
    job_json.write_text(json.dumps({}))

    maas2 = Maas2(config=mock_config_file, job_data=job_json)

    with (
        pytest.raises(ProvisioningError),
        caplog.at_level(
            logging.ERROR,
            logger="testflinger_device_connectors.devices.maas2.maas2",
        ),
    ):
        maas2.deploy_node()

    assert "Failed Deployment" in caplog.text
    mock_get_info.assert_called()
