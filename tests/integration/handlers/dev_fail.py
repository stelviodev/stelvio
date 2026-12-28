def main(event, context):
    raise LookupError("order 7 not found")


def authorizer(event, context):
    """How a REST API authorizer asks for a 401: the message must be exactly this."""
    raise Exception("Unauthorized")  # noqa: TRY002
