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
# along with this program.  If not, see <http://www.gnu.org/licenses/>

import codecs
import fcntl
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections import defaultdict
from enum import Enum
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Tuple

from testflinger_common.enums import TestEvent

from testflinger_agent.masking import Masker

logger = logging.getLogger(__name__)

OutputHandlerType = Callable[[str], None]
StopConditionType = Callable[[], Optional[str]]


class RunnerEvents(Enum):
    """Runner events that can be subscribed to."""

    OUTPUT_RECEIVED = "output_received"


class CommandRunner:
    """
    Run a command and handle output and stop conditions.

    There are also events that can be subscribed to for notifications. The
    known event types are defined in RunnerEvents.
    """

    def __init__(self, cwd: Path, env: Optional[dict]):
        self.output_handlers: List[OutputHandlerType] = []
        self.stop_condition_checkers: List[StopConditionType] = []
        self.process: Optional[subprocess.Popen] = None
        self.cwd = cwd
        self.env = os.environ.copy()
        self.events = defaultdict(list)
        # keeps an incomplete multi-byte character at the end of a read
        # until the rest of it arrives with the next read
        self.decoder = codecs.getincrementaldecoder(sys.stdout.encoding)(
            errors="replace"
        )
        if env:
            self.env.update(
                {k: str(v) for k, v in env.items() if isinstance(v, str)}
            )

    def register_output_handler(self, handler: OutputHandlerType):
        self.output_handlers.append(handler)

    def subscribe_event(self, event_name: RunnerEvents, handler: Callable):
        """Set a callback for an event that we want to be notified of."""
        self.events[event_name].append(handler)

    def post_event(self, event_name: RunnerEvents):
        """Post an event for subscribers to be notified of."""
        for handler in self.events[event_name]:
            handler()

    def post_output(self, data: str):
        for handler in self.output_handlers:
            handler(data)

    def register_stop_condition_checker(self, checker: StopConditionType):
        self.stop_condition_checkers.append(checker)

    def check_stop_conditions(self) -> Tuple[Optional[TestEvent], str]:
        """
        Check stop conditions and return the reason if any are met. Otherwise,
        return an empty string if none are met.
        """
        for checker in self.stop_condition_checkers:
            event, detail = checker()
            if event is not None:
                return event, detail
        return None, ""

    def check_and_post_output(self, final: bool = False):
        raw_output = self.process.stdout.read()
        if raw_output:
            self.post_event(RunnerEvents.OUTPUT_RECEIVED)
        # on the final read, incomplete characters are decoded as well
        output = self.decoder.decode(raw_output or b"", final=final)
        if output:
            self.post_output(output)

    def run_command_thread(self, cmd: str):
        self.process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=self.cwd,
            env=self.env,
            shell=True,
        )
        # Ensure that the output doesn't get buffered on our end
        if self.process.stdout is not None:
            set_nonblock(self.process.stdout.fileno())
        self.process.wait()

    def cleanup(self):
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        if self.process is not None:
            self.process.kill()

    def run(self, cmd: str) -> Tuple[int, Optional[TestEvent], str]:
        # Ensure that the process is None before starting
        self.process = None
        stop_event = None
        stop_reason = ""

        signal.signal(signal.SIGTERM, lambda signum, frame: self.cleanup())

        run_cmd_thread = threading.Thread(
            target=self.run_command_thread, args=(cmd,)
        )
        run_cmd_thread.start()

        # Make sure to wait until the process actually starts
        while self.process is None:
            time.sleep(1)

        while self.process.poll() is None:
            time.sleep(10)

            stop_event, stop_reason = self.check_stop_conditions()
            if stop_event is not None:
                self.post_output(f"\n{stop_reason}\n")
                self.cleanup()
                break

            self.check_and_post_output()

        # Check for any final output before exiting
        run_cmd_thread.join()
        self.check_and_post_output(final=True)
        self.cleanup()
        if stop_reason == "":
            stop_reason = get_stop_reason(self.process.returncode, "")

        return self.process.returncode, stop_event, stop_reason


class MaskingCommandRunner(CommandRunner):
    """
    A CommandRunner that masks sensitive information in the output.

    The output is read in chunks, so a secret can be split between two
    chunks. Then neither part matches, and both parts are posted unmasked.
    To prevent this, when a chunk ends with the beginning of a secret, that
    end is held back and posted together with the next chunk.
    """

    def __init__(
        self,
        *args,
        masker: Masker,
        secrets: Iterable[str] = (),
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.masker = masker
        self._secrets = [secret for secret in secrets if secret]
        # the end of the output that is not posted yet,
        # because it can be the beginning of a secret
        self._held_back = ""

    def _secret_beginning_length(self, text: str) -> int:
        """
        Return the length of the longest end of `text` that is also the
        beginning of a secret (but not the complete secret), or 0 if none.
        """
        return max(
            (
                length
                for secret in self._secrets
                for length in range(1, len(secret))
                if text.endswith(secret[:length])
            ),
            default=0,
        )

    def post_output(self, data: str):
        text = self._held_back + data
        # the number of characters at the start of `text` that are safe to
        # mask and post now; the rest is held back
        safe_length = len(text) - self._secret_beginning_length(text)
        # do not split a complete secret: post all of it now
        for match in self.masker.pattern.finditer(text):
            if match.start() >= safe_length:
                break
            safe_length = max(safe_length, match.end())
        self._held_back = text[safe_length:]
        if safe_length > 0:
            super().post_output(self.masker.apply(text[:safe_length]))

    def flush_output(self):
        """Mask and post the held back text, when no more output follows."""
        if self._held_back:
            text, self._held_back = self._held_back, ""
            super().post_output(self.masker.apply(text))

    def run(self, cmd: str) -> Tuple[int, Optional[TestEvent], str]:
        # flush on every exit: normal end, stop condition or error
        try:
            return super().run(cmd)
        finally:
            self.flush_output()


def get_stop_reason(returncode: int, stop_reason: str) -> str:
    """Try to give some reason for the job stopping based on what we know."""
    if returncode == 0:
        return "Normal exit"
    return f"Unknown error rc={returncode}"


def set_nonblock(fd: int):
    """Set the specified fd to nonblocking output.

    :param fd:
        File descriptor that should be set to nonblocking mode
    """
    fl = fcntl.fcntl(fd, fcntl.F_GETFL)
    fcntl.fcntl(fd, fcntl.F_SETFL, fl | os.O_NONBLOCK)
