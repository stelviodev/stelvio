# State Management

Stelvio stores your infrastructure state in S3, so multiple team members can work on the same application without sharing files or syncing manually.

## Where State Lives

When you first deploy, Stelvio creates an S3 bucket named `stlv-state-{id}` in your AWS account. Each app and environment has separate files:

```
stlv-state-{id}/
├── state/{app}/{env}.json           # Current resource state
├── lock/{app}/{env}.json            # Active lock (who's deploying)
├── update/{app}/{env}/{id}.json     # Operation history & errors
└── snapshot/{app}/{env}/{id}.json   # Saved after successful deploys
```

## Locking

Stelvio locks state during operations that modify it: `deploy`, `dev` (while it deploys), `refresh`, `destroy`, `state rm`, `state repair`.

If someone else is running one of these, you'll see:

```
✗ State is locked
  Environment 'staging' is locked by 'deploy' since 2026-12-28 14:03:12 on annas-mbp in /Users/anna/shop

  If it is no longer running, run this in the project folder it ran in:
  stlv unlock staging
```

!!! warning
    Only unlock if you're certain the command is not running any more. Two deploys at the same time can corrupt the state.

## When a deploy is interrupted

While `deploy`, `dev`, `refresh` or `destroy` changes your infrastructure, Stelvio works on a copy of the state in `.stelvio/{id}/` in your project. It uploads the copy to S3 as resources finish, and once more at the end. It deletes the folder and releases the lock only after that last upload worked.

If the last upload fails, the folder stays and the environment stays locked:

```
✗ Could not save the state of 'staging' to S3: Failed to upload [...]: An error occurred (ExpiredToken) when calling the PutObject operation (reached max retries: 2): The provided token has expired.
  It is kept in .stelvio/20261228135057-335c702b, and 'staging' stays locked.
  Fix the cause, then on this machine: stlv unlock staging && stlv deploy staging
```

`stlv unlock` uploads the kept state and releases the lock. The next deploy continues from there. The folder stays, and you can then delete it.

### What to do

| What happened | What to run |
| -- | -- |
| Stelvio could not save the state (expired login, no network) | Fix the cause, then `stlv unlock staging` on the same machine |
| You pressed `Ctrl+C` once | Nothing. Stelvio waits for the resources in progress, saves and unlocks |
| You pressed `Ctrl+C` twice, or the command or machine crashed | `stlv unlock staging` on the same machine |
| The command ran on another machine | `stlv unlock staging` on that machine, in the same project folder |
| That machine is gone, such as a CI runner | `stlv unlock staging --force` on any machine. First check for a [saved folder](#in-ci): `--force` gives it up |

### If the machine is gone

Without the folder, `stlv unlock` stops, because the folder may hold resources that the state in S3 doesn't have:

```
✗ The state of 'prod' may be on another machine
  'deploy' ran on annas-mbp in /Users/anna/shop, and its folder
  .stelvio/20261228135057-335c702b is not here.
  Run 'stlv unlock prod' there. If that machine is gone: stlv unlock prod --force
```

You see the same if the folder was deleted, or if you are in another checkout of the project.

With `--force`, Stelvio unlocks and continues with the last state it saved to S3. After a crash that is usually a few seconds old. If uploads were failing, for example after a login expired, it is as old as the last upload that worked. Resources created since then stay in AWS, and Stelvio doesn't know them.

### Resources that were being created

If a command stops in the middle of creating a resource, AWS may finish creating it. Stelvio can't know, so `stlv unlock` names it:

```
✓ 'prod' unlocked. Its state was last saved at 2026-12-28 14:03:12.
⚠ Was being created when the run stopped: orders (SQS Queue)
  Check AWS. If it exists, delete it before you deploy, or you may get a second one.
```

If the state already holds a live resource under that name, only a second copy would be a leftover, and `stlv unlock` says which one to keep:

```
⚠ A second copy may exist: orders (SQS Queue)
  Keep 'https://sqs.us-east-1.amazonaws.com/123456789012/shop-prod-orders-1a2b3c4', the one Stelvio manages. If AWS has another, delete only that one.
```

A new resource may not show up in AWS right away. If you don't see it, look again after a minute, before you deploy or clear the warning.

`stlv diff` and `stlv deploy` warn about the resource too. Once you have checked AWS, clear the warning with `stlv state repair -e prod`.

`stlv refresh` does not find such a resource. It only updates resources that are already in the state, for example after someone changed one in the AWS console.

### In CI

A cancelled job is [stopped within seconds](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-cancellation), so it ends like a crash and the environment stays locked. If the job saved its state folder, as below, use that. Otherwise run `stlv unlock prod --force`.

In GitHub Actions, `cancel-in-progress: false` keeps a new push from cancelling a running deploy, and an upload step keeps the state folder:

```yaml
concurrency:
  group: deploy-prod
  cancel-in-progress: false   # a new push waits for the running deploy

jobs:
  deploy:
    runs-on: ubuntu-latest
    steps:
      # checkout, uv and AWS credentials
      - run: uv run stlv deploy prod --yes
      - uses: actions/upload-artifact@v7
        if: ${{ failure() || cancelled() }}
        with:
          name: stelvio-state
          path: .stelvio/2*/
          include-hidden-files: true
          if-no-files-found: ignore
```

The last step uploads the state folder when a deploy was cancelled or could not save its state. Download the artifact, put the folder back in `.stelvio/` of your project with its hidden `.pulumi` folder, and run `stlv unlock prod`. Don't use `--force` first: without the lock, `stlv unlock` no longer uploads the folder.

!!! warning
    The state holds resource names, ARNs and settings of your app, including the environment variables of your functions in plain text. Anyone who can read the repository can download the artifact. Don't use this step in a public repository.

## Renaming

Changing the app name or environment name creates new infrastructure - it doesn't rename existing resources.

**To rename your app:**

1. `stlv destroy` - destroy the old app
2. Change the name in `stlv_app.py`
3. `stlv deploy` - deploy with new name

**To rename an environment:**

1. `stlv destroy staging` - destroy old environment
2. `stlv deploy stage` - deploy with new name

!!! warning
    If you rename without destroying first, you'll have two sets of resources both running in AWS.

Renaming a single component works the same way: the next deploy creates a new resource and deletes the old one. See [Renaming a component](naming.md#renaming-a-component) for where that loses data.

## State Commands

See [Using CLI - state](../intro/using-cli.md#state) for `stlv state list`, `stlv state rm`, and `stlv state repair`.

## What Else Gets Stored

Stelvio stores encryption passphrases for state secrets in AWS Parameter Store at `/stlv/passphrase/{app}/{env}`, and bootstrap info (bucket name, version) at `/stlv/bootstrap`.

During operations, Stelvio downloads state from S3 to a temporary folder `.stelvio/{id}/` in your project. Stelvio deletes it when the command completes, unless it holds [state that is not in S3 yet](#when-a-deploy-is-interrupted).
