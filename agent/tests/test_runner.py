# Copyright (C) 2025 Canonical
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

import re
import time
from unittest import mock

import pytest
from testflinger_common.enums import TestEvent

from testflinger_agent.handlers import FileLogHandler
from testflinger_agent.masking import Masker
from testflinger_agent.runner import CommandRunner, MaskingCommandRunner

# keep a reference to the real sleep for tests that patch `time.sleep`
REAL_SLEEP = time.sleep

# base64-like secrets (with `+`, `/` and `=`) and output that contains them
SECRETS = ["Zm9vYmFy+YmF6/cXV4==", "p4ss/w0rd="]
OUTPUT = f"user=bob token={SECRETS[0]}\npass={SECRETS[1]} again {SECRETS[0]}\n"

# a secret with 2-, 3- and 4-byte UTF-8 characters, and output with it
UTF8_SECRETS = ["pä€🔑ss"]
UTF8_OUTPUT = f"key={UTF8_SECRETS[0]}\n".encode()


@pytest.fixture
def no_sleep(monkeypatch):
    """Skip the polling delays of CommandRunner.run()."""
    monkeypatch.setattr(time, "sleep", lambda _: None)


def make_runner(tmp_path, secrets):
    """Return a runner masking the literal `secrets`, as the job does."""
    patterns = [re.escape(s) for s in sorted(secrets, key=len, reverse=True)]
    masker = Masker(patterns, hash_length=6)
    return MaskingCommandRunner(
        tmp_path, env={}, masker=masker, secrets=secrets
    )


def read_chunks(runner, chunks):
    """Make `runner` read `chunks` of output, one per read of the process.

    Return the list of pieces posted so far, which keeps growing.
    """
    posted = []
    runner.register_output_handler(posted.append)
    runner.process = mock.Mock()
    runner.process.stdout.read.side_effect = [
        c if isinstance(c, bytes) else c.encode() for c in chunks
    ]
    for _ in chunks:
        runner.check_and_post_output()
    return posted


def wait_for(path):
    """Wait until `path` exists, i.e. the command has written its output."""
    for _ in range(500):
        if path.exists():
            return
        REAL_SLEEP(0.01)
    pytest.fail(f"{path} was not created")


def run(runner, command, tmp_path):
    logfile = tmp_path / "testlog"
    log_handler = FileLogHandler(logfile)
    runner.register_output_handler(log_handler)
    exit_code, _, _ = runner.run(command)
    with open(logfile) as log:
        log_data = log.read()
    return exit_code, log_data


def test_runner(tmp_path):
    """Check that runner output is as expected."""
    runner = CommandRunner(tmp_path, env={})
    exit_code, log_data = run(runner, "echo -n Message", tmp_path)
    print(log_data)
    assert exit_code == 0
    assert log_data == "Message"


def test_runner_environment(tmp_path):
    """Check injection of environment variables."""
    runner = CommandRunner(tmp_path, env={"MESSAGE": "Message"})
    exit_code, log_data = run(runner, "echo -n $MESSAGE", tmp_path)
    print(log_data)
    assert exit_code == 0
    assert log_data == "Message"


def test_masking_runner(tmp_path):
    """Check masking."""
    hash_length = 24
    non_sensitive = "Message:"
    sensitive = "Sensitive"
    masker = Masker([r"\bSen.*ve\b"], hash_length=hash_length)
    runner = MaskingCommandRunner(tmp_path, env={}, masker=masker)
    exit_code, log_data = run(
        runner, f"echo -n {non_sensitive} {sensitive}", tmp_path
    )
    print(log_data)
    assert exit_code == 0
    assert log_data.startswith(non_sensitive)
    assert sensitive not in log_data
    assert len(log_data) == len(non_sensitive) + 1 + hash_length + 4


def test_masking_runner_environment(tmp_path):
    """Check masking of sensitive environment variables."""
    hash_length = 24
    non_sensitive = "Message:"
    variables = {"ENV_1": "secret", "ENV_2": "another_secret"}
    masker = Masker(patterns=list(variables.values()), hash_length=hash_length)
    runner = MaskingCommandRunner(tmp_path, env=variables, masker=masker)
    exit_code, log_data = run(
        runner,
        f"echo -n {non_sensitive} {variables['ENV_1']} {variables['ENV_2']}",
        tmp_path,
    )
    print(log_data)
    assert exit_code == 0
    assert log_data.startswith("Message: ")
    for value in variables.values():
        assert value not in log_data
    assert len(log_data) == len(non_sensitive) + 2 + 2 * (hash_length + 4)


@pytest.mark.parametrize("split", range(1, len(OUTPUT)))
def test_masking_runner_secret_split_across_reads(tmp_path, split):
    """Check secrets are masked wherever two reads split the output."""
    runner = make_runner(tmp_path, SECRETS)
    posted = read_chunks(runner, [OUTPUT[:split], OUTPUT[split:]])
    runner.flush_output()
    assert "".join(posted) == runner.masker.apply(OUTPUT)
    assert not any(s in piece for piece in posted for s in SECRETS)


