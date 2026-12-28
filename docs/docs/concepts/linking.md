# Linking in Stelvio

Linking in Stelvio is a powerful concept that automates IAM permission management and environment variable configuration between AWS resources.

## What is a Link?

A Link represents a connection between two resources in your infrastructure. It defines:

1. **Permissions**: The IAM policies that allow one resource to interact with another (such as a Lambda function accessing a DynamoDB table)
2. **Properties**: Key-value pairs that one resource shares with another (like environment variables passed to a Lambda function)

Links make it easy to establish secure, properly configured connections between resources without manually setting up complex IAM policies or environment configurations.

## How Linking Works

Resources that can be linked implement the `Linkable` protocol, which requires a `link()` method that returns a `Link` object. This object contains default permissions and properties appropriate for that resource type.

## Default Link Permissions

When Stelvio creates links automatically, each resource type provides sensible default permissions:

### DynamoDB Table → Lambda/API
When you link a DynamoDB table to a Lambda function or API route, you get these permissions by default:

- `dynamodb:Scan` - Full table scan operations
- `dynamodb:Query` - Query using partition key (and sort key)  
- `dynamodb:GetItem` - Retrieve single items by primary key
- `dynamodb:PutItem` - Create or replace items
- `dynamodb:UpdateItem` - Modify existing items
- `dynamodb:DeleteItem` - Delete items by primary key
- `dynamodb:BatchGetItem` - Retrieve many items in one call
- `dynamodb:BatchWriteItem` - Put and delete many items in one call, as boto3's `batch_writer()` does
- `dynamodb:ConditionCheckItem` - Check an item in a transaction without changing it

Plus these environment variables:
- `STLV_{TABLE_NAME}_TABLE_ARN` - The table's ARN
- `STLV_{TABLE_NAME}_TABLE_NAME` - The table's name

This gives your Lambda full read/write access to the table.

For a complete list of DynamoDB IAM actions and when to use them, see the [AWS DynamoDB Actions Reference](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazondynamodb.html).

### Function → Lambda
When you link a Function to another Lambda function, you get this permission by default:

- `lambda:InvokeFunction` - Invoke the target function

Plus these environment variables:

- `STLV_{FUNCTION_NAME}_FUNCTION_ARN` - The function's ARN
- `STLV_{FUNCTION_NAME}_FUNCTION_NAME` - The function's name

This allows your Lambda to invoke the linked function using boto3.

### DocumentDB → Lambda
When you link a DocumentDB cluster to a Lambda function, you get this permission by default:

- `secretsmanager:GetSecretValue` - Read the AWS-managed master-user password

Plus these environment variables:

- `STLV_{NAME}_HOST` - The cluster writer endpoint
- `STLV_{NAME}_READER_HOST` - The cluster reader endpoint
- `STLV_{NAME}_PORT` - The port (default `27017`)
- `STLV_{NAME}_USERNAME` - The master username (default `stelvio`)
- `STLV_{NAME}_SECRET_ARN` - The Secrets Manager ARN for the password
- `STLV_{NAME}_REPLICA_SET` - Replica set name (`rs0`)
- `STLV_{NAME}_CA_FILE` - Path to Amazon's CA bundle in the Lambda package
- `STLV_{NAME}_CONNECTION_URI` - Writer `mongodb://` URI without credentials (safe with rotation)

