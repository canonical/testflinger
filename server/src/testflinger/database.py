# Copyright (C) 2022 Canonical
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
"""Return a db object for talking to MongoDB."""

import functools
import logging
import os
import urllib
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from flask_pymongo import PyMongo
from gridfs import GridFS, errors
from pymongo import ASCENDING, DESCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError, PyMongoError
from testflinger_common.enums import (
    AgentMode,
    AgentState,
    LogType,
    ServerRoles,
    TestPhase,
)

from testflinger.logs import MongoLogHandler

# Field that should be allowed for grouping in the job_statistics collection.
_STATS_GROUP_FIELDS = frozenset({"queue", "submitted_by"})
# For statistics, these fields are only set on job submission (POST)
# Other fields are more flexible and can be inserted by other callers.
_STATS_IMMUTABLE_FIELDS = frozenset({"submitted_by", "created_at", "queue"})

# Constants for TTL indexes
REFRESH_TOKEN_IDEL_EXPIRATION = 60 * 60 * 24 * 90  # 90 days
DEFAULT_EXPIRATION = 60 * 60 * 24 * 7  # 7 days
OUTPUT_EXPIRATION = 60 * 60 * 4  # 4 hours
ACCOUNT_DELETE_EXPIRATION = 60 * 60 * 24 * 90  # 90 days

# Number of most recent entries kept in each agent's provision log
PROVISION_LOG_LIMIT = 100

mongo = PyMongo()
logger = logging.getLogger(__name__)

PREFIX_COMMENT_ATTEMPTS = 3


def _now() -> datetime:
    """Return the current UTC time.

    A thin seam so tests can script ``job_state_changed_at`` timestamps
    without patching the ``datetime`` class wholesale. Production behavior
    is identical to ``datetime.now(timezone.utc)``.
    """
    return datetime.now(timezone.utc)


def _validate_group_by(group_by: str) -> str:
    """Validate the group by parameter.

    :param group_by: The field to group by.
    :return: The corresponding MongoDB field name.
    :raises ValueError: If the group_by parameter is not supported.
    """
    if group_by not in _STATS_GROUP_FIELDS:
        raise ValueError(f"Unsupported group_by: {group_by}")
    return f"${group_by}"


def _statistics_match(
    start_at: datetime | None,
    end_at: datetime | None,
    queues: list[str] | None,
    submitters: list[str] | None = None,
) -> dict:
    """Build a MongoDB match filter for job statistics queries.

    :param start_at: Optional start datetime for filtering, assumed to be
        a naive UTC datetime (matching how ``created_at`` is stored).
    :param end_at: Optional end datetime for filtering, assumed to be
        a naive UTC datetime (matching how ``created_at`` is stored).
    :param queues: Optional list of queue names for filtering.
    :param submitters: Optional list of submitter names for filtering.
    :return: A MongoDB match filter dictionary.
    """
    match: dict[str, Any] = {}
    if start_at or end_at:
        match["created_at"] = {
            operator: bound
            for operator, bound in (("$gte", start_at), ("$lt", end_at))
            if bound is not None
        }
    if queues:
        match["queue"] = {"$in": queues}
    if submitters:
        match["submitted_by"] = {"$in": submitters}
    return match


def mongo_best_effort(func):
    """Log and continue on MongoDB errors for non-critical operations.

    This decorator should be used by functions that should not block but
    provide visibility into the system.
    """

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except DuplicateKeyError:
            # Some indices require unique values, if this is for non-critical
            # operations, we can ignore this error and continue.
            pass
        except PyMongoError:
            logger.exception("MongoDB write failed in %s", func.__name__)

    return wrapper


def get_mongo_uri():
    """Create mongodb uri from environment variables."""
    mongo_user = os.environ.get("MONGODB_USERNAME")
    mongo_pass = os.environ.get("MONGODB_PASSWORD")
    if mongo_pass:
        # password might contain special chars
        mongo_pass = urllib.parse.quote_plus(mongo_pass)

    mongo_db = os.environ.get("MONGODB_DATABASE")
    mongo_host = os.environ.get("MONGODB_HOST")
    mongo_port = os.environ.get("MONGODB_PORT", "27017")
    mongo_uri = os.environ.get("MONGODB_URI")
    mongo_auth = os.environ.get("MONGODB_AUTH_SOURCE", "admin")

    if not mongo_uri:
        if not (mongo_host and mongo_db):
            raise SystemExit("No MongoDB URI configured!")
        mongo_creds = (
            f"{mongo_user}:{mongo_pass}@" if mongo_user and mongo_pass else ""
        )
        mongo_uri = (
            f"mongodb://{mongo_creds}{mongo_host}:{mongo_port}/{mongo_db}"
            f"?authSource={mongo_auth}"
        )

    return mongo_uri


def setup_mongodb(application):
    """
    Setups mongodb connection if we have valid config data
    Otherwise leave it empty, which means we are probably running unit tests.
    """
    mongo_uri = get_mongo_uri()
    mongo.init_app(
        application,
        uri=mongo_uri,
        uuidRepresentation="standard",
        serverSelectionTimeoutMS=2000,
        maxPoolSize=int(os.environ.get("MONGODB_MAX_POOL_SIZE", "100")),
    )

    create_indexes()


def create_indexes():
    """Initialize collections and indexes in case they don't exist already."""
    # Automatically expire jobs after 7 days if nothing runs them
    mongo.db.jobs.create_index(
        "created_at", expireAfterSeconds=DEFAULT_EXPIRATION
    )

    # Remove output 4 hours after the last entry if nothing polls for it
    mongo.db.output.create_index(
        "updated_at", expireAfterSeconds=OUTPUT_EXPIRATION
    )

    # Remove logs after 7 days
    mongo.db.logs.create_index(
        "updated_at", expireAfterSeconds=DEFAULT_EXPIRATION
    )

    # Remove artifacts after 7 days
    mongo.db["fs.chunks"].create_index(
        "uploadDate", expireAfterSeconds=DEFAULT_EXPIRATION
    )
    mongo.db["fs.files"].create_index(
        "uploadDate", expireAfterSeconds=DEFAULT_EXPIRATION
    )

    # Remove agents that haven't checked in for 7 days
    mongo.db.agents.create_index(
        "updated_at", expireAfterSeconds=DEFAULT_EXPIRATION
    )

    # Remove advertised queues that haven't updated in over 7 days
    mongo.db.queues.create_index(
        "updated_at", expireAfterSeconds=DEFAULT_EXPIRATION
    )

    # Remove refresh tokens that haven't been accessed over 90 days
    mongo.db.refresh_tokens.create_index(
        "last_accessed", expireAfterSeconds=REFRESH_TOKEN_IDEL_EXPIRATION
    )

    # Remove OIDC device codes after the defined expiration time
    mongo.db.device_codes.create_index("expires_at", expireAfterSeconds=0)

    # Remove stale client permissions after defined expiration
    mongo.db.client_permissions.create_index(
        "last_login",
        expireAfterSeconds=ACCOUNT_DELETE_EXPIRATION,
        partialFilterExpression={"sub": {"$exists": True}},
    )

    # Remove stale job events after defined expiration
    mongo.db.jobs_events.create_index(
        "updated_at", expireAfterSeconds=DEFAULT_EXPIRATION
    )

    # Faster lookups for common queries
    mongo.db.refresh_tokens.create_index("refresh_token", unique=True)
    mongo.db.refresh_tokens.create_index("client_id")
    mongo.db.agents.create_index("name", unique=True)
    mongo.db.client_permissions.create_index("client_id", unique=True)
    mongo.db.client_permissions.create_index("sub", sparse=True)
    mongo.db.client_permissions.create_index(
        [("client_id", ASCENDING), ("allowed_queues", ASCENDING)]
    )
    mongo.db.jobs.create_index("job_id")
    mongo.db.jobs.create_index(
        [
            ("result_data.job_state", ASCENDING),
            ("job_data.job_queue", ASCENDING),
            ("job_priority", DESCENDING),
        ]
    )
    mongo.db.jobs_events.create_index("job_id", unique=True)
    mongo.db.job_statistics.create_index("job_id", unique=True)
    mongo.db.job_statistics.create_index(
        [("queue", ASCENDING), ("created_at", ASCENDING)]
    )
    mongo.db.job_statistics.create_index(
        [("submitted_by", ASCENDING), ("created_at", ASCENDING)]
    )
    mongo.db.agents.create_index("queues")

    # Faster lookups for logs
    mongo.db.logs.create_index(
        ["job_id", "log_type", "phase", "fragment_number"]
    )


