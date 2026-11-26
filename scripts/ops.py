"""Operations against the live Knowledge Base — the things that are actions, not resources.

    python scripts/ops.py sync      # index what is in S3, and wait for it
    python scripts/ops.py status    # last ingestion job and its counts

Deliberately not in the provisioning script: starting an ingestion job is something you
do repeatedly against infrastructure that already exists. Modelling it as a resource is
how infrastructure state drifts from reality.
"""

import os
import pathlib
import sys
import time

import boto3
from dotenv import load_dotenv

# Run as a plain script (python scripts/x.py), so put the repo root on the path
# before importing anything from app/.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.backend.bedrock import REGION

load_dotenv()

KB_ID = os.environ.get("KNOWLEDGE_BASE_ID", "")
DS_ID = os.environ.get("DATA_SOURCE_ID", "")


def client():
    if not KB_ID or not DS_ID:
        sys.exit("KNOWLEDGE_BASE_ID and DATA_SOURCE_ID must be set in .env "
                 "(scripts/provision.py prints them).")
    return boto3.client("bedrock-agent", region_name=REGION)


def sync() -> int:
    agent = client()
    job = agent.start_ingestion_job(knowledgeBaseId=KB_ID, dataSourceId=DS_ID)["ingestionJob"]
    job_id = job["ingestionJobId"]
    print(f"ingestion job {job_id} started", flush=True)

    while True:
        job = agent.get_ingestion_job(
            knowledgeBaseId=KB_ID, dataSourceId=DS_ID, ingestionJobId=job_id
        )["ingestionJob"]
        status = job["status"]

        if status in ("COMPLETE", "FAILED", "STOPPED"):
            stats = job.get("statistics", {})
            print(f"\n{status}")
            for k, v in sorted(stats.items()):
                print(f"  {k}: {v}")
            for reason in job.get("failureReasons", []):
                print(f"  ! {reason}")
            return 0 if status == "COMPLETE" else 1

        print(f"  {status}...", flush=True)
        time.sleep(10)


def status() -> int:
    agent = client()
    jobs = agent.list_ingestion_jobs(knowledgeBaseId=KB_ID, dataSourceId=DS_ID).get(
        "ingestionJobSummaries", []
    )
    if not jobs:
        print("no ingestion job has run yet — try: python scripts/ops.py sync")
        return 0

    latest = sorted(jobs, key=lambda j: j["startedAt"])[-1]
    print(f"{latest['ingestionJobId']}  {latest['status']}  started {latest['startedAt']}")
    for k, v in sorted(latest.get("statistics", {}).items()):
        print(f"  {k}: {v}")
    return 0


COMMANDS = {"sync": sync, "status": status}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        print(__doc__)
        return 2
    return COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    raise SystemExit(main())
