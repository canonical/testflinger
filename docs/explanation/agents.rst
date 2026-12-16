.. _explain_agents:

Testflinger Agents
==================

Introduction
--------------

The Testflinger agent is a per-machine service that runs on an agent host
system. The agent is configured with a set of :doc:`queues <queues>` for which
it knows how to run jobs. When it is not running a job, the agent:

   * Asks the server for a job to run from the list of configured :doc:`queues <queues>`
   * Dispatches the device connector to execute each :doc:`phase <../reference/test-phases>` of the job against the device under test (DUT)
   * Reports the results of the job back to the server
   * Uploads artifacts (if any) saved from the job to the server

You can see a list of agents in the Testflinger web interface by clicking on the
"Agents" link in the top navigation bar or by using the ``list-agents``
subcommand of the testflinger CLI. For more information, see :ref:`listing_agents`.

Communication with the Server
------------------------------

The agent communicates with the server using a REST API. The agent polls the
server for jobs to run at a configurable interval. When a job is found, the agent
downloads the job and any associated artifacts and begins running the job. When
the job is complete, the agent uploads the results and any artifacts to the server.

The server does not push jobs to the agent, and never needs to initiate a connection
to the agent. This makes it easy to run agents behind firewalls or in other
network configurations where the agent cannot be directly reached by the server.
However, it also means that the server has no way of knowing if an agent has gone
away forever if it stops checking in. If this happens, the server will continue to
show the agent in the "Agents" list, but it's important to pay attention to the
timestamp for when the agent was last updated.  This timestamp will continue to
be updated even if the agent is offline as long as the agent is still running and
able to communicate with the server. If an agent has not checked in after 7 days,
it will automatically be removed from the database and will no longer appear in
the "Agents" list.

Agent Host Charms vs Agents
-----------------------------

Administrators of a Testflinger setup must understand the difference between an
Agent and the Agent Host Charms. The Agent Host Charm is managed within a Juju
environment is responsible for running the Agent itself.

Agent Host
----------

The host machine on which the Agent Host Charm and thus the Agent run on. This
is different than the machine which the Agent's device connector will manage.

Agent Host Administration
----------------------------

Agent Host Administration is the concept of managing the running agent charms
on the agent's host machine via Juju. For guidance on how to manage running
agent host charms, see :ref:`howto-manage-agent-host`.

Agent Administration
--------------------

To manage a running agent a Testflinger administrative user can communicate with
the Testflinger server to tell the Agent to go ``offline``, ``online``, or into
``maintenance`` mode. See :ref:`howto-manage-agent`

A user logged in to the web UI with the ``admin``, ``manager`` or
``contributor`` role can also report a broken agent with the
**Mark as Broken** button on its page. The button is hidden while the agent is in,
or has been commanded into, ``maintenance``. The dialog lists up to the 10 most
recent provision failures from the last 7 days and asks for a description of
the issue. On submit, the server commands the agent into ``maintenance``: it
stops taking new jobs, and a job that is already running completes first. If
the server has Jira settings and the agent has ``jira_space``, a Jira ticket is
created as described in `Agent Operating Modes`_, with the description and
the listed failures. An administrator brings the agent back by setting it to
``online`` with **Change Agent Mode** on the same page.

The same report can be made from the command line with
``testflinger-cli mark-broken <agent_name> --description "..."`` (see
:doc:`../how-to/mark-agent-broken`), or through the
``POST /v2/agents/<agent_name>/broken`` API endpoint, which requires the same
roles (see :ref:`api-roles`). If the server does not use OIDC
authentication, callers without credentials are treated as contributors.
``GET /v2/agents/<agent_name>/broken`` shows what such a report would do in
Jira without changing anything.


Agent Operating Modes
---------------------

The agent starts up as ``online`` and will stay ``online`` unless there is a
recurring problem while trying to bring the target machine up. If an agent puts
itself ``offline`` the status comment will look like this:

- Set to offline by agent. Recovery failed during job '<job_id>' execution."

Testflinger administrators can also change the status of running agents via the
command line to either ``offline`` or ``maintenance``. See :ref:`howto-manage-agent`
for more details.

If an agent with ``jira_space`` configured (see :doc:`../reference/testflinger-agent-conf`)
reports ``maintenance`` through the v2 agent API, and no mode was already
commanded, the server commands the agent to stay in ``maintenance`` and creates
a Jira ticket in that space. If the agent was running a job, the ticket links to
it and has the job queue and provision data (``job_definition.yaml``) and the
provision output (``provision-output.log``) attached; the Jira user needs
permission to create attachments. Once the ticket exists, its key is shown on the
agent and added in front of the agent's comment; if it can't be created, the
comment says so instead. Only one ticket is opened until the agent is back
``online``; going ``offline`` or restarting keeps the ticket. Agents without ``jira_space``, or servers without Jira
settings, keep the existing behavior.

The server also limits consecutive provision failures. The limit is set by
the server charm's ``max_provision_failures`` option (default 10); setting it
to 0 disables the limit. When an agent reaches the limit of provision failures
in a row, and no mode was already commanded, the server commands the agent
into ``maintenance`` with a comment explaining that the provision failure
limit was exceeded. This happens even without Jira
settings. If ``jira_space`` is configured, a Jira ticket is also created in the
same way as above. The agent stays in ``maintenance`` until an admin changes
its mode. A successful provision resets the count.

        Agent states follow the job execution phase order:
        - waiting: idle, ready for jobs
        - setup, provision, firmware_update, test, allocate, reserve: running job phases
        - offline, maintenance: offline states
