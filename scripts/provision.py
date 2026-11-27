"""Create everything the chatbot needs, with boto3. Idempotent — safe to re-run.

    python scripts/provision.py

Creates, in order: a monthly budget, the documents bucket, an S3 Vectors bucket and
index, the Knowledge Base execution role, the Knowledge Base itself, and its S3 data
source. Prints the ids to put in .env.

Terraform was the original plan and the .tf files are still in infra/ for reference, but
this is the fast path: no tool to install, and no guessing at provider argument names for
a service this new. `scripts/teardown.py` is the matching delete — on a fixed credit
grant, being able to remove everything in one command is the part that actually matters.
"""

import argparse
import json
import pathlib
import sys
import time

import boto3
from botocore.exceptions import ClientError

# Run as a plain script (python scripts/x.py), so put the repo root on the path
# before importing anything from app/.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.backend.bedrock import EMBED_MODEL, REGION
from scripts._guardrail import ensure_guardrail

NAME = "aichat"
VECTOR_DIM = 1024  # must match Titan Text Embeddings V2
CHUNK_MAX_TOKENS = 512
CHUNK_OVERLAP_PCT = 20
MONTHLY_BUDGET_USD = 20


def log(step: str, detail: str = "") -> None:
    print(f"  {step:<34} {detail}", flush=True)


def account_id() -> str:
    return boto3.client("sts").get_caller_identity()["Account"]


# --------------------------------------------------------------------------- budget


def ensure_budget(acct: str, email: str | None) -> None:
    budgets = boto3.client("budgets", region_name="us-east-1")  # global endpoint
    name = f"{NAME}-monthly"

    spec = {
        "BudgetName": name,
        "BudgetLimit": {"Amount": str(MONTHLY_BUDGET_USD), "Unit": "USD"},
        "TimeUnit": "MONTHLY",
        "BudgetType": "COST",
        # Credits are netted off by default, so a credit-funded project reports ~$0
        # and the budget stays silent until the credits are gone. Track gross spend.
        "CostTypes": {"IncludeCredit": False, "IncludeRefund": False},
    }

    notifications = []
    if email:
        for threshold, kind in ((80, "ACTUAL"), (100, "FORECASTED")):
            notifications.append(
                {
                    "Notification": {
                        "NotificationType": kind,
                        "ComparisonOperator": "GREATER_THAN",
                        "Threshold": threshold,
                        "ThresholdType": "PERCENTAGE",
                    },
                    "Subscribers": [{"SubscriptionType": "EMAIL", "Address": email}],
                }
            )

    try:
        budgets.create_budget(
            AccountId=acct, Budget=spec, NotificationsWithSubscribers=notifications
        )
        log("budget", f"{name} (${MONTHLY_BUDGET_USD}/mo, gross spend)")
    except budgets.exceptions.DuplicateRecordException:
        log("budget", f"{name} (exists)")


# --------------------------------------------------------------------------- buckets


def ensure_docs_bucket(acct: str) -> str:
    s3 = boto3.client("s3", region_name=REGION)
    bucket = f"{NAME}-docs-{acct}"

    try:
        s3.create_bucket(
            Bucket=bucket,
            CreateBucketConfiguration={"LocationConstraint": REGION},
        )
        log("docs bucket", bucket)
    except ClientError as e:
        if e.response["Error"]["Code"] not in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
            raise
        log("docs bucket", f"{bucket} (exists)")

    s3.put_public_access_block(
        Bucket=bucket,
        PublicAccessBlockConfiguration={
            "BlockPublicAcls": True,
            "IgnorePublicAcls": True,
            "BlockPublicPolicy": True,
            "RestrictPublicBuckets": True,
        },
    )
    return bucket


def ensure_vector_index(acct: str) -> tuple[str, str]:
    sv = boto3.client("s3vectors", region_name=REGION)
    bucket = f"{NAME}-vectors-{acct}"

    try:
        sv.create_vector_bucket(vectorBucketName=bucket)
        log("vector bucket", bucket)
    except ClientError as e:
        if e.response["Error"]["Code"] != "ConflictException":
            raise
        log("vector bucket", f"{bucket} (exists)")

    try:
        sv.create_index(
            vectorBucketName=bucket,
            indexName="filings",
            dataType="float32",
            dimension=VECTOR_DIM,
            distanceMetric="cosine",
            # The chunk text is large and never filtered on; keeping it out of the
            # filter index is what leaves tenant_id and friends filterable.
            metadataConfiguration={"nonFilterableMetadataKeys": ["AMAZON_BEDROCK_TEXT"]},
        )
        log("vector index", f"filings (dim {VECTOR_DIM}, cosine)")
    except ClientError as e:
        if e.response["Error"]["Code"] != "ConflictException":
            raise
        log("vector index", "filings (exists)")

    index = sv.get_index(vectorBucketName=bucket, indexName="filings")["index"]
    vb = sv.get_vector_bucket(vectorBucketName=bucket)["vectorBucket"]
    return vb["vectorBucketArn"], index["indexArn"]


