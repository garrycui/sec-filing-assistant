"""Lakeflow Declarative Pipeline: raw SEC data in a volume -> bronze -> silver -> gold.

Runs on serverless pipeline compute. Created and refreshed by `scripts/filing_watch.py`.

    volume/companyfacts/<date>/<TICKER>.json   (written daily by jobs/ingest_facts.py)
    volume/chunks/<TICKER>-<FY>.jsonl          (filing text, uploaded by the setup script)

Bronze keeps what arrived, unparsed, so a parsing bug is fixed by re-running silver rather
than re-downloading. Silver applies the period logic from `filing_watch/xbrl.py` (the same
code the original loader used, so the two cannot drift). Gold is where "what changed"
is decided, in SQL: the magnitude of a change is a number the agents read, not a judgement
they make. Expectations are the data-quality gate: a row that fails is dropped and counted
in the pipeline's event log, visible in the pipeline UI.
"""

import sys

import dlt
from pyspark.sql import functions as F

# The pipeline's root folder holds filing_watch/ beside this file.
_root = spark.conf.get("fw.root", "")  # noqa: F821 - `spark` is injected by the runtime
if _root and _root not in sys.path:
    sys.path.insert(0, _root)

from filing_watch import xbrl  # noqa: E402

VOLUME = spark.conf.get("fw.volume")  # noqa: F821

# The metrics a change can be detected on. Debt and inventory rising is the adverse
# direction; for everything else, falling is.
KEY_TAGS = [
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "NetIncomeLoss",
    "GrossProfit",
    "OperatingIncomeLoss",
    "EarningsPerShareDiluted",
    "CashAndCashEquivalentsAtCarryingValue",
    "LongTermDebt",
    "ResearchAndDevelopmentExpense",
    "InventoryNet",
    "NetCashProvidedByUsedInOperatingActivities",
]
RISING_IS_ADVERSE = ["LongTermDebt", "InventoryNet"]
# Spending more on R&D is neither good nor bad news on its own.
NO_DIRECTION = ["ResearchAndDevelopmentExpense"]

NOTABLE, MAJOR = 0.10, 0.25


# ------------------------------------------------------------------ bronze


@dlt.table(comment="Raw SEC companyfacts JSON, one row per downloaded file.")
def bronze_companyfacts():
    return (
        spark.readStream.format("cloudFiles")  # noqa: F821
        .option("cloudFiles.format", "text")
        .option("wholetext", "true")
        .load(f"{VOLUME}/companyfacts/")
        .select(
            F.col("value").alias("payload"),
            F.col("_metadata.file_path").alias("source_file"),
            F.col("_metadata.file_modification_time").alias("ingested_at"),
        )
        .withColumn("ticker", F.regexp_extract("source_file", r"/([A-Z]+)\.json$", 1))
    )


@dlt.table(comment="Filing text chunks as uploaded.")
def bronze_filing_chunks():
    return (
        spark.readStream.format("cloudFiles")  # noqa: F821
        .option("cloudFiles.format", "json")
        .option("cloudFiles.schemaHints", "fiscal_year INT")
        .load(f"{VOLUME}/chunks/")
        .withColumn("source_file", F.col("_metadata.file_path"))
    )


# ------------------------------------------------------------------ silver

FACT_SCHEMA = (
    "ticker string, cik bigint, fiscal_year int, fiscal_period string, tag string, "
    "label string, value double, unit string, start_date date, end_date date, form string"
)


def _flatten_partition(batches):
    import json

    import pandas as pd

    for pdf in batches:
        for ticker, payload in zip(pdf["ticker"], pdf["payload"]):
            if ticker not in xbrl.COMPANIES:
                continue
            facts = xbrl.flatten(ticker, json.loads(payload))
            yield pd.DataFrame([f.__dict__ for f in facts])


