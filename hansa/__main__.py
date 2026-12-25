import sys

if sys.argv[1:2] == ["agy-hook"]:
    # an Antigravity hook from <desk>/.agents/hooks.json, run on every tool call and model call: straight to the hook,
    # without the CLI's imports or its checks of who runs it. The policy refuses `hansa agy-hook` in an agent's
    # commands in the forms it can read; run by agy as a hook, it asks the host only what the hook asks.
    try:
        from .acp_host.hook_shim import launch

        code = launch(sys.argv[2:])
    except BaseException:  # noqa: BLE001 - the policy hook never fails open: a deny, status 0
        if sys.argv[2:4] not in (["policy"], ["policy", "pre-tool-use"]):
            raise
        try:
            sys.stdout.write('{"decision": "deny", "reason": "The Hansa policy hook failed to start. The tool call '
                             'was denied (fail-closed); retry shortly or continue other safe work."}\n')
            sys.stdout.flush()
            code = 0
        except BaseException:  # noqa: BLE001 - the sh wrapper in hooks.json prints the deny
            code = 1
    sys.exit(code)

from .cli import main  # noqa: E402

sys.exit(main())
