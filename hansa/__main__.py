import sys

if sys.argv[1:2] == ["agy-hook"]:
    # an Antigravity hook from <desk>/.agents/hooks.json, run on every tool call and model call: straight to the hook,
    # without the CLI's imports (cli.py lists it among hansa's hidden commands, which agents are refused)
    from .acp_host.hook_shim import launch

    sys.exit(launch(sys.argv[2:]))

from .cli import main  # noqa: E402

sys.exit(main())
