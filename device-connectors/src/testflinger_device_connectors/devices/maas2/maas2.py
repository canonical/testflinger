# Copyright (C) 2023 Canonical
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

"""Ubuntu MAAS 2.x CLI support code."""

import base64
import json
import logging
import re
import subprocess
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

import yaml

from testflinger_device_connectors.devices import (
    ProvisioningError,
    RecoveryError,
)
from testflinger_device_connectors.devices.maas2.maas_storage import (
    MaasStorage,
    MaasStorageError,
)
from testflinger_device_connectors.devices.maas2.uc_storage import (
    apply_data_disk,
    plan_data_disks,
)

logger = logging.getLogger(__name__)

MAAS_EPHEMERAL_SUPPORT_VERSION = (3, 5, 0)


class Maas2:
    """Device Connector for Maas2."""

    def __init__(self, config, job_data):
        with open(config) as configfile:
            self.config = yaml.safe_load(configfile)
        with open(job_data) as j:
            self.job_data = json.load(j)
        self.maas_user = self.config.get("maas_user")
        self.node_id = self.config.get("node_id")
        self.agent_name = self.config.get("agent_name")
        self.timeout_min = int(self.config.get("timeout_min", 60))
        self.maas_storage = MaasStorage(self.maas_user, self.node_id)
        self.debug = self.job_data.get("debug", False)
        self.starting_installation_id = None

    def _logger_debug(self, message):
        logger.debug("MAAS: %s", message)

    def _logger_info(self, message):
        logger.info("MAAS: %s", message)

    def _logger_warning(self, message):
        logger.warning("MAAS: %s", message)

    def _logger_error(self, message):
        logger.error("MAAS: %s", message)

    def _logger_critical(self, message):
        logger.critical("MAAS: %s", message)

    def recover(self):
        if self.config.get("reset_efi"):
            self.reset_efi()
        self._logger_info("Releasing node {}".format(self.agent_name))
        self.node_release()
        self._logger_info(
            "Successfully released node {}".format(self.agent_name)
        )

    def provision(self):
        if self.config.get("reset_efi"):
            self.reset_efi()
        # Check if this is a device where we need to clear the tpm (dawson)
        if self.config.get("clear_tpm"):
            self.clear_tpm()
        provision_data = self.job_data.get("provision_data") or {}
        # Default to a safe LTS if no distro is specified
        distro = provision_data.get("distro", "jammy")
        kernel = provision_data.get("kernel")
        user_data = provision_data.get("user_data")
        storage_data = provision_data.get("disks")
        ephemeral = provision_data.get("ephemeral", False)
        self.deploy_node(distro, kernel, user_data, storage_data, ephemeral)

    def cleanup(self):
        """Try to release the node in maas at the end of the job."""
        self.recover()

    def _install_efitools_snap(self):
        cmd = [
            "ssh",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "ubuntu@{}".format(self.config["device_ip"]),
            "sudo snap install efi-tools-ijohnson --devmode --edge",
        ]
        try:
            subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired:
            self._logger_error(
                "Timed out installing efitools snap over SSH, device may "
                "be unreachable"
            )
            return
        cmd = [
            "ssh",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "ubuntu@{}".format(self.config["device_ip"]),
            "sudo snap alias efi-tools-ijohnson.efibootmgr efibootmgr",
        ]
        try:
            subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired:
            self._logger_error(
                "Timed out aliasing efitools snap over SSH, device may be "
                "unreachable"
            )

    def _get_efi_data(self):
        cmd = [
            "ssh",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "ubuntu@{}".format(self.config["device_ip"]),
            "sudo efibootmgr -v",
        ]
        try:
            p = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired:
            self._logger_error(
                "Timed out getting EFI data over SSH, device may be "
                "unreachable"
            )
            return
        # If it fails the first time, try installing efitools snap
        if p.returncode:
            self._install_efitools_snap()
            try:
                p = subprocess.run(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    timeout=60,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                self._logger_error(
                    "Timed out getting EFI data over SSH, device may be "
                    "unreachable"
                )
                return
        if p.returncode:
            return None
        # Use OrderedDict because often the NIC entries in EFI are in a good
        # order with ipv4 ones coming first
        efi_data = OrderedDict()
        for line in p.stdout.decode().splitlines():
            k, v = line.split(" ", maxsplit=1)
            efi_data[k] = v
        return efi_data

    def _set_efi_data(self, boot_order):
        # Set the boot order to the comma separated string of entries
        self._logger_info("Setting boot order to {}".format(boot_order))
        cmd = [
            "ssh",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "ubuntu@{}".format(self.config["device_ip"]),
            "sudo efibootmgr -o {}".format(boot_order),
        ]
        try:
            p = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired:
            self._logger_error(
                "Timed out setting EFI boot order over SSH, device may be "
                "unreachable"
            )
            return
        if p.returncode:
            self._logger_error(
                'Failed to set efi boot order to "{}":\n{}'.format(
                    boot_order, p.stdout.decode()
                )
            )

    def reset_efi(self):
        # Try to reset the boot order so that NICs boot first
        self._logger_info("Fixing EFI boot order before provisioning")
        efi_data = self._get_efi_data()
        if not efi_data:
            return

        boot_order = efi_data.get("BootOrder:")
        if not boot_order:
            self._logger_warning(
                "No BootOrder found in EFI data, skipping EFI boot order fix"
            )
            return

        current_boot = efi_data.get("BootCurrent:")
        bootlist = boot_order.split(",")
        new_boot_order = []

        # If current boot is IPv4, add it first to the boot order
        if current_boot:
            device_descr = next(
                (v for k, v in efi_data.items() if f"Boot{current_boot}" in k),
                None,
            )
            if device_descr and "IPv4" in device_descr:
                new_boot_order.append(current_boot)

        # Add other additional IPv4 entries
        for k, v in efi_data.items():
            if ("IPv4" in v) and "Boot" in k:
                boot_match = re.search(r"Boot([0-9A-Fa-f]{4})", k)
                if boot_match:
                    boot_num = boot_match.group(1)
                    if boot_num not in new_boot_order:
                        new_boot_order.append(boot_num)

        # Add remaining entries
        for entry in bootlist:
            if entry not in new_boot_order:
                new_boot_order.append(entry)

        self._set_efi_data(",".join(new_boot_order))

    def clear_tpm(self):
        self._logger_info("Clearing the TPM before provisioning")
        # First see if we can run the command on the current install
        if self._run_tpm_clear_cmd():
            return
        # If not, then deploy the node and try again
        self.deploy_node()
        if not self._run_tpm_clear_cmd():
            raise ProvisioningError("Failed to clear TPM")

    def _run_tpm_clear_cmd(self):
        # Run the command to clear the tpm over ssh
        cmd = [
            "ssh",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "ubuntu@{}".format(self.config["device_ip"]),
            "echo 5 | sudo tee /sys/class/tpm/tpm0/ppi/request",
        ]
        proc = subprocess.run(cmd, timeout=30, check=False)
        if proc.returncode:
            return False

        cmd = [
            "ssh",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "ubuntu@{}".format(self.config["device_ip"]),
            "cat /sys/class/tpm/tpm0/ppi/request",
        ]
        proc = subprocess.run(
            cmd, timeout=30, capture_output=True, check=False
        )
        if proc.returncode:
            return False

        # If we now see "5" in that file, then clearing tpm succeeded
        if proc.stdout.decode("utf-8").strip() == "5":
            return True
        return False

    def run_maas_cmd_with_retry(
        self, cmd: list[str], max_retries: int = 3, backoff_start: int = 10
    ) -> subprocess.CompletedProcess:
        """Run maas command with retries on failure.

        :param cmd:
            MAAS command to be run
        :param max_retries:
            Maximum amount of times to retry the command on failure
        :param backoff_start:
            Initial time in seconds to sleep after failure

        :return: Process handle for completed process
        """
        retry_count = 0
        errors = []
        while True:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                check=False,
            )
            if proc.returncode == 0:
                return proc

            # Each time we error, we may or may not get a different error,
            # since this will be all the information that we know, we should
            # track and share the history of failed attempts rather than only
            # the last.
            errors.append(
                (
                    proc.returncode,
                    proc.stdout.decode("utf-8", errors="replace"),
                )
            )
            if retry_count >= max_retries:
                self._logger_error(
                    (
                        f"maas error running: {' '.join(cmd)}; "
                        "maximum retries reached"
                    )
                )
                raise ProvisioningError(f"{errors}")

            timeout = backoff_start * 2**retry_count
            self._logger_warning(
                (
                    f"maas error running: {' '.join(cmd)}; "
                    f"trying again in {timeout} seconds"
                )
            )
            time.sleep(timeout)
            retry_count += 1

    def deploy_node(
        self,
        distro: str = "jammy",
        kernel: str | None = None,
        user_data: str | None = None,
        storage_data: list[dict] | None = None,
        ephemeral: bool = False,
    ) -> None:
        """Deploy the node in MAAS with the specified parameters.

        :param distro: The distribution series to deploy (default: bionic)
        :param kernel: Optional kernel to use for deployment
        :param user_data: Optional user data to pass to the deployment
        :param storage_data: Optional storage configuration to apply
        :param ephemeral: Whether to deploy the node as ephemeral (RAM only)
        """
        # Deploy the node in maas, default to bionic if nothing is specified
        self.recover()
        status = self.node_status()
        # do not process an empty dataset
        if storage_data is not None:
            try:
                self.maas_storage.configure_node_storage(storage_data)
            except MaasStorageError as error:
                self._logger_error(
                    f"Unable to configure node storage: {error}"
                )
                raise ProvisioningError from error
        else:
            def_storage_data = self.config.get("default_disks")
            self._logger_debug(f"Using def storage data: {def_storage_data}")
            if not def_storage_data:
                self._logger_warning(
                    "'default_disks' and/or 'disks' unspecified; "
                    "setting default storage layout to flat"
                )
                self.set_flat_storage_layout()
            else:
                # reset to the default layout
                try:
                    self.maas_storage.configure_node_storage(
                        def_storage_data, reset=True
                    )
                except MaasStorageError as error:
                    self._logger_error(
                        "Unable to reset node storage to "
                        f"default_disk layout: {error}"
                    )
                    raise ProvisioningError from error

            self.format_non_os_disks()

        self._logger_info("Acquiring node")
        cmd = [
            "maas",
            self.maas_user,
            "machines",
            "allocate",
            "system_id={}".format(self.node_id),
        ]
        self.run_maas_cmd_with_retry(cmd)

        # Gather the maas installation id before we start so that we know when
        # we get a new one
        self.starting_installation_id = self.get_current_installation_id()

        self._logger_info(
            "Starting node {} with distro {}".format(self.agent_name, distro)
        )
        cmd = [
            "maas",
            self.maas_user,
            "machine",
            "deploy",
            self.node_id,
            "distro_series={}".format(distro),
        ]
        if kernel:
            cmd.append("hwe_kernel={}".format(kernel))
        if user_data:
            data = base64.b64encode(user_data.encode()).decode()
            cmd.append("user_data={}".format(data))

        # Ephemeral deployment is only supported in MAAS >= 3.5.0
        if (
            ephemeral
            and (maas_version := self.get_maas_version()) is not None
            and maas_version >= MAAS_EPHEMERAL_SUPPORT_VERSION
        ):
            cmd.append("ephemeral_deploy=true")
            self._logger_info("Deployment set to ephemeral")

        proc = self.run_maas_cmd_with_retry(cmd)

        # Make sure the device is available before returning
        minutes_spent = 0
        self._logger_info(
            "Timeout value: {} minutes.".format(self.timeout_min)
        )
        while minutes_spent < self.timeout_min:
            time.sleep(60)
            minutes_spent += 1
            self._logger_info(
                "{} minutes passed since deployment.".format(minutes_spent)
            )
            status = self.node_status()

            if status == "Failed deployment":
                self._logger_error("MAAS reports Failed Deployment")
                self._logger_info(self.get_deployment_information())
                exception_msg = (
                    "Provisioning failed because "
                    + "MAAS got unexpected or "
                    + "deployment failure status signal."
                )
                raise ProvisioningError(exception_msg)

            if status == "Deployed":
                addresses = self.node_addresses()
                if self.config["device_ip"] not in addresses:
                    self._logger_error("MAAS reports Wrong IP Address")
                    self._logger_info(self.get_deployment_information())
                    exception_msg = (
                        "Provisioning failed because of bad device "
                        + "configuration. Expected device ip {} was not any of"
                        + " the addresses known to maas: {}"
                    ).format(self.config["device_ip"], addresses)
                    raise ProvisioningError(exception_msg)

                if self.check_test_image_booted():
                    if self.is_ubuntu_core_deployment(distro):
                        self.prepare_ubuntu_core_storage()
                    self._logger_info("Deployed and booted.")
                    return

        self._logger_error(
            'Device {} still in "{}" state, deployment failed!'.format(
                self.agent_name, status
            )
        )
        self._logger_error(proc.stdout.decode())
        self._logger_info(self.get_deployment_information())
        exception_msg = (
            "Provisioning failed because deployment timeout. "
            + "Deploying for more than "
            + "{} minutes.".format(self.timeout_min)
        )
        raise ProvisioningError(exception_msg)

    def check_test_image_booted(self) -> bool:
        """Verify the deployed system is accessible via SSH.

        Attempts an SSH connection to confirm the test image has booted
        and the system is responsive. If SSH fails, checks installation
        logs to validate the expected device IP is present.

        :return: True if SSH succeeds, False otherwise
        :raises ProvisioningError: If SSH fails and device IP not found in logs
        """
        self._logger_info("Checking if test image booted.")
        cmd = [
            "ssh",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "ubuntu@{}".format(self.config["device_ip"]),
            "/bin/true",
        ]
        try:
            subprocess.run(
                cmd, stderr=subprocess.STDOUT, timeout=60, check=True
            )
        except subprocess.SubprocessError:
            return False
        # If we get here, then the above command proved we are booted
        return True

    def run_uc_ssh(self, command: str, input_data: str | None = None):
        """Run a non-interactive command on the deployed Ubuntu Core device."""
        cmd = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            f"ubuntu@{self.config['device_ip']}",
            command,
        ]
        try:
            result = subprocess.run(
                cmd,
                input=input_data,
                text=True,
                capture_output=True,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise ProvisioningError(
                f"UC SSH command timed out: {command}"
            ) from error
        except OSError as error:
            raise ProvisioningError(
                f"UC SSH command could not start: {command}: {error}"
            ) from error
        if result.returncode:
            raise ProvisioningError(
                f"UC SSH command failed: {command}: {result.stderr.strip()}"
            )
        return result

    def wait_for_uc_refresh_idle(self) -> None:
        """Wait for snap seeding, refresh completion, and any reboot."""
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            try:
                boot_id = self.run_uc_ssh(
                    "cat /proc/sys/kernel/random/boot_id"
                ).stdout
                self.run_uc_ssh("sudo -n snap wait system seed.loaded")
                changes = self.run_uc_ssh("sudo -n snap changes").stdout
                active = any(
                    len(fields := line.split()) > 1
                    and fields[1] in {"Do", "Doing", "Wait", "Undo", "Undoing"}
                    for line in changes.splitlines()[1:]
                )
                current_id = self.run_uc_ssh(
                    "cat /proc/sys/kernel/random/boot_id"
                ).stdout
                if not active and boot_id == current_id:
                    return
            except ProvisioningError:
                # snapd/SSH can disappear temporarily during a refresh reboot.
                pass
            time.sleep(10)
        raise ProvisioningError(
            "UC snap refresh did not settle within 10 minutes"
        )

    def is_ubuntu_core_deployment(self, distro: str) -> bool:
        """Use MAAS's deployed OS for bare series such as core24-latest."""
        if distro == "ubuntu-core" or distro.startswith("ubuntu-core/"):
            return True
        cmd = ["maas", self.maas_user, "machine", "read", self.node_id]
        machine = json.loads(self.run_maas_cmd_with_retry(cmd).stdout)
        return machine.get("osystem") == "ubuntu-core"

    def apply_uc_disk(self, disk: dict) -> None:
        """Apply one pre-validated MAAS data disk layout via SSH."""
        apply_data_disk(self.run_uc_ssh, disk)

    def prepare_ubuntu_core_storage(self) -> None:
        """Hold refresh while applying supported UC data disk layouts."""
        machine_cmd = [
            "maas",
            self.maas_user,
            "machine",
            "read",
            self.node_id,
        ]
        disks_cmd = [
            "maas",
            self.maas_user,
            "block-devices",
            "read",
            self.node_id,
        ]
        machine = json.loads(self.run_maas_cmd_with_retry(machine_cmd).stdout)
        disks = json.loads(self.run_maas_cmd_with_retry(disks_cmd).stdout)
        plans = plan_data_disks(machine, disks)
        if not plans:
            return

        try:
            config = json.loads(
                self.run_uc_ssh("sudo -n snap get -d system").stdout
            )
            refresh = config.get("refresh") or {}
            existing_hold = refresh.get("hold")
        except (AttributeError, TypeError, ValueError) as error:
            raise ProvisioningError(
                "Unable to read the existing UC snap refresh hold"
            ) from error
        if existing_hold:
            if existing_hold != "forever":
                try:
                    expiry = datetime.fromisoformat(
                        existing_hold.replace("Z", "+00:00")
                    )
                    if expiry.tzinfo is None:
                        raise ValueError("refresh hold has no timezone")
                except (AttributeError, TypeError, ValueError) as error:
                    raise ProvisioningError(
                        "Invalid existing UC snap refresh hold"
                    ) from error
                if expiry <= datetime.now(timezone.utc) + timedelta(
                    minutes=30
                ):
                    raise ProvisioningError(
                        "Existing UC snap refresh hold expires too soon"
                    )
        else:
            try:
                self.run_uc_ssh("sudo -n snap refresh --hold=2h")
            except ProvisioningError:
                # A timed-out SSH response may follow a successful remote hold.
                # Leave its bounded two-hour expiry rather than clearing a hold
                # whose ownership cannot be confirmed.
                self._logger_warning(
                    "UC refresh hold result is uncertain; a hold may "
                    "remain until its two-hour expiry"
                )
                raise
        try:
            self.wait_for_uc_refresh_idle()
            for disk in plans:
                self.apply_uc_disk(disk)
                self._logger_info(
                    f"UC data disk {disk['serial']} verified as ext4"
                )
        finally:
            if not existing_hold:
                try:
                    self.run_uc_ssh("sudo -n snap refresh --unhold")
                except ProvisioningError as error:
                    self._logger_warning(
                        f"Could not remove UC refresh hold: {error}"
                    )

    def node_addresses(self) -> str | None:
        """Return IP addresses for node according to maas."""
        cmd = ["maas", self.maas_user, "machine", "read", self.node_id]
        # Do not use runcmd for this - we need the output, not the end user
        proc = self.run_maas_cmd_with_retry(cmd)
        data = json.loads(proc.stdout.decode())
        return data.get("ip_addresses")

    def node_status(self) -> str | None:
        """Return status of the node according to maas.

        Ready: Node is unused
        Allocated: Node is allocated
        Deploying: Deployment in progress
        Deployed: Node is provisioned and ready for use
        """
        cmd = ["maas", self.maas_user, "machine", "read", self.node_id]
        proc = self.run_maas_cmd_with_retry(cmd)
        data = json.loads(proc.stdout.decode())
        return data.get("status_name")

    def node_release(self) -> None:
        """Release the node to make it available again."""
        cmd = ["maas", self.maas_user, "machine", "release", self.node_id]
        # Use the retry method to validate if cmd execution succeded
        proc = self.run_maas_cmd_with_retry(cmd)
        output = proc.stdout.decode()
        if self.debug:
            # Use logger_info to not modify agent config file
            self._logger_info(output)
        # Make sure the device is available before returning
        for _ in range(0, 30):
            time.sleep(10)
            status = self.node_status()
            if status == "Ready":
                return
        self._logger_error(
            'Device {} still in "{}" state, attempting recovery!'.format(
                self.agent_name, status
            )
        )
        self._recover_node_control()

    def _recover_node_control(self):
        """Attempt to recover the node by any means necessary."""
        # Gentle kick: recovery method one: mark-broken, mark-fixed.
        self._logger_info("Attempt to mark-broken:")
        cmd = ["maas", self.maas_user, "machine", "mark-broken", self.node_id]
        proc = self.run_maas_cmd_with_retry(cmd)
        if self.debug:
            output = proc.stdout.decode()
            # Use logger_info to not modify agent config file
            self._logger_info(output)
        if not proc.returncode:
            self._logger_info("Attempt to mark-fixed:")
            cmd = [
                "maas",
                self.maas_user,
                "machine",
                "mark-fixed",
                self.node_id,
            ]
            proc = self.run_maas_cmd_with_retry(cmd)
            if self.debug:
                output = proc.stdout.decode()
                # Use logger_info to not modify agent config file
                self._logger_info(output)

        self._logger_info("Check for Ready status")
        # Make sure the device is available before returning
        for _ in range(0, 3):  # wait up to 30 seconds
            time.sleep(10)
            status = self.node_status()
            if status == "Ready":
                return

        # Brute force: recovery method two: power-off.
        self._logger_info("Attempt to just power-off the machine")
        cmd = ["maas", self.maas_user, "machine", "power-off", self.node_id]
        proc = self.run_maas_cmd_with_retry(cmd)
        output = proc.stdout.decode()
        if self.debug:
            # Use logger_info to not modify agent config file
            self._logger_info(output)

        self._logger_info("Check for Ready status")
        # Make sure the device is available before returning
        for _ in range(0, 3):  # wait up to 30 seconds
            time.sleep(10)
            status = self.node_status()
            if status == "Ready":
                return

        # Give up and throw an error.
        self._logger_error(
            'Device {} still in "{}" state, could not recover!'.format(
                self.agent_name, status
            )
        )
        # release was unsuccessful, log the output if not already done
        if not self.debug:
            self._logger_error(output)
        raise RecoveryError("Device recovery failed!")

    def set_flat_storage_layout(self) -> None:
        """Reset to default flat storage layout."""
        cmd = [
            "maas",
            self.maas_user,
            "machine",
            "set-storage-layout",
            self.node_id,
            "storage_layout=flat",
        ]
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False
        )
        output = proc.stdout.decode()
        if self.debug:
            # Use logger_info to not modify agent config file
            self._logger_info(output)

        if proc.returncode:
            self._logger_error(
                "Unable to set flat disk layout, attempting to continue anyway"
            )
            # set-storage-layout failed, log the output if not already done
            if not self.debug:
                self._logger_error(output)

    def format_non_os_disks(self) -> None:
        """Create and format one ext4 partition on every unused data disk.

        The MAAS boot disk is treated as the OS disk and is never modified.
        Disks with an existing filesystem or partition layout are skipped.
        This method must be called while the machine is in the Ready state.
        """

        def run_json_command(cmd, description):
            proc = self.run_maas_cmd_with_retry(cmd)
            try:
                return json.loads(proc.stdout.decode())
            except (
                AttributeError,
                UnicodeDecodeError,
                json.JSONDecodeError,
            ) as error:
                raise ProvisioningError(
                    f"Unable to read MAAS response while {description}"
                ) from error

        machine = run_json_command(
            [
                "maas",
                self.maas_user,
                "machine",
                "read",
                self.node_id,
            ],
            "reading the machine",
        )
        boot_disk = machine.get("boot_disk") or {}
        boot_disk_id = boot_disk.get("id")
        if boot_disk_id is None:
            raise ProvisioningError("MAAS machine has no boot disk")

        block_devices = run_json_command(
            [
                "maas",
                self.maas_user,
                "block-devices",
                "read",
                self.node_id,
            ],
            "reading block devices",
        )

        if not isinstance(block_devices, list) or any(
            not isinstance(device, dict) for device in block_devices
        ):
            raise ProvisioningError("Invalid MAAS block devices response")
        if any(
            device.get("id") is None
            for device in block_devices
            if device.get("type") == "physical"
        ):
            raise ProvisioningError("MAAS physical block device has no ID")

        for block_device in block_devices:
            block_device_id = block_device.get("id")
            if block_device.get("type") != "physical":
                continue
            if str(block_device_id) == str(boot_disk_id):
                continue
            if block_device.get("used_for") != "Unused":
                self._logger_info(
                    "Skipping non-OS disk {} because it is already "
                    "in use".format(block_device.get("name", block_device_id))
                )
                continue
            if block_device.get("partitions") or block_device.get(
                "filesystem"
            ):
                self._logger_info(
                    "Skipping non-OS disk {} because it has a storage "
                    "layout".format(block_device.get("name", block_device_id))
                )
                continue

            partition = run_json_command(
                [
                    "maas",
                    self.maas_user,
                    "partitions",
                    "create",
                    self.node_id,
                    str(block_device_id),
                ],
                "creating a data partition",
            )
            partition_id = partition.get("id")
            if partition_id is None:
                raise ProvisioningError(
                    "MAAS did not return an ID for the new data partition"
                )

            self.run_maas_cmd_with_retry(
                [
                    "maas",
                    self.maas_user,
                    "partition",
                    "format",
                    self.node_id,
                    str(block_device_id),
                    str(partition_id),
                    "fstype=ext4",
                    "label=data",
                ]
            )
            self._logger_info(
                "Formatted non-OS disk {} as ext4".format(
                    block_device.get("name", block_device_id)
                )
            )

    def get_maas_version(self) -> tuple[int, ...] | None:
        """Get MAAS instance version.

        :return: MAAS version as a tuple of ints if available, else None
        """
        cmd = ["maas", self.maas_user, "version", "read"]

        try:
            # Using the retry with a faster backoff to avoid long delays
            proc = self.run_maas_cmd_with_retry(
                cmd, max_retries=3, backoff_start=10
            )
            output_dict = json.loads(proc.stdout.decode())
            version_str = output_dict.get("version") if output_dict else None
            if not version_str:
                return None

            self._logger_info(f"MAAS version detected: {version_str}")
            return tuple(int(x) for x in version_str.split("."))
        except (ProvisioningError, ValueError) as exc:
            self._logger_warning(
                f"Unable to determine MAAS version: {exc}. "
                "Proceeding without ephemeral deployment"
            )
            return None

    def get_current_installation_id(self) -> int | None:
        """Get the ID of the most recent installation script result.

        Queries MAAS for installation-type script results and returns the ID
        of the most recently started one. Used to snapshot the installation
        state before deployment so we can later detect if a new installation
        attempt occurred.

        :return: Installation result ID if available, else None
        """
        cmd = [
            "maas",
            self.maas_user,
            "node-script-results",
            "read",
            self.node_id,
            "type=installation",
        ]

        proc = self.run_maas_cmd_with_retry(cmd)
        json_out = json.loads(proc.stdout.decode())

        # If the output we got wasn't a list of dictionaries, throw it out,
        # we are only expecting a list of dictionaries be returned by the
        # maas `node-script-results`
        if not isinstance(json_out, list) or not json_out:
            return None
        json_out = [_ for _ in json_out if isinstance(_, dict)]
        if not json_out:
            return None

        # MAAS team suggested sorting by id and taking the largest
        json_out = sorted(json_out, key=lambda x: x.get("id", 0))
        try:
            return int(json_out[-1]["id"])
        except (AttributeError, IndexError, ValueError):
            return None

    def get_deployment_information(self) -> str | None:
        """Fetch installation logs if a new installation occurred.

        Compares the current installation ID against the starting ID captured
        before deployment. If they differ (indicating a new installation ran),
        downloads and returns the installation log. Otherwise returns None.

        :return: Installation log text if new installation detected, else None
        """
        install_id = self.get_current_installation_id()
        if install_id and self.starting_installation_id != install_id:
            # we have new data that is relevant to our installation
            cmd = [
                "maas",
                self.maas_user,
                "node-script-result",
                "download",
                self.node_id,
                str(install_id),
            ]
        else:
            return None

        proc = self.run_maas_cmd_with_retry(cmd)
        txt_out = proc.stdout.decode()
        return txt_out
