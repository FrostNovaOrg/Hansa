import sys

if sys.argv[1:2] == ["agy-hook"]:
    # an Antigravity hook from <desk>/.agents/hooks.json, run on every tool call and model call: straight to the hook,
    # without the CLI's imports or its checks of who runs it. It is a command for agy's hooks, not a guard: an agent's
    # shell can run it as it can run the hook scripts themselves, and it only asks the host what the hook asks
    from .acp_host.hook_shim import launch

    sys.exit(launch(sys.argv[2:]))

from .cli import main  # noqa: E402

sys.exit(main())
