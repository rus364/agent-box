"""Explicit speed requests; provider access and delivered speed remain external facts."""

SPEEDS = ("inherit", "standard", "fast")


def configuration_error(provider, spec):
    speed = spec.get("speed", "inherit")
    if speed not in SPEEDS:
        return "speed must be inherit, standard, or fast"
    if speed != "inherit" and spec.get("api_provider"):
        return "Explicit speed is not supported for external API candidates; use inherit"
    if provider == "mcode" and speed != "inherit":
        return "MiniMax Code has no service tier switch; use inherit"
    if provider == "freehand" and speed != "inherit":
        return "Freehand has no service tier switch. Use inherit"
    if provider == "agy" and speed != "inherit":
        return "Antigravity CLI has no service tier switch; use inherit"
    return None


def native_limitation(provider, speed="inherit"):
    if speed != "inherit":
        reason = ("Codex native agents share the root session's service tier" if provider == "codex" else
                  "Claude native profiles inherit speed")
        return reason + "; use managed CLI to request " + str(speed)
    return None
