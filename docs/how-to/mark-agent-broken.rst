.. _mark-agent-broken:

Mark an agent as broken
=======================

If an agent cannot run jobs correctly, any authenticated user with the
``contributor``, ``manager`` or ``admin`` role can report it as broken (see
:doc:`authentication` and :ref:`api-roles`). This
is the command-line equivalent of the **Mark as Broken** button in the web UI,
described in :doc:`Testflinger Agents <../explanation/agents>`.

Run Testflinger CLI with the ``mark-broken`` argument, the agent name and a
description of the problem (at most 2000 characters):

.. code-block:: shell

    $ testflinger-cli mark-broken <agent_name> --description "Fails to boot after provisioning"

Before marking the agent, the CLI shows whether a Jira ticket will be opened
and in which Jira space, then asks for confirmation; use ``--yes`` (``-y``)
to skip this. ``--yes`` is required when the CLI is not run from an
interactive terminal, such as in a script. ``--description`` can be shortened
to ``-d``. The server then commands the agent into ``maintenance``: the agent
stops taking new jobs, and a job that is already running completes first. If
the server has Jira configured and the agent has a Jira space, a Jira ticket is
opened with your description and the agent's recent provision failures. The
CLI reports whether a ticket is being created or why it was not. Use ``--json``
to print the server response instead.

If the agent already has an open maintenance ticket, no new ticket is
created; the CLI shows the existing ticket so you can add your details there.

The command fails if the agent does not exist, is already in
``maintenance``, or has a pending mode change that it has not applied yet;
in the last case, try again once the agent has applied it. An administrator
brings the agent back by setting it to ``online``; see
:ref:`handling-agent-status`.
