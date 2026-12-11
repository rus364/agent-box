"""Pin direct helper launches to this package, even in a same-named workspace."""
if not __package__:
    import importlib.util
    import sys
    from pathlib import Path

    # Load only this package. An isolated helper must not expose its package's
    # siblings as top-level imports when a workspace can write to them.
    package = Path(__file__).resolve().parent
    spec = importlib.util.spec_from_file_location("agent_box", package / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

from agent_box.cli import main  # noqa: E402

main()