def save_file(data: Any, filename: str):
    """Store a file in the database (using GridFS)."""
    # Normally we would use flask-pymongo save_file but it doesn't seem to
    # work nicely for me with mongomock
    storage = GridFS(mongo.db)
    file_id = storage.put(data, filename=filename)
    # Add a timestamp to the chunks - do this so we can set a TTL for them
    timestamp = mongo.db["fs.files"].find_one({"_id": file_id})["uploadDate"]
    mongo.db["fs.chunks"].update_many(
        {"files_id": file_id}, {"$set": {"uploadDate": timestamp}}
    )


def retrieve_file(filename):
    """Retrieve a file from the database (using GridFS)."""
    # Normally we would use flask-pymongo send_file but it doesn't seem to
    # work nicely for me with mongomock
    storage = GridFS(mongo.db)
    try:
        return storage.get_last_version(filename=filename)
    except errors.NoFile as error:
        raise FileNotFoundError from error


def get_attachments_status(job_id: str) -> str:
    """Return the attachments status of a job with `job_id`.

    :raises:
        `ValueError` if no such job exists
    :returns:
        - None if the job is not awaiting attachments
        - "waiting" if the job is awaiting attachments
        - "complete" if the job has already received attachments
    """
    response = mongo.db.jobs.find_one(
        {
            "job_id": job_id,
            "result_data.job_state": "waiting",
        },
        projection={"_id": False, "job_data": True},
    )
    if response is None:
        raise ValueError(f"{job_id} is not valid")
    return response["job_data"].get("attachments_status")


def attachments_received(job_id):
    """Inform the database that a job attachment archive has been stored."""
    mongo.db.jobs.find_one_and_update(
        {
            "job_id": job_id,
            "job_data.attachments_status": "waiting",
        },
        {"$set": {"job_data.attachments_status": "complete"}},
        projection={},
    )


def add_job(job: dict):
    """Add the `job` to the database."""
    mongo.db.jobs.insert_one(job)


def pop_job(queue_list: list[str], agent_name: str) -> dict | None:
    """Get the next job in the queue.

    :param queue_list: List of queues to search for jobs
    :param agent_name: Name of the agent requesting the job (used to filter
        and prevent excluded agents from taking work they shouldn't)

    :returns: The next job in the queue, or None if no job is available.
    """
    try:
        # Allow an agent who's top job(s) would be excluded from running to
        # reach deeper into the queue to find a job it can run.
        query_filter = {
            "result_data.job_state": "waiting",
            "job_data.job_queue": {"$in": queue_list},
            "$or": [
                {"job_data.attachments_status": {"$exists": False}},
                {"job_data.attachments_status": "complete"},
            ],
            "job_data.exclude_agents": {"$nin": [agent_name]},
        }

        response = mongo.db.jobs.find_one_and_update(
            query_filter,
            {
                "$set": {
                    "result_data.job_state": "running",
                    "result_data.job_state_changed_at": _now(),
                    "result_data.agent_id": agent_name,
                }
            },
            projection={
                "job_id": True,
                "created_at": True,
                "job_data": True,
                "_id": True,
            },
            sort=[("job_priority", -1)],
        )
    except TypeError:
        return None
    if not response:
        return None
    # Flatten the job_data and include the job_id
    job = response["job_data"]
    job_id = response["job_id"]
    job["job_id"] = job_id
    # Mark the time the job was started
    started_at = datetime.now(timezone.utc)
    mongo.db.jobs.update_one(
        {"job_id": job_id},
        {"$set": {"started_at": started_at}},
    )
    # Save data about the wait time in the queue
    created_at = response["created_at"]
    queue = job["job_queue"]
    save_queue_wait_time(queue, started_at, created_at)

    return job


def cancel_job(job_id, client_id: str | None = None):
    """Cancel a specified job ID.

    :param job_id:
        UUID as a string for the job
    :param client_id:
        The client ID of the user requesting the cancellation
    """
    modifications = 0
    update_fields = {
        "result_data.job_state": "cancelled",
        "result_data.job_state_changed_at": _now(),
    }
    if client_id is not None:
        update_fields["result_data.cancelled_by"] = client_id
    # Set the job status to cancelled
    response = mongo.db.jobs.update_one(
        {
            "job_id": job_id,
            "result_data.job_state": {
                "$nin": ["cancelled", "complete", "completed"]
            },
        },
        {"$set": update_fields},
    )
    modifications += response.modified_count

    # Furthermore disassociate from the agent:
    modifications += clear_agent_job(job_id)

    return modifications


def save_queue_wait_time(
    queue: str, started_at: datetime, created_at: datetime
):
    """Save data about the wait time in seconds for the specified queue."""
    # Ensure that python knows both datestamps are in UTC
    started_at = started_at.replace(tzinfo=timezone.utc)
    created_at = created_at.replace(tzinfo=timezone.utc)
    wait_seconds = (started_at - created_at).seconds
    mongo.db.queue_wait_times.update_one(
        {"name": queue},
        {
            "$push": {
                "wait_times": wait_seconds,
            }
        },
        upsert=True,
    )


def get_queue_wait_times(queues: list[str] | None = None) -> list[dict]:
    """Get the percentiles of wait times for specified queues or all queues."""
    if not queues:
        wait_times = mongo.db.queue_wait_times.find({}, {"_id": False})
    else:
        wait_times = mongo.db.queue_wait_times.find(
            {"name": {"$in": queues}}, {"_id": False}
        )
    return list(wait_times)


def get_agent_names_on_queue(queue: str) -> list[str]:
    """Return a list of agent names listening on the given queue."""
    agents = mongo.db.agents.find(
        {"queues": {"$in": [queue]}},
        {"_id": 0, "name": 1},
    )
    return [agent["name"] for agent in agents]


def get_jobs_on_queue(queue: str) -> list[dict]:
    """Get the jobs that are assigned on a specific queue."""
    jobs = mongo.db.jobs.find({"job_data.job_queue": queue})
    return list(jobs)


def get_num_incomplete_jobs_on_queue(queue: str) -> int:
    """Get the number of incomplete jobs on a specific queue."""
    return mongo.db.jobs.count_documents(
        {
            "job_data.job_queue": queue,
            "result_data.job_state": {
                "$nin": ["complete", "completed", "cancelled"]
            },
        }
    )


def calculate_percentiles(data: list) -> dict:
    """
    Calculate the percentiles of the wait times for each queue.

    This uses the nearest rank with interpolation method, which can help in
    cases where the data is not evenly distributed, such as when we might
    have big gaps between the best and worst case scenarios.
    """
    if not data:
        return {}
    percentiles = [5, 10, 50, 90, 95]
    data.sort()
    percentile_results = {}
    for percentile in percentiles:
        # Index is the position in our sorted data that goes with this
        # percentile
        index = (len(data) - 1) * (percentile / 100.0)
        # Lower and upper index are the indexes of two closest data points
        # that are below and above the percentile
        lower_index = int(index)
        upper_index = lower_index + 1
        if upper_index < len(data):
            # Interpolate the value based on how far the lower and upper
            # data points are from the percentile
            lower_value = data[lower_index] * (upper_index - index)
            upper_value = data[upper_index] * (index - lower_index)
            percentile_results[percentile] = lower_value + upper_value
        else:
            # If the upper index is out of bounds, just use the lower value
            percentile_results[percentile] = data[lower_index]
    return percentile_results


