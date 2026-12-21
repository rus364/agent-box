class AgentBoxError(RuntimeError):
    """A user-facing error; the CLI prints its message and exits(1)."""


class WorkspaceAppeared(AgentBoxError):
    """Another launcher created the box before this invocation admitted its provider."""


class HerdrApplyError(AgentBoxError):
    """Only the optional Desktop integration still needs a successful apply."""


class AgyRefreshError(AgentBoxError):
    """The Antigravity profile needs repair before its integration refresh can finish."""


class FreehandRefreshError(AgentBoxError):
    """A Freehand profile problem can defer refresh without blocking other agents."""

    @property
    def pending(self):
        return f"Freehand configuration refresh pending. {self}. Resolve the problem and run agent-box config apply"


class HerdrStateUnavailable(AgentBoxError):
    """A Desktop recovery record could not be stored before any provider starts."""


class SharedFileConflict(AgentBoxError):
    """A concurrent save interrupted reconciliation of user-owned settings."""


class ProfileRefreshError(SharedFileConflict):
    """Only optional native profiles need another apply. Managed roles remain available."""
