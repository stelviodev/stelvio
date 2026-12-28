"""The console every command prints to."""

import os

import rich.console


class Console(rich.console.Console):
    """A Rich console that goes silent when nobody reads it any more, as with `| tee log`, where
    Ctrl-C ends `tee` too.

    Rich raises `SystemExit` there: in Pulumi's event thread that hangs the deploy, and in a
    command it skips what must follow, such as the last save of the state."""

    def on_broken_pipe(self) -> None:
        self.quiet = True
        # Others write to this stream too, past this console, and would fail on it.
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, self.file.fileno())
        os.close(devnull)