# ------------------------------------------------------------------------------ iam


def ensure_kb_role(acct: str, docs_bucket: str, index_arn: str) -> str:
    iam = boto3.client("iam")
    role_name = f"AmazonBedrockExecutionRoleForKnowledgeBase_{NAME}"

    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "bedrock.amazonaws.com"},
                "Action": "sts:AssumeRole",
                # Documented confused-deputy guard for Bedrock service roles.
                "Condition": {
                    "StringEquals": {"aws:SourceAccount": acct},
                    "ArnLike": {
                        "aws:SourceArn": f"arn:aws:bedrock:{REGION}:{acct}:knowledge-base/*"
                    },
                },
            }
        ],
    }

    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "ReadFilings",
                "Effect": "Allow",
                "Action": ["s3:GetObject", "s3:ListBucket"],
                "Resource": [f"arn:aws:s3:::{docs_bucket}", f"arn:aws:s3:::{docs_bucket}/*"],
                "Condition": {"StringEquals": {"aws:ResourceAccount": acct}},
            },
            {
                "Sid": "Embed",
                "Effect": "Allow",
                "Action": "bedrock:InvokeModel",
                # Embedding model only. This role must never reach a chat model.
                "Resource": f"arn:aws:bedrock:{REGION}::foundation-model/{EMBED_MODEL}",
            },
            {
                "Sid": "Vectors",
                "Effect": "Allow",
                "Action": [
                    "s3vectors:GetIndex",
                    "s3vectors:PutVectors",
                    "s3vectors:GetVectors",
                    "s3vectors:QueryVectors",
                    "s3vectors:ListVectors",
                    "s3vectors:DeleteVectors",
                ],
                "Resource": index_arn,
            },
        ],
    }

    try:
        arn = iam.create_role(
            RoleName=role_name, AssumeRolePolicyDocument=json.dumps(trust)
        )["Role"]["Arn"]
        log("kb role", role_name)
    except iam.exceptions.EntityAlreadyExistsException:
        arn = iam.get_role(RoleName=role_name)["Role"]["Arn"]
        iam.update_assume_role_policy(RoleName=role_name, PolicyDocument=json.dumps(trust))
        log("kb role", f"{role_name} (exists)")

    iam.put_role_policy(
        RoleName=role_name, PolicyName="kb-access", PolicyDocument=json.dumps(policy)
    )
    return arn


# ------------------------------------------------------------------- knowledge base


def ensure_knowledge_base(acct: str, role_arn: str, vb_arn: str, index_arn: str) -> str:
    agent = boto3.client("bedrock-agent", region_name=REGION)
    kb_name = f"{NAME}-filings"

    for kb in agent.list_knowledge_bases()["knowledgeBaseSummaries"]:
        if kb["name"] == kb_name:
            log("knowledge base", f"{kb['knowledgeBaseId']} (exists)")
            return kb["knowledgeBaseId"]

    config = {
        "name": kb_name,
        "roleArn": role_arn,
        "knowledgeBaseConfiguration": {
            "type": "VECTOR",
            "vectorKnowledgeBaseConfiguration": {
                "embeddingModelArn": f"arn:aws:bedrock:{REGION}::foundation-model/{EMBED_MODEL}"
            },
        },
        "storageConfiguration": {
            "type": "S3_VECTORS",
            "s3VectorsConfiguration": {"vectorBucketArn": vb_arn, "indexArn": index_arn},
        },
    }

    # IAM is eventually consistent: a role created seconds ago is often not yet
    # visible to Bedrock, which reports it as an invalid role rather than a retry.
    for attempt in range(12):
        try:
            kb_id = agent.create_knowledge_base(**config)["knowledgeBase"]["knowledgeBaseId"]
            log("knowledge base", kb_id)
            return kb_id
        except ClientError as e:
            if e.response["Error"]["Code"] != "ValidationException" or attempt == 11:
                raise
            if attempt == 0:
                log("knowledge base", "waiting for the IAM role to propagate...")
            time.sleep(5)

    raise RuntimeError("unreachable")


