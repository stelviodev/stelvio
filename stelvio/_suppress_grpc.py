"""Keep log lines and warnings of the libraries under Stelvio out of the terminal.

gRPC's C++ code logs straight to file descriptor 2, past Python's loggers and `sys.stderr`:

    fork_posix.cc:71] Other threads are currently calling into gRPC, skipping fork() handlers

GRPC_VERBOSITY stops it, but most versions read it only once, when `grpc` is imported, and `pulumi`
imports `grpc`. So this module is the first import of `stelvio/__init__.py`.
"""

import os
import warnings

os.environ["GRPC_VERBOSITY"] = "NONE"

# The providers send each deprecation twice: as a Python warning, and through `pulumi.warn()`,
# which the CLI shows in its own format.
warnings.filterwarnings("ignore", module=r"pulumi_aws\..*")
warnings.filterwarnings("ignore", module=r"pulumi_cloudflare\..*")
