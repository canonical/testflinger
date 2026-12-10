# PYTHON_ARGCOMPLETE_OK
# Copyright (C) 2017-2022 Canonical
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

"""TestflingerCli module."""

import contextlib
import json
import logging
import os
import re
import sys
import tarfile
import tempfile
import time
from argparse import ArgumentParser, RawTextHelpFormatter
from collections import Counter
from datetime import datetime, timedelta, timezone
from functools import partial
from http import HTTPStatus
from pathlib import Path
from typing import Optional

import argcomplete
import requests
import yaml

from testflinger_cli import (
    autocomplete,
    client,
    config,
    consts,
    errors,
    helpers,
    history,
)
from testflinger_cli.admin import TestflingerAdminCLI
from testflinger_cli.auth import TestflingerCliAuth
from testflinger_cli.consts import (
    DEFAULT_RESERVE_TIMEOUT,
    DEFAULT_SECRET_EXPIRATION,
    MARK_BROKEN_DESCRIPTION_MAX,
)
from testflinger_cli.enums import LogType, TestPhase
from testflinger_cli.errors import (
    AttachmentError,
    CredentialsError,
    NetworkError,
    SnapPrivateFileError,
    UnknownStatusError,
)
from testflinger_cli.status_line import StatusLine

logger = logging.getLogger(__name__)

ARGPARSE_SYNTAX_ERROR = 2


