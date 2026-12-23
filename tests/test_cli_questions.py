"""The questions the CLI asks, as a person at a terminal sees them."""

import os
import pty
import subprocess
import sys

from pytest import mark, param

# The real entry point, without the Pulumi download.
STLV = """
import stelvio.cli
stelvio.cli.ensure_pulumi = lambda **_: None
stelvio.cli.main()
"""

APP = """
from stelvio.app import StelvioApp
from stelvio.config import StelvioAppConfig

app = StelvioApp("shop")


@app.config
def configuration(env):
    return StelvioAppConfig(environments=["staging"])


@app.run
def run():
    pass
"""


def run_in_terminal(args, cwd, typed):
    """Exit code and everything the terminal showed. `typed` waits in the terminal's input from
    the start, so a question that is not shown can't hang the test."""
    terminal, child_side = pty.openpty()
    os.write(terminal, typed.encode())
    process = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", STLV, *args],
        cwd=cwd,
        stdin=child_side,
        stdout=child_side,
        stderr=child_side,
    )
    os.close(child_side)
    shown = b""
    try:
        while chunk := os.read(terminal, 4096):
            shown += chunk
    except OSError:  # Linux's end of file on a terminal
        pass
    os.close(terminal)
    return process.wait(), shown.decode()


@mark.parametrize(
    ("args", "question", "after_no"),
    [
        param(
            ["init"],
            "Do you want to initialize a git repository? [Y/n]: ",
            "You're all set up!",
            id="init",
        ),
        param(
            ["deploy", "staging"],
            "Deploy to staging? [y/N]: ",
            "Deployment cancelled.",
            id="deploy",
        ),
        param(["dev", "staging"], "Deploy to staging? [y/N]: ", "Deployment cancelled.", id="dev"),
    ],
)
def test_question_is_shown_in_a_terminal(tmp_path, args, question, after_no):
    if args != ["init"]:
        (tmp_path / "stlv_app.py").write_text(APP)

    exit_code, shown = run_in_terminal(
        args, tmp_path, typed="n\n\x04"
    )  # Ctrl+D: a second question aborts

    assert question in shown
    assert after_no in shown
    assert exit_code == 0
