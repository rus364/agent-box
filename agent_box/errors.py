class AgentBoxError(RuntimeError):
    """A user-facing error; the CLI prints its message and exits(1)."""


class WorkspaceAppeared(AgentBoxError):
    """Another launcher created the box before this invocation admitted its provider."""


class HerdrApplyError(AgentBoxError):
    """Only the optional Desktop integration still needs a successful apply."""
