import time


class AgentBoxError(RuntimeError):
    """A user-facing error; the CLI prints its message and exits(1)."""

    def add_report(self, lines):
        """Keep earlier diagnostics without changing the exception type that decides retry or deferral."""
        message = str(self)
        reported = set(message.splitlines())
        if missing := [line for line in dict.fromkeys(lines) if line not in reported]:
            self.args = ("\n".join([message, *missing]),)


class LaunchRaced(AgentBoxError):
    """Another command changed the workspace before this one started anything in it; starting over is safe."""


#: The pauses before the second and third attempt at an action that lost a harmless race.
RACE_DELAYS = (0.5, 2.0)
#: An editor's save or a profile lock normally clears faster than a launch.
FILE_RACE_DELAYS = (0.2, 1.0)


def retried(action, races, report=None, delays=RACE_DELAYS, lasting=()):
    """Run ``action`` again when it lost a harmless race; the last loss is raised with its cause.

    ``action`` must be safe to repeat after it raises ``races``. A loss whose
    message may be the only one naming a preserved copy needs ``report``.
    ``lasting`` names subclasses of ``races`` that repeating cannot clear.
    """
    for delay in delays:
        try:
            return action()
        except races as exc:
            if isinstance(exc, lasting):
                raise
            if report:
                report(f"{exc}; trying again")
            time.sleep(delay)
    return action()


class HerdrApplyError(AgentBoxError):
    """Only the optional Desktop integration still needs a successful apply."""


class AgyRefreshError(AgentBoxError):
    """The Antigravity profile needs repair before its integration refresh can finish."""


class FunesRefreshError(AgentBoxError):
    """Local memory setup can retry independently of launching an agent."""

    @property
    def pending(self):
        return str(self)


class FunesScopeError(AgentBoxError):
    """Only the recovery instruction may cross the managed provider boundary."""

    message = ("Cannot verify private Funes homes. Check the host Funes state and Git worktree access, "
               "then relaunch this session.")

    def __init__(self):
        super().__init__(self.message)


class FreehandRefreshError(AgentBoxError):
    """A Freehand profile problem can defer refresh without blocking other agents."""

    @property
    def pending(self):
        return f"Freehand configuration refresh pending. {self}. Resolve the problem and run agent-box config apply"


class CodexRefreshError(AgentBoxError):
    """A Codex config problem can defer refresh without blocking other agents."""

    @property
    def pending(self):
        return f"Codex configuration refresh pending. {self}"


class HerdrStateUnavailable(AgentBoxError):
    """A Desktop recovery record could not be stored before any provider starts."""


class SharedFileConflict(AgentBoxError):
    """A concurrent save interrupted reconciliation of user-owned settings."""


class ProfileRefreshError(SharedFileConflict):
    """Only optional native profiles need another apply. Managed roles remain available."""
