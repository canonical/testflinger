# Copyright (C) 2017-2024 Canonical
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
# along with this program.  If not, see <http://www.gnu.org/licenses/>

import json
import logging
import re
import signal
import time
from pathlib import Path
from typing import Iterable, List, Optional

from testflinger_common.enums import JobState, TestEvent, TestPhase

from testflinger_agent.errors import TFServerError
from testflinger_agent.handlers import (
    FileLogHandler,
    OutputLogHandler,
    SerialLogHandler,
)
from testflinger_agent.masking import Masker
from testflinger_agent.runner import (
    CommandRunner,
    MaskingCommandRunner,
    RunnerEvents,
)
from testflinger_agent.stop_condition_checkers import (
    GlobalTimeoutChecker,
    JobCancelledChecker,
    OutputTimeoutChecker,
)

logger = logging.getLogger(__name__)


def secret_patterns(values: Iterable[str]) -> List[str]:
    """Build literal masking patterns from secret values.

    Empty values are dropped because an empty pattern matches everywhere.
    Patterns are ordered longest first because regex alternation takes the
    first alternative that matches, so a secret that is a prefix of another
    would otherwise leave the rest of the longer secret visible.
    """
    unique = dict.fromkeys(value for value in values if value)
    return [re.escape(v) for v in sorted(unique, key=len, reverse=True)]