@dlt.table(comment="One row per fact, labelled by the fiscal period it measures.")
@dlt.expect_or_drop("value present", "value IS NOT NULL")
@dlt.expect_or_drop("known period", "fiscal_period IN ('FY','Q1','Q2','Q3','Q4')")
@dlt.expect("plausible year", "fiscal_year BETWEEN 2000 AND 2100")
def silver_facts():
    raw = dlt.read("bronze_companyfacts")
    # Each company's latest download wins; older files stay in bronze as history.
    latest = raw.groupBy("ticker").agg(F.max("ingested_at").alias("ingested_at"))
    return raw.join(latest, ["ticker", "ingested_at"]).select("ticker", "payload").mapInPandas(
        _flatten_partition, FACT_SCHEMA
    )


@dlt.table(
    comment="Filing text chunks; the Vector Search index syncs from this table.",
    # Delta Sync indexes read the change data feed to stay current incrementally.
    table_properties={"delta.enableChangeDataFeed": "true"},
)
@dlt.expect_or_drop("has id", "chunk_id IS NOT NULL")
@dlt.expect_or_drop("has text", "length(text) > 50")
def silver_filing_chunks():
    return dlt.read_stream("bronze_filing_chunks").select(
        "chunk_id", "ticker", "fiscal_year", "item", "section", "doc_type", "text"
    )


# ------------------------------------------------------------------ gold


@dlt.table(comment="Year-over-year change of each key metric, per filing. Magnitude decided here.")
def gold_quarterly_changes():
    facts = dlt.read("silver_facts").where(F.col("tag").isin(KEY_TAGS))
    # The last three fiscal years. A join, not .first(): actions are not allowed while the
    # pipeline is still building its graph.
    newest = facts.agg(F.max("fiscal_year").alias("newest"))
    recent = facts.crossJoin(newest).where(F.col("fiscal_year") >= F.col("newest") - 2).drop("newest")
    prior = facts.select(
        "ticker", "tag", "unit", "fiscal_period",
        (F.col("fiscal_year") + 1).alias("fiscal_year"),
        F.col("value").alias("prior_value"),
    )
    joined = recent.join(prior, ["ticker", "tag", "unit", "fiscal_period", "fiscal_year"], "left")
    pct = F.when(
        F.col("prior_value").isNotNull() & (F.col("prior_value") != 0),
        (F.col("value") - F.col("prior_value")) / F.abs(F.col("prior_value")),
    )
    out = (
        joined.withColumn("pct_change", pct)
        .withColumn(
            "magnitude",
            F.when(F.col("pct_change").isNull(), "minor")
            .when(F.abs("pct_change") >= MAJOR, "major")
            .when(F.abs("pct_change") >= NOTABLE, "notable")
            .otherwise("minor"),
        )
        .withColumn(
            "adverse",
            F.when(F.col("pct_change").isNull() | F.col("tag").isin(NO_DIRECTION), False)
            .when(F.col("tag").isin(RISING_IS_ADVERSE), F.col("pct_change") > 0)
            .otherwise(F.col("pct_change") < 0),
        )
        .withColumn(
            "filing_id",
            F.concat_ws("-", "ticker", F.col("fiscal_year").cast("string"), "fiscal_period"),
        )
        .withColumn(
            "change_id",
            F.concat(
                F.lit("chg_"),
                F.substring(
                    F.sha2(F.concat_ws("|", "filing_id", "tag", "unit"), 256), 1, 12
                ),
            ),
        )
    )
    return out.select(
        "change_id", "filing_id", "ticker", "fiscal_year", "fiscal_period", "tag",
        "label", "unit", "value", "prior_value", "pct_change", "magnitude", "adverse",
        "end_date",
    ).dropDuplicates(["change_id"])


@dlt.table(comment="One row per filing period: the units of work the agents process.")
def gold_filings():
    return (
        dlt.read("gold_quarterly_changes")
        .groupBy("filing_id", "ticker", "fiscal_year", "fiscal_period")
        .agg(
            F.max("end_date").alias("period_end"),
            F.count("*").alias("n_changes"),
            F.sum(F.when(F.col("magnitude") == "notable", 1).otherwise(0)).alias("n_notable"),
            F.sum(F.when(F.col("magnitude") == "major", 1).otherwise(0)).alias("n_major"),
        )
    )