def get_provision_log(
    agent_id: str, start_datetime: datetime, stop_datetime: datetime
) -> list:
    """Get the provision log for an agent between two dates."""
    provision_log_entries = mongo.db.provision_logs.aggregate(
        [
            {"$match": {"name": agent_id}},
            {
                "$project": {
                    "provision_log": {
                        "$filter": {
                            "input": "$provision_log",
                            "as": "log",
                            "cond": {
                                "$and": [
                                    {
                                        "$gte": [
                                            "$$log.timestamp",
                                            start_datetime,
                                        ]
                                    },
                                    {
                                        "$lt": [
                                            "$$log.timestamp",
                                            stop_datetime,
                                        ]
                                    },
                                ]
                            },
                        }
                    }
                }
            },
        ]
    )
    # Convert the aggregated result to a list of logs
    provision_log_entries = list(provision_log_entries)

    return (
        provision_log_entries[0]["provision_log"]
        if provision_log_entries
        else []
    )


def check_queue_restricted(queue: str) -> bool:
    """Check if queue is restricted.

    :param queue: Name of the queue to validate.
    :return: True if restricted, False otherwise.
    """
    queue_count = mongo.db.restricted_queues.count_documents(
        {"queue_name": queue}
    )
    return queue_count != 0


def _active_job_pipeline_stages() -> list[dict]:
    """Return aggregation stages that join agents with their active job.

    The ``$lookup`` uses the basic localField/foreignField form for broad
    driver and mongomock compatibility.  A subsequent ``$addFields`` stage
    builds a nested ``job`` object containing lightweight job data
    (``job_id``, ``submitted_by``, ``created_at``, ``started_at``,
    ``job_queue``, ``job_state``, ``job_priority``, ``tags``) from the
    matched job document, or ``None`` when the agent has no active job.
    """
    return [
        {
            "$lookup": {
                "from": "jobs",
                "localField": "job_id",
                "foreignField": "job_id",
                "as": "_job_docs",
            }
        },
        {
            "$addFields": {
                "job": {
                    "$let": {
                        "vars": {"j": {"$arrayElemAt": ["$_job_docs", 0]}},
                        "in": {
                            "$cond": {
                                "if": {"$eq": ["$$j", None]},
                                "then": None,
                                "else": {
                                    "job_id": "$$j.job_id",
                                    "submitted_by": "$$j.submitted_by",
                                    "created_at": "$$j.created_at",
                                    "started_at": "$$j.started_at",
                                    "job_queue": "$$j.job_data.job_queue",
                                    "job_state": "$$j.result_data.job_state",
                                    "job_priority": "$$j.job_priority",
                                    "tags": "$$j.job_data.tags",
                                },
                            }
                        },
                    }
                }
            }
        },
        {"$project": {"_job_docs": False}},
    ]


# TODO: once support for v1 endpoints is no longer needed, the
#  _promote_v1_to_v2 function can be removed.
def _promote_v1_to_v2(agent: dict) -> list[str]:
    """Normalize legacy v1-shaped agent records to v2 canonical format.

    V1 Client (v1 format) --[_promote]--> (v2 format) ----+
                                                           |
    V1 Database (v1 format) --[_promote]--> (v2 format) --+
                                                           |
    All data written to database in V2 format <-----------+

    Converts from flat structure (state only) to v2 nested format (mode/state).
    Also handles v2 agents sending the flat wire schema with mode and/or state
    strings and nests them.

    Uses _is_v2_format() to detect if agent is already in v2 format (no-op).

    :param agent: Agent record; modified in place with normalized structures.
    :return: List of field names that were removed and must be ``$unset``
        in the database.
    """
    # If already in v2 format, nothing to do
    if _is_v2_format(agent):
        return []

    now = _now()
    fields_to_unset = []

    # We are only dealing with V1 data structures at this point:
    state_value = agent.get("state")
    comment = agent.pop("comment", None)

    # Determine mode value and whether to create a state sub-structure
    mode_value = None
    state_nested = None

    if state_value in (AgentMode.OFFLINE, AgentMode.RESTART):
        mode_value = state_value
        agent.pop("state", None)
        fields_to_unset.append("state")
    elif state_value == AgentMode.MAINTENANCE:
        mode_value = AgentMode.MAINTENANCE
        state_nested = AgentState.WAITING
    elif state_value == AgentState.UNKNOWN:
        mode_value = AgentMode.ONLINE
        state_nested = AgentState.WAITING
    elif state_value:
        # A v1 agent reporting a sub-state implicitly means online.
        mode_value = AgentMode.ONLINE
        state_nested = state_value
    else:
        # No state_value, restore comment to top level if present
        if comment:
            agent["comment"] = comment
        return fields_to_unset

    # Create mode dict with comment if present
    agent["mode"] = {
        "value": mode_value,
        "changed_at": now,
    }
    if comment:
        agent["mode"]["comment"] = comment

    # Create state dict if needed
    if state_nested:
        agent["state"] = {
            "value": state_nested,
            "changed_at": now,
        }

    return fields_to_unset


def _is_v2_format(agent: dict) -> bool:
    """Check if an agent record is in v2 nested format or v1 flat format.

    v2 format: mode/state/commanded_mode fields contain dicts with 'value' key
    v1 format: state field is a string (or mode is a string)

    :param agent: Agent dict from database
    :return: True if v2 format, False if v1 format
    """
    # Check if mode is a dict (v2 nested format)
    if isinstance(agent.get("mode"), dict):
        return True
    # Check if state is a dict (v2 nested format)
    if isinstance(agent.get("state"), dict):
        return True
    # Otherwise it's v1 flat format (state/mode are strings or absent)
    return False


def _reconstruct_v1_from_v2(agent: dict) -> None:
    """Transform v2 nested database format to v1 flat format for output.

    Converts the nested v2 format stored in MongoDB back to the flat v1
    format expected by v1 API clients. Modifies the agent dict in place.

    :param agent: Agent dict in modified in place to flatten if necessary
    """
    # Extract state value from nested structure
    # Only process if data is confirmed to be v2 format
    if _is_v2_format(agent):
        # Extract mode value from nested structure
        mode_value = None
        mode_comment = None
        if "mode" in agent and isinstance(agent["mode"], dict):
            mode_value = agent["mode"].get("value")
            mode_comment = agent["mode"].get("comment")
        agent.pop("mode", None)

        # Check for commanded_mode (admin override)
        commanded_mode_value = None
        commanded_mode_comment = None
        if "commanded_mode" in agent and isinstance(
            agent["commanded_mode"], dict
        ):
            commanded_mode_value = agent["commanded_mode"].get("value")
            commanded_mode_comment = agent["commanded_mode"].get("comment")
        agent.pop("commanded_mode", None)

        # Extract state value from nested structure if present
        # 1. If commanded_mode exists, use it (admin override)
        # 2. Else if mode is not online, send state = mode
        # 3. Else (ONLINE), send state = state (sub-state)
        state_value = None
        if "state" in agent and isinstance(agent["state"], dict):
            state_value = agent["state"].get("value")

        if commanded_mode_value:
            agent["state"] = commanded_mode_value
        elif mode_value != AgentMode.ONLINE.value:
            agent["state"] = mode_value
        else:
            agent["state"] = state_value

        # Extract comment from commanded_mode or mode (both optional)
        agent["comment"] = commanded_mode_comment or mode_comment or ""


