"""
Shared ingestion-job progress helper.

Every stage of the ingestion pipeline must account for each document it
handles — success or failure — so that a job reaches
``processed_docs + failed_docs >= total_docs`` and flips to 'completed'.
Any code path that skips a document without counting it here leaves the
job stuck in 'running' forever (and the data source locked).

``increment_job_progress`` performs the counter increment and the
completion check in a single atomic UPDATE. Invalid/empty job ids are
silently ignored so test/legacy messages without a job never crash a
worker.
"""

import json
import logging
import uuid
from datetime import datetime, timezone

logger = logging.getLogger("job-progress")

MAX_ERROR_LOG_ENTRIES = 100


def make_error_entry(doc_id, stage: str, error: str) -> dict:
    """Build a standardized error_log entry for a failed document."""
    return {
        "doc_id": str(doc_id),
        "stage": stage,
        "error": str(error)[:500],
        "ts": datetime.now(timezone.utc).isoformat(),
    }


async def increment_job_progress(pg, job_id, processed: int = 0, failed: int = 0, error_entry: dict | None = None):
    """Atomically increment job counters and mark the job completed when done.

    - processed_docs += processed, failed_docs += failed
    - status/completed_at flip to 'completed'/NOW() once
      processed + failed >= total_docs (and total_docs > 0)
    - error_entry (dict) is appended to error_log (jsonb array), keeping
      the most recent MAX_ERROR_LOG_ENTRIES entries in original order.

    Empty or non-UUID job_id is silently skipped.
    """
    if not job_id:
        return
    try:
        job_uuid = uuid.UUID(str(job_id))
    except (ValueError, AttributeError, TypeError):
        return
    try:
        async with pg.acquire() as conn:
            if error_entry is not None:
                await conn.execute(
                    """
                    UPDATE ingestion_jobs
                    SET processed_docs = processed_docs + $2,
                        failed_docs = failed_docs + $3,
                        status = CASE
                            WHEN processed_docs + $2 + failed_docs + $3 >= total_docs AND total_docs > 0
                            THEN 'completed' ELSE status END,
                        completed_at = CASE
                            WHEN processed_docs + $2 + failed_docs + $3 >= total_docs AND total_docs > 0
                            THEN NOW() ELSE completed_at END,
                        error_log = (
                            SELECT COALESCE(jsonb_agg(e ORDER BY ord), '[]'::jsonb)
                            FROM (
                                SELECT e, ord
                                FROM jsonb_array_elements(error_log || $4::jsonb) WITH ORDINALITY AS t(e, ord)
                                ORDER BY ord DESC LIMIT 100
                            ) s
                        )
                    WHERE id = $1
                    """,
                    job_uuid, processed, failed, json.dumps([error_entry]),
                )
            else:
                await conn.execute(
                    """
                    UPDATE ingestion_jobs
                    SET processed_docs = processed_docs + $2,
                        failed_docs = failed_docs + $3,
                        status = CASE
                            WHEN processed_docs + $2 + failed_docs + $3 >= total_docs AND total_docs > 0
                            THEN 'completed' ELSE status END,
                        completed_at = CASE
                            WHEN processed_docs + $2 + failed_docs + $3 >= total_docs AND total_docs > 0
                            THEN NOW() ELSE completed_at END
                    WHERE id = $1
                    """,
                    job_uuid, processed, failed,
                )
    except Exception as e:
        logger.warning("Failed to update job progress for job_id=%s: %s", job_id, e)
