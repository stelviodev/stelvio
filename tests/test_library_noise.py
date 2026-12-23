"""What the libraries under the CLI print by themselves stays out of the user's terminal."""

import subprocess
import sys

from pytest import mark, param

# What a deploy does to gRPC: a server and a client in this process, then a child process.
GRPC_WITH_A_FORK = """
import os
from concurrent import futures

import stelvio.cli
import grpc

server = grpc.server(futures.ThreadPoolExecutor(1))
port = server.add_insecure_port("127.0.0.1:0")
server.start()
channel = grpc.insecure_channel(f"127.0.0.1:{port}")
grpc.channel_ready_future(channel).result(timeout=10)
child = os.fork()
if child == 0:
    os._exit(0)
os.waitpid(child, 0)
channel.close()
server.stop(None)
print("done")
"""


def test_grpc_prints_nothing_to_stderr(monkeypatch):
    # This process has it from conftest's stelvio import; the child must set it itself, in time.
    monkeypatch.delenv("GRPC_VERBOSITY", raising=False)

    result = subprocess.run(  # noqa: S603
        # Python's own warning about os.fork() in a process with threads
        [sys.executable, "-W", "ignore::DeprecationWarning", "-c", GRPC_WITH_A_FORK],
        capture_output=True,
        text=True,
        check=True,
    )

    assert (result.stdout, result.stderr) == ("done\n", "")


@mark.parametrize(
    "read_deprecated",
    [
        param("import pulumi_aws; pulumi_aws.s3.BucketArgs(acl='private').acl", id="aws"),
        param(
            "import pulumi_cloudflare; pulumi_cloudflare.WorkersCustomDomainArgs("
            "account_id='a', hostname='h', service='s', environment='e').environment",
            id="cloudflare",
        ),
    ],
)
def test_provider_deprecation_shows_no_python_warning(read_deprecated):
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", f"import stelvio; {read_deprecated}"],
        capture_output=True,
        text=True,
        check=True,
    )

    # Pulumi's own lines, which the CLI formats, and no Python warning next to them
    lines = result.stderr.splitlines()
    assert lines
    assert [line for line in lines if not line.startswith("warning: ")] == []