# TODO: when `views.py` is updated to use the v2 data format this function
#  can be switched over to the v2 footprint.
def get_agent_info_v1(agent: str) -> dict | None:
    """Return the information for a specified agent, with active job attached.

    Uses a single aggregation pipeline to join the agent with its current
    job document (if any), populating a nested ``job`` object with
    lightweight job data (``job_id``, ``submitted_by``, ``job_queue``,
    ``job_state``, ``job_priority``, ``tags``).

    :param agent: Agent name
    :return: Agent dict, or None if not found
    """
    pipeline = [
        {"$match": {"name": agent}},
        {"$project": {"_id": False, "log": False}},
        *_active_job_pipeline_stages(),
    ]
    results = list(mongo.db.agents.aggregate(pipeline))
    if not results:
        return None

    agent_data = results[0]

    # Promote any v1 flat format data to v2 nested format
    _promote_v1_to_v2(agent_data)

    # TODO: Remove this once v1 web ui is gone, still used by ui (v1)
    _reconstruct_v1_from_v2(agent_data)

    return agent_data


def get_agent_mode_snapshot(agent_name: str) -> tuple[str | None, str | None]:
    """Return the mode an agent last reported and any pending command.

    :param agent_name: Name of the agent.
    :return: ``(reported_mode, commanded_mode)``; each is None when unknown
        or unset.
    """
    agent = mongo.db.agents.find_one(
        {"name": agent_name},
        {"_id": False, "mode": True, "state": True, "commanded_mode": True},
    )
    if not agent:
        return None, None
    _promote_v1_to_v2(agent)
    values = []
    for field in ("mode", "commanded_mode"):
        value = agent.get(field)
        values.append(value.get("value") if isinstance(value, dict) else None)
    return values[0], values[1]


def get_agent_info(agent: str) -> dict | None:
    """Return agent information in v2 nested format for v2 API clients.

    Uses a single aggregation pipeline to join the agent with its current
    job document (if any), populating a nested ``job`` object with
    lightweight job data (``job_id``, ``submitted_by``, ``job_queue``,
    ``job_state``, ``job_priority``, ``tags``).

    :param agent: Agent name
    :return: Agent dict in v2 nested format, or None if not found
    """
    pipeline = [
        {"$match": {"name": agent}},
        {"$project": {"_id": False, "log": False}},
        *_active_job_pipeline_stages(),
    ]
    results = list(mongo.db.agents.aggregate(pipeline))
    if not results:
        return None

    agent_data = results[0]

    # TODO: since we are avoiding write-on-get, we may encounter v1 data for
    #  up to 7 days or until every agent with existing data has written v2 data
    _promote_v1_to_v2(agent_data)

    return agent_data


def set_agent_job(agent_name: str, job_id: str) -> None:
    """Record the job an agent is currently running.

    :param agent_name: Name of the agent.
    :param job_id: ID of the job the agent has been assigned.
    """
    mongo.db.agents.update_one(
        {"name": agent_name},
        {"$set": {"job_id": job_id}},
    )


def claim_agent_jira_ticket(agent_name: str) -> str | None:
    """Reserve the agent's Jira ticket so only one is ever opened.

    The claim is atomic, so when several requests race to open a ticket
    for the same agent, only one of them wins. It is released when the
    agent is back online, or if the ticket could not be created.

    :param agent_name: Name of the agent.
    :return: A token identifying this claim, or None if it was not won.
    """
    token = uuid.uuid4().hex
    result = mongo.db.agents.update_one(
        {"name": agent_name, "jira_ticket": {"$exists": False}},
        {
            "$set": {
                "jira_ticket": {
                    "key": None,
                    "token": token,
                    "created_at": _now(),
                }
            }
        },
    )
    return token if result.modified_count == 1 else None


def set_agent_jira_ticket_key(agent_name: str, token: str, key: str) -> bool:
    """Record the key of the Jira ticket claimed for an agent.

    :param agent_name: Name of the agent.
    :param token: Token returned when the ticket was claimed.
    :param key: Key of the created ticket.
    :return: True if the claim was still current and the key recorded.
    """
    result = mongo.db.agents.update_one(
        {"name": agent_name, "jira_ticket.token": token},
        {"$set": {"jira_ticket.key": key}},
    )
    return result.matched_count == 1


def release_agent_jira_ticket(agent_name: str, token: str) -> None:
    """Drop an agent's Jira ticket claim so a later trigger can retry.

    :param agent_name: Name of the agent.
    :param token: Token returned when the ticket was claimed.
    """
    mongo.db.agents.update_one(
        {"name": agent_name, "jira_ticket.token": token},
        {"$unset": {"jira_ticket": ""}},
    )


def set_agent_commanded_mode_if_unset(
    agent_name: str, mode: str, comment: str, changed_by: str | None
) -> bool:
    """Command an agent to change mode only if no command is pending.

    The check and the update are atomic, so a command issued concurrently
    by someone else is never overwritten.

    :param agent_name: Name of the agent.
    :param mode: The commanded mode value.
    :param comment: Comment to store with the command.
    :param changed_by: Identity of whoever commands the mode.
    :return: True if the command was set.
    """
    updated_at = _now()
    result = mongo.db.agents.update_one(
        {"name": agent_name, "commanded_mode": {"$exists": False}},
        {
            "$set": {
                "commanded_mode": {
                    "value": mode,
                    "comment": comment,
                    "changed_at": updated_at,
                    "changed_by": changed_by,
                },
                "updated_at": updated_at,
            }
        },
    )
    return result.modified_count == 1


def prefix_agent_comment(
    agent_name: str, text: str, ticket_token: str | None = None
) -> None:
    """Add text in front of the comment on an agent's pending command.

    When the agent already acknowledged the command, the text goes on the
    comment of its current mode instead, so it is not lost. The update only
    applies if the comment is unchanged since it was read, so concurrent
    edits are not overwritten.

    :param agent_name: Name of the agent.
    :param text: Text to add, e.g. a Jira ticket key.
    :param ticket_token: If given, only update while this Jira ticket claim
        is still current, i.e. the agent has not been back online since.
    """
    claim = {"jira_ticket.token": ticket_token} if ticket_token else {}
    for field in ("commanded_mode", "mode"):
        for _ in range(PREFIX_COMMENT_ATTEMPTS):
            agent = mongo.db.agents.find_one(
                {
                    "name": agent_name,
                    f"{field}.value": {"$exists": True},
                    **claim,
                },
                {field: True},
            )
            if not agent:
                break
            existing = agent[field].get("comment")
            comment = f"{text}: {existing}" if existing else text
            result = mongo.db.agents.update_one(
                {
                    "name": agent_name,
                    f"{field}.value": agent[field]["value"],
                    f"{field}.comment": existing,
                    **claim,
                },
                {"$set": {f"{field}.comment": comment}},
            )
            if result.matched_count:
                return


