"""Explicit speed requests; provider access and delivered speed remain external facts."""

SPEEDS = ("inherit", "standard", "fast")


def configuration_error(spec):
    speed = spec.get("speed", "inherit")
    if speed not in SPEEDS:
        return "speed must be inherit, standard, or fast"
    return None


def launch_error(provider, speed, *, transport=None):
    """A saved choice can travel to another CLI before a role runs."""
    if speed == "inherit":
        return None
    cli = {"mcode": "MiniMax Code", "agy": "Antigravity"}.get(provider)
    if provider == "freehand" and transport == "anthropic":
        cli = "Freehand Anthropic"
    if cli:
        return f"{cli} CLI cannot request {speed} speed. Use inherit"
    return None


def native_limitation(provider, speed="inherit"):
    if provider == "claude" and speed != "inherit":
        return f"Claude native profiles inherit speed. Use managed CLI to request {speed}"
    return launch_error(provider, speed)


def service_tier(speed):
    """Codex spawn and OpenAI-compatible requests use wire values, not CLI aliases."""
    return {"fast": "priority", "standard": "default", "inherit": None}[speed]
