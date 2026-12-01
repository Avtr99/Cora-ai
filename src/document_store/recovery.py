"""Crash recovery and stale document-lock cleanup.

Called once at startup to reconcile the ``document_store_documents`` and
``document_store_jobs`` tables after an ungraceful shutdown: in-flight
documents are flipped to ``failed`` so the UI shows a retry option instead
of a permanently stuck status, and document locks held by dead/missing jobs
are released.
"""

from __future__ import annotations

import sqlite3

from ..db.database import get_connection
from .schema import _INTERRUPTED_STATUSES


def _release_stale_document_locks(conn: sqlite3.Connection) -> int:
    """Clear document locks held by jobs that are no longer processing, or whose
    job row has been deleted (e.g. by ``ON DELETE CASCADE``). Without the
    ``NOT IN`` form, an orphaned ``processing_job_id`` pointing at a missing
    job row would never be cleared -- permanently locking the document.
    """
    cursor = conn.execute(
        """
        UPDATE document_store_documents
        SET processing_job_id = NULL, updated_at = CURRENT_TIMESTAMP
        WHERE processing_job_id IS NOT NULL
          AND processing_job_id NOT IN (
            SELECT id FROM document_store_jobs WHERE status = 'processing'
          )
        """
    )
    return cursor.rowcount


def recover_interrupted_documents(recover_queued_jobs: bool = True) -> int:
    """Mark documents stuck in an in-flight status as failed.

    Called once at startup. Returns the number of documents recovered.
    Each recovered document gets error="Interrupted by server restart" so
    the UI can surface a clear reason and the user can re-trigger ingestion.

    Also flips jobs left in 'processing' to 'failed' (a job that was actively
    running when the process died cannot be resumed mid-conversion). When
    ``recover_queued_jobs`` is True (the default, used by the in-process
    dispatch mode), jobs left in 'queued' are also flipped to 'failed' so the
    document_store_jobs table doesn't accumulate ghost rows, AND documents
    still at 'queued' (uploaded but never picked up before the crash) are
    flipped to 'failed' so the UI shows a clear retry option instead of a
    permanently stuck 'queued' document.

    When ``recover_queued_jobs`` is False (used in worker-dispatch mode),
    'queued' jobs AND documents are LEFT in place so the ingest-worker can
    pick them up after an API-container restart -- only 'processing' jobs
    (from a worker crash) are marked failed.

    Live in-flight jobs are never inspected here: a running job is bounded by
    the hard asyncio timeout in ``handlers._run_job_with_hard_timeout``,
    whose monotonic clock cannot be fooled by host sleep or clock jumps.
    """
    conn = get_connection()
    try:
        # Startup recovery: mark interrupted documents failed — a restarted
        # process has no in-flight job to resume. in_process mode also flips
        # 'queued' docs (their BackgroundTask died with the process, so the
        # document would stay 'queued' forever); worker mode leaves them for
        # the ingest-worker to pick up.
        doc_statuses = _INTERRUPTED_STATUSES + (("queued",) if recover_queued_jobs else ())
        doc_placeholders = ",".join("?" for _ in doc_statuses)
        cursor = conn.execute(
            f"""
            UPDATE document_store_documents
            SET status = 'failed',
                error = 'Interrupted by server restart',
                updated_at = CURRENT_TIMESTAMP
            WHERE status IN ({doc_placeholders})
            """,
            tuple(doc_statuses),
        )
        count = cursor.rowcount
        if recover_queued_jobs:
            job_cursor = conn.execute(
                """
                UPDATE document_store_jobs
                SET status = 'failed',
                    error = 'Interrupted by server restart',
                    updated_at = CURRENT_TIMESTAMP
                WHERE status IN ('queued', 'processing')
                """
            )
        else:
            # Worker startup: all 'processing' jobs are interrupted;
            # 'queued' jobs must survive so the worker can pick them up.
            job_cursor = conn.execute(
                """
                UPDATE document_store_jobs
                SET status = 'failed',
                    error = 'Interrupted by worker restart',
                    updated_at = CURRENT_TIMESTAMP
                WHERE status = 'processing'
                """
            )
        job_rows = job_cursor.rowcount
        released_locks = _release_stale_document_locks(conn)
        if count or job_rows or released_locks:
            conn.commit()
        return count
    finally:
        conn.close()