def set_agent_commanded_mode(
    agent_name: str, mode: str, comment: str, changed_by: str | None
) -> None:
    """Command an agent to change its operating mode.

    Sets ``commanded_mode`` (the server-to-agent instruction) as a nested
    document with value, timestamps, attribution, and optional comment.
    An empty comment clears any existing comment.

    :param agent_name: Name of the agent.
    :param mode: The commanded mode value.
    :param comment: The admin's comment (empty string to clear).
    :param changed_by: Identity of the admin commanding the mode.
    """
    updated_at = _now()

    # TODO: Remove this once v1 is gone, upgrade any old v1 data first.
    _upgrade_db_agent_v1_to_v2(agent_name)

    # Pre-fetch to determine if mode is actually changing
    existing_doc = mongo.db.agents.find_one({"name": agent_name})
    mode_is_changing = (
        not existing_doc
        or existing_doc.get("commanded_mode", {}).get("value") != mode
    )

    # Build commanded_mode dict with timestamps only if mode is changing
    commanded_mode = {
        "value": mode,
        "comment": comment,
    }

    if mode_is_changing:
        commanded_mode["changed_at"] = updated_at
        commanded_mode["changed_by"] = changed_by
    elif existing_doc:
        # Preserve existing timestamps if mode unchanged
        if "changed_at" in existing_doc.get("commanded_mode", {}):
            commanded_mode["changed_at"] = existing_doc["commanded_mode"][
                "changed_at"
            ]
        if "changed_by" in existing_doc.get("commanded_mode", {}):
            commanded_mode["changed_by"] = existing_doc["commanded_mode"][
                "changed_by"
            ]

    mongo.db.agents.update_one(
        {"name": agent_name},
        {
            "$set": {
                "commanded_mode": commanded_mode,
                "updated_at": updated_at,
            }
        },
        upsert=True,
    )


def clear_agent_job(job_id: str) -> int:
    """Unset job_id on whichever agent was running the given job.

    Called when a job reaches a terminal state so the agent record no longer
    shows a stale job_id.

    :param job_id: ID of the job that has completed or been cancelled.
    """
    response = mongo.db.agents.update_one(
        {"job_id": job_id},
        {"$unset": {"job_id": ""}},
    )
    return response.modified_count


def queue_exists(queue: str) -> bool:
    """Validate the existance of a queue.

    :param queue: Name of the queue to validate.
    :return: True if exists, False otherwise.
    """
    return mongo.db.agents.find_one({"queues": queue}) is not None


def get_restricted_queues() -> set[str]:
    """Return a set of all restricted queues."""
    restricted_queues = mongo.db.restricted_queues.distinct("queue_name")
    return set(restricted_queues)


def get_restricted_queues_owners() -> dict[str, list[str]]:
    """Return a mapping of restricted queues and its permitted client IDs."""
    docs = mongo.db.client_permissions.find(
        {}, {"_id": False, "allowed_queues": True, "client_id": True}
    )
    queue_to_clients = {}
    for doc in docs:
        client_id = doc["client_id"]
        for queue_name in doc.get("allowed_queues", []):
            queue_to_clients.setdefault(queue_name, []).append(client_id)
    return queue_to_clients


# TODO: when `views.py` is updated to use the v2 data format this function
#  can be switched over to the v2 footprint.
def get_agents(queue: str | None = None) -> list[dict]:
    """Return a list of agents with active job info attached.

    This is a wrapper for the UI views which need v2 nested format
    (mode/state/commanded_mode structure).
    """
    return get_agents_v2(queue)


def get_agents_v1(queue: str | None = None) -> list[dict]:
    """Return a list of agents in v1 flat format for v1 API clients.

    Retrieves all agents and applies appropriate transformation based on
    whether each agent's data is in v1 flat format or v2 nested format.

    Uses a single aggregation pipeline to join each agent with its
    current job document (if any), populating a nested ``job`` object
    with lightweight job data (``job_id``, ``submitted_by``,
    ``job_queue``, ``job_state``, ``job_priority``, ``tags``).

    :param queue: If provided, filter agents to those listening on this
        queue.

    :returns: List of agent dicts in v1 flat format, each with a ``job``
        field (or ``None`` when the agent has no active job).
    """
    match_stage = (
        {"$match": {"queues": {"$in": [queue]}}} if queue else {"$match": {}}
    )
    pipeline = [
        match_stage,
        {"$project": {"_id": False, "log": False}},
        *_active_job_pipeline_stages(),
    ]
    agents = list(mongo.db.agents.aggregate(pipeline))

    # TODO: Remove this once the web views are updated to support v2
    for agent in agents:
        _reconstruct_v1_from_v2(agent)

    return agents


def get_agents_v2(queue: str | None = None) -> list[dict]:
    """Return a list of agents in v2 nested format for v2 API clients.

    Retrieves all agents and applies appropriate transformation based on
    whether each agent's data is in v1 flat format or v2 nested format.

    Uses a single aggregation pipeline to join each agent with its
    current job document (if any), populating a nested ``job`` object
    with lightweight job data (``job_id``, ``submitted_by``,
    ``job_queue``, ``job_state``, ``job_priority``, ``tags``).

    :param queue: If provided, filter agents to those listening on this
        queue.
    :returns: List of agent dicts in v2 nested format, each with a ``job``
        field (or ``None`` when the agent has no active job).
    """
    match_stage = (
        {"$match": {"queues": {"$in": [queue]}}} if queue else {"$match": {}}
    )
    pipeline = [
        match_stage,
        {"$project": {"_id": False, "log": False}},
        *_active_job_pipeline_stages(),
    ]
    agents = list(mongo.db.agents.aggregate(pipeline))

    # TODO: remove this when v1 data no longer needs to be supported
    for agent in agents:
        # Normalize legacy v1 format to v2 if needed (no-op if already v2 fmt)
        _promote_v1_to_v2(agent)

    return agents


def add_restricted_queue(queue: str, client_id: str):
    """Add a restricted queue for a client.

    :param queue: Name of the queue to add to restricted_queue collection.
    :param client_id: The client ID to grant access to the queue
        (added to allowed_queues).
    """
    mongo.db.restricted_queues.update_one(
        {"queue_name": queue}, {"$set": {"queue_name": queue}}, upsert=True
    )
    mongo.db.client_permissions.update_one(
        {"client_id": client_id},
        {"$addToSet": {"allowed_queues": queue}},
    )


def delete_restricted_queue(queue: str, client_id: str):
    """Delete a restricted queue for a client.

    :param queue: Name of the queue to delete from restricted_queue collection.
    :param client_id: The client ID whose access to the queue will be revoked.
    """
    mongo.db.restricted_queues.delete_one({"queue_name": queue})

    mongo.db.client_permissions.update_one(
        {"client_id": client_id}, {"$pull": {"allowed_queues": queue}}
    )


def check_client_exists(client_id: str) -> bool:
    """Check if client id exists in client_permissions."""
    return (
        mongo.db.client_permissions.count_documents(
            {"client_id": client_id}, limit=1
        )
        != 0
    )


def get_client_permissions(client_id: str) -> dict:
    """Retrieve the client permissions for a specific user.

    :param client_id: User to retrieve permissions from.
    :return: Dictionary with the permissions for the user.
    """
    return (
        mongo.db.client_permissions.find_one(
            {"client_id": client_id}, {"_id": False}
        )
        or {}
    )


def get_client_permissions_by_sub(sub: str) -> dict:
    """Retrieve client permissions for an OIDC subject.

    :param sub: OIDC subject identifier.
    :return: Dictionary with the permissions for the subject.
    """
    return (
        mongo.db.client_permissions.find_one({"sub": sub}, {"_id": False})
        or {}
    )


def get_all_client_permissions() -> list[dict]:
    """Retrieve a list of all client permissions known; will return the
    permissions from all users.

    :return: List of dictionaries with the permissions for all users.
    """
    return list(mongo.db.client_permissions.find({}, {"_id": False}))


def create_or_update_client_permissions(
    client_id: str, client_permissions: dict
) -> None:
    """Create or update client_id with specified permissions.

    :param client_id: client_id to set permissions
    :param client_permissions: Permissions to set to client_id.
    """
    mongo.db.client_permissions.update_one(
        {"client_id": client_id}, {"$set": client_permissions}, upsert=True
    )


def delete_client_permissions(client_id: str) -> None:
    """Delete a client_permissions entry with given client_id.

    :param client_id: client_id to delete
    """
    mongo.db.client_permissions.delete_one({"client_id": client_id})


