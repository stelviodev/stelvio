# `stlv dev`: run Lambda functions locally

`stlv dev` is like `stlv deploy`, but your Lambda handler code runs on your machine while the rest of your infrastructure stays in AWS.

## Why you'd use it

- No redeploy on every code change
- See `print()` output immediately
- Exceptions show up in your terminal, and [reach AWS](#errors-and-retries) as they do deployed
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
- **Everything else** (queues, streams, topics, buckets, `Cron`, authorizers, WebSocket routes, direct invokes): the Lambda fails with your exception's class name and message, as your deployed one would.

So AWS retries in dev mode too. How often depends on the caller:

| Caller | What AWS does with the failed event |
|---|---|
| Queue | Delivers the message again after the queue's `visibility_timeout`, until the handler succeeds, the message moves to the dead-letter queue or its retention ends |
| DynamoDB stream | Repeats the batch and holds back later records of that shard, [for up to a day](https://docs.aws.amazon.com/lambda/latest/dg/services-dynamodb-errors.html) |
| Topic, bucket notification, `Cron` | Runs the handler [two more times](https://docs.aws.amazon.com/lambda/latest/dg/invocation-async-error-handling.html), after one and then two minutes |

The same happens while `stlv dev` isn't running: the stub Lambda fails with `StlvDevError`. A queue message sent in that time waits, and your handler gets it once you start `stlv dev` again. Each of those tries runs the stub for the Function's whole `timeout`, and AWS bills it. To end that, run `stlv deploy`.

!!! note
    Dev mode tells an HTTP request by the shape of its event. If you pass a whole API event on as the payload of another function, a failure of that function comes back as a 500 result, not as a failed Lambda.

## Limitations

### Target Architecture

Stelvio's dev mode will execute your local Lambda functions natively, i.e. the Python interpreter is used on your workstation's operating system and CPU architecture, no matter your Lambda function definition. There is no emulator in place that would match the os/architecture on AWS with the one on your workstation.

Since your workstation is likely equipped with more RAM than your Lambda function, this also mean that you're less likely to run into memory limits on your workstation.

### Response Time

A dev request waits for your handler up to the Function's `timeout`. For API routes and Function URLs the wait is capped at 25 s, because API Gateway cuts a request off at 29 s. A handler that takes longer gets "Local dev server did not respond within 25.0 s" (less for a shorter `timeout`), the same message you see when `stlv dev` isn't running.

### Request/Response Size Limits

Dev mode supports the same payload limits as [AWS Lambda](https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html) (internally, large payloads are chunked into multiple AppSync events and reassembled on the other end):

- **6 MB** for request and response (synchronous invocations)
- **1 MB** for asynchronous invocations
