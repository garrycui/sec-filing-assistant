"""Deploy the API to Lambda and the web client to CloudFront. Idempotent.

    python scripts/deploy.py              # everything
    python scripts/deploy.py --api        # Lambda only
    python scripts/deploy.py --web        # S3 + CloudFront invalidation only

## The shape

    viewer ──> CloudFront ──┬── /api/*  ──> Lambda function URL  (OAC-signed)
                            └── /*      ──> S3 private bucket    (OAC-signed)

One distribution, two origins, one domain. Which means no CORS in production: the
browser sees a single origin, and the `allow_origins` list in the API only matters
for local development.

**Why Lambda Web Adapter instead of Mangum.** Python Lambda has no native response
streaming. A conventional ASGI adapter would collect the whole SSE stream and deliver
it in one piece when the answer was already finished — which is every event arriving
too late to be worth sending. The adapter runs the app as a real web server and the
function URL is set to RESPONSE_STREAM, so events reach the browser as they happen.

**Why OAC on both origins.** Neither the bucket nor the function URL is reachable
directly: the bucket has no public access and the function URL requires a SigV4
signature that only this distribution can produce. There is one front door.

**Where the secret is.** `DATABRICKS_TOKEN` goes to Secrets Manager and the function
reads it at cold start (see app/api/boot.py). Lambda environment variables are shown
by the console and by `get-function-configuration`, which is the wrong place for a
credential with full workspace access.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import pathlib
import subprocess
import sys
import time

import boto3
from botocore.exceptions import ClientError

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.backend.bedrock import MODEL, REGION  # noqa: E402
from scripts._dashboard import ensure_alarms, ensure_dashboard  # noqa: E402

NAME = "aichat"
FUNCTION = f"{NAME}-api"
SECRET = f"{NAME}/databricks"
LWA_LAYER = f"arn:aws:lambda:{REGION}:753240598075:layer:LambdaAdapterLayerX86:25"

# Verified against the account rather than remembered:
#   aws cloudfront list-cache-policies --type managed
CACHE_DISABLED = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"
CACHE_OPTIMIZED = "658327ea-f89d-4fab-a63d-7e88639e58f6"
ALL_VIEWER_EXCEPT_HOST = "b689b0a8-53d0-40ab-baf2-68738e2966ac"

ORIGIN_DEFAULTS = {
    "OriginPath": "",
    # boto3 names this CustomHeaders; the service error calls it OriginCustomHeaders.
    "CustomHeaders": {"Quantity": 0},
    "ConnectionAttempts": 3,
    "ConnectionTimeout": 10,
    "OriginShield": {"Enabled": False},
}

WEB = ROOT / "web"
DIST = WEB / "dist"
BUNDLE = ROOT / "build" / "api.zip"


def log(step: str, detail: str = "") -> None:
    print(f"  {step:<30} {detail}", flush=True)


def env_file() -> dict[str, str]:
    values = {}
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                values[k.strip()] = v.strip()
    return values


# --------------------------------------------------------------------- secret


def ensure_secret(sm, env: dict[str, str]) -> str:
    payload = json.dumps(
        {
            "DATABRICKS_TOKEN": env.get("DATABRICKS_TOKEN", ""),
            "DATABRICKS_HOST": env.get("DATABRICKS_HOST", ""),
            "DATABRICKS_HTTP_PATH": env.get("DATABRICKS_HTTP_PATH", ""),
        }
    )
    try:
        arn = sm.create_secret(Name=SECRET, SecretString=payload)["ARN"]
        log("secret", "created")
    except sm.exceptions.ResourceExistsException:
        arn = sm.put_secret_value(SecretId=SECRET, SecretString=payload)["ARN"]
        log("secret", "updated")
    return arn.rsplit(":", 1)[0] if arn.count(":") > 6 else arn


# ----------------------------------------------------------------------- iam


def ensure_role(iam, account: str, secret_arn: str) -> str:
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "lambda.amazonaws.com"},
                "Action": "sts:AssumeRole",
            }
        ],
    }
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "Logs",
                "Effect": "Allow",
                "Action": [
                    "logs:CreateLogGroup",
                    "logs:CreateLogStream",
                    "logs:PutLogEvents",
                ],
                "Resource": f"arn:aws:logs:{REGION}:{account}:*",
            },
            {
                "Sid": "Inference",
                "Effect": "Allow",
                "Action": ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
                # Inference profiles are cross-region by design, so the resource
                # cannot be pinned to one region without breaking the "us." models.
                "Resource": "*",
            },
            {
                "Sid": "RetrieveAndGuard",
                "Effect": "Allow",
                # InvokeAutomatedReasoningPolicy is separate from ApplyGuardrail
                # and is checked against the policy resource. Without it a guardrail
                # that carries an Automated Reasoning policy fails every call —
                # invisible locally, where the developer has admin.
                "Action": [
                    "bedrock:Retrieve",
                    "bedrock:ApplyGuardrail",
                    "bedrock:InvokeAutomatedReasoningPolicy",
                ],
                "Resource": "*",
            },
            {
                "Sid": "Memory",
                "Effect": "Allow",
                "Action": [
                    "bedrock-agentcore:CreateEvent",
                    "bedrock-agentcore:ListEvents",
                ],
                "Resource": "*",
            },
            {
                "Sid": "Secret",
                "Effect": "Allow",
                "Action": ["secretsmanager:GetSecretValue"],
                "Resource": f"{secret_arn}*",
            },
        ],
    }

    role_name = f"{FUNCTION}-role"
    try:
        arn = iam.create_role(
            RoleName=role_name,
            AssumeRolePolicyDocument=json.dumps(trust),
            Description="Runtime role for the SEC filing assistant API",
        )["Role"]["Arn"]
        log("role", "created")
    except iam.exceptions.EntityAlreadyExistsException:
        arn = iam.get_role(RoleName=role_name)["Role"]["Arn"]
        log("role", "exists")

    iam.put_role_policy(
        RoleName=role_name, PolicyName="runtime", PolicyDocument=json.dumps(policy)
    )
    return arn


# -------------------------------------------------------------------- lambda


def ensure_artifacts_bucket(s3, account: str) -> str:
    bucket = f"{NAME}-artifacts-{account}"
    try:
        s3.head_bucket(Bucket=bucket)
    except ClientError:
        s3.create_bucket(
            Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": REGION}
        )
        s3.put_public_access_block(
            Bucket=bucket,
            PublicAccessBlockConfiguration={
                "BlockPublicAcls": True,
                "IgnorePublicAcls": True,
                "BlockPublicPolicy": True,
                "RestrictPublicBuckets": True,
            },
        )
        log("artifacts bucket", "created")
    return bucket


def stale_sources() -> list[Path]:
    """This project's own files that changed after the bundle was built.

    Worth a function because the failure it prevents is silent and expensive. The
    check used to be `BUNDLE.exists()`, so a deploy after an edit uploaded the
    previous bundle, reported "bundle uploaded" and "function updated", and left
    the old code running. Nothing in the output said so, and the configuration it
    deployed alongside was new — environment variables for code that was not
    there. That cost a deploy and a confusing round of debugging.
    """
    if not BUNDLE.exists():
        return []
    built = BUNDLE.stat().st_mtime
    roots = (ROOT / "app", ROOT / "scripts")
    return [
        path
        for root in roots
        for path in root.rglob("*.py")
        if "__pycache__" not in path.parts and path.stat().st_mtime > built
    ]


def rebundle() -> None:
    """Re-stage this project's code into the existing bundle.

    `_bundle.build()` re-resolves and re-downloads every wheel, which takes minutes
    and reaches the network. Re-staging only unpacks the wheels already cached in
    build/wheels and copies `app/` and `scripts/` over them, so an ordinary code
    change does not pay for a dependency resolve.
    """
    sys.path.insert(0, str(ROOT / "scripts"))
    import _bundle

    if not any(_bundle.WHEELS.glob("*.whl")):
        log("bundle", "no cached wheels — full build")
        _bundle.build()
        return
    _bundle.stage()
    _bundle.archive()


def deploy_api(boto, account: str, env: dict[str, str]) -> str:
    if not BUNDLE.exists():
        sys.exit(f"{BUNDLE} is missing — run: python scripts/_bundle.py")

    changed = stale_sources()
    if changed:
        names = ", ".join(sorted(p.name for p in changed)[:4])
        log("bundle stale", f"{len(changed)} file(s) newer: {names}")
        rebundle()
        log("bundle", "rebuilt")

    sm = boto.client("secretsmanager", region_name=REGION)
    secret_arn = ensure_secret(sm, env)
    role_arn = ensure_role(boto.client("iam"), account, secret_arn)

    s3 = boto.client("s3", region_name=REGION)
    bucket = ensure_artifacts_bucket(s3, account)
    key = "api.zip"
    s3.upload_file(str(BUNDLE), bucket, key)
    log("bundle uploaded", f"s3://{bucket}/{key} ({BUNDLE.stat().st_size / 1e6:.0f} MB)")

    variables = {
        "AWS_LAMBDA_EXEC_WRAPPER": "/opt/bootstrap",  # hands control to the adapter
        "AWS_LWA_INVOKE_MODE": "response_stream",
        "PORT": "8000",
        "PYTHONPATH": "/var/task",
        "BEDROCK_MODEL_ID": MODEL,
        # Which service answers the question. Retrieval and guardrails stay on
        # Bedrock either way: this account's Converse quotas are applied at 0, but
        # Retrieve and ApplyGuardrail are not, so only generation has to move.
        "LLM_BACKEND": env.get("LLM_BACKEND", "bedrock"),
        "DATABRICKS_LLM_ENDPOINT": env.get("DATABRICKS_LLM_ENDPOINT", ""),
        "KNOWLEDGE_BASE_ID": env.get("KNOWLEDGE_BASE_ID", ""),
        "GUARDRAIL_ID": env.get("GUARDRAIL_ID", ""),
        "GUARDRAIL_VERSION": env.get("GUARDRAIL_VERSION", ""),
        "AGENTCORE_MEMORY_ID": env.get("AGENTCORE_MEMORY_ID", ""),
        "DATABRICKS_SECRET_ARN": secret_arn,
        # Tracing is a round trip to Databricks per span batch, so it stays off in
        # the deployed function; EMF metrics are free and turn themselves on when
        # AWS_LAMBDA_FUNCTION_NAME is present.
        "MLFLOW_TRACING": env.get("MLFLOW_TRACING", "0"),
    }
    config = dict(
        Role=role_arn,
        Handler="run.sh",
        Runtime="python3.13",
        Timeout=120,
        MemorySize=2048,
        Layers=[LWA_LAYER],
        Environment={"Variables": variables},
    )

    lam = boto.client("lambda", region_name=REGION)
    try:
        lam.get_function(FunctionName=FUNCTION)
        lam.update_function_code(FunctionName=FUNCTION, S3Bucket=bucket, S3Key=key)
        wait_updated(lam)
        lam.update_function_configuration(FunctionName=FUNCTION, **config)
        log("function", "updated")
    except lam.exceptions.ResourceNotFoundException:
        # IAM is eventually consistent: a role created a second ago is often not yet
        # assumable by Lambda, and the error says the role is invalid rather than new.
        for attempt in range(12):
            try:
                lam.create_function(
                    FunctionName=FUNCTION,
                    Code={"S3Bucket": bucket, "S3Key": key},
                    **config,
                )
                break
            except ClientError as e:
                if "cannot be assumed" not in str(e) and "not authorized" not in str(e):
                    raise
                time.sleep(5)
        else:
            sys.exit("Lambda never accepted the role; re-run in a minute")
        log("function", "created")

    wait_updated(lam)

    try:
        url = lam.create_function_url_config(
            FunctionName=FUNCTION, AuthType="AWS_IAM", InvokeMode="RESPONSE_STREAM"
        )["FunctionUrl"]
    except lam.exceptions.ResourceConflictException:
        url = lam.update_function_url_config(
            FunctionName=FUNCTION, AuthType="AWS_IAM", InvokeMode="RESPONSE_STREAM"
        )["FunctionUrl"]
    log("function url", url)

    return url


def wait_updated(lam) -> None:
    for _ in range(60):
        state = lam.get_function(FunctionName=FUNCTION)["Configuration"]
        if state.get("LastUpdateStatus") != "InProgress" and state.get("State") != "Pending":
            return
        time.sleep(2)


# ---------------------------------------------------------------- cloudfront


def ensure_site_bucket(s3, account: str) -> str:
    bucket = f"{NAME}-web-{account}"
    try:
        s3.head_bucket(Bucket=bucket)
    except ClientError:
        s3.create_bucket(
            Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": REGION}
        )
        s3.put_public_access_block(
            Bucket=bucket,
            PublicAccessBlockConfiguration={
                "BlockPublicAcls": True,
                "IgnorePublicAcls": True,
                "BlockPublicPolicy": True,
                "RestrictPublicBuckets": True,
            },
        )
        log("web bucket", "created")
    return bucket


def ensure_oac(cf, name: str, origin_type: str) -> str:
    for item in cf.list_origin_access_controls().get("OriginAccessControlList", {}).get(
        "Items", []
    ):
        if item["Name"] == name:
            return item["Id"]

    return cf.create_origin_access_control(
        OriginAccessControlConfig={
            "Name": name,
            "SigningProtocol": "sigv4",
            "SigningBehavior": "always",
            "OriginAccessControlOriginType": origin_type,
        }
    )["OriginAccessControl"]["Id"]


def distribution_config(bucket: str, function_host: str, s3_oac: str, lambda_oac: str) -> dict:
    return {
        "CallerReference": f"{NAME}-web",
        "Comment": "SEC filing assistant",
        "Enabled": True,
        "DefaultRootObject": "index.html",
        "Origins": {
            "Quantity": 2,
            "Items": [
                {
                    "Id": "site",
                    "DomainName": f"{bucket}.s3.{REGION}.amazonaws.com",
                    "S3OriginConfig": {"OriginAccessIdentity": ""},
                    "OriginAccessControlId": s3_oac,
                    # Stated rather than defaulted: UpdateDistribution requires the
                    # complete shape back and rejects a config that leaves these
                    # out, even though CreateDistribution fills them in for you.
                    **ORIGIN_DEFAULTS,
                },
                {
                    "Id": "api",
                    "DomainName": function_host,
                    "OriginAccessControlId": lambda_oac,
                    "CustomOriginConfig": {
                        "HTTPPort": 80,
                        "HTTPSPort": 443,
                        "OriginProtocolPolicy": "https-only",
                        "OriginSslProtocols": {"Quantity": 1, "Items": ["TLSv1.2"]},
                        # The tool loop can take a while; the default 30s read
                        # timeout would cut a long answer off mid-stream.
                        "OriginReadTimeout": 60,
                        "OriginKeepaliveTimeout": 5,
                    },
                    **ORIGIN_DEFAULTS,
                },
            ],
        },
        "DefaultCacheBehavior": {
            "TargetOriginId": "site",
            "ViewerProtocolPolicy": "redirect-to-https",
            "CachePolicyId": CACHE_OPTIMIZED,
            "Compress": True,
            "AllowedMethods": {
                "Quantity": 2,
                "Items": ["GET", "HEAD"],
                "CachedMethods": {"Quantity": 2, "Items": ["GET", "HEAD"]},
            },
        },
        "CacheBehaviors": {
            "Quantity": 1,
            "Items": [
                {
                    "PathPattern": "/api/*",
                    "TargetOriginId": "api",
                    "ViewerProtocolPolicy": "https-only",
                    # Never cache an answer, and pass the X-Principal header
                    # through — without the origin request policy CloudFront
                    # strips it and every request arrives unauthenticated.
                    "CachePolicyId": CACHE_DISABLED,
                    "OriginRequestPolicyId": ALL_VIEWER_EXCEPT_HOST,
                    "Compress": False,
                    "AllowedMethods": {
                        "Quantity": 7,
                        "Items": ["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"],
                        "CachedMethods": {"Quantity": 2, "Items": ["GET", "HEAD"]},
                    },
                }
            ],
        },
        # A single-page app owns its routes: a deep link is not a missing object.
        #
        # 404 only, deliberately. Custom error responses are distribution-wide, not
        # per-behaviour, so adding 403 here rewrites the API's 403s into the index
        # page with a 200 — an entitlement refusal arriving as a working HTML page.
        # That is why the bucket policy grants s3:ListBucket: without it S3 answers
        # 403 for a missing key and a deep link would never reach this rule.
        "CustomErrorResponses": {
            "Quantity": 1,
            "Items": [
                {
                    "ErrorCode": 404,
                    "ResponseCode": "200",
                    "ResponsePagePath": "/index.html",
                    "ErrorCachingMinTTL": 10,
                }
            ],
        },
        "PriceClass": "PriceClass_100",
    }


def overlay(base: dict, mine: dict) -> dict:
    """Deep-merge `mine` onto a copy of `base`, keeping every key `base` already has.

    UpdateDistribution demands the complete shape back — not just the parts you want
    changed — and the required set is deep and undocumented in practice
    (OriginCustomHeaders, OriginKeepaliveTimeout, SmoothStreaming, and on). Replacing
    the config with a hand-written one means discovering those fields one failed call
    at a time.

    Overlaying onto what CloudFront already returned skips all of that: the existing
    structures are complete by construction, so only the values this script actually
    manages are touched. Lists of origins and behaviours are matched by their natural
    key rather than by position, because position is not stable.
    """
    out = dict(base)
    for key, value in mine.items():
        current = out.get(key)
        if key == "Origins" and isinstance(current, dict):
            by_id = {o["Id"]: o for o in current.get("Items", [])}
            merged = [overlay(by_id.get(o["Id"], {}), o) for o in value["Items"]]
            out[key] = {"Quantity": len(merged), "Items": merged}
        elif key == "CacheBehaviors" and isinstance(current, dict):
            by_path = {b["PathPattern"]: b for b in current.get("Items", [])}
            merged = [overlay(by_path.get(b["PathPattern"], {}), b) for b in value["Items"]]
            out[key] = {"Quantity": len(merged), "Items": merged}
        elif isinstance(value, dict) and isinstance(current, dict):
            out[key] = overlay(current, value)
        else:
            out[key] = value
    return out


def ensure_distribution(cf, bucket: str, function_url: str, s3_oac: str, lambda_oac: str):
    host = function_url.replace("https://", "").rstrip("/")

    for item in cf.list_distributions().get("DistributionList", {}).get("Items", []):
        if item.get("Comment") != "SEC filing assistant":
            continue
        # Update rather than just report: otherwise a change to the config here
        # silently does nothing on every run after the first, which is the worst
        # property a deploy script can have.
        current = cf.get_distribution_config(Id=item["Id"])
        # Merge, do not replace. UpdateDistribution wants the whole config back,
        # including fields CloudFront filled in itself (Aliases, Logging, WebACLId,
        # HttpVersion...), and sending only the parts this script cares about is
        # rejected with "Aliases are missing for the resource".
        mine = distribution_config(bucket, host, s3_oac, lambda_oac)
        mine.pop("CallerReference", None)
        wanted = overlay(current["DistributionConfig"], mine)
        if wanted != current["DistributionConfig"]:
            cf.update_distribution(
                Id=item["Id"], IfMatch=current["ETag"], DistributionConfig=wanted
            )
            log("distribution", f"updated ({item['Id']})")
        else:
            log("distribution", f"unchanged ({item['Id']})")
        return item["Id"], item["DomainName"], item["ARN"]

    created = cf.create_distribution(
        DistributionConfig=distribution_config(bucket, host, s3_oac, lambda_oac)
    )["Distribution"]
    log("distribution", f"created ({created['Id']})")
    return created["Id"], created["DomainName"], created["ARN"]


def allow_cloudfront(s3, lam, bucket: str, account: str, dist_arn: str) -> None:
    """Both origins trust exactly one distribution and nothing else."""
    s3.put_bucket_policy(
        Bucket=bucket,
        Policy=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Principal": {"Service": "cloudfront.amazonaws.com"},
                        "Action": "s3:GetObject",
                        "Resource": f"arn:aws:s3:::{bucket}/*",
                        "Condition": {"StringEquals": {"AWS:SourceArn": dist_arn}},
                    },
                    {
                        # Lets S3 answer 404 instead of 403 for a key that is not
                        # there, which is what makes the SPA fallback above safe to
                        # scope to 404 alone.
                        "Effect": "Allow",
                        "Principal": {"Service": "cloudfront.amazonaws.com"},
                        "Action": "s3:ListBucket",
                        "Resource": f"arn:aws:s3:::{bucket}",
                        "Condition": {"StringEquals": {"AWS:SourceArn": dist_arn}},
                    }
                ],
            }
        ),
    )

    # Both actions, not just InvokeFunctionUrl. The function URL rejects a signed
    # CloudFront request with "requires both lambda:InvokeFunctionUrl and
    # lambda:InvokeFunction" when only the first is granted.
    for statement, action in (
        ("cloudfront-oac", "lambda:InvokeFunctionUrl"),
        ("cloudfront-oac-invoke", "lambda:InvokeFunction"),
    ):
        kwargs = dict(
            FunctionName=FUNCTION,
            StatementId=statement,
            Action=action,
            Principal="cloudfront.amazonaws.com",
            SourceArn=dist_arn,
        )
        # FunctionUrlAuthType is only accepted on the InvokeFunctionUrl statement;
        # sending it with InvokeFunction is rejected outright.
        if action.endswith("InvokeFunctionUrl"):
            kwargs["FunctionUrlAuthType"] = "AWS_IAM"
        try:
            lam.add_permission(**kwargs)
        except lam.exceptions.ResourceConflictException:
            pass
    log("origin policies", "cloudfront only")


def deploy_web(boto, account: str, dist_id: str, bucket: str) -> None:
    build = subprocess.run(
        ["npm", "--prefix", str(WEB), "run", "build"],
        capture_output=True, text=True, shell=sys.platform == "win32",
    )
    if build.returncode != 0:
        sys.exit(f"vite build failed:\n{build.stdout[-1500:]}{build.stderr[-1500:]}")
    log("web build", "ok")

    s3 = boto.client("s3", region_name=REGION)
    count = 0
    for path in DIST.rglob("*"):
        if not path.is_file():
            continue
        key = str(path.relative_to(DIST)).replace("\\", "/")
        ctype = mimetypes.guess_type(key)[0] or "application/octet-stream"
        # Hashed asset filenames may be cached forever; index.html must not be,
        # or a deploy ships new assets behind a stale page that cannot see them.
        cache = (
            "public,max-age=31536000,immutable"
            if key.startswith("assets/")
            else "no-cache"
        )
        s3.upload_file(
            str(path), bucket, key,
            ExtraArgs={"ContentType": ctype, "CacheControl": cache},
        )
        count += 1
    log("uploaded", f"{count} file(s)")

    boto.client("cloudfront").create_invalidation(
        DistributionId=dist_id,
        InvalidationBatch={
            "Paths": {"Quantity": 1, "Items": ["/*"]},
            "CallerReference": str(int(time.time())),
        },
    )
    log("invalidation", "/*")


# ---------------------------------------------------------------------- main


def whoami(session) -> str:
    """The account id, or one line about why we have no credentials.

    This account signs in through `aws login`, which hands back an assumed-role
    session rather than a long-lived key. The session lapses after a day or two and
    then every boto3 call raises on credential refresh — thirty lines of botocore
    traceback whose actual message is the last line. Checking STS first turns that
    into one sentence, before any resource has been touched.
    """
    try:
        return session.client("sts").get_caller_identity()["Account"]
    except Exception as e:
        kind = type(e).__name__
        if kind in ("LoginRefreshRequired", "UnauthorizedSSOTokenError", "TokenRetrievalError"):
            raise SystemExit(
                "\nAWS session has expired. Run `aws login`, then try again.\n"
            )
        if kind in ("NoCredentialsError", "ProfileNotFound", "CredentialRetrievalError"):
            raise SystemExit(f"\nNo usable AWS credentials ({kind}). Run `aws login`.\n")
        raise


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--api", action="store_true", help="deploy the Lambda only")
    ap.add_argument("--web", action="store_true", help="deploy the static site only")
    args = ap.parse_args()
    both = not (args.api or args.web)

    session = boto3.Session()
    account = whoami(session)
    env = env_file()

    print(f"\ndeploying to {REGION}, account {account}\n")

    lam = session.client("lambda", region_name=REGION)
    s3 = session.client("s3", region_name=REGION)
    cf = session.client("cloudfront")

    if args.api or both:
        function_url = deploy_api(session, account, env)
    else:
        function_url = lam.get_function_url_config(FunctionName=FUNCTION)["FunctionUrl"]

    bucket = ensure_site_bucket(s3, account)
    s3_oac = ensure_oac(cf, f"{NAME}-s3", "s3")
    lambda_oac = ensure_oac(cf, f"{NAME}-lambda", "lambda")
    dist_id, domain, dist_arn = ensure_distribution(cf, bucket, function_url, s3_oac, lambda_oac)
    allow_cloudfront(s3, lam, bucket, account, dist_arn)

    if args.web or both:
        deploy_web(session, account, dist_id, bucket)

    cloudwatch = session.client("cloudwatch", region_name=REGION)
    ensure_dashboard(cloudwatch, REGION, log)
    ensure_alarms(cloudwatch, REGION, log)

    print(f"\n  https://{domain}\n")
    print("  A new distribution takes 5-10 minutes to finish deploying.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