Fetch the current password at runtime from `secret_arn`. That needs NAT or a
Secrets Manager VPC endpoint. The cluster already admits the Vpc's app security
group; put the Function in that Vpc with `vpc=` so it can open TCP to the
cluster. See
[Using the cluster from Lambda](../components/aws/document-db.md#using-the-cluster-from-lambda).

## Generated Resource Access

When you link resources to Lambda functions, Stelvio automatically generates a `stlv_resources.py` file in your Lambda's source directory. This file provides type-safe, IDE-friendly access to all linked resources:

```python
# Generated stlv_resources.py
import os
from dataclasses import dataclass
from typing import Final
from functools import cached_property


@dataclass(frozen=True)
class TodosResource:
    @cached_property
    def table_arn(self) -> str:
        return os.environ["STLV_TODOS_TABLE_ARN"]

    @cached_property
    def table_name(self) -> str:
        return os.environ["STLV_TODOS_TABLE_NAME"]


@dataclass(frozen=True)
class LinkedResources:
    todos: Final[TodosResource] = TodosResource()


Resources: Final = LinkedResources()
```

Use it in your Lambda code with full IDE support:

```python
from stlv_resources import Resources
import boto3

dynamodb = boto3.resource('dynamodb')
table = dynamodb.Table(Resources.todos.table_name)

def handler(event, context):
    # Your IDE knows about Resources.todos and provides autocomplete!
    print(f"Table ARN: {Resources.todos.table_arn}")
    
    # Use the table
    table.put_item(Item={'id': '123', 'data': 'example'})
```

!!! info "Generation Timing"
    The `stlv_resources.py` file is generated or updated in your function's source directory whenever you run `stlv diff` or `stlv deploy`. Functions in the same folder share it, so your IDE completes every link in that folder. Each deployed Lambda gets its own copy with only its links, generated at packaging time; the file on disk is not packaged.

## Using Links

### Basic Linking

```python
from stelvio.aws.dynamo_db import DynamoTable, FieldType
from stelvio.aws.function import Function

# Create a DynamoDB table
table = DynamoTable(
    name="todos",
    fields={"username": FieldType.STRING},
    partition_key="username"
)

# Link the table to a Lambda function
fn = Function(
   "users",
   handler="users/handler.process",
   links=[table]  # Link the table to the function
)
```

When you link a DynamoDB table to a Lambda function, Stelvio automatically:

1. Creates IAM permissions allowing the Lambda to perform operations on the table
2. Passes the table ARN and name as environment variables to the Lambda

### Linking with API Routes

You can also link resources to REST API and HTTP API routes:

```python
from stelvio.aws.api_gateway import HttpApi

api = HttpApi("todo-api")
api.route("POST", "/todos", handler="functions/todos.post", links=[table])
```

API components are linkable too. Linking a `RestApi` or `HttpApi` to a function exposes
its `api_url` and `api_execution_arn` properties and grants `execute-api:Invoke` on the
API, so the function can call routes with `auth="IAM"`. See the
[HTTP API linking section](../components/aws/http-api.md#linking).

### Creating Custom Links

You can also create standalone links with custom properties and permissions:

```python
from stelvio.aws.function import Function
from stelvio.aws.permission import AwsPermission
from stelvio.link import Link

# Create a custom link with specific properties
custom_link = Link(
    name="custom-config",
    properties={"api_url": "https://example.com/api", "timeout": "30"},
    permissions=None
)

# Link with specific permissions to an S3 bucket
s3_link = Link(
    name="logs-bucket",
    properties={"bucket_name": "my-logs-bucket"},
    permissions=[
        AwsPermission(
            actions=["s3:GetObject", "s3:PutObject"],
            resources=["arn:aws:s3:::my-logs-bucket/*"]
        )
    ]
)

# Use these custom links with a function
fn = Function(
    "process",
    handler="functions/process.handler",
    links=[custom_link, s3_link]
)
```

### Customizing Links

You can customize links using various methods which all return a new Link instance (the original link remains unchanged):

- `with_properties()` - Replace all properties
- `with_permissions()` - Replace all permissions  
- `add_properties()` - Add to existing properties
- `add_permissions()` - Add to existing permissions
- `remove_properties()` - Remove specific properties

Example:

```python
from stelvio.aws.function import Function
from stelvio.aws.permission import AwsPermission

# `table` is the DynamoTable from the first example
# Create a read-only link to the table (creates a new Link object)
read_only_link = table.link().with_permissions(
    AwsPermission(
        actions=["dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan"],
        resources=[table.arn]
    )
)

# Link with custom properties (creates a new Link object)
fn = Function(
   "users-west",
   handler="users/handler.process",
   links=[table.link().add_properties(table_region="us-west-2")]
)
```

## Overriding Default Link Creation

You can override how links are created for specific component types by providing custom link configurations to your Stelvio application:

```python
from stelvio.app import StelvioApp
from stelvio.aws.dynamo_db import DynamoTable
from stelvio.link import LinkConfig
from stelvio.aws.permission import AwsPermission

# Define a custom link creation function
def read_only_dynamo_link(table: DynamoTable) -> LinkConfig:
    return LinkConfig(
        properties={"table_arn": table.arn, "table_name": table.resources.table.name},
        permissions=[
            AwsPermission(
                actions=["dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan"],
                resources=[table.arn]
            )
        ]
    )

# Initialize app with custom link configs
app = StelvioApp(
    name="my-app",
    link_configs={
        DynamoTable: read_only_dynamo_link  # Override default DynamoTable link creation
    }
)
```

## Next Steps

Now that you understand linking, you might want to explore:

- [Working with Lambda Functions](../components/aws/lambda.md) - Learn more about how to work with Lambda functions
- [Working with REST APIs](../components/aws/rest-api.md) - Learn how to create APIs
- [Working with HTTP APIs](../components/aws/http-api.md) - Learn how to create HTTP APIs
- [Working with DynamoDB](../components/aws/dynamo-db.md) - Learn how to create DynamoDB tables
- [Project Structure](../intro/project-structure.md) - Discover patterns for organizing your Stelvio applications
