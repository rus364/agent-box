"""Deterministic model selection: an ordered candidate list per role, and per task tier when enabled."""
from __future__ import annotations

import time

from .config import AGENT_PROVIDERS, TIERED_ROLES, TIERS, model_entry, vendor
from .errors import AgentBoxError
from .usage import agy_model_windows, finite
from .workflow_state import balance_vendor


SCOPED_PROVIDERS = frozenset({"mcode", "agy", "freehand"})


def applicable_windows(snapshot, model, *, provider=None):
    windows = snapshot.get("windows", [])
    if (provider or snapshot.get("provider")) == "agy":
        return agy_model_windows(windows, model)
    return [window for window in windows
            if not window.get("models") or any(name in model for name in window["models"])]


def reserve_excluded(candidate, snapshot, reserve_percent, *, now=None):
    """External APIs and already-reset or unrelated windows cannot exclude a model."""
    now = time.time() if now is None else now
    return not candidate.get("api_provider") and any(
        finite(window.get("reset_at")) and window["reset_at"] > now
        and finite(window.get("remaining")) and window["remaining"] <= reserve_percent
        for window in applicable_windows(snapshot, candidate["model"], provider=candidate["provider"]))


def eligible_weights(config, models):
    """Positive vendor weights in first-candidate order, for a caller's eligible list."""
    return {vendor(spec): config.balance.weights[vendor(spec)] for spec in models
            if config.balance.weights.get(vendor(spec), 0) > 0}


def select(config, role, tier, usage=None, *, now=None, available=None, authors=(), balance=balance_vendor,
           final_reviewer=None, unavailable_reviewer=None, model_source=None, model_choice=False, retry_model=None):
    """Choose a usable opener, retaining list order for all remaining fallbacks.

    Static vendor weights describe subscriptions, independently of how many
    models each has. Smooth round-robin avoids random streaks and usage-score
    argmax herding on lagging data. Off keeps the first available candidate.
    ``tier`` is effective (scouts have none); CLI and reserve filters run before
    balancing. Pins bypass balancing, and reviewer authors stay last as
    ``models_for`` describes. ``model_source`` carries the configured path and
    candidates when the launch narrows the list. Only launch selection consumes a turn;
    ``balance`` may supply an in-memory allocator for tests. ``model_choice``
    is a model the user named for this one launch: it bypasses pins, tiers,
    reserve and balancing and has no fallback. A configured native retry has
    already spent its turn but still needs the CLI and reserve checks.
    """
    errors = config.validate()
    if errors:
        raise AgentBoxError("; ".join(errors))
    if tier is not None and (role not in TIERED_ROLES or tier not in TIERS):
        raise AgentBoxError(f"A {role} has no tier {tier}; task tiers 1-3 select worker and reviewer lists")
    if model_source is not None:
        path, models = model_source
    elif final_reviewer is None:
        path, models = config.models_for(role, tier, authors)
    else:
        path = "--model" if model_choice else "workflow.review.final_reviewer"
        models = [final_reviewer]
    pinned = model_choice or (final_reviewer is None and role in config.pins)
    now = time.time() if now is None else now
    usage = usage or {}
    available = set(AGENT_PROVIDERS if available is None else available)
    # A native reviewer already took the opening turn. Its backups keep list order.
    if unavailable_reviewer is not None:
        models = [spec for spec in models if spec != unavailable_reviewer]
        if not models:
            raise AgentBoxError(f"No other reviewer candidate configured in {path}")
    if retry_model is not None:
        if pinned or final_reviewer is not None or unavailable_reviewer is not None:
            raise AgentBoxError("--retry-model requires the original configured candidate list")
        index = next((i for i, spec in enumerate(models) if model_entry(spec) == retry_model), None)
        if index is None:
            raise AgentBoxError(f"The native candidate is no longer configured in {path}. Inspect the current route")
        models = [models[index], *models[:index], *models[index + 1:]]
    allowed = [spec for spec in models if spec["provider"] in available]
    if not allowed and models:
        message = f"No configured candidate in {path} has its CLI installed here"
        if any(spec["provider"] == "mcode" for spec in models):
            from . import mcode
            workspace = mcode.managed_binary("mcode") == mcode.BINARY
            message += ". " + mcode.version_error("is missing", workspace=workspace)
        raise AgentBoxError(message)
    if not pinned:
        # A pin names its model outright; lists preserve subscription headroom.
        usable = [spec for spec in allowed if not reserve_excluded(
            spec, usage.get(spec["provider"], {}), config.reserve_percent, now=now)]
        if allowed and not usable:
            raise AgentBoxError(f"Every candidate in {path} is at or below the {config.reserve_percent}% usage reserve; "
                                "wait for a reset or add a candidate")
        allowed = usable
    if not allowed:
        raise AgentBoxError(f"No {role} candidate configured in {path}")
    reason = ("Selected for this round by --model" if model_choice
              else f"Pinned for this session by --{role}" if pinned
              else "First available candidate")
    if retry_model is not None:
        reason = ("Retrying the native candidate" if allowed[0] is models[0]
                  else "First available fallback for the native candidate")
    elif final_reviewer is None and unavailable_reviewer is None and not pinned and config.balance.mode == "weighted":
        group = allowed
        if role == "reviewer" and authors and config.review.other_vendor_first:
            # Author weights cannot displace a usable independent reviewer.
            group = [spec for spec in allowed if vendor(spec) not in authors] or allowed
        weights = eligible_weights(config, group)
        if weights:
            # A sole weighted vendor takes every turn, so it opens without spending a counter.
            winner = balance(role, tier, weights) if len(weights) > 1 else next(iter(weights))
            index = next(index for index, spec in enumerate(allowed) if vendor(spec) == winner)
            allowed.insert(0, allowed.pop(index))
            reason = "Balanced by weights " + ", ".join(f"{name}={weight}" for name, weight in weights.items())
            reason += f"; chose {winner}"
    if final_reviewer is None and not pinned and role == "reviewer" and authors and config.review.other_vendor_first:
        reason += f" from vendors other than {', '.join(authors)}, then theirs"

    def entry(spec):
        return {"provider": spec["provider"], "model": spec["model"], "effort": spec["effort"],
                **({"api_provider": spec["api_provider"]} if spec.get("api_provider") else {}),
                "speed": spec.get("speed", "inherit"), "tier": tier}
    return {**entry(allowed[0]), "role": role, "reason": f"{reason}; models from {path}",
            "fallbacks": [entry(spec) for spec in allowed[1:]]}