@pytest.mark.parametrize("split", range(1, len(UTF8_OUTPUT)))
def test_masking_runner_utf8_secret_split_across_reads(tmp_path, split):
    """Check a non-ASCII secret is masked wherever two reads split it."""
    runner = make_runner(tmp_path, UTF8_SECRETS)
    posted = read_chunks(runner, [UTF8_OUTPUT[:split], UTF8_OUTPUT[split:]])
    runner.flush_output()
    assert "".join(posted) == runner.masker.apply(UTF8_OUTPUT.decode())


def test_runner_utf8_character_split_across_reads(tmp_path):
    """Check a character split between two reads is decoded whole."""
    runner = CommandRunner(tmp_path, env={})
    posted = read_chunks(runner, [b"caf\xc3", b"\xa9\n"])
    assert "".join(posted) == "café\n"


def test_runner_incomplete_utf8_at_exit(tmp_path, no_sleep):
    """Check incomplete bytes at the end of the output are not lost."""
    runner = CommandRunner(tmp_path, env={})
    _, log_data = run(runner, r"printf 'x\342\202'", tmp_path)
    assert log_data == "x\ufffd"


def test_masking_runner_secret_split_across_many_reads(tmp_path):
    """Check secrets are masked when output trickles in character by char."""
    runner = make_runner(tmp_path, SECRETS)
    posted = read_chunks(runner, list(OUTPUT))
    runner.flush_output()
    assert "".join(posted) == runner.masker.apply(OUTPUT)
    assert not any(s in piece for piece in posted for s in SECRETS)


def test_masking_runner_secret_overlapping_another_secret(tmp_path):
    """Check a secret ending past the start of another one is masked."""
    runner = make_runner(tmp_path, ["xyz", "yzw"])
    posted = read_chunks(runner, ["xyz", "q"])
    runner.flush_output()
    assert "".join(posted) == runner.masker.apply("xyzq")
    assert "xyz" not in "".join(posted)


def test_masking_runner_secret_prefixing_another_secret(tmp_path):
    """Check the longer secret wins when the shorter one is split first."""
    runner = make_runner(tmp_path, ["abc", "abcdef"])
    posted = read_chunks(runner, ["ab", "cdef"])
    assert posted == [runner.masker.apply("abcdef")]
    runner.flush_output()
    assert len(posted) == 1


def test_masking_runner_holds_back_only_secret_prefix(tmp_path):
    """Check only a possible start of a secret is held back."""
    runner = make_runner(tmp_path, ["world"])
    posted = read_chunks(runner, ["hello wor"])
    assert posted == ["hello "]
    runner.flush_output()
    assert posted == ["hello ", "wor"]
    # the held output was posted only once
    runner.flush_output()
    assert posted == ["hello ", "wor"]


def test_masking_runner_posts_output_without_secret_prefix_at_once(tmp_path):
    """Check output that cannot start a secret is not delayed."""
    chunks = ["hello ", "wor ", "xyz"]
    runner = make_runner(tmp_path, ["world"])
    posted = read_chunks(runner, chunks)
    assert posted == chunks
    runner.flush_output()
    assert posted == chunks


def test_masking_runner_flushes_held_output_at_exit(tmp_path, no_sleep):
    """Check the held back output is masked and posted at command exit."""
    runner = make_runner(tmp_path, ["ab", "abcdef"])
    exit_code, log_data = run(runner, "printf 'xx abc'", tmp_path)
    assert exit_code == 0
    assert log_data == "xx " + runner.masker.apply("ab") + "c"


def test_masking_runner_flushes_held_output_on_stop(tmp_path, no_sleep):
    """Check the held back output is posted when a stop condition is met."""
    runner = make_runner(tmp_path, ["ab", "abcdef"])
    done = tmp_path / "done"

    def stop_once_output_written():
        wait_for(done)
        return TestEvent.GLOBAL_TIMEOUT, "stop"

    runner.register_stop_condition_checker(stop_once_output_written)
    _, log_data = run(
        runner, "printf 'xx abc'; touch done; exec sleep 30", tmp_path
    )
    assert log_data == "\nstop\nxx " + runner.masker.apply("ab") + "c"


def test_masking_runner_flushes_held_output_on_error(tmp_path, no_sleep):
    """Check the held back output is posted when running the command fails."""
    runner = make_runner(tmp_path, ["ab", "abcdef"])
    posted = []
    runner.register_output_handler(posted.append)
    done = tmp_path / "done"
    calls = []

    def fail_after_first_read():
        calls.append(None)
        if len(calls) > 1:
            raise RuntimeError("checker failed")
        wait_for(done)
        return None, ""

    runner.register_stop_condition_checker(fail_after_first_read)
    try:
        with pytest.raises(RuntimeError, match="checker failed"):
            runner.run("printf 'xx abc'; touch done; exec sleep 30")
    finally:
        runner.cleanup()
    assert posted == ["xx ", runner.masker.apply("ab") + "c"]
