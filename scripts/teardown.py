"""Delete everything scripts/provision.py created.

    python scripts/teardown.py              # show what would go
    python scripts/teardown.py --confirm    # actually delete

On a fixed credit grant the thing that quietly drains the balance is not a mistake during
setup — it is a resource nobody remembers creating. This is the counterpart to
provision.py, and it deletes in reverse dependency order.

Dry run by default. Nothing is removed without --confirm.
"""

import argparse
import pathlib
import sys

import boto3
from botocore.exceptions import ClientError

# Run as a plain script (python scripts/x.py), so put the repo root on the path
# before importing anything from app/.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.backend.bedrock import REGION

NAME = "aichat"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--confirm", action="store_true", help="actually delete")
    args = ap.parse_args()
    dry = not args.confirm

    try:
        acct = boto3.client("sts").get_caller_identity()["Account"]
    except Exception as e:
        sys.exit(f"AWS credentials are not usable ({e}). Run: aws login")

    docs_bucket = f"{NAME}-docs-{acct}"
    vector_bucket = f"{NAME}-vectors-{acct}"
    role_name = f"AmazonBedrockExecutionRoleForKnowledgeBase_{NAME}"

    print(f"\n{'DRY RUN — nothing will be deleted' if dry else 'DELETING'}  ({REGION}, {acct})\n")

    agent = boto3.client("bedrock-agent", region_name=REGION)
    sv = boto3.client("s3vectors", region_name=REGION)
    s3 = boto3.resource("s3", region_name=REGION)
    iam = boto3.client("iam")
    budgets = boto3.client("budgets", region_name="us-east-1")

    def do(label: str, fn):
        """Run one delete step, reporting rather than aborting on what is already gone."""
        if dry:
            print(f"  would delete   {label}")
            return
        try:
            fn()
            print(f"  deleted        {label}")
        except ClientError as e:
            code = e.response["Error"]["Code"]
            if code in ("ResourceNotFoundException", "NoSuchBucket", "NoSuchEntity", "NotFoundException"):
                print(f"  already gone   {label}")
            else:
                print(f"  FAILED         {label}: {code}")

    # Knowledge Base first — it holds references to the index and the bucket.
    for kb in agent.list_knowledge_bases().get("knowledgeBaseSummaries", []):
        if kb["name"] != f"{NAME}-filings":
            continue
        kb_id = kb["knowledgeBaseId"]
        for ds in agent.list_data_sources(knowledgeBaseId=kb_id).get("dataSourceSummaries", []):
            do(
                f"data source {ds['dataSourceId']}",
                lambda i=kb_id, d=ds["dataSourceId"]: agent.delete_data_source(
                    knowledgeBaseId=i, dataSourceId=d
                ),
            )
        do(f"knowledge base {kb_id}", lambda i=kb_id: agent.delete_knowledge_base(knowledgeBaseId=i))

    # Vector index, then its bucket.
    try:
        for idx in sv.list_indexes(vectorBucketName=vector_bucket).get("indexes", []):
            do(
                f"vector index {idx['indexName']}",
                lambda n=idx["indexName"]: sv.delete_index(
                    vectorBucketName=vector_bucket, indexName=n
                ),
            )
        do(f"vector bucket {vector_bucket}", lambda: sv.delete_vector_bucket(vectorBucketName=vector_bucket))
    except ClientError:
        print(f"  already gone   vector bucket {vector_bucket}")

    # S3 bucket must be emptied before it can go, versions included.
    def empty_and_delete():
        b = s3.Bucket(docs_bucket)
        b.object_versions.delete()
        b.delete()

    do(f"docs bucket {docs_bucket} (and contents)", empty_and_delete)

    do(
        f"role {role_name}",
        lambda: (
            iam.delete_role_policy(RoleName=role_name, PolicyName="kb-access"),
            iam.delete_role(RoleName=role_name),
        ),
    )

    do(
        f"budget {NAME}-monthly",
        lambda: budgets.delete_budget(AccountId=acct, BudgetName=f"{NAME}-monthly"),
    )

    if dry:
        print("\nre-run with --confirm to delete.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