def add_refresh_token(data: dict) -> None:
    """Create a new refresh_token for a client_id.

    :param data: refresh_token along with its client_id.
    """
    mongo.db.refresh_tokens.insert_one(data)


def get_refresh_token(
    client_id: str | None = None,
) -> dict | list[dict] | None:
    """Retrieve refresh tokens for a specified client_id.

    If no client_id is specified, will return the refresh tokens from
    all client_ids.

    Returns None if no token is found for the specified client_id.

    :param client_id: The client ID to search for.
    """
    if client_id:
        return mongo.db.refresh_tokens.find_one(
            {"client_id": client_id}, {"_id": False}
        )
    else:
        return list(mongo.db.refresh_tokens.find({}, {"_id": False}))


def get_refresh_token_by_token(token: str) -> dict | None:
    """
    Retrieve a refresh token entry using the refresh token string itself.

    :param token: The refresh token string to search for.

    :return: Dictionary with refresh token data, or None if not found.
    """
    return mongo.db.refresh_tokens.find_one({"refresh_token": token})


def edit_refresh_token(token: str, update_fields: dict) -> None:
    """Update refresh token with specified fields.

    :param token: The refresh token to update.
    :param update_fields: Dictionary of fields to update.
    """
    mongo.db.refresh_tokens.update_one(
        {"refresh_token": token}, {"$set": update_fields}
    )


def delete_refresh_token(token: str) -> None:
    """Delete a refresh token entry.

    :param token: The refresh token to delete.
    """
    mongo.db.refresh_tokens.delete_one({"refresh_token": token})


def register_oidc_client(userinfo: dict) -> None:
    """Register or update an OIDC user in client_permissions.

    This uses the OIDC subject identifier (sub) as the primary identity anchor,
    but uses email as the client_id as human readable identifier for permission
    lookups.

    :param userinfo: User information dict from the OIDC id_token.
    """
    sub, email, name = (
        userinfo["sub"],
        userinfo.get("email", ""),
        userinfo.get("name", ""),
    )
    now = datetime.now(timezone.utc)

    # Update or insert the OIDC user in client_permissions
    # This uses the sub as the unique identifier but uses email as client_id
    mongo.db.client_permissions.update_one(
        {"sub": sub},
        {
            "$set": {
                "client_id": email,
                "email": email,
                "name": name,
                "last_login": now,
            },
            "$setOnInsert": {
                "sub": sub,
                "role": ServerRoles.CONTRIBUTOR,
                "created_at": now,
            },
        },
        upsert=True,
    )


def search_jobs_by_pipeline(pipeline: list[dict]) -> list[dict]:
    """Run an aggregation pipeline on the jobs collection.

    :param pipeline: MongoDB aggregation pipeline.
    :returns: List of matching job documents.
    """
    return list(mongo.db.jobs.aggregate(pipeline))


def get_advertised_queues() -> list[dict]:
    """Return all advertised queues with name and description."""
    return list(
        mongo.db.queues.find(
            {}, projection={"_id": False, "name": True, "description": True}
        )
    )


def upsert_queue(name: str, description: str, timestamp: datetime) -> None:
    """Insert or update an advertised queue entry.

    :param name: Queue name.
    :param description: Queue description.
    :param timestamp: Timestamp of the update.
    """
    mongo.db.queues.update_one(
        {"name": name},
        {"$set": {"description": description, "updated_at": timestamp}},
        upsert=True,
    )


def get_queue_images(queue: str) -> dict | None:
    """Return the images data for a given queue.

    :param queue: Name of the queue.
    :returns: Dictionary containing the queue's images field, or None if the
        queue does not exist.
    """
    return mongo.db.queues.find_one(
        {"name": queue}, {"_id": False, "images": True}
    )


def set_queue_images(queue: str, image_data: dict) -> None:
    """Set the images for a given queue.

    :param queue: Queue name.
    :param image_data: Dict of image_name to provision_data mappings.
    """
    mongo.db.queues.update_one(
        {"name": queue},
        {"$set": {"images": image_data}},
        upsert=True,
    )


def _upgrade_db_agent_v1_to_v2(agent_name):
    agent_data = mongo.db.agents.find_one({"name": agent_name}, {"_id": False})
    if agent_data and not _is_v2_format(agent_data):
        fields_to_unset = _promote_v1_to_v2(agent_data)
        update = {"$set": agent_data}
        if fields_to_unset:
            update["$unset"] = dict.fromkeys(fields_to_unset, "")
        mongo.db.agents.update_one(
            {"name": agent_name},
            update,
            upsert=False,
        )


def upsert_agent_document(
    agent_name: str,
    data: dict,
    log: list[str],
    *,
    upsert: bool = True,
    unset: list[str] | None = None,
    changed_by: str | None = None,
) -> None:
    """Insert or update an agent record.

    Accepts both:
    - v2 database format (nested mode/state dicts)
    - v1 flat format (state string only)

    Uses aggregation pipeline with $cond to atomically update mode/state
    timestamps only when their values actually change.

    For v2 callers from API: Already converted to nested dicts by API layer.
    For v1 callers from API: Flat state string; v1->v2 promotion is automatic.
    For tests: Can call with either format.

    :param agent_name: Name of the agent.
    :param data: Agent data - v2 nested format (mode/state dicts) or v1
        flat format (state string).
    :param log: Log lines to push (kept to last 100).
    :param upsert: Whether to create the record when it does not exist.
    :param unset: Fields to unset in database.
    :param changed_by: Identity of the admin for commanded_mode
        operations (v2 only).
    """
    # Ensure unset is a list
    if unset is None:
        unset = []

    # TODO: remove the v1 reshaping once it's no longer needed
    #  Promote incoming v1 data to v2 format as necessary
    incoming_unset = _promote_v1_to_v2(data)
    if incoming_unset:
        unset = unset + incoming_unset

    # TODO: remove the latent db data upgrade from v1 once no longer needed.
    #  Read and if necessary re-write v1 data as v2 before continuing edits.
    _upgrade_db_agent_v1_to_v2(agent_name)

    updated_at = data.get("updated_at") or _now()

    reported_mode = None
    if "mode" in data:
        reported_mode = data["mode"]["value"]

    # Extract values for mode/commanded_mode logic
    current_mode = None
    commanded_mode = None
    if existing_agent := (mongo.db.agents.find_one({"name": agent_name})):
        current_mode = existing_agent.get("mode", {}).get("value")
        # The next prescribed mode value will be exactly what it is unless
        # other conditions exist to change that.
        commanded_mode = existing_agent.get("commanded_mode", {}).get("value")

    # Considerations:
    #  - If the commanded mode equals the reported mode, clear the commanded
    #    mode (agent acked the command).
    #  - If the agent is reporting mode=RESTART, preserve the current
    #    mode as the restoration target (unless a command is pending).
    #  - Otherwise, retain any pending commanded mode for next cycle.

    # Agent adopted the commanded mode; clear the command
    acknowledged = (
        reported_mode
        and commanded_mode
        and reported_mode == commanded_mode
        and commanded_mode != AgentMode.RESTART.value
    )

    # Agent is restarting; preserve restoration target, favor exiting command
    # if the command has not yet been ack'ed.
    restore_target = None
    if (
        reported_mode == AgentMode.RESTART.value
        and current_mode
        and commanded_mode in (None, AgentMode.RESTART.value)
    ):
        restore_target = {
            "value": current_mode,
            "changed_at": updated_at,
            "changed_by": changed_by,
        }

    # Build set_fields for the aggregation pipeline, handling mode and state
    # specially for conditional timestamp updates.
    set_fields = {}

    for key, value in data.items():
        if key not in {"mode", "state"}:
            set_fields[key] = value

    # Handle mode with conditional changed_at timestamp
    if "mode" in data and isinstance(data["mode"], dict):
        mode_is_changing = {"$ne": ["$mode.value", data["mode"].get("value")]}
        set_fields["mode"] = {
            "value": data["mode"]["value"],
            "changed_at": {
                "$cond": [
                    mode_is_changing,
                    updated_at,
                    {"$ifNull": ["$mode.changed_at", updated_at]},
                ]
            },
            "changed_by": {
                "$cond": [
                    mode_is_changing,
                    changed_by,
                    {"$ifNull": ["$mode.changed_by", changed_by]},
                ]
            },
        }
        # Preserve other fields that may exist (comment, changed_by, etc)
        for key in {"comment"}:
            if key in data["mode"]:
                set_fields["mode"][key] = data["mode"][key]

    # Handle state with conditional changed_at timestamp
    if "state" in data and isinstance(data["state"], dict):
        state_is_changing = {
            "$ne": ["$state.value", data["state"].get("value")]
        }
        set_fields["state"] = {
            "value": data["state"]["value"],
            "changed_at": {
                "$cond": [
                    state_is_changing,
                    updated_at,
                    {"$ifNull": ["$state.changed_at", updated_at]},
                ]
            },
        }

    # The Jira ticket claim lasts until the agent is back online. A busy
    # agent keeps reporting online until its job ends, so a pending
    # maintenance command keeps the claim. It is checked at write time,
    # so a maintenance command issued since the read keeps its claim.
    if reported_mode == AgentMode.ONLINE.value:
        mongo.db.agents.update_one(
            {
                "name": agent_name,
                "commanded_mode.value": {"$ne": AgentMode.MAINTENANCE.value},
            },
            {"$unset": {"jira_ticket": ""}},
        )

    # Build aggregation pipeline for mode/state conditional updates
    pipeline = [{"$set": set_fields}]

    mongo.db.agents.update_one(
        {"name": agent_name},
        pipeline,
        upsert=upsert,
    )

    # Handle unset separately (mongomock doesn't support $unset in pipelines)
    if unset:
        mongo.db.agents.update_one(
            {"name": agent_name},
            {"$unset": dict.fromkeys(unset, "")},
        )

    # The commanded mode may have changed since it was read, e.g. an agent
    # marked as broken, so only touch it if it is still the one read.
    if acknowledged:
        mongo.db.agents.update_one(
            {"name": agent_name, "commanded_mode.value": commanded_mode},
            {"$unset": {"commanded_mode": ""}},
        )
    if restore_target:
        mongo.db.agents.update_one(
            {
                "name": agent_name,
                "$or": [
                    {"commanded_mode": {"$exists": False}},
                    {"commanded_mode.value": AgentMode.RESTART.value},
                ],
            },
            {"$set": {"commanded_mode": restore_target}},
        )

    # Handle log separately using dict-based $push (not pipeline-compatible)
    if log:
        mongo.db.agents.update_one(
            {"name": agent_name},
            {"$push": {"log": {"$each": log, "$slice": -100}}},
        )


