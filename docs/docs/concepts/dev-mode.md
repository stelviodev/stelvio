# `stlv dev`: run Lambda functions locally

`stlv dev` is like `stlv deploy`, but your Lambda handler code runs on your machine while the rest of your infrastructure stays in AWS.

## Why you'd use it

- No redeploy on every code change
- See `print()` output immediately
- Exceptions show up in your terminal, and [AWS sees them too](#errors-and-retries)
- Easy to attach a local debugger

## How it works

When you run `stlv dev`, Stelvio deploys your app in **dev mode**:

- Your Lambdas get replaced with a small stub Lambda.
- The stub forwards each invocation over an AppSync Events channel.
- The `stlv dev` process runs a local dev server, executes your real handler, then sends the result back to AWS.

This covers every Lambda function that runs your code: each `Function` you create and each one a component creates from a [handler](../components/aws/lambda.md#handler-forms), such as API routes and authorizers, `Cron`, queue, topic and table subscriptions, bucket notifications, AppSync data sources and authorizers, and `UserPool` triggers.

Your public entrypoint (API Gateway URL / Function URL) stays the same — you hit it like normal.

## Using it

No changes to `stlv_app.py` are needed.

```python
from stelvio.aws.api_gateway import RestApi

@app.run
def run() -> None:
    api = RestApi("MyApi")
    api.route("get", "/", "functions/api.handler")
```

Start dev mode:

```bash
stlv dev            # uses your personal environment
stlv dev staging    # explicit environment
```

Now call your API like you normally would (e.g. `https://...execute-api.../v1/`). Every request loads your handler and the files it imports fresh, so an edit shows on the next request. Installed packages stay loaded.

To stop the local server: `Ctrl+C`. A handler that is still running stops where it is.

!!! warning
    Stopping the dev server won't change the infrastructure in AWS. In particular, the replacement Lambda function that handles the dev mode ("stub Lambda") will remain deployed.

    You need to re-deploy without dev mode using `stlv deploy` again to switch back to your real Lambda code being deployed to AWS.

!!! warning
    `stlv dev` still deploys real AWS resources (so it needs AWS credentials and it can cost money). It will also create an AppSync API named `stelvio` in your account if it's not already present. The AppSync API is a purely usage-based cost model.

## Errors and retries

What AWS gets from a handler that raises depends on who called it:

- **API routes and Function URLs:** the client gets a 500 with the error, its type and the traceback in the body.
- **Everything else** (queues, streams, topics, buckets, `Cron`, authorizers, WebSocket routes, AppSync data sources, `UserPool` triggers, direct invokes): the Lambda fails with your exception's class name and message, as your deployed one would.

AWS sends some of these events again, in dev mode too:

| Caller | What AWS does with the failed event |
|---|---|
| Queue | Delivers the message again after the queue's `visibility_timeout`, until the handler succeeds, the message moves to the dead-letter queue or its retention ends |
| DynamoDB stream | Repeats the batch and holds back later records of that shard, [for up to a day](https://docs.aws.amazon.com/lambda/latest/dg/services-dynamodb-errors.html). To give up sooner, set `maximum_retry_attempts` in the subscription's [`customize`](../components/aws/dynamo-db.md#customization) |
| Topic, bucket notification, `Cron` | Runs the handler [two more times](https://docs.aws.amazon.com/lambda/latest/dg/invocation-async-error-handling.html), after one and then two minutes |

For these callers the Lambda also fails while `stlv dev` isn't running, with a `StlvDevError`. A queue message sent in that time stays in the queue, and your handler gets it once you start `stlv dev` again. With a [dead-letter queue](../components/aws/queues.md#dead-letter-queues) it waits only for the `retry` count: after 3 failed tries by default, the message moves to the dead-letter queue.

Each of those tries runs the stub for the Function's whole `timeout`, and AWS bills it. To end that, run `stlv deploy`.

## Limitations

### Target Architecture

Stelvio's dev mode will execute your local Lambda functions natively, i.e. the Python interpreter is used on your workstation's operating system and CPU architecture, no matter your Lambda function definition. There is no emulator in place that would match the os/architecture on AWS with the one on your workstation.

Since your workstation is likely equipped with more RAM than your Lambda function, this also mean that you're less likely to run into memory limits on your workstation.

### Response Time

A dev request waits for your handler up to the Function's `timeout`. For API routes and Function URLs the wait is capped at 25 s, because API Gateway cuts a request off soon after: at [29 s](https://docs.aws.amazon.com/apigateway/latest/developerguide/api-gateway-execution-service-limits-table.html) for a `RestApi` and [30 s](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-quotas.html) for an `HttpApi`. When the wait ends, the caller gets "Local dev server did not respond within 25.0 s", with the seconds it waited. The message is the same when `stlv dev` isn't running.

Your local handler keeps running after that. A queue, stream, topic, bucket or `Cron` event comes again, and the handler runs a second time. Raise the Function's `timeout` before you stop at a breakpoint in one. For a queue, raise its `visibility_timeout` to at least the same value.

### One handler at a time

`stlv dev` runs one handler at a time, and other requests wait for it. A request that waited longer than its limit above is skipped, with a line in the terminal. For AWS that is a failed try, so [Errors and retries](#errors-and-retries) says what comes next. If a queue has a dead-letter queue, a message that is skipped each time ends up there, and your handler never sees it.

### Signal handlers

A signal handler that your handler file sets while it loads, such as one for SIGTERM or an alarm, has no effect in `stlv dev`. On Lambda it is set as usual.

### Request/Response Size Limits

Dev mode supports the same payload limits as [AWS Lambda](https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html) (internally, large payloads are chunked into multiple AppSync events and reassembled on the other end):

- **6 MB** for request and response (synchronous invocations)
- **1 MB** for asynchronous invocations