class TestflingerJob:
    __test__ = False
    """This prevents pytest from trying to run this class as a test."""

    # secrets are masked with a hash of this length
    _hash_length: int = 6

    def __init__(self, job_data, client):
        """
        :param job_data:
            Dictionary containing data for the test job_data
        :param client:
            Testflinger client object for communicating with the server
        """
        self.client = client
        self.job_data = job_data
        self.job_id = job_data.get("job_id")
        self.phase = "unknown"
        self.live_output_handler = OutputLogHandler(
            self.client, self.job_id, self.phase
        )
        self.serial_output_handler = SerialLogHandler(
            self.client, self.job_id, self.phase
        )

    def get_runner(self, rundir: Path, phase: TestPhase):
        try:
            secrets = self.job_data[f"{phase}_data"]["secrets"]
        except KeyError:
            return CommandRunner(cwd=rundir, env=self.client.config)

        # inject phase secrets into the environment
        environment = {
            **self.client.config,
            **secrets,
        }
        # remove phase secrets from the job data
        del self.job_data[f"{phase}_data"]["secrets"]

        patterns = secret_patterns(secrets.values())
        if not patterns:
            # e.g. all secrets expired and arrived empty: nothing to mask
            return CommandRunner(cwd=rundir, env=environment)

        return MaskingCommandRunner(
            cwd=rundir,
            env=environment,
            masker=Masker(patterns=patterns, hash_length=self._hash_length),
            secrets=secrets.values(),
        )

    def run_test_phase(self, phase, rundir: Path):
        """Run the specified test phase in rundir.

        :param phase:
            Name of the test phase (setup, provision, test, ...)
        :param rundir:
            Directory in which to run the command defined for the phase
        :return:
            Returncode from the command that was executed, 0 will be returned
            if there was no command to run
        """
        self.phase = phase
        cmd = self.client.config.get(f"{phase}_command")
        node = self.client.config.get("agent_id")
        if not cmd:
            logger.info("No %s_command configured, skipping...", phase)
            return 0, None, None
        if phase in (
            "provision",
            "firmware_update",
            "test",
            "allocate",
            "reserve",
        ):
            if not self.job_data.get(f"{phase}_data"):
                logger.info(
                    "No %s_data defined in job data, skipping...", phase
                )
                return 0, None, None
            if self.job_data.get(f"{phase}_data", {}).get("skip", False):
                logger.info(
                    "Skipping %s phase as requested in job data", phase
                )
                return 0, None, None
        results_file = rundir / "testflinger-outcome.json"
        output_log = rundir / f"{phase}.log"
        serial_log = rundir / f"{phase}-serial.log"

        logger.info("Running %s_command: %s", phase, cmd)
        runner = self.get_runner(rundir, phase)
        output_file_handler = FileLogHandler(output_log)
        self.live_output_handler.phase = phase
        self.serial_output_handler.phase = phase
        runner.register_output_handler(output_file_handler)
        runner.register_output_handler(self.live_output_handler)

        # Reserve phase uses a separate timeout handler
        if phase != "reserve":
            global_timeout_checker = GlobalTimeoutChecker(
                self.get_global_timeout()
            )
            runner.register_stop_condition_checker(global_timeout_checker)

        # We only need to check for output timeouts during the test phase
        if phase == "test":
            output_timeout_checker = OutputTimeoutChecker(
                self.get_output_timeout()
            )
            runner.register_stop_condition_checker(output_timeout_checker)
            runner.subscribe_event(
                RunnerEvents.OUTPUT_RECEIVED, output_timeout_checker.update
            )

        # Do not allow cancellation during provision for safety reasons
        if phase != "provision":
            job_cancelled_checker = JobCancelledChecker(
                self.client, self.job_id
            )
            runner.register_stop_condition_checker(job_cancelled_checker)

        for line in self.banner(
            "Starting testflinger {} phase on {}".format(phase, node)
        ):
            runner.run(f"echo '{line}'")

        # Retrieve device info and send it to /result/<job_id> endpoint
        device_info = self.get_device_info(rundir)
        if device_info:
            try:
                # raises TFServerError upon HTTP failure
                self.client.post_result(self.job_id, device_info)
            except TFServerError as exc:
                logger.warning(
                    "Failed to post device info during %s for job %s: %s",
                    phase,
                    self.job_id,
                    exc,
                )

        try:
            # Set exit_event to fail for this phase in case of an exception
            exit_event = f"{phase}_fail"
            exitcode, exit_event, exit_reason = runner.run(cmd)
            # make sure the exit code is within the expected 0-255 range
            # (this also handles negative numbers)
            exitcode = exitcode % 256
        except Exception as exc:
            logger.exception(exc)
            exitcode = 100
            exit_reason = str(exc)  # noqa: F841 - ignore this until it's used
        finally:
            # Write serial log file generated in device connector to
            # the serial log endpoint if the file exists
            self.serial_output_handler.write_from_file(serial_log)
            self._update_phase_results(
                results_file,
                phase,
                exitcode,
            )

        # Allocate phase has special behavior where we wait for the parent job
        if phase == TestPhase.ALLOCATE:
            wait_exit_event, wait_exit_reason = self.allocate_phase(
                rundir, global_timeout_checker
            )
            if wait_exit_event is not None:
                # If allocate_phase returns a non-None event
                # it means the global timeout was reached
                exit_event = wait_exit_event
                exit_reason = wait_exit_reason
                exitcode = -signal.SIGKILL.value % 256
                self._update_phase_results(results_file, phase, exitcode)

        return exitcode, exit_event, exit_reason

    def _update_phase_results(
        self, results_file: Path, phase: str, exitcode: int
    ):
        """Update the results file with the results of the specified phase.

        This also sends the phase results to the server.

        :param results_file: Path to the results file
        :param phase: Name of the phase to report results for
        :param exitcode: Exit code from the phase
        """
        # Store phase status results in file first to accumulate all statuses
        with results_file.open("r+") as results:
            outcome_data = json.load(results)
            phase_status = outcome_data.setdefault("status", {})
            phase_status[phase] = exitcode
            results.seek(0)
            json.dump(outcome_data, results)

        # Send cumulative phase status to server
        try:
            self.client.post_result(self.job_id, outcome_data)
        except TFServerError as exc:
            logger.warning(
                "Failed to post %s phase results for job %s: %s",
                phase,
                self.job_id,
                exc,
            )

    def allocate_phase(
        self,
        rundir: Path,
        global_timeout_checker: GlobalTimeoutChecker,
    ) -> tuple[TestEvent, str] | tuple[None, None]:
        """Send device info to server and wait for the parent job completion.

        This reads "device-info.json" and sends it to the server
        so that the multi-device agent can find the IP addresses of all
        subordinate jobs.

        :param rundir: Directory in which to look for "device-info.json"
        :param global_timeout_checker: timeout checker for the allocate phase.
        :return: Tuple of (event, reason) if the global timeout was reached,
            otherwise (None, None).
        """
        device_info = self.get_device_info(rundir)

        # The allocated state MUST be reflected on the server or the multi-
        # device job can't continue
        while True:
            try:
                self.client.post_result(self.job_id, device_info)
                break
            except TFServerError:
                logger.warning("Failed to post device_info, retrying...")
            event, reason = global_timeout_checker()
            if event is not None:
                # Don't retry forever if the server keeps failing
                return event, reason
            time.sleep(60)

        # Multi Device looks for a job that is `allocated` to know when
        # a child job has already sent its device info and is ready.
        self.client.post_job_state(self.job_id, JobState.ALLOCATED)

        # Child job is now allocated, wait for parent job to complete
        # or for global timeout to be reached.
        return self.wait_for_completion(global_timeout_checker)

    def wait_for_completion(
        self,
        global_timeout_checker: GlobalTimeoutChecker,
    ) -> tuple[TestEvent, str] | tuple[None, None]:
        """Monitor the parent job and exit when it completes.

        :param global_timeout_checker: timeout checker for the allocate phase.
        :return: Tuple of (event, reason) if the global timeout was reached,
            otherwise (None, None) when this job or its parent job ends.
        """
        while True:
            try:
                this_job_state = self.client.check_job_state(self.job_id)
                if this_job_state in ("complete", "completed", "cancelled"):
                    logger.info("This job completed, exiting...")
                    break

                parent_job_id = self.job_data.get("parent_job_id")
                if not parent_job_id:
                    # TODO: Remove this path once Spread testing use cases
                    # are migrated to reserve phase instead of allocate phase.
                    logger.warning("No parent job ID found while allocated")
                else:
                    parent_job_state = self.client.check_job_state(
                        parent_job_id
                    )
                    if parent_job_state in (
                        "complete",
                        "completed",
                        "cancelled",
                    ):
                        logger.info("Parent job completed, exiting...")
                        break
            except TFServerError:
                logger.warning("Failed to get allocated job status, retrying")
            event, reason = global_timeout_checker()
            if event is not None:
                # If global timeout is reached, return event and reason
                return event, reason
            time.sleep(60)

        # The job was completed or cancelled
        # Returning a None tuple indicates normal allocate phase completion
        return None, None

    def get_global_timeout(self):
        """Get the global timeout for the test run in seconds."""
        # Default timeout is 4 hours
        default_timeout = 4 * 60 * 60

        # Don't exceed the maximum timeout configured for the device!
        return min(
            self.job_data.get("global_timeout", default_timeout),
            self.client.config.get("global_timeout", default_timeout),
        )

    def get_output_timeout(self):
        """Get the output timeout for the test run in seconds."""
        # Default timeout is 15 minutes
        default_timeout = 15 * 60

        # Don't exceed the maximum timeout configured for the device!
        return min(
            self.job_data.get("output_timeout", default_timeout),
            self.client.config.get("output_timeout", default_timeout),
        )

    def banner(self, line):
        """Yield text lines to print a banner around a sting.

        :param line:
            Line of text to print a banner around
        """
        yield "*" * (len(line) + 4)
        yield "* {} *".format(line)
        yield "*" * (len(line) + 4)

    def get_device_info(self, rundir: Path) -> Optional[dict]:
        """Read the json dict from "device-info.json" with information
        about the device associated with an agent.

        :param rundir: Path to the directory where the file is located
        :return: Device information from device-info.json
        """
        if rundir:
            device_info_file = rundir / "device-info.json"
            try:
                with device_info_file.open() as f:
                    device_info = json.load(f)
                return device_info
            except FileNotFoundError:
                return None

        return None