def get_waiting_jobs_in_queue(queue: str) -> list[dict]:
    """Return waiting jobs in a queue sorted by priority descending.

    :param queue: Queue name.
    :returns: List of dicts with job_id field.
    """
    return list(
        mongo.db.jobs.find(
            {"job_data.job_queue": queue, "result_data.job_state": "waiting"},
            {"job_id": 1},
            sort=[("job_priority", -1)],
        )
    )


def get_queue_document(queue_name: str) -> dict | None:
    """Return a queue document by name.

    :param queue_name: Name of the queue.
    :returns: Queue document or None if not found.
    """
    return mongo.db.queues.find_one({"name": queue_name})


def get_all_jobs_sorted() -> list[dict]:
    """Return full job documents sorted by creation time, newest first.

    :returns: List of full job documents, sorted by created_at descending.
    """
    return list(mongo.db.jobs.find(sort=[("created_at", -1)]))


def get_job_document(job_id: str) -> dict | None:
    """Return the full stored job document for a given job ID.

    Includes the submitted job data, submitter, and results such as
    ``result_data``, ``agent_id``, ``job_priority``, and timestamps.
    Does NOT include logs.

    :param job_id: UUID string of the job.
    :returns: Full job document or None if not found.
    """
    return mongo.db.jobs.find_one({"job_id": job_id}, {"_id": False})


def get_all_agent_queue_names() -> set[str]:
    """Return a set of all queue names reported by agents."""
    agent_data = mongo.db.agents.find({}, {"_id": 0, "queues": 1})
    return {queue for agent in agent_data for queue in agent.get("queues", [])}


def get_active_jobs_in_queue(queue_name: str) -> list[dict]:
    """Return incomplete (active) jobs in a specified queue.

    :param queue_name: Name of the queue.
    :returns: List of job documents.
    """
    return list(
        mongo.db.jobs.find(
            {
                "job_data.job_queue": queue_name,
                "result_data.job_state": {
                    "$nin": ["complete", "completed", "cancelled"]
                },
            }
        )
    )


def get_job_results(job_id: str):
    """Retrieve results for a specific job id."""
    return mongo.db.jobs.find_one(
        {"job_id": job_id},
        {"result_data": True, "_id": False},
    )


def get_job_log(job_id: str, log_type: LogType, phase: TestPhase) -> str:
    """Return the combined log of one type for a phase of a job.

    :param job_id: The job ID.
    :param log_type: The type of log, e.g. standard output.
    :param phase: The test phase the log belongs to.
    :return: The log text, empty if there is none.
    """
    return MongoLogHandler(mongo).retrieve_logs(job_id, log_type, phase)[
        "log_data"
    ]


def update_job_results(job_id: str, json_data: dict) -> dict:
    """Update results for a job and return the previous `result_data`.

    State timestamps and event detection use the same atomic update.

    :param job_id: The job ID to update results for.
    :param json_data: The result data to store (not modified).
    :return: The previous `result_data` dict, or an empty dict.
    """
    # Direct callers do not benefit from ResultPost schema validation.
    job_state = json_data.get("job_state")
    if job_state is not None and not isinstance(job_state, str):
        raise TypeError(
            f"job_state must be a string, got {type(job_state).__name__}"
        )
    # Defense in depth: strip any client-supplied job_state_changed_at so the
    # server-managed timestamp always wins even if the API schema is relaxed.
    # Pipeline values must be literal, including nested client data.
    set_fields = {
        f"result_data.{key}": {"$literal": value}
        for key, value in json_data.items()
        if key not in {"job_state", "job_state_changed_at"}
    }

    if job_state is not None:
        # Both expressions see the old document in this single $set stage.
        set_fields["result_data.job_state_changed_at"] = {
            "$cond": [
                {
                    "$ne": [
                        {"$ifNull": ["$result_data.job_state", None]},
                        {"$literal": job_state},
                    ]
                },
                {"$literal": _now()},
                "$result_data.job_state_changed_at",
            ]
        }
        set_fields["result_data.job_state"] = {"$literal": job_state}

    if not set_fields:
        return (get_job_results(job_id) or {}).get("result_data", {})

    # Return the exact pre-image for event detection, even on repeated states.
    previous_doc = mongo.db.jobs.find_one_and_update(
        {"job_id": job_id},
        [{"$set": set_fields}],
        projection={"result_data": True, "_id": False},
        return_document=ReturnDocument.BEFORE,
    )

    # Additionally, because the job_data may reflect that the job is now done,
    # we need to disassociate the agent from the job if the job is done.
    # Note: this checks the *submitted* state, not what was persisted, so
    # posting a terminal state clears the agent even if the job was already
    # in that terminal state (idempotent, matches prior behavior).
    terminal_states = {"complete", "completed", "cancelled"}
    if job_state in terminal_states:
        clear_agent_job(job_id)

    return (previous_doc or {}).get("result_data", {})


