Mark an agent as broken
=======================

If an agent cannot run jobs correctly, any authenticated user with the
``contributor``, ``manager`` or ``admin`` role can report it as broken. This
is the command-line equivalent of the **Mark as Broken** button in the web UI,
described in :doc:`Testflinger Agents <../explanation/agents>`.

Run Testflinger CLI with the ``mark-broken`` argument, the agent name and a
description of the problem (at most 2000 characters):

.. code-block:: shell

    $ testflinger-cli mark-broken <agent_name> --description "Fails to boot after provisioning"

Before marking the agent, the CLI shows whether a Jira ticket will be opened
and in which Jira space, then asks for confirmation; use ``--yes`` to skip
this. The server then commands the agent into ``maintenance``: the agent
stops taking new jobs, and a job that is already running completes first. If
the server has Jira configured and the agent has a Jira space, a Jira ticket is
opened with your description and the agent's recent provision failures. The
CLI reports whether a ticket is being created or why it was not. Use ``--json``
to print the server response instead.

The command fails if the agent does not exist or is already in
``maintenance``. An administrator brings the agent back by setting it to
``online``, see :ref:`handling-agent-status`.
