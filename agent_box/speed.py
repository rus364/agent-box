"""Explicit speed requests; provider access and delivered speed remain external facts."""

SPEEDS = ("inherit", "standard", "fast")
CLAUDE_TRANSPORTS_WITHOUT_FAST = {
    "CLAUDE_CODE_USE_BEDROCK": "Bedrock",
    "CLAUDE_CODE_USE_FOUNDRY": "Foundry",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS": "Claude Platform on AWS",
}


def configuration_error(spec):
    speed = spec.get("speed", "inherit")
    if speed not in SPEEDS:
        return "speed must be inherit, standard, or fast"
    return None


def launch_diagnostics(route):
    """Distinguish a requested override from the default used by a CLI without a control."""
    speed = route.get("speed", "inherit")
    if speed not in ("fast", "standard"):
        return {}
    provider = route["provider"]
    cli = {"mcode": "MiniMax Code", "agy": "Antigravity"}.get(provider)
    if provider == "freehand" and route.get("transport") == "anthropic":
        cli = "Freehand Anthropic"
    return default_speed(cli, speed) if cli else {}


def default_speed(cli, speed):
    warning = f"{cli} cannot apply the requested speed ({speed}). The same model uses its default speed."
    return {"speed": "inherit", "requested_speed": speed, "warnings": [warning]}


def requested_speed(route):
    return route.get("requested_speed", route.get("speed", "inherit"))


def native_limitation(provider, speed="inherit"):
    if provider == "claude" and speed != "inherit":
        return f"Claude native profiles inherit speed. Use managed CLI to request {speed}"
    return None


def service_tier(speed):
    """Codex spawn and OpenAI-compatible requests use wire values, not CLI aliases."""
    return {"fast": "priority", "standard": "default", "inherit": None}[speed]