def job_exists(job_id: str) -> bool:
    """Validate job exists on database.

    :param job_id: The job ID to check.
    :return: True if the job exists, False otherwise.
    """
    return (
        mongo.db.jobs.find_one({"job_id": job_id}, {"_id": True}) is not None
    )


def add_oidc_device_code(device_code: str, request_id: str, expires_in: int):
    """Add OIDC device code to the database with an expiration time.

    :param device_code: The OIDC device code to store.
    :param request_id: The unique request ID associated with the device code.
    :param expires_in: The number of seconds until the device code expires.
    """
    mongo.db.device_codes.insert_one(
        {
            "device_code": device_code,
            "request_id": request_id,
            "expires_at": (
                datetime.now(timezone.utc) + timedelta(seconds=expires_in)
            ),
        }
    )


def get_oidc_device_code(request_id: str) -> str | None:
    """Retrieve the OIDC device code associated with a request ID.

    :param request_id: The unique request ID to search for.
    :return: The OIDC device code if found, or None if not found.
    """
    result = mongo.db.device_codes.find_one(
        {"request_id": request_id}, {"_id": False, "device_code": True}
    )
    return result["device_code"] if result else None


def delete_oidc_device_code(request_id: str) -> None:
    """Delete the OIDC device code associated with a request ID.

    while the TTL index will automatically remove expired device codes,
    we need to ensure device code removal after successful authentication.

    :param request_id: The unique request ID to delete.
    """
    mongo.db.device_codes.delete_one({"request_id": request_id})


def update_agent_provision_log(agent_name, json_data) -> bool:
    """Update provision logs for the agent.

    :param agent_name: The name of the agent.
    :param json_data: The data to update.
    :return: True if the update was successful, False otherwise.
    """
    agent_record = {}

    # timestamp this agent record and provision log entry
    timestamp = datetime.now(timezone.utc)
    agent_record["updated_at"] = json_data["timestamp"] = timestamp

    # Look up the submitted_by from the job so it can be displayed in the
    # provision history table.
    job = mongo.db.jobs.find_one(
        {"job_id": json_data["job_id"]},
        {"submitted_by": 1, "_id": 0},
    )
    json_data["submitted_by"] = job.get("submitted_by") if job else None

    update_operation = {
        "$set": json_data,
        "$push": {
            "provision_log": {
                "$each": [json_data],
                "$slice": -PROVISION_LOG_LIMIT,
            },
        },
    }
    mongo.db.provision_logs.update_one(
        {"name": agent_name},
        update_operation,
        upsert=True,
    )
    agent = mongo.db.agents.find_one(
        {"name": agent_name},
        {"provision_streak_type": 1, "provision_streak_count": 1},
    )

    found = False
    if agent:
        prev_provision_streak_type = agent.get("provision_streak_type", "")
        prev_provision_streak_count = agent.get("provision_streak_count", 0)

        agent["provision_streak_type"] = (
            "fail" if json_data["exit_code"] != 0 else "pass"
        )
        if agent["provision_streak_type"] == prev_provision_streak_type:
            agent["provision_streak_count"] = prev_provision_streak_count + 1
        else:
            agent["provision_streak_count"] = 1
        mongo.db.agents.update_one({"name": agent_name}, {"$set": agent})
        found = True
    return found


@mongo_best_effort
def add_job_event(job_id: str, event: dict) -> None:
    """Add an event to the job events collection.

    Events are appended in natural insertion order (oldest first).
    This is done on best effort basis to not block core logic.

    :param job_id: The ID of the job.
    :param event: The event data to add.
    """
    mongo.db.jobs_events.update_one(
        {"job_id": job_id},
        {
            "$push": {"events": event},
            "$set": {"updated_at": datetime.now(timezone.utc)},
        },
        upsert=True,
    )


def get_job_events(job_id: str) -> list[dict]:
    """Retrieve events for a specific job id.

    :param job_id: The ID of the job.
    :return: List of events for the job, or an empty list if none exist.
    """
    result = mongo.db.jobs_events.find_one(
        {"job_id": job_id}, {"_id": False, "events": True}
    )
    return result.get("events", []) if result else []


@mongo_best_effort
def add_job_statistics(job_id: str, statistics: dict) -> None:
    """Add statistics to the ``job_statistics`` collection.

    The inserted document remains a flat document that can later
    be grouped or aggregated as needed. The ``statistics`` parameter is
    defined by the caller for flexibility. This is done on best effort basis
    to not block core logic. This also mutates the ``statistics`` dict to
    remove any immutable fields that are only meant to be set on insert.

    :param job_id: The ID of the job.
    :param statistics: Statistics to add for the specified job.
    """
    update_fields = {}
    on_insert_fields = {
        key: statistics.pop(key)
        for key in _STATS_IMMUTABLE_FIELDS
        if key in statistics
    }

    if on_insert_fields:
        update_fields["$setOnInsert"] = on_insert_fields

    # Any additional statistic should be set on the document.
    # This allows flexibility for the caller to set any other valuable
    # statistics using job_id as the primary key.
    if statistics:
        update_fields["$set"] = statistics

    if not update_fields:
        return  # Nothing to write to DB

    mongo.db.job_statistics.update_one(
        {"job_id": job_id},
        update_fields,
        upsert=True,
    )


def get_job_statistics_totals(
    group_by: str,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    queues: list[str] | None = None,
    submitters: list[str] | None = None,
) -> list[dict]:
    """Total job counts grouped by the given dimension.

    :param group_by: The dimension to group by.
    :param start_at: Optional start datetime for filtering, assumed to be
        a naive UTC datetime (matching how ``created_at`` is stored).
    :param end_at: Optional end datetime for filtering, assumed to be
        a naive UTC datetime (matching how ``created_at`` is stored).
    :param queues: Optional list of queue names for filtering.
    :param submitters: Optional list of submitters for filtering.
    :return: List of dictionaries with keys 'key' and 'count'.
    """
    group_field = _validate_group_by(group_by)
    pipeline = [
        {"$match": _statistics_match(start_at, end_at, queues, submitters)},
        {"$group": {"_id": group_field, "count": {"$sum": 1}}},
        {"$sort": {"count": -1, "_id": 1}},
    ]
    return [
        {"key": doc["_id"], "count": doc["count"]}
        for doc in mongo.db.job_statistics.aggregate(pipeline)
    ]


def get_job_statistics_daily(
    group_by: str,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    queues: list[str] | None = None,
    submitters: list[str] | None = None,
) -> list[dict]:
    """Per-day job counts grouped by the given dimension.

    :param group_by: The dimension to group by.
    :param start_at: Optional start datetime for filtering, assumed to be
        a naive UTC datetime (matching how ``created_at`` is stored).
    :param end_at: Optional end datetime for filtering, assumed to be
        a naive UTC datetime (matching how ``created_at`` is stored).
    :param queues: Optional list of queue names for filtering.
    :param submitters: Optional list of submitters for filtering.
    :return: List of dictionaries with keys 'date', 'key', and 'count'.
    """
    group_field = _validate_group_by(group_by)
    pipeline = [
        {"$match": _statistics_match(start_at, end_at, queues, submitters)},
        {
            "$group": {
                "_id": {
                    "date": {
                        "$dateToString": {
                            "format": "%Y-%m-%d",
                            "date": "$created_at",
                        }
                    },
                    "key": group_field,
                },
                "count": {"$sum": 1},
            }
        },
        {"$sort": {"_id.date": 1, "_id.key": 1}},
    ]
    return [
        {
            "date": doc["_id"]["date"],
            "key": doc["_id"]["key"],
            "count": doc["count"],
        }
        for doc in mongo.db.job_statistics.aggregate(pipeline)
    ]
