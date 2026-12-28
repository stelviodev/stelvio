import json
import os
from pathlib import Path


def main(event, context):
    """Record each delivery in a local file. The first one fails, the next returns None."""
    log = Path(os.environ["DEV_JOB_LOG"])
    first = not log.exists()
    [record] = event["Records"]
    delivery = {
        "task": json.loads(record["body"])["task"],
        "receive_count": int(record["attributes"]["ApproximateReceiveCount"]),
    }
    with log.open("a") as f:
        f.write(json.dumps(delivery) + "\n")
    if first:
        raise ValueError("first delivery fails")