class SubcommandAwareParser(ArgumentParser):
    """ArgumentParser that shows subcommand help on error."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.subparsers_dict = {}
        self.subparser_dests = set()

    def add_subparsers(self, *args, **kwargs):
        """Record subparser destinations for concise invalid-choice errors."""
        subparsers = super().add_subparsers(*args, **kwargs)
        self.subparser_dests.add(subparsers.dest)
        return subparsers

    def error(self, message):
        """Show subcommand-specific help if applicable."""
        # Nested parsers receive only the remaining arguments, but parse_known
        # args below uses sys.argv. Show this parser's help instead of
        # reparsing the full command line as a nested command.
        if not self.subparsers_dict:
            self.print_help()
            invalid_choice = re.fullmatch(
                r"argument (\w+): (invalid choice: .+)", message
            )
            if (
                invalid_choice
                and invalid_choice.group(1) in self.subparser_dests
            ):
                self.exit(
                    ARGPARSE_SYNTAX_ERROR,
                    f"{self.prog}: {invalid_choice.group(2)}\n",
                )
            self.exit(
                ARGPARSE_SYNTAX_ERROR,
                f"{self.prog}: error: {message}\n",
            )

        if getattr(self, "_finding_subcommand", False):
            super().error(message)

        # Parsing to find the subcommand may call error() itself, such as when
        # a required argument is missing. In that case, use argparse's normal
        # error handling instead of recursively trying to parse again.
        self._finding_subcommand = True
        try:
            namespace, _ = self.parse_known_args()
        except SnapPrivateFileError:
            super().error(message)
        finally:
            self._finding_subcommand = False
        subcommand = getattr(namespace, "subcommand", None)
        if subcommand in self.subparsers_dict:
            self.subparsers_dict[subcommand].print_help()
            # Exit with argparse's syntax-error status.
            self.exit(
                ARGPARSE_SYNTAX_ERROR,
                f"{self.prog}: error: {message}\n",
            )
        super().error(message)


# Make it easier to run from a checkout
basedir = os.path.abspath(os.path.join(__file__, ".."))
if os.path.exists(os.path.join(basedir, "setup.py")):
    sys.path.insert(0, basedir)

STYLE_BOLD = "\033[1m"
STYLE_RESET_ALL = "\033[0m"

# Top-level (gross) states
VALID_STATES = frozenset({"online", "offline", "maintenance"})
# Define fine-grained state groupings and display order
ONLINE_STATES = (
    "waiting",
    "setup",
    "provision",
    "firmware_update",
    "test",
    "allocate",
    "reserve",
    "cleanup",
)
OFFLINE_STATES = (
    "offline",
    "maintenance",
)
POSSIBLE_STATES = frozenset(VALID_STATES | set(ONLINE_STATES))

FIELDS_CHOICES = (
    "name",
    "status",
    "location",
    "provision_type",
    "comment",
    "job_id",
    "submitted_by",
    "queues",
)


def cli():
    """Generate the TestflingerCli instance and run it."""
    tfcli = TestflingerCli()
    logging.basicConfig(
        level=logging.WARNING,
        format=consts.LOG_FORMAT,
        datefmt=consts.LOG_DATE_FORMAT,
    )
    try:
        tfcli.run()
    except KeyboardInterrupt:
        sys.exit("Received KeyboardInterrupt")
    except (CredentialsError, NetworkError) as exc:
        sys.exit(exc)
    finally:
        StatusLine.stop()


class TestflingerCli:
    """Class for handling the Testflinger CLI."""

    def __init__(self):
        self.history = history.TestflingerCliHistory()
        self.get_args()
        self.config = config.TestflingerCliConfig(self.args.configfile)
        server = (
            self.args.server
            or self.config.get("server")
            or os.environ.get("TESTFLINGER_SERVER")
            or consts.TESTFLINGER_SERVER
        )
        self.client_id = (
            getattr(self.args, "client_id", None)
            or self.config.get("client_id")
            or os.environ.get("TESTFLINGER_CLIENT_ID")
        )
        self.secret_key = (
            getattr(self.args, "secret_key", None)
            or self.config.get("secret_key")
            or os.environ.get("TESTFLINGER_SECRET_KEY")
        )
        error_threshold = (
            self.config.get("error_threshold")
            or os.environ.get("TESTFLINGER_ERROR_THRESHOLD")
            or consts.TESTFLINGER_ERROR_THRESHOLD
        )

        # Allow config subcommand without worrying about server or client
        if hasattr(self.args, "func") and self.args.func == self.configure:
            return
        if not server.startswith(("http://", "https://")):
            sys.exit(
                'Server must start with "http://" or "https://" '
                f'- currently set to: "{server}"'
            )
        self.auth = TestflingerCliAuth(server, self.client_id, self.secret_key)
        self.client = client.Client(
            server, self.auth, error_threshold=error_threshold
        )

    def run(self):
        """Run the subcommand specified in command line arguments."""
        if not hasattr(self.args, "func"):
            print(self.help)
            return
        self.args.func()

    def _register_subparser(self, parser, subcommand_name):
        """Register a subparser for better error messages."""
        parser.prog = f"{self.main_parser.prog} {subcommand_name}"
        self.main_parser.subparsers_dict[subcommand_name] = parser
        return parser

    def get_args(self):
        """Handle command line arguments."""
        parser = SubcommandAwareParser()
        self.main_parser = parser  # Store for use in _register_subparser
        parser.add_argument(
            "-c",
            "--configfile",
            type=helpers.parse_filename,
            default=None,
            help="Configuration file to use",
        )
        parser.add_argument(
            "-d", "--debug", action="store_true", help="Enable debug logging"
        )
        parser.add_argument(
            "--server", default=None, help="Testflinger server to use"
        )
        parser.set_defaults(client_id=None, secret_key=None)
        subparsers = parser.add_subparsers(dest="subcommand")
        self.admin_cli = TestflingerAdminCLI(subparsers, self)
        self._add_artifacts_args(subparsers)
        self._add_cancel_args(subparsers)
        self._add_config_args(subparsers)
        self._add_jobs_args(subparsers)
        self._add_list_agent_args(subparsers)
        self._add_list_queues_args(subparsers)
        self._add_login_args(subparsers)
        self._add_mark_broken_args(subparsers)
        self._add_poll_args(subparsers)
        self._add_poll_serial_args(subparsers)
        self._add_reserve_args(subparsers)
        self._add_status_args(subparsers)
        self._add_agent_status_args(subparsers)
        self._add_queue_status_args(subparsers)
        self._add_results_args(subparsers)
        self._add_show_args(subparsers)
        self._add_submit_args(subparsers)
        self._add_secret_args(subparsers)
        self._add_job_events_args(subparsers)

        argcomplete.autocomplete(parser)
        try:
            self.args = parser.parse_args()
        except SnapPrivateFileError as exc:
            parser.error(exc)
        except SystemExit:
            # Re-raise to let argparse handle errors, but with better help
            raise
        self.help = parser.format_help()

        # Early validation of credentials
        if bool(self.args.client_id) != bool(self.args.secret_key):
            parser.error(
                "Both --client-id and --secret-key must be provided together"
            )

    def _add_auth_args(self, parser):
        parser.add_argument(
            "--client-id",
            "--client_id",
            default=None,
            help="Client ID to authenticate with Testflinger server",
        )
        parser.add_argument(
            "--secret-key",
            "--secret_key",
            default=None,
            help="Secret key to be used with client id for authentication",
        )

    def _add_artifacts_args(self, subparsers):
        """Command line arguments for artifacts."""
        parser = subparsers.add_parser(
            "artifacts",
            help="Download a tarball of artifacts saved for a specified job",
        )
        self._register_subparser(parser, "artifacts")
        parser.set_defaults(func=self.artifacts)
        parser.add_argument(
            "--filename", type=helpers.parse_filename, default="artifacts.tgz"
        )
        parser.add_argument("job_id").completer = partial(
            autocomplete.job_ids_completer, history=self.history
        )

    def _add_cancel_args(self, subparsers):
        """Command line arguments for cancel."""
        parser = subparsers.add_parser(
            "cancel", help="Tell the server to cancel a specified JOB_ID"
        )
        self._register_subparser(parser, "cancel")
        parser.set_defaults(func=self.cancel)
        parser.add_argument("job_id").completer = partial(
            autocomplete.job_ids_completer, history=self.history
        )

    def _add_config_args(self, subparsers):
        """Command line arguments for config."""
        parser = subparsers.add_parser(
            "config", help="Get or set configuration options"
        )
        self._register_subparser(parser, "config")
        parser.set_defaults(func=self.configure)
        parser.add_argument("setting", nargs="?", help="setting=value")

    def _add_jobs_args(self, subparsers):
        """Command line arguments for jobs."""
        parser = subparsers.add_parser(
            "jobs", help="List the previously started test jobs"
        )
        self._register_subparser(parser, "jobs")
        parser.set_defaults(func=self.jobs)
        parser.add_argument(
            "--status",
            "-s",
            action="store_true",
            help="Include job status (may add delay)",
        )

    def _add_list_queues_args(self, subparsers):
        """Command line arguments for list-queues."""
        parser = subparsers.add_parser(
            "list-queues",
            help="List the advertised queues on the Testflinger server",
        )
        self._register_subparser(parser, "list-queues")
        parser.set_defaults(func=self.list_queues)
        parser.add_argument(
            "--json", action="store_true", help="Print output in JSON format"
        )

    def _add_login_args(self, subparsers):
        """Command line arguments for login."""
        parser = subparsers.add_parser(
            "login",
            help="Authenticate with server",
        )
        self._register_subparser(parser, "login")
        parser.set_defaults(func=self.login)
        self._add_auth_args(parser)

    def _add_mark_broken_args(self, subparsers):
        """Command line arguments for mark-broken."""
        parser = subparsers.add_parser(
            "mark-broken",
            help=(
                "Report an agent as broken and put it into maintenance. "
                "Requires authentication"
            ),
        )
        self._register_subparser(parser, "mark-broken")
        parser.set_defaults(func=self.mark_broken)
        parser.add_argument("agent_name", help="Name of the broken agent")
        parser.add_argument(
            "-d",
            "--description",
            required=True,
            help=(
                "What is wrong with the agent "
                f"(at most {MARK_BROKEN_DESCRIPTION_MAX} characters)"
            ),
        )
        parser.add_argument(
            "-y",
            "--yes",
            action="store_true",
            help="Skip the confirmation prompt",
        )
        parser.add_argument(
            "--json", action="store_true", help="Print output in JSON format"
        )
        self._add_auth_args(parser)

    def _add_poll_args_generic(self, parser):
        """Add arguments for poll and poll-serial."""
        parser.add_argument(
            "--oneshot",
            "-o",
            action="store_true",
            help="Get latest output and exit immediately",
        )
        parser.add_argument(
            "--start_fragment",
            "-f",
            type=int,
            default=0,
            help="Start fragment",
        )
        parser.add_argument(
            "--start_timestamp",
            "-t",
            type=datetime.fromisoformat,
            help="Start timestamp",
        )
        parser.add_argument(
            "--phase",
            "-p",
            type=str,
            choices=[phase.value for phase in TestPhase],
            help="Return logs from a specific phase",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            help="Return logs in JSON format and exit immediately",
        )
        parser.add_argument("job_id").completer = partial(
            autocomplete.job_ids_completer, history=self.history
        )

    def _add_poll_args(self, subparsers):
        """Command line arguments for poll."""
        parser = subparsers.add_parser(
            "poll", help="Poll for output from a job until it is complete"
        )
        self._register_subparser(parser, "poll")
        parser.set_defaults(func=self.poll_output)
        self._add_poll_args_generic(parser)

    def _add_poll_serial_args(self, subparsers):
        """Command line arguments for poll-serial."""
        parser = subparsers.add_parser(
            "poll-serial",
            help="Poll for serial output from a job until it is complete",
        )
        self._register_subparser(parser, "poll-serial")
        parser.set_defaults(func=self.poll_serial)
        self._add_poll_args_generic(parser)

    def _add_reserve_args(self, subparsers):
        """Command line arguments for reserve."""
        parser = subparsers.add_parser(
            "reserve", help="Install and reserve a system"
        )
        self._register_subparser(parser, "reserve")
        parser.set_defaults(func=self.reserve)
        parser.add_argument(
            "--dry-run",
            "-d",
            action="store_true",
            help="Only show the job data, don't submit it",
        )
        parser.add_argument("--queue", "-q", help="Name of the queue to use")
        subgroup = parser.add_mutually_exclusive_group()
        subgroup.add_argument(
            "--image", "-i", help="Name of the image to use for provisioning"
        )
        subgroup.add_argument(
            "--distro", help="Name of the distro to use for provisioning"
        )
        parser.add_argument(
            "--key",
            "-k",
            action="append",
            help=(
                "Ssh key(s) to use for reservation "
                "(ex: -k lp:userid -k gh:userid)"
            ),
        )
        parser.add_argument(
            "-y",
            "--yes",
            action="store_true",
            help="Skip the Proceed confirmation prompt",
        )
        parser.add_argument(
            "--timeout",
            type=int,
            default=DEFAULT_RESERVE_TIMEOUT,
            help="Reservation timeout in seconds (default "
            f"{DEFAULT_RESERVE_TIMEOUT})",
        )
        parser.add_argument(
            "--ephemeral",
            action="store_true",
            help="MAAS ephemeral (in-memory) deployment.",
        )

    def _add_status_args(self, subparsers):
        """Command line arguments for status."""
        parser = subparsers.add_parser(
            "status", help="Show the status of a specified JOB_ID"
        )
        self._register_subparser(parser, "status")
        parser.set_defaults(func=self.status)
        parser.add_argument("job_id").completer = partial(
            autocomplete.job_ids_completer, history=self.history
        )

    def _add_agent_status_args(self, subparsers):
        """Command line arguments for agent status."""
        parser = subparsers.add_parser(
            "agent-status", help="Show the status of a specified agent"
        )
        self._register_subparser(parser, "agent-status")
        parser.set_defaults(func=self.agent_status)
        parser.add_argument("agent_name")
        parser.add_argument(
            "--json", action="store_true", help="Print output in JSON format"
        )

    def _add_list_agent_args(self, subparsers: object) -> None:
        """Command line arguments for list of agents.

        :param subparsers: The subparsers object from argparse
        """
        parser = subparsers.add_parser(
            "list-agents",
            help="List agents with optional filtering",
            formatter_class=RawTextHelpFormatter,
        )
        self._register_subparser(parser, "list-agents")
        parser.set_defaults(func=self.list_agents)
        subgroup = parser.add_mutually_exclusive_group()
        subgroup.add_argument(
            "-1",
            dest="single_column",
            action="store_true",
            help="Single-column list of one agent name per line (suitable for "
            "piping)",
        )
        subgroup.add_argument(
            "--summary",
            action="store_true",
            help="Show summary of online/offline agent counts",
        )
        subgroup.add_argument(
            "--fields",
            type=helpers.parse_comma_list(choices=FIELDS_CHOICES),
            default=[
                "name",
                "status",
                "location",
                "provision_type",
                "comment",
            ],
            help=(
                "Fields to display in the agent table (comma-separated)."
                f" Available fields: {', '.join(FIELDS_CHOICES)}."
                " Default: name,status,location,provision_type,comment"
            ),
        )
        parser.add_argument(
            "--filter-status",
            dest="filter_status",
            type=helpers.parse_comma_list(
                choices=[x.strip() for x in POSSIBLE_STATES]
                + [f"^{x.strip()}" for x in POSSIBLE_STATES]
            ),
            default=None,
            help=(
                "Filter agents by status (comma-separated). "
                "Use ^ prefix to exclude.\n"
                f"Gross: {', '.join(VALID_STATES)}\n"
                f"Fine: {', '.join(ONLINE_STATES)}\n"
                "Example: --filter-status online,^waiting"
            ),
        )
        parser.add_argument(
            "--filter-name",
            dest="filter_name",
            type=helpers.regex_arg,
            default=None,
            help="Filter agents by name (regex)",
        )
        parser.add_argument(
            "--filter-queues",
            dest="filter_queues",
            type=helpers.regex_arg,
            default=None,
            help="Filter agents by queues (regex, matches any queue)",
        )
        parser.add_argument(
            "--filter-location",
            dest="filter_location",
            type=helpers.regex_arg,
            default=None,
            help="Filter agents by location (regex)",
        )
        parser.add_argument(
            "--filter-provision-type",
            dest="filter_provision_type",
            type=helpers.regex_arg,
            default=None,
            help="Filter agents by provision-type (regex)",
        )
        parser.add_argument(
            "--filter-comment",
            dest="filter_comment",
            type=helpers.regex_arg,
            default=None,
            help="Filter agents by comment (regex)",
        )
        parser.add_argument(
            "--filter-submitted-by",
            dest="filter_submitted_by",
            type=helpers.regex_arg,
            default=None,
            help="Filter agents by the submitter of their current job (regex)",
        )

    def _add_queue_status_args(self, subparsers):
        """Command line arguments for queue status."""
        parser = subparsers.add_parser(
            "queue-status",
            help="Show the status of the agents in a specified queue",
        )
        self._register_subparser(parser, "queue-status")
        parser.set_defaults(func=self.queue_status)
        parser.add_argument("queue_name")
        parser.add_argument(
            "--verbose",
            "-v",
            action="store_true",
            help="Show individual jobs with details",
        )
        parser.add_argument(
            "--json", action="store_true", help="Print output in JSON format"
        )

    def _add_results_args(self, subparsers):
        """Command line arguments for results."""
        parser = subparsers.add_parser(
            "results", help="Get results JSON for a complete JOB_ID"
        )
        self._register_subparser(parser, "results")
        parser.set_defaults(func=self.results)
        parser.add_argument("job_id").completer = partial(
            autocomplete.job_ids_completer, history=self.history
        )

    def _add_show_args(self, subparsers):
        """Command line arguments for show."""
        parser = subparsers.add_parser(
            "show", help="Show the requested job JSON for a specified JOB_ID"
        )
        self._register_subparser(parser, "show")
        parser.set_defaults(func=self.show)
        parser.add_argument("job_id").completer = partial(
            autocomplete.job_ids_completer, history=self.history
        )
        parser.add_argument(
            "--yaml",
            action="store_true",
            help="Print the job as a YAML document instead of a JSON object",
        )

    def _add_submit_args(self, subparsers):
        """Command line arguments for submit."""
        parser = subparsers.add_parser(
            "submit", help="Submit a new test job to the server"
        )
        self._register_subparser(parser, "submit")
        parser.set_defaults(func=self.submit)
        parser.add_argument("--poll", "-p", action="store_true")
        parser.add_argument("--quiet", "-q", action="store_true")
        parser.add_argument("--wait-for-available-agents", action="store_true")
        parser.add_argument(
            "filename",
            type=partial(helpers.parse_filename, parse_stdin=True),
            help="YAML or JSON file with your job definition, '-' for stdin",
        ).completer = argcomplete.completers.FilesCompleter(
            allowednames=("*.yaml", "*.yml", "*.json")
        )
        self._add_auth_args(parser)
        relative = parser.add_mutually_exclusive_group()
        relative.add_argument(
            "--attachments-relative-to",
            dest="relative",
            help="The reference directory for relative attachment paths",
        )

    def _add_secret_args(self, subparsers):
        """Command line arguments for secret management."""
        parser = subparsers.add_parser(
            "secret", help="Manage secrets. Requires authentication"
        )
        self._register_subparser(parser, "secret")
        secret_subparser = parser.add_subparsers(
            dest="secret_command", required=True
        )

        # secret write command
        write_parser = secret_subparser.add_parser(
            "write", help="Write a secret value"
        )
        write_parser.set_defaults(func=self.secret_write)
        write_parser.add_argument(
            "path", help="Path for the secret", type=helpers.regex_path
        )
        write_parser.add_argument("value", help="Value of the secret")
        expiry_group = write_parser.add_mutually_exclusive_group()
        expiry_group.add_argument(
            "--expire-after",
            help=(
                "Seconds until the secret expires. Use -1 for no expiration."
            ),
            type=int,
            default=DEFAULT_SECRET_EXPIRATION,
        )
        expiry_group.add_argument(
            "--single-use",
            help="Secret will be deleted after the first time it is read.",
            action="store_true",
        )
        self._add_auth_args(write_parser)

        # secret delete command
        delete_parser = secret_subparser.add_parser(
            "delete", help="Delete a secret"
        )
        delete_parser.set_defaults(func=self.secret_delete)
        delete_parser.add_argument(
            "path",
            help="Path for the secret to delete",
            type=helpers.regex_path,
        )
        self._add_auth_args(delete_parser)

    def _add_job_events_args(self, subparsers):
        parser = subparsers.add_parser(
            "job-events", help="Show events for a specified job"
        )
        parser.set_defaults(func=self.job_events)
        parser.add_argument("job_id", help="ID of the job")
        parser.add_argument(
            "--format",
            choices=["table", "json"],
            default="table",
            help="Output format to display events",
        )
        parser.add_argument(
            "--no-headers",
            action="store_true",
            help="Do not print table headers",
        )
        parser.add_argument(
            "--fields",
            default=[
                "event_name",
                "timestamp",
                "message",
            ],
            type=helpers.parse_comma_list(choices=consts.EVENTS_CHOICES),
            help=(
                "Fields to display in the events table (comma-separated)."
                f" Available fields: {', '.join(consts.EVENTS_CHOICES)}."
                " Default: event_name,timestamp,message"
            ),
        )
        self._add_auth_args(parser)

    def status(self):
        """Show the status of a specified JOB_ID."""
        try:
            job_state = self.get_job_state(self.args.job_id)["job_state"]
            if job_state != "unknown":
                self.history.update(self.args.job_id, job_state)
                print(job_state)
            else:
                print(
                    "Unable to retrieve job state from the server, check your "
                    "connection or try again later."
                )
        except (errors.NoJobDataError, errors.InvalidJobIdError) as exc:
            sys.exit(str(exc))

    def agent_status(self):
        """Show the status of a specified agent."""
        try:
            try:
                agent_status = self.client.get_agent_data(self.args.agent_name)
            except client.HTTPError as exc:
                if exc.status == HTTPStatus.NOT_FOUND:
                    sys.exit(f"Agent '{self.args.agent_name}' does not exist.")
                # If any other HTTP error, raise UnknownStatusError
                raise UnknownStatusError("agent") from exc
            except (IOError, ValueError) as exc:
                # For other types of network errors or JSONDecodeError
                # if we got a bad return
                logger.debug("Unable to retrieve agent state: %s", exc)
                raise UnknownStatusError("agent") from exc

        except UnknownStatusError as exc:
            sys.exit(exc)

        if self.args.json:
            # For unclear historical reasons,
            # the "name" and "state" fields were renamed,
            # so we maintain that for compatibility
            agent_status["agent"] = agent_status.pop("name")
            agent_status["status"] = agent_status.pop("state")
            output = json.dumps(agent_status, sort_keys=True)
        else:
            output = agent_status["state"]
        print(output)

    def list_agents(self) -> None:
        """List agents with optional filtering."""
        try:
            agents = self.client.get_all_agents()
        except client.HTTPError as exc:
            sys.exit(f"Error retrieving agents: {exc.msg}")
        except (IOError, ValueError) as exc:
            logger.debug("Unable to retrieve agents: %s", exc)
            sys.exit(f"Error retrieving agents: {exc}")

        # Filter agents based on arguments
        filtered_agents = self._filter_agents(agents)

        # Display output based on flags
        if self.args.summary:
            # just a summary of counts per status
            self._print_agent_summary(filtered_agents)
        elif self.args.single_column:
            # single-column flag: machine names only
            self._print_agent_names(filtered_agents)
        else:
            # table with details, supporting --fields
            self._print_agent_table(filtered_agents)

    def _filter_agents(self, agents: list[dict]) -> list[dict]:
        """Filter agents based on command line arguments.

        :param agents: List of agent dictionaries
        :return: Filtered list of agents
        """

        def status_filter(a: dict) -> bool:
            # Filter by status
            if self.args.filter_status:
                # Separate included and excluded statuses
                allowed_states = {
                    s for s in self.args.filter_status if not s.startswith("^")
                }
                if "online" in allowed_states:
                    allowed_states.update(ONLINE_STATES)
                if "offline" in allowed_states:
                    allowed_states.update(OFFLINE_STATES)
                # Start with all states if only exclusions are specified
                if not allowed_states:
                    # Only exclusions: start with all possible states
                    allowed_states = set(POSSIBLE_STATES)

                excluded_statuses = {
                    s[1:] for s in self.args.filter_status if s.startswith("^")
                }
                if "online" in excluded_statuses:
                    allowed_states.difference_update(ONLINE_STATES)
                if "offline" in excluded_statuses:
                    allowed_states.difference_update(OFFLINE_STATES)
                allowed_states.difference_update(excluded_statuses)

                return a.get("state") in allowed_states
            else:
                return True

        # queues are a list within each agent dictionary
        def queue_filter(agent: dict) -> bool:
            return (
                any(
                    self.args.filter_queues.search(str(q))
                    for q in agent.get("queues", [])
                )
                if self.args.filter_queues
                else True
            )

        # everything else operates on a single value under the agent dictionary
        def re_filter(field: str, regex: object) -> callable:
            if regex:
                return lambda a: regex.search(str(a.get(field, "")))
            return lambda a: True

        def nested_job_re_filter(field: str, regex: object) -> callable:
            """Filter on a field nested inside agent['job']."""
            if regex:
                return lambda a: regex.search(
                    str((a.get("job") or {}).get(field, ""))
                )
            return lambda a: True

        # Filter agents by allowed states
        return [
            a
            for a in agents
            if all(
                (
                    status_filter(a),
                    queue_filter(a),
                    re_filter("name", self.args.filter_name)(a),
                    re_filter("location", self.args.filter_location)(a),
                    re_filter(
                        "provision_type", self.args.filter_provision_type
                    )(a),
                    re_filter("comment", self.args.filter_comment)(a),
                    nested_job_re_filter(
                        "submitted_by", self.args.filter_submitted_by
                    )(a),
                )
            )
        ]

    def _print_agent_summary(self, agents: list[dict]) -> None:
        """Print summary of agent statuses grouped by online/offline.

        Agent states follow the job execution phase order, with offline states
        displayed last.

        :param agents: List of agent dictionaries to summarize
        """
        # Count per state
        state_counts = {}
        for a in agents:
            state = a.get("state", "unknown")
            state_counts[state] = state_counts.get(state, 0) + 1

        # Calculate totals
        overall_online = sum(
            count
            for state, count in state_counts.items()
            if state in ONLINE_STATES
        )
        overall_offline = sum(
            count
            for state, count in state_counts.items()
            if state in OFFLINE_STATES
        )

        # Print header
        print(
            "  ".join(
                f"{STYLE_BOLD}{h.upper():<{w}}{STYLE_RESET_ALL}"
                for h, w in zip(
                    ["State", "Count", "Total"], (16, 6, 6), strict=True
                )
            )
        )
        # Print summary
        print(f"Online:                   {overall_online}")
        for state in ONLINE_STATES:
            count = state_counts.get(state, 0)
            if count > 0:
                print(f"  {state:<16}{count}")

        print(f"Offline:                  {overall_offline}")
        for state in OFFLINE_STATES:
            count = state_counts.get(state, 0)
            if count > 0:
                print(f"  {state:<16}{count}")

    def _print_agent_table(self, agents: list[dict]) -> None:
        """Print agents in table format, supporting custom fields.

        :param agents: List of agent dictionaries to display in table format
        """
        if not agents:
            print("No agents found matching the filter criteria.")
            return

        # Map 'status' to 'state' in agent dicts for backward compatibility
        field_map = {"status": "state"}

        def get_field(agent: dict, field: str) -> str:
            """Resolve a field value from an agent dict, including nested."""
            if field in ("job_id", "submitted_by"):
                return (agent.get("job") or {}).get(field, "-")
            key = field_map.get(field, field)
            val = agent.get(key, "-")
            if isinstance(val, list):
                val = ", ".join(str(v) for v in val)
            return str(val)

        # Header names and valid fields
        header_map = {
            "name": "Name",
            "status": "Status",
            "location": "Location",
            "provision_type": "Provision Type",
            "comment": "Comment",
            "job_id": "Job ID",
            "submitted_by": "Submitted By",
            "queues": "Queues",
        }
        headers = [header_map[f] for f in self.args.fields]

        # Calculate column widths
        col_widths = [
            max(
                len(header),
                max((len(get_field(a, f)) for a in agents), default=0),
            )
            for f, header in zip(self.args.fields, headers, strict=False)
        ]

        # Print header
        print(
            "  ".join(
                f"{STYLE_BOLD}{h.upper():<{w}}{STYLE_RESET_ALL}"
                for h, w in zip(headers, col_widths, strict=True)
            )
        )
        # Print rows
        for agent in agents:
            row = [
                f"{get_field(agent, f):<{w}}"
                for f, w in zip(self.args.fields, col_widths, strict=True)
            ]
            print("  ".join(row))

    def _print_agent_names(self, agents: list[dict]) -> None:
        """Print agent names only (one per line).

        Outputs one agent name per line, suitable for piping to other
        commands.

        :param agents: List of filtered agent dictionaries
        """
        for agent in agents:
            print(agent.get("name", ""))

    def queue_status(self):
        """Show agent and job status in a specified queue."""
        # Get agent and job status data
        agents_status = self._get_agents_status()
        jobs_status = self._get_jobs_status()

        if self.args.json:
            output = self._queue_status_format_json_output(
                agents_status, jobs_status
            )
        else:
            output = self._queue_status_format_human_output(
                agents_status, jobs_status
            )

        print(output)

    def _get_agents_status(self):
        """Retrieve the status of the agents in a specified queue."""
        try:
            try:
                agents_status = self.client.get_agent_status_by_queue(
                    self.args.queue_name
                )
                return agents_status
            except client.HTTPError as exc:
                if exc.status == HTTPStatus.NO_CONTENT:
                    sys.exit(
                        "No agent is listening on "
                        f"queue '{self.args.queue_name}'."
                    )
                if exc.status == HTTPStatus.NOT_FOUND:
                    # Error message is specified on server side
                    sys.exit(exc.msg)
                # If any other HTTP error, raise UnknownStatusError
                raise UnknownStatusError("queue") from exc
            except (IOError, ValueError) as exc:
                # For other types of network errors or JSONDecodeError
                # if we got a bad return
                logger.debug("Unable to retrieve agent state: %s", exc)
                raise UnknownStatusError("queue") from exc

        except UnknownStatusError as exc:
            sys.exit(exc)

    def get_job_data(self, job_id: str) -> dict | None:
        """Get the data for the specified job ID.

        Retrieves job information (state, timeouts, provisioning/reserve data)
        and phase information from the server. Raises specific errors for
        missing data or invalid job IDs, returns None for other failures.

        :param job_id: Job ID to retrieve data for
        :raises NoJobDataError: When HTTP 204 (no data found)
        :raises InvalidJobIdError: When HTTP 400 (invalid job ID)
        :raises IOError: When network error occurs
        :raises ValueError: When response cannot be parsed
        :return: Job and phase statuses, or None if retrieval fails
        """
        try:
            return self.client.get_job_data(job_id)
        except client.HTTPError as exc:
            if exc.status == HTTPStatus.NO_CONTENT:
                raise errors.NoJobDataError from exc
            if exc.status == HTTPStatus.BAD_REQUEST:
                raise errors.InvalidJobIdError from exc
            # re-raise any other HTTPError
            raise
        except (IOError, ValueError) as exc:
            # For other types of network errors, or JSONDecodeError, log it.
            logger.debug("Unable to retrieve job state: %s", exc)
        return None

    def _get_jobs_status(self):
        """Retrieve the status of jobs in a specified queue."""
        try:
            jobs_data = self.client.get_jobs_on_queue(self.args.queue_name)
        except client.HTTPError as exc:
            if exc.status == HTTPStatus.NO_CONTENT:
                jobs_data = []
            else:
                logger.debug("Unable to retrieve job data: %s", exc)
                jobs_data = []
        except (IOError, ValueError) as exc:
            logger.debug("Unable to retrieve job data: %s", exc)
            jobs_data = []

        # Categorize jobs based on completion outcome
        jobs_waiting = []
        jobs_running = []
        jobs_completed = []

        for job in jobs_data:
            # Handle MongoDB date structure or plain string
            created_at = job.get("created_at", "")
            if isinstance(created_at, dict) and "$date" in created_at:
                created_at = created_at["$date"]

            job_info = {
                "job_id": job["job_id"],
                "created_at": created_at,
            }

            job_state = job.get("job_state", "").lower()
            if job_state == "waiting":
                jobs_waiting.append(job_info)
            elif job_state == "complete":
                jobs_completed.append(job_info)
            elif job_state not in ("cancelled",):  # Ignore cancelled jobs
                # All non-waiting, non-complete, non-cancelled are "running"
                jobs_running.append(job_info)

        return {
            "jobs_waiting": jobs_waiting,
            "jobs_running": jobs_running,
            "jobs_completed": jobs_completed,
        }

    def _queue_status_format_json_output(self, agents_status, jobs_status):
        """Format queue status output as JSON."""
        output_data = {
            "queue": self.args.queue_name,
            "agents": agents_status,
        }

        if self.args.verbose:
            # In verbose mode, include all job details
            output_data.update(jobs_status)
        else:
            # In non-verbose mode, only include waiting jobs
            output_data["jobs_waiting"] = jobs_status["jobs_waiting"]
        return json.dumps(output_data, indent=2)

    def _queue_status_format_human_output(self, agents_status, jobs_status):
        """Format queue status output for human reading."""
        # Get agent status count
        agents = Counter(
            (
                agent["status"]
                if agent["status"] in ("waiting", "offline")
                else "busy"
            )
            for agent in agents_status
        )

        output_lines = [
            f"Agents in queue: {agents.total()}",
            f"Available:       {agents['waiting']}",
            f"Busy:            {agents['busy']}",
            f"Offline:         {agents['offline']}",
        ]

        if self.args.verbose:
            # Add individual job details
            for job_type, jobs in jobs_status.items():
                if jobs:  # Only show if there are jobs
                    job_type_display = job_type.replace("_", " ").title()
                    output_lines.append(f"\n{job_type_display}:")
                    for job in jobs:
                        timestamp = helpers.format_timestamp(
                            job.get("created_at", "")
                        )
                        output_lines.append(f"  {job['job_id']} - {timestamp}")
        else:
            output_lines.extend(
                [
                    f"Jobs waiting:    {len(jobs_status['jobs_waiting'])}",
                    f"Jobs running:    {len(jobs_status['jobs_running'])}",
                    f"Jobs completed:   {len(jobs_status['jobs_completed'])}",
                ]
            )

        return "\n".join(output_lines)

    def cancel(self, job_id=None):
        """Tell the server to cancel a specified JOB_ID."""
        if not job_id:
            try:
                job_id = self.args.job_id
            except AttributeError:
                sys.exit("No job id specified to cancel.")
        try:
            self.client.post(f"/v1/job/{job_id}/action", {"action": "cancel"})
            self.history.update(job_id, "cancelled")
        except client.HTTPError as exc:
            if exc.status == HTTPStatus.BAD_REQUEST:
                sys.exit(
                    "Invalid job ID specified or the job is already "
                    "complete/cancelled."
                )
            raise

    def configure(self):
        """Print or set configuration values."""
        if self.args.setting:
            setting = self.args.setting.split("=")
            if len(setting) == 2:
                self.config.set(*setting)
                return
            if len(setting) == 1:
                print(f"{setting[0]} = {self.config.get(setting[0])}")
                return
        print("Current Configuration")
        print("---------------------")
        for k, v in self.config.data.items():
            print(f"{k} = {v}")
        print()

    @staticmethod
    def extract_attachment_data(job_data: dict) -> Optional[dict]:
        """Pull together the attachment data per phase from the `job_data`."""
        attachments = {}
        for phase in ("provision", "firmware_update", "test"):
            with contextlib.suppress(KeyError):
                attachments[phase] = [
                    attachment
                    for attachment in job_data[f"{phase}_data"]["attachments"]
                    if attachment.get("local")
                ]
        return attachments or None

    def pack_attachments(self, archive: str, attachment_data: dict):
        """Pack the attachments specifed by `attachment_data` into `archive`.

        Use `tarfile` instead of `shutil` because:
        > [it] handles directories, regular files, hardlinks, symbolic links,
        > fifos, character devices and block devices and is able to acquire
        > and restore file information like timestamp, access permissions and
        > owner.
        Ref: https://docs.python.org/3/library/tarfile.html
        """
        # determine the reference directory for relative attachment paths
        if self.args.relative:
            # provided as a command-line argument
            reference = Path(self.args.relative).resolve(strict=True)
        elif not self.args.filename:
            # no job file provided: use the current working directory
            reference = Path(".").resolve(strict=True)
        else:
            # retrieved from the directory where the job file is contained
            reference = self.args.filename.parent.resolve(strict=True)

        with tarfile.open(archive, "w:gz") as tar:
            for phase, attachments in attachment_data.items():
                phase_path = Path(phase)
                for attachment in attachments:
                    local_path = Path(attachment["local"])
                    if not local_path.is_absolute():
                        # make relative attachment path absolute
                        local_path = reference / local_path
                    local_path = local_path.resolve()
                    # determine the archive path for the attachment
                    # (essentially: the destination path on the agent host)
                    try:
                        agent_path = Path(attachment["agent"])
                        if agent_path.is_absolute():
                            # strip leading '/' from absolute path
                            agent_path = agent_path.relative_to(
                                agent_path.root
                            )
                    except KeyError:
                        # no agent path provided: determine it from local path
                        try:
                            # make agent path relative to the reference path
                            agent_path = local_path.relative_to(reference)
                        except ValueError:
                            # unable to determine the agent path (cannot make
                            # the local path relative to the reference path):
                            # just use the filename
                            agent_path = local_path.name
                    archive_path = phase_path / agent_path
                    try:
                        tar.add(local_path, arcname=archive_path)
                    except FileNotFoundError as exc:
                        if (
                            helpers.is_snap()
                            and helpers.file_is_in_snap_private_dir(local_path)
                        ):
                            raise SnapPrivateFileError(local_path) from exc
                        raise
                    # side effect: strip "local" information
                    attachment["agent"] = str(agent_path)
                    del attachment["local"]

    def _submit(self, job_dict):
        """Submit a new test job to the server."""
        # Check if agents are available to handle this queue
        # and warn or exit depending on options
        try:
            queue = job_dict["job_queue"]
        except KeyError:
            sys.exit("Error: Queue was not specified in job")

        exclude_agents = job_dict.get("exclude_agents", [])
        if not (isinstance(exclude_agents, list)):
            sys.exit("Error: exclude_agents must be a list if provided.")
        self.check_online_agents_available(queue, exclude_agents)

        attachments_data = self.extract_attachment_data(job_dict)
        if attachments_data is None:
            # submit job, no attachments
            job_id = self.submit_job_data(job_dict)
        else:
            with tempfile.NamedTemporaryFile(suffix="tar.gz") as archive:
                archive_path = Path(archive.name)
                # create attachments archive prior to job submission
                logger.info("Packing attachments into %s", archive_path)
                self.pack_attachments(archive_path, attachments_data)
                # submit job, followed by the submission of the archive
                job_id = self.submit_job_data(job_dict)
                try:
                    logger.info("Submitting attachments for %s", job_id)
                    self.submit_job_attachments(job_id, path=archive_path)
                except AttachmentError as error:
                    self.cancel(job_id)
                    sys.exit(
                        f"Job {job_id} submitted and cancelled: "
                        f"failed to submit attachments ({error})"
                    )

        self.history.new(job_id, queue)

        return job_id

    def submit(self):
        """Submit a new test job to the server."""
        if not self.args.filename:
            data = sys.stdin.read()
        else:
            try:
                data = self.args.filename.read_text(
                    encoding="utf-8", errors="ignore"
                )
            except (PermissionError, FileNotFoundError):
                logger.exception("Cannot read file %s", self.args.filename)
                sys.exit(1)
        job_dict = yaml.safe_load(data)

        job_id = self._submit(job_dict)

        if self.args.quiet:
            print(job_id)
        else:
            print("Job submitted successfully!")
            print(f"job_id: {job_id}")

        if self.args.poll:
            self.do_poll(job_id)

    def check_online_agents_available(self, queue: str, exclude_agents: list):
        """Exit or warn if no online agents available for a specified queue."""
        try:
            agents = self.client.get_agents_on_queue(queue)
        except client.HTTPError as exc:
            if exc.status == HTTPStatus.NOT_FOUND:
                sys.exit(exc.msg)
            agents = []
        online_agents = [
            agent
            for agent in agents
            if agent["state"] != "offline"
            and agent["name"] not in exclude_agents
        ]
        if len(online_agents) > 0:
            # If there are online agents, then we can proceed
            return
        message = f"No online agents available for queue {queue}. "
        if (
            not hasattr(self.args, "wait_for_available_agents")
            or not self.args.wait_for_available_agents
        ):
            message = f"ERROR: {message}"
            # Since we're not waiting, we need to produce a good error message
            # to assist in understanding why the job cannot be queued.
            message += (
                "If you want to wait for agents to become available, "
                "use the --wait-for-available-agents option."
            )

            # If some of the agents in the queue are excluded, let the user
            # known, in case this is not intended.
            online_excluded_agents = [
                agent
                for agent in agents
                if agent["state"] != "offline"
                and agent["name"] in exclude_agents
            ]
            if online_excluded_agents:
                message += (
                    "\nAdditionally, the following agents ARE online, "
                    "but they have been excluded from running this job in the "
                    "job definition file:"
                )
                for agent in online_excluded_agents:
                    message += f"\n\t- {agent['name']}"
            print(message, file=sys.stderr)
            sys.exit(1)

        # else, wait_for_available_agents is set:
        message = (
            f"WARNING: {message} Waiting for agents to become available..."
        )
        print(message)

    def submit_job_data(self, data: dict):
        """Submit data that was generated or read from a file as a test job."""
        try:
            job_id = self.client.submit_job(data)
        except CredentialsError as auth_exc:
            sys.exit(auth_exc)
        except client.HTTPError as exc:
            if exc.status == HTTPStatus.BAD_REQUEST:
                sys.exit(
                    "The job you submitted contained bad data or "
                    "bad formatting, or did not specify a "
                    "job_queue."
                )
            if exc.status == HTTPStatus.FORBIDDEN:
                sys.exit(
                    "Received 403 error from server with reason: "
                    f"{exc.msg}\n"
                    "The specified client credentials do not have "
                    "sufficient permissions for the resource(s) "
                    "you are trying to access."
                )
            if exc.status == HTTPStatus.UNAUTHORIZED:
                sys.exit(
                    "Received 401 error from server with reason: "
                    f"{exc.msg}\n"
                    "You are attempting to use a feature "
                    "that requires client authorisation "
                    "without using client credentials."
                )
            # This shouldn't happen, so let's get more information
            sys.exit(
                "Unexpected error status from testflinger "
                f"server: [{exc.status}] {exc.msg}"
            )
        return job_id

    def submit_job_attachments(self, job_id: str, path: Path):
        """Submit attachments archive for a job to the server.

        :param job_id:
            ID for the test job
        :param path:
            The path to the attachment archive
        """
        # defaults for retries
        wait = self.config.get("attachments_retry_wait", 10)
        timeout = self.config.get("attachments_timeout", 600)
        tries = self.config.get("attachments_tries", 3)

        for _ in range(tries):
            try:
                self.client.post_attachment(job_id, path, timeout=timeout)
            except KeyboardInterrupt as error:
                raise AttachmentError(
                    f"Unable to submit attachment archive for {job_id}: "
                    f"attachment upload was cancelled by the user"
                ) from error
            except requests.HTTPError as error:
                # we can't recover from these errors, give up without retrying
                if error.response.status_code in (
                    HTTPStatus.BAD_REQUEST,
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                ):
                    raise AttachmentError(
                        f"Unable to submit attachment archive for {job_id}: "
                        f"{error.response.text}"
                    ) from error
                # This shouldn't happen, so let's get more information
                sys.exit(
                    "Unexpected error status from testflinger server "
                    f"({error.response.status_code}): {error.response.text}"
                )
            except (requests.Timeout, requests.ConnectionError):
                # recoverable errors, try again
                time.sleep(wait)
                wait *= 1.3
            else:
                # success
                return

        # having reached this point, all tries have failed
        raise AttachmentError(
            f"Unable to submit attachment archive for {job_id}: "
            f"failed after {tries} tries"
        )

    def show(self):
        """Show the requested job JSON for a specified JOB_ID."""
        try:
            results = self.get_job_data(self.args.job_id)
        except errors.NoJobDataError:
            sys.exit("No data found for that job id.")
        except errors.InvalidJobIdError:
            sys.exit(
                "Invalid job id specified. Check the job id "
                "to be sure it is correct"
            )
        except client.HTTPError as exc:
            sys.exit(exc.msg)

        if self.args.yaml:
            to_print = helpers.pretty_yaml_dump(
                results, sort_keys=True, indent=4, default_flow_style=False
            )
        else:
            to_print = json.dumps(results, sort_keys=True, indent=4)
        print(to_print)

    def results(self):
        """Get results JSON for a complete JOB_ID."""
        try:
            results = self.client.get_results(self.args.job_id)
        except client.HTTPError as exc:
            if exc.status == HTTPStatus.NO_CONTENT:
                sys.exit("No results found for that job id.")
            if exc.status == HTTPStatus.NOT_FOUND:
                sys.exit(
                    "Invalid job id specified. Check the job id "
                    "to be sure it is correct"
                )
            # This shouldn't happen, so let's get more information
            logger.error(
                "Unexpected error status from testflinger server: %s",
                exc.status,
            )
            sys.exit(1)

        print(json.dumps(results, sort_keys=True, indent=4))

    def artifacts(self):
        """Download a tarball of artifacts saved for a specified job."""
        print("Downloading artifacts tarball...")
        try:
            self.client.get_artifact(self.args.job_id, self.args.filename)
        except client.HTTPError as exc:
            if exc.status == HTTPStatus.NO_CONTENT:
                sys.exit("No artifacts tarball found for that job id.")
            if exc.status == HTTPStatus.BAD_REQUEST:
                sys.exit(
                    "Invalid job id specified. Check the job id "
                    "to be sure it is correct"
                )
            # This shouldn't happen, so let's get more information
            logger.error(
                "Unexpected error status from testflinger server: %s",
                exc.status,
            )
            sys.exit(1)
        print(f"Artifacts downloaded to {self.args.filename}")

    def _get_combined_log_output(
        self,
        job_id: str,
        log_type: LogType,
        phase: str = None,
        start_fragment: int = 0,
        start_timestamp=None,
    ):
        """
        Return last fragment number and combined logs for specified phase
        or for all phases if unspecified.
        """
        output_json = self.client.get_logs(
            job_id,
            log_type,
            phase,
            start_fragment,
            start_timestamp,
        )
        log_dict = output_json[log_type]
        if phase:
            return (
                log_dict[phase]["last_fragment_number"],
                log_dict[phase]["log_data"],
            )

        log_tuples = [
            (phase_logs["last_fragment_number"], phase_logs["log_data"])
            for phase in TestPhase
            if (phase_logs := log_dict.get(phase.value))
        ]
        if not log_tuples:
            return -1, ""
        fragment_numbers, log_data_list = zip(*log_tuples, strict=False)
        last_fragment_number = max(fragment_numbers)
        combined_logs = "".join(log_data_list)
        return last_fragment_number, combined_logs

    def poll(self, log_type: LogType):
        """Poll for output from a job until it is complete."""
        start_fragment = self.args.start_fragment
        start_timestamp = self.args.start_timestamp
        job_id = self.args.job_id
        phase = self.args.phase
        if self.args.oneshot:
            # This could get an IOError for connection errors or timeouts
            # Raise it since it's not running continuously in this mode
            last_fragment_number, log_data = self._get_combined_log_output(
                job_id, log_type, phase, start_fragment, start_timestamp
            )

            if last_fragment_number < 0:
                print("Waiting on Output")
            else:
                print(log_data, end="", flush=True)
                print(f"Last Fragment Number: {last_fragment_number}")
            sys.exit(0)
        if self.args.json:
            output_json = self.client.get_logs(
                job_id,
                log_type,
                phase,
                start_fragment,
                start_timestamp,
            )
            print(json.dumps(output_json, indent=4))
            sys.exit(0)

        self.do_poll(job_id, log_type)

    def _filter_and_print_logs(self, log_data: str) -> None:
        """Filter and print log data.

        In TTY mode: When a line matches the MAAS deployment time pattern,
        update the status line instead of printing it to suppress noise.
        All other lines pass through unfiltered.
        In non-TTY mode: Print all logs as-is.

        :param log_data: Log output to filter and print
        """
        if sys.stdout.isatty() and StatusLine.state == "provision":
            # When actively monitoring a job as it runs, suppress clutter
            for line in log_data.splitlines():
                match = re.search(
                    r"INFO:.*\s*\d+\s+minutes? passed since deployment\.\s*$",
                    line,
                )
                if match:
                    StatusLine.set_message("Deployment in progress...")
                else:
                    print(line)
        else:
            # Non-TTY mode: print everything
            print(log_data, end="", flush=True)

    def poll_output(self):
        """Poll for agent output from a job until it is complete."""
        self.poll(LogType.STANDARD_OUTPUT)

    def poll_serial(self):
        """Poll for serial output from a job until it is complete."""
        self.poll(LogType.SERIAL_OUTPUT)

    def _on_state_change(self, job_state: str, job_details: dict) -> None:
        """Handle job state changes and update the status line message.

        Updates the status line with state-specific messages and manages
        countdown/elapsed timing. Handles transitions between job states
        (waiting, running, provision, reserve, complete, cancelled).

        Note: job_details will not be None entering into this function as it
        will be handled in the outer scope.

        :param job_state: The new job state string
        :param job_details: Job details dict
        """
        msg = "Waiting on output..."
        if job_state == "waiting":
            msg = "Waiting on a node to become available..."
        elif job_state == "running":
            msg = "Waiting for deployment to finish..."
        elif job_state == "provision":
            msg = "Provisioning device..."
        elif job_state == "reserve":
            timeout = int(
                job_details.get("reserve_data", {}).get(
                    "timeout", DEFAULT_RESERVE_TIMEOUT
                )
            )
            now = datetime.now().astimezone()
            # TODO: not `now` but rather the reservation start time. At the
            # present time, the reservation start time is not available in the
            # job data and so this will have to be fixed once it it available.
            expire_time = now + timedelta(seconds=timeout)
            msg = f"Reservation expires at: [{expire_time.isoformat()}]"
            StatusLine.set_countdown(timeout)
        elif job_state in ("cancelled", "complete"):
            hours, minutes, seconds = StatusLine.get_elapsed_time()
            result_msg = (
                "Job cancelled" if job_state == "cancelled" else "Job complete"
            )
            msg = (
                f"{result_msg} - Total time in use: "
                f"{hours:02d}:{minutes:02d}:{seconds:02d}"
            )

        # if last state was counting down, start counting up.
        if StatusLine.state == "reserve":
            StatusLine.disable_countdown()

        StatusLine.set_state(job_state)
        if msg:
            StatusLine.set_message(msg)

    def do_poll(
        self,
        job_id: str,
        log_type: LogType = LogType.STANDARD_OUTPUT,
    ):
        """Poll for output from a running job and print it while it runs.

        :param str job_id: Job ID
        :param LogType log_type: Enum representing serial or agent output.
        """
        start_fragment = getattr(self.args, "start_fragment", 0)
        start_timestamp = getattr(self.args, "start_timestamp", None)
        phase = getattr(self.args, "phase", None)

        try:
            job_details = self.get_job_data(job_id)
            job_state_data = self.get_job_state(job_id)
        except (errors.NoJobDataError, errors.InvalidJobIdError) as exc:
            sys.exit(str(exc))

        # Do not proceed if there are no job details available.
        if not job_details:
            sys.exit("Job details could not be fetched.")

        # If the job is already complete (e.g. late or after-action request to
        # poll) then we can skip using the StatusLine in a live manner
        if job_state_data["job_state"] not in ("complete", "cancelled"):
            StatusLine.init()

        prev_queue_pos = None
        cur_fragment = start_fragment
        while True:
            try:
                job_state_data = self.get_job_state(job_id)
                job_state = job_state_data["job_state"]

                self.history.update(job_id, job_state)

                last_fragment_number, log_data = self._get_combined_log_output(
                    job_id, log_type, phase, cur_fragment, start_timestamp
                )

                # Print logs before any check
                if last_fragment_number >= 0 and log_data:
                    self._filter_and_print_logs(log_data)
                    cur_fragment = last_fragment_number + 1

                # If we just entered this state, initialize the StatusLine
                # Note: we finish printing information about the last (and
                # maybe also the current) state before updating our StatusLine
                if job_state not in ("unknown", StatusLine.state):
                    self._on_state_change(job_state, job_details)

                if phase:
                    phase_status = job_state_data.get(phase)
                    if phase_status is not None:
                        print(
                            f"\nPhase '{phase}' completed with "
                            f"exit code: {phase_status}",
                            file=sys.stderr,
                        )
                        print(
                            f"Use 'testflinger poll {job_id} --start_fragment "
                            f"{cur_fragment}' to continue polling.",
                            file=sys.stderr,
                        )
                        break

                if job_state in ("cancelled", "complete"):
                    break

                if job_state == "waiting":
                    queue_pos = int(self.client.get_job_position(job_id))
                    if queue_pos != prev_queue_pos:
                        prev_queue_pos = queue_pos
                        if queue_pos == 0:
                            print(
                                "This job will be picked up after the "
                                "current job is complete (it is next in line)"
                            )
                        else:
                            print(
                                f"This job will be picked up after the "
                                f"current job and {queue_pos} job(s) ahead "
                                f"of it in the queue are complete"
                            )
                time.sleep(10)
            except (errors.NoJobDataError, errors.InvalidJobIdError):
                # Job-specific errors should exit immediately
                raise
            except (IOError, client.HTTPError):
                # Ignore/retry or debug any connection errors or timeouts
                if self.args.debug:
                    logger.exception("Error polling for job output")
            except KeyboardInterrupt:
                choice = input(
                    f"\nCancel job {job_id} before exiting "
                    "(y)es/(N)o/(c)ontinue? "
                )
                if choice:
                    choice = choice[0].lower()
                    if choice == "c":
                        continue
                    if choice == "y":
                        self.cancel(job_id)
                        StatusLine.set_message("Job cancelled")
                print(f"\nNext fragment number: {cur_fragment}")
                # Both y and n will allow the external handler deal with it
                raise

    def jobs(self):
        """List the previously started test jobs."""
        # Getting job state may be slow, only include if requested
        status_text = "Status" if self.args.status else ""
        print(f"{'Job ID':36} {status_text:9} Submission Time  Queue")
        print("-" * 79)
        for job_id, jobdata in self.history.history.items():
            if self.args.status:
                job_state = jobdata.get("job_state")
                if job_state not in ("cancelled", "complete"):
                    try:
                        job_state = self.get_job_state(job_id)["job_state"]
                        self.history.update(job_id, job_state)
                    except (
                        errors.NoJobDataError,
                        errors.InvalidJobIdError,
                        IOError,
                        ValueError,
                    ):
                        # Handle errors gracefully for job listings
                        job_state = "unknown"
            else:
                job_state = ""
            timestamp = datetime.fromtimestamp(
                jobdata.get("submission_time"), tz=timezone.utc
            )
            queue = jobdata["queue"]
            print(f"{job_id} {job_state:9} {timestamp:%a %b %d %H:%M} {queue}")

    def list_queues(self):
        """List the advertised queues on the current Testflinger server."""
        queues = self.do_list_queues()
        if self.args.json:
            print(json.dumps(queues))
        else:
            print("Advertised queues on this server:")
            for name, description in sorted(queues.items()):
                print(f" {name} - {description}")

    def reserve(self):
        """Install and reserve a system."""
        queue = self.args.queue or helpers.prompt_for_queue(
            self.do_list_queues()
        )

        # Ephemeral only supported for MAAS deployments via distro argument
        if self.args.ephemeral and not self.args.distro:
            sys.exit(
                "Error: --ephemeral option requires --distro to be specified."
            )

        # Handle distro if provided
        provision_data = {}
        if self.args.distro:
            # Only include ephemeral in provision_data if it's set
            provision_data = {
                "provision_data": {
                    "distro": self.args.distro,
                }
                | ({"ephemeral": True} if self.args.ephemeral else {})
            }
        else:
            try:
                images = self.client.get_images(queue)
            except (OSError, client.HTTPError):
                logger.warning(
                    "Unable to get a list of images from the server!"
                )
                images = {}
            image = self.args.image or helpers.prompt_for_image(images)
            if image:
                provision_data = {"provision_data": {"url": image}}

        ssh_keys = self.args.key or helpers.prompt_for_ssh_keys()
        for ssh_key in ssh_keys:
            if not ssh_key.startswith("lp:") and not ssh_key.startswith("gh:"):
                logger.error("Invalid SSH key format: %s", ssh_key)

        job_dict = {
            "job_queue": queue,
            "reserve_data": {
                "ssh_keys": ssh_keys,
                "timeout": self.args.timeout,
            },
        }
        job_dict.update(provision_data)

        print("\nThe following job will be submitted:")
        print(json.dumps(job_dict, indent=2))

        # Note: The args --dry-run and --yes are mutually exclusive, and if
        #       both are specified --dry-run will take precedence.
        if self.args.dry_run:
            return
        if self.args.yes:
            answer = "y"
        else:
            answer = input("Proceed? (Y/n) ")
        if answer in ("Y", "y", ""):
            job_id = self._submit(job_dict)
            print("Job submitted successfully!")
            print(f"job_id: {job_id}")
            self.do_poll(job_id)

    def do_list_queues(self) -> dict[str, str]:
        """List the advertised queues on the Testflinger server.

        :return: A dictionary of queue names and their descriptions.
        """
        logger.warning(
            "This only shows a curated list of queues with descriptions"
        )
        try:
            queues = self.client.get_queues()
        except client.HTTPError:
            logger.exception("Unable to get a list of queues from the server.")
            return {}
        return queues

    def get_job_state(self, job_id: str) -> dict:
        """Return the job state for the specified job_id.

        :param job_id: Job ID
        :raises NoJobDataError: When HTTP 204 (no data found)
        :raises InvalidJobIdError: When HTTP 400 (invalid job ID)
        :raises IOError: When network error occurs
        :raises ValueError: When response cannot be parsed
        :return: Job and phase statuses
        """
        try:
            return self.client.get_status(job_id)
        except client.HTTPError as exc:
            if exc.status == HTTPStatus.NO_CONTENT:
                raise errors.NoJobDataError from exc
            if exc.status == HTTPStatus.BAD_REQUEST:
                raise errors.InvalidJobIdError from exc
            # For other HTTP errors, log and return unknown state
            logger.debug("HTTP error retrieving job state: %s", exc)
        except (IOError, ValueError) as exc:
            # For other types of network errors, or JSONDecodeError if we got
            # a bad return from get_status()
            logger.debug("Unable to retrieve job state: %s", exc)
        return {"job_state": "unknown"}

    def login(self):
        """Authenticate using refresh_token or provided credentials."""
        # Clear refresh token if user is attempting reauthentication
        self.auth.clear_refresh_token()
        try:
            # Since refresh token was cleared, we need to re-authenticate
            if self.auth.authenticate():
                print(f"Successfully authenticated as '{self.auth.client_id}'")
            else:
                # authenticate can return None if no credentials were provided
                sys.exit("Please provide credentials and reattempt login")
        except CredentialsError as exc:
            sys.exit(exc)

    def mark_broken(self):
        """Report an agent as broken and put it into maintenance."""
        agent = self.args.agent_name
        description = self.args.description.strip()
        if not description:
            sys.exit("A description is required to mark the agent as broken.")
        if len(description) > MARK_BROKEN_DESCRIPTION_MAX:
            sys.exit(
                "The description must be at most "
                f"{MARK_BROKEN_DESCRIPTION_MAX} characters."
            )

        try:
            if not self.auth.is_authenticated():
                sys.exit(
                    "Error marking agent as broken: Authentication is required"
                )
        except CredentialsError as exc:
            sys.exit(exc)

        if not self.args.yes:
            if not sys.stdin.isatty():
                sys.exit(
                    "Use --yes to confirm marking the agent as broken when "
                    "not running interactively."
                )
            preview = self._mark_broken_request(
                self.client.preview_mark_agent_broken, agent
            )
            if preview.get("in_maintenance"):
                sys.exit(f"{agent} is already in maintenance.")
            # Prompt on stderr to keep stdout clean for --json output
            print(
                f"Agent '{agent}' will be put into maintenance: it will stop "
                "taking new jobs and a running job will finish first. "
                f"{self._broken_jira_message(preview, done=False)} An "
                "administrator must bring the agent back online.",
                file=sys.stderr,
            )
            print(
                f"Mark {agent} as broken? [y/N] ",
                end="",
                file=sys.stderr,
                flush=True,
            )
            try:
                answer = input()
            except EOFError:
                answer = ""
            if answer.strip().lower() not in ("y", "yes"):
                sys.exit("Aborted.")

        response = self._mark_broken_request(
            self.client.mark_agent_broken, agent, description
        )
        if self.args.json:
            print(json.dumps(response, sort_keys=True))
            return
        print(
            f"{agent} was put into maintenance. "
            f"{self._broken_jira_message(response, done=True)}".rstrip()
        )

    @staticmethod
    def _mark_broken_request(request, agent: str, *args) -> dict:
        """Send a mark-broken request, exiting with a message on errors."""
        try:
            return request(agent, *args)
        except client.HTTPError as exc:
            if exc.status == HTTPStatus.NOT_FOUND:
                sys.exit(f"Agent '{agent}' does not exist.")
            if exc.status in (HTTPStatus.BAD_REQUEST, HTTPStatus.CONFLICT):
                sys.exit(exc.msg)
            if exc.status == HTTPStatus.FORBIDDEN:
                sys.exit(
                    "Received 403 error from server with reason: "
                    f"{exc.msg}\n"
                    "The specified client credentials do not have "
                    "sufficient permissions to mark an agent as broken."
                )
            sys.exit(
                f"Error marking agent as broken: [{exc.status}] {exc.msg}"
            )
        except (IOError, ValueError, NetworkError) as exc:
            # Network errors, or JSONDecodeError on a bad response
            sys.exit(f"Error marking agent as broken: {exc}")

    @staticmethod
    def _broken_jira_message(info: dict, done: bool) -> str:
        """Describe what marking an agent as broken does in Jira.

        :param info: Server response telling the Jira outcome
        :param done: Whether the agent was already marked as broken
        :return: A sentence like the one in the web UI
        """
        host = info.get("jira_host")
        on_host = f" on {host}" if host else ""
        opened = "was created" if done else "will be opened"
        jira = info.get("jira")
        if jira == "created":
            space = info.get("jira_space")
            where = f" in the {space} Jira space" if space else ""
            if done:
                return f"A Jira ticket is being created{where}{on_host}."
            return f"A Jira ticket will be opened{where}{on_host}."
        if jira == "existing":
            key = info.get("jira_ticket")
            ticket = f"Jira ticket {key}" if key else "a Jira ticket"
            return (
                f"It already has {ticket}{on_host}, so no new ticket "
                f"{opened}; please add your details there."
            )
        if jira == "no_space":
            return (
                f"No Jira ticket {opened} because this agent has no Jira "
                "space."
            )
        if jira == "not_configured":
            return (
                f"No Jira ticket {opened} because Jira is not configured "
                "on this server."
            )
        return ""

    def secret_write(self):
        """Write a secret value for the authenticated client."""
        # Explicit authentication to populate client_id for secret write
        try:
            self.auth.authenticate()
        except CredentialsError as exc:
            sys.exit(exc)

        if not self.auth.client_id:
            sys.exit("Error writing secret: Authentication is required")

        if self.args.single_use:
            secret_data = {"value": self.args.value, "ephemeral": True}
        else:
            expire_after = self.args.expire_after
            if expire_after == -1:
                expire_after = None
            elif expire_after <= 0:
                sys.exit(
                    "Error writing secret: --expire-after must be a positive "
                    "integer or -1 for no expiration"
                )
            secret_data = {
                "value": self.args.value,
                "expire_after": expire_after,
            }
        endpoint = f"/v1/secrets/{self.auth.client_id}/{self.args.path}"
        try:
            response = self.client.put(endpoint, secret_data)
        except client.HTTPError as exc:
            sys.exit(f"Error writing secret: [{exc.status}] {exc.msg}")
        print(f"Secret '{self.args.path}' written successfully")
        if self.args.single_use:
            print("This secret will be deleted after first use")
        else:
            try:
                expires_at = json.loads(response).get("expires_at")
            except (json.JSONDecodeError, AttributeError):
                expires_at = None
            if expires_at:
                expiration_date = datetime.fromisoformat(expires_at).strftime(
                    "%Y-%m-%d %H:%M:%S %Z"
                )
                print(f"This secret will expire at {expiration_date}")
            else:
                print("This secret will not expire automatically")

    def secret_delete(self):
        """Delete a secret for the authenticated client."""
        # Explicit authentication to populate client_id for secret delete
        try:
            self.auth.authenticate()
        except CredentialsError as exc:
            sys.exit(exc)

        if not self.auth.client_id:
            sys.exit("Error deleting secret: Authentication is required")

        endpoint = f"/v1/secrets/{self.auth.client_id}/{self.args.path}"
        try:
            self.client.delete(endpoint)
        except client.HTTPError as exc:
            sys.exit(f"Error deleting secret: [{exc.status}] {exc.msg}")
        print(f"Secret '{self.args.path}' deleted successfully")

    def job_events(self):
        """Show events for a specified job."""
        try:
            response = self.client.get_job_events(self.args.job_id)
        except client.HTTPError as exc:
            sys.exit(f"Error retrieving job events: [{exc.status}] {exc.msg}")

        # Extract events from the response
        events = response["events"]

        for event in events:
            event["timestamp"] = helpers.format_timestamp(
                event.get("timestamp", "")
            )

        if self.args.format == "json":
            print(json.dumps(events, sort_keys=True, indent=4))
        else:
            headers = self.args.fields
            # Extract event data for each header
            rows = [
                [str(event.get(header, "")) for header in headers]
                for event in events
            ]
            helpers.print_table(
                item="events",
                headers=headers,
                rows=rows,
                hide_headers=self.args.no_headers,
            )
