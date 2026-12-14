import os
import select
import stat
import sys

from .cli import main


def _is_serve_command(args):
    # --desk is the only global option that takes a value. argparse also
    # accepts --desk=PATH and unambiguous abbreviations.
    words = iter(args)
    for word in words:
        option, equals, _ = word.partition("=")
        if not (option.startswith("--d") and "--desk".startswith(option)):
            return word == "serve"
        if not equals:
            next(words, None)
    return False


if (sys.stdout is None or not stat.S_ISFIFO(os.fstat(sys.stdout.fileno()).st_mode)
        or _is_serve_command(sys.argv[1:])):
    sys.exit(main())

try:
    try:
        sys.exit(main())
    except SystemExit:
        # Include argparse exits such as --version, before Python's final flush.
        sys.stdout.flush()
        raise
except BrokenPipeError:
    # A broken connection elsewhere in a command must still be reported.
    poll = select.poll()
    poll.register(sys.stdout, select.POLLOUT)
    if not any(events & (select.POLLERR | select.POLLHUP) for _, events in poll.poll(0)):
        raise
    # Python retries buffered writes at shutdown.
    with open(os.devnull, "w") as sink:
        os.dup2(sink.fileno(), sys.stdout.fileno())
    sys.exit(1)