def ensure_data_source(kb_id: str, docs_bucket: str) -> str:
    agent = boto3.client("bedrock-agent", region_name=REGION)
    ds_name = "s3-filings"

    for ds in agent.list_data_sources(knowledgeBaseId=kb_id)["dataSourceSummaries"]:
        if ds["name"] == ds_name:
            log("data source", f"{ds['dataSourceId']} (exists)")
            return ds["dataSourceId"]

    ds_id = agent.create_data_source(
        knowledgeBaseId=kb_id,
        name=ds_name,
        dataDeletionPolicy="DELETE",
        dataSourceConfiguration={
            "type": "S3",
            "s3Configuration": {
                "bucketArn": f"arn:aws:s3:::{docs_bucket}",
                "inclusionPrefixes": ["filings/"],
            },
        },
        vectorIngestionConfiguration={
            "chunkingConfiguration": {
                # scripts/ingest.py already split on 10-K Item boundaries, so this
                # only subdivides within a section and never merges two of them.
                "chunkingStrategy": "FIXED_SIZE",
                "fixedSizeChunkingConfiguration": {
                    "maxTokens": CHUNK_MAX_TOKENS,
                    "overlapPercentage": CHUNK_OVERLAP_PCT,
                },
            }
        },
    )["dataSource"]["dataSourceId"]

    log("data source", ds_id)
    return ds_id


# ---------------------------------------------------------------------------- main


def ensure_memory() -> str:
    """AgentCore Memory for conversation state. Returns the memory id.

    Events expire after 7 days. This is a demo corpus of public filings, not a
    record anyone needs to keep, and an expiry that short means a mistake in how
    conversations are stored cannot accumulate quietly for months.

    No memory strategies are configured. The summary and semantic strategies run
    models over stored events; enabling them here would add per-event model cost on
    an account with a daily ceiling, and nothing has exercised them yet. When they
    are turned on, the namespace must carry the actor — "/conversations/{actorId}" —
    so an extracted summary cannot outlive the tenant boundary its source events
    were written under.
    """
    client = boto3.client("bedrock-agentcore-control", region_name=REGION)

    for page in client.get_paginator("list_memories").paginate():
        for memory in page.get("memories", []):
            if memory.get("id", "").startswith(f"{NAME}_conversations"):
                log("memory", f"exists ({memory['id']})")
                return memory["id"]

    created = client.create_memory(
        name=f"{NAME}_conversations",
        description="Conversation turns, namespaced by principal and tenant.",
        eventExpiryDuration=7,
    )["memory"]
    log("memory", f"created ({created['id']})")
    return created["id"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--budget-email", help="address for budget alerts; omit to skip alerts")
    args = ap.parse_args()

    try:
        acct = account_id()
    except Exception as e:
        sys.exit(f"AWS credentials are not usable ({e}). Run: aws login")

    print(f"\nprovisioning in {REGION}, account {acct}\n")

    ensure_budget(acct, args.budget_email)
    docs_bucket = ensure_docs_bucket(acct)
    vb_arn, index_arn = ensure_vector_index(acct)
    role_arn = ensure_kb_role(acct, docs_bucket, index_arn)
    kb_id = ensure_knowledge_base(acct, role_arn, vb_arn, index_arn)
    ds_id = ensure_data_source(kb_id, docs_bucket)
    memory_id = ensure_memory()
    guardrail_id, guardrail_version = ensure_guardrail(
        boto3.client("bedrock", region_name=REGION), log
    )

    print("\nput these in .env:\n")
    print(f"  AWS_REGION={REGION}")
    print(f"  DOCS_BUCKET={docs_bucket}")
    print(f"  KNOWLEDGE_BASE_ID={kb_id}")
    print(f"  DATA_SOURCE_ID={ds_id}")
    print(f"  GUARDRAIL_ID={guardrail_id}")
    print(f"  GUARDRAIL_VERSION={guardrail_version}")
    print(f"  AGENTCORE_MEMORY_ID={memory_id}")
    print("\nnext:  python scripts/ingest.py --bucket " + docs_bucket)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
