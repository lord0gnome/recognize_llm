"""Persistent SQLite-backed job queue with a small worker pool.

This is the bulk path: upload events and backfill both enqueue ``(user_id, file_id)`` jobs which a
configurable number of worker threads drain at a controlled rate, so the local vision model is
never flooded. State lives on disk so the queue survives an exApp restart (resumable backfill).
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

import activity
import settings as settings_mod
from nc_py_api import NextcloudApp
from nc_py_api.ex_app import LogLvl, persistent_storage

MAX_ATTEMPTS = 3
# A job still 'processing' after this long is treated as wedged (dead/blocked worker) and requeued.
# Must exceed the worst-case single attempt: ffprobe(30s) + 9×ffmpeg(30s) + vision(≤180s) ≈ 8 min.
STUCK_JOB_TIMEOUT = 900
# The worker reuses one NextcloudApp for its lifetime; if its session goes stale (dead keep-alive
# connection / stale capabilities) EVERY call starts failing (400) or hanging and no job completes.
# After this many consecutive failures, rebuild the session — a fresh nc is exactly what a container
# restart used to provide. Cooldown prevents thrashing when Nextcloud itself is genuinely down.
NC_REFRESH_AFTER_FAILURES = 3
NC_REFRESH_COOLDOWN = 30
# ── Never-stuck retry policy ────────────────────────────────────────────────────────────────────
# Infrastructure-flavoured failures (transport races, NC restarts, gateway blips) are requeued
# WITHOUT burning an attempt: the job rotates to the back of the queue and is retried forever.
# Each one also pauses the worker with escalating backoff and rebuilds the session, so a failure
# storm slows the loop OUT of the ~5s keep-alive danger window instead of tightening into it
# (the historic "queue frozen until restart" trap — see OPERATIONS.md). Statuses NOT listed here
# (403, 404, 422, ...) are job-level: they burn attempts and can park a job in 'failed'.
# 996/997/999 are nc_py_api's OCS pseudo-statuses (RESPOND_SERVER_ERROR / RESPOND_UNAUTHORISED /
# unknown error) — the OCS-envelope twins of 500/401. 998 (= not found) stays job-level.
TRANSIENT_HTTP_STATUSES = {400, 401, 408, 425, 429, 500, 502, 503, 504, 996, 997, 999}
TRANSIENT_BACKOFF_BASE = 5.0
TRANSIENT_BACKOFF_CAP = 300.0
_DB = os.path.join(persistent_storage(), "recognize_llm_queue.db")
_claim_lock = threading.Lock()


def _connect() -> sqlite3.Connection:
    # 60s busy timeout so a brief lock from a concurrent writer (clustering / thumbnail passes) waits
    # instead of raising OperationalError; WAL + synchronous=NORMAL keep writers short and concurrent.
    con = sqlite3.connect(_DB, timeout=60)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=60000")
    con.execute("PRAGMA synchronous=NORMAL")
    con.row_factory = sqlite3.Row
    return con


def _vision_reachable(cfg) -> bool:
    """True once the model is on the GPU and answering. Gate-aware (see vision_client.backend_ready):
    while the GPU broker has the card with another tenant, the token-logger gate answers 503 and
    this stays False, without the probe itself waking the broker."""
    import vision_client
    return vision_client.backend_ready(cfg)


# How often a yielding worker re-checks whether the broker gave the card back to the LLM. The
# broker's own give-back follows `restore_after_idle_seconds` (90 s) of idle ComfyUI, so a short
# fixed poll resumes promptly; the probe is one local GET.
GPU_YIELD_POLL = 15.0
GPU_YIELD_REASON = ("GPU in use by another tenant (GPU broker) or model loading. The queue yields "
                    "and resumes when the broker hands the card back to the LLM.")


def _has_pending() -> bool:
    with _connect() as con:
        return con.execute("SELECT 1 FROM jobs WHERE status='pending' LIMIT 1").fetchone() is not None


def _safe_log(nc, msg: str) -> None:
    """Log to Nextcloud without ever raising — logging failures must not bubble into the worker loop.
    Also lands in the dashboard's "recent events" list (activity), since every caller is a notable
    engine event (outage, backoff, respawn, job error)."""
    activity.event(msg.removeprefix("recognize_llm: "))
    try:
        nc.log(LogLvl.ERROR, msg)
    except Exception:
        pass


def _add_column(con: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    """Idempotently add a column (SQLite has no ADD COLUMN IF NOT EXISTS)."""
    cols = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


_RECENT_LIMIT = 50


def init_db() -> None:
    with _connect() as con:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                user_id   TEXT NOT NULL,
                file_id   INTEGER NOT NULL,
                status    TEXT NOT NULL DEFAULT 'pending',
                source    TEXT NOT NULL DEFAULT 'manual',
                force     INTEGER NOT NULL DEFAULT 0,
                attempts  INTEGER NOT NULL DEFAULT 0,
                error     TEXT NOT NULL DEFAULT '',
                updated_at INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, file_id)
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS recent_results (
                file_id      INTEGER NOT NULL,
                user_id      TEXT NOT NULL,
                processed_at INTEGER NOT NULL,
                name         TEXT NOT NULL DEFAULT '',
                path         TEXT NOT NULL DEFAULT '',
                description  TEXT NOT NULL DEFAULT '',
                tags         TEXT NOT NULL DEFAULT '[]',
                PRIMARY KEY (file_id)
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS face_embeddings (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id    TEXT NOT NULL,
                file_id    INTEGER NOT NULL,
                face_index INTEGER NOT NULL,
                embedding  BLOB NOT NULL,
                cluster_id INTEGER NOT NULL DEFAULT -1,
                created_at INTEGER NOT NULL DEFAULT 0,
                UNIQUE(user_id, file_id, face_index)
            )
            """
        )
        # M7: face review needs a bounding box (to crop thumbnails) and a detection score
        # (to pick the sharpest face as a person's representative). Added post-hoc so existing
        # embedding rows survive; new columns default empty and get populated on next extraction.
        _add_column(con, "face_embeddings", "bbox", "TEXT NOT NULL DEFAULT ''")
        _add_column(con, "face_embeddings", "det_score", "REAL NOT NULL DEFAULT 0")
        con.execute("CREATE INDEX IF NOT EXISTS idx_face_emb_person ON face_embeddings(user_id, cluster_id)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_face_emb_file ON face_embeddings(user_id, file_id)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status_updated ON jobs(status, updated_at)")

        # Small JPEG face crops (~112px) shown in the People review UI. Kept in a side table so
        # the embeddings table stays lean and thumbnails can be pruned independently.
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS face_thumbs (
                face_id INTEGER PRIMARY KEY,
                jpeg    BLOB NOT NULL
            )
            """
        )
        # A "person" is a stable identity: its person_id is preserved across re-clustering runs by
        # matching cluster centroids (not DBSCAN's volatile labels), so user-given names, merges and
        # splits survive. cluster_id in face_embeddings holds this person_id (-1 = unassigned).
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS face_persons (
                user_id        TEXT NOT NULL,
                person_id      INTEGER NOT NULL,
                name           TEXT NOT NULL DEFAULT '',
                tag_id         INTEGER NOT NULL DEFAULT -1,
                centroid       BLOB,
                sample_face_id INTEGER NOT NULL DEFAULT -1,
                face_count     INTEGER NOT NULL DEFAULT 0,
                ignored        INTEGER NOT NULL DEFAULT 0,
                updated_at     INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, person_id)
            )
            """
        )
        # Monotonic per-user person_id allocator so ids are never reused (stable across deletes).
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS face_meta (
                user_id        TEXT PRIMARY KEY,
                next_person_id INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        # Legacy table from the pre-M7 clustering prototype; superseded by face_persons. Kept
        # (unused) so an in-place upgrade doesn't drop data mid-migration.
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS face_clusters (
                user_id       TEXT NOT NULL,
                cluster_id    INTEGER NOT NULL,
                tag_name      TEXT NOT NULL,
                file_ids_json TEXT NOT NULL DEFAULT '[]',
                PRIMARY KEY (user_id, cluster_id)
            )
            """
        )
        # Per-user high-water mark for the periodic backstop scan (lib/file_events.PollLoop):
        # the newest file mtime we've already enqueued for a user, so each scan only picks up
        # genuinely new files instead of re-walking the whole library every cycle.
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS scan_state (
                user_id    TEXT PRIMARY KEY,
                last_mtime INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS tag_merge_runs (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at        INTEGER NOT NULL,
                finished_at       INTEGER NOT NULL DEFAULT 0,
                phase             TEXT NOT NULL DEFAULT 'analyzing',
                include_uppercase INTEGER NOT NULL DEFAULT 0,
                tags_total        INTEGER NOT NULL DEFAULT 0,
                chunks_total      INTEGER NOT NULL DEFAULT 0,
                chunks_done       INTEGER NOT NULL DEFAULT 0,
                error             TEXT NOT NULL DEFAULT ''
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS tag_merge_pairs (
                run_id           INTEGER NOT NULL,
                source           TEXT NOT NULL,
                canonical        TEXT NOT NULL,
                source_tag_id    INTEGER NOT NULL DEFAULT -1,
                canonical_tag_id INTEGER NOT NULL DEFAULT -1,
                source_count     INTEGER NOT NULL DEFAULT 0,
                canonical_count  INTEGER NOT NULL DEFAULT 0,
                reason           TEXT NOT NULL DEFAULT '',
                status           TEXT NOT NULL DEFAULT 'proposed',
                error            TEXT NOT NULL DEFAULT '',
                updated_at       INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (run_id, source)
            )
            """
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_tag_merge_pairs_status ON tag_merge_pairs(run_id, status)"
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS tag_aliases (
                source     TEXT PRIMARY KEY,
                canonical  TEXT NOT NULL,
                run_id     INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        # Any job left in 'processing' on startup is orphaned (container died mid-job).
        # Burn an attempt: if the job itself killed the process (e.g. an OOM poison pill —
        # a media file whose decode exceeds the memory limit), an un-burned requeue would
        # crash-loop the container forever. Three crashes park it in 'failed' like any other
        # job-level problem, and the queue moves on.
        con.execute(
            "UPDATE jobs SET "
            "status=CASE WHEN attempts + 1 < ? THEN 'pending' ELSE 'failed' END, "
            "attempts=attempts + 1, "
            "error='interrupted: container died while processing (possible OOM)', "
            "updated_at=? WHERE status='processing'",
            (MAX_ATTEMPTS, int(time.time())),
        )
        # An analyze interrupted by a restart is cheap to re-run; mark it failed so the UI
        # offers a fresh start. Runs mid-'applying' stay as-is (apply is resumable by re-trigger).
        con.execute(
            "UPDATE tag_merge_runs SET phase='failed', error='interrupted by restart' "
            "WHERE phase='analyzing'"
        )


def enqueue(user_id: str, file_id: int, source: str = "manual", force: bool = False) -> None:
    # Without force (backfill/event), don't reset already-done or in-flight jobs.
    # With force (manual re-describe), always reset so the file is reprocessed.
    conflict = (
        "DO UPDATE SET status='pending', source=excluded.source, force=excluded.force, "
        "attempts=0, error='', updated_at=excluded.updated_at"
        + ("" if force else " WHERE jobs.status NOT IN ('done', 'processing')")
    )
    with _connect() as con:
        con.execute(
            f"""
            INSERT INTO jobs (user_id, file_id, status, source, force, attempts, error, updated_at)
            VALUES (?, ?, 'pending', ?, ?, 0, '', ?)
            ON CONFLICT(user_id, file_id) {conflict}
            """,
            (user_id, int(file_id), source, 1 if force else 0, int(time.time())),
        )


def get_scan_watermark(user_id: str) -> int | None:
    """Newest file mtime already scanned for *user_id*, or None if never scanned."""
    with _connect() as con:
        row = con.execute(
            "SELECT last_mtime FROM scan_state WHERE user_id=?", (user_id,)
        ).fetchone()
    return int(row["last_mtime"]) if row else None


def set_scan_watermark(user_id: str, last_mtime: int) -> None:
    """Advance (never lower) the per-user backstop-scan high-water mark."""
    with _connect() as con:
        con.execute(
            "INSERT INTO scan_state (user_id, last_mtime) VALUES (?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET last_mtime=MAX(scan_state.last_mtime, excluded.last_mtime)",
            (user_id, int(last_mtime)),
        )


def known_user_ids() -> list[str]:
    """Every user we've ever queued, scanned, or extracted a face for — the backstop scan's user
    set when the provisioning (users) scope isn't available to enumerate all accounts."""
    with _connect() as con:
        rows = con.execute(
            "SELECT user_id FROM jobs "
            "UNION SELECT user_id FROM scan_state "
            "UNION SELECT user_id FROM face_embeddings"
        ).fetchall()
    return [r["user_id"] for r in rows]


def status(user_id: str | None = None) -> dict:
    with _connect() as con:
        if user_id:
            rows = con.execute(
                "SELECT status, COUNT(*) c FROM jobs WHERE user_id=? GROUP BY status", (user_id,)
            ).fetchall()
        else:
            rows = con.execute("SELECT status, COUNT(*) c FROM jobs GROUP BY status").fetchall()
    counts = {r["status"]: r["c"] for r in rows}
    return {
        "pending": counts.get("pending", 0),
        "processing": counts.get("processing", 0),
        "done": counts.get("done", 0),
        "failed": counts.get("failed", 0),
        "total": sum(counts.values()),
    }


def throughput(now: float | None = None) -> dict:
    """Completions (done, incl. skipped) over the last 15 min / hour, and the latest one."""
    now = int(now or time.time())
    with _connect() as con:
        r = con.execute(
            "SELECT MAX(updated_at) last, "
            "SUM(CASE WHEN updated_at >= ? THEN 1 ELSE 0 END) q, "
            "SUM(CASE WHEN updated_at >= ? THEN 1 ELSE 0 END) h "
            "FROM jobs WHERE status='done'",
            (now - 900, now - 3600),
        ).fetchone()
    return {"last_done_ts": r["last"] or 0, "done_last_15min": r["q"] or 0, "done_last_hour": r["h"] or 0}


def status_by_user() -> list[dict]:
    """Per-user job counts, busiest queues first (admin dashboard)."""
    with _connect() as con:
        rows = con.execute(
            "SELECT user_id, status, COUNT(*) c FROM jobs GROUP BY user_id, status"
        ).fetchall()
    per: dict[str, dict] = {}
    for r in rows:
        u = per.setdefault(
            r["user_id"],
            {"user_id": r["user_id"], "pending": 0, "processing": 0, "done": 0, "failed": 0},
        )
        u[r["status"]] = r["c"]
    for u in per.values():
        u["total"] = u["pending"] + u["processing"] + u["done"] + u["failed"]
    return sorted(
        per.values(),
        key=lambda u: (-(u["pending"] + u["processing"] + u["failed"]), u["user_id"]),
    )


def record_recent(user_id: str, file_id: int, name: str, path: str, description: str, tags: list[str]) -> None:
    with _connect() as con:
        con.execute(
            "INSERT OR REPLACE INTO recent_results "
            "(file_id, user_id, processed_at, name, path, description, tags) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (file_id, user_id, int(time.time()), name, path, description, json.dumps(tags)),
        )
        con.execute(
            "DELETE FROM recent_results WHERE file_id NOT IN "
            "(SELECT file_id FROM recent_results ORDER BY processed_at DESC LIMIT ?)",
            (_RECENT_LIMIT,),
        )


def retry_failed(user_id: str | None = None) -> int:
    """Reset failed jobs to pending. Returns the number of jobs reset."""
    with _connect() as con:
        if user_id:
            cur = con.execute(
                "UPDATE jobs SET status='pending', attempts=0, error='', updated_at=? "
                "WHERE status='failed' AND user_id=?",
                (int(time.time()), user_id),
            )
        else:
            cur = con.execute(
                "UPDATE jobs SET status='pending', attempts=0, error='', updated_at=? WHERE status='failed'",
                (int(time.time()),),
            )
        return cur.rowcount


def get_recent(limit: int = 20, user_id: str | None = None) -> list[dict]:
    with _connect() as con:
        if user_id:
            rows = con.execute(
                "SELECT file_id, user_id, processed_at, name, path, description, tags "
                "FROM recent_results WHERE user_id=? ORDER BY processed_at DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT file_id, user_id, processed_at, name, path, description, tags "
                "FROM recent_results ORDER BY processed_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return [
        {
            "file_id": r[0],
            "user_id": r[1],
            "processed_at": r[2],
            "name": r[3],
            "path": r[4],
            "description": r[5],
            "tags": json.loads(r[6]),
        }
        for r in rows
    ]


def _claim() -> dict | None:
    """Atomically move one pending job to 'processing' and return it, along with its claim stamp.

    The stamp lets _finish/_requeue verify the row is still THIS worker's claim: if the attempt
    outlived STUCK_JOB_TIMEOUT, the reaper requeued the job and another worker may hold it now —
    the stale worker's write must become a no-op instead of clobbering the fresh claim."""
    with _claim_lock, _connect() as con:
        row = con.execute(
            "SELECT user_id, file_id, source, force, attempts FROM jobs WHERE status='pending' "
            "ORDER BY updated_at LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        now = int(time.time())
        con.execute(
            "UPDATE jobs SET status='processing', updated_at=? WHERE user_id=? AND file_id=?",
            (now, row["user_id"], row["file_id"]),
        )
        return {**dict(row), "claim_ts": now}


def _is_transient_infra_error(e: Exception) -> bool:
    """True for failures that indicate infrastructure trouble (dead keep-alive reuse, NC or
    gateway hiccup, network blip) rather than a problem with the job itself. A definitive HTTP
    status outside TRANSIENT_HTTP_STATUSES is a job-level answer; only status-less errors fall
    back to exception-type checks (requests-style HTTPError subclasses OSError, so the status
    check MUST come first or every 4xx would count as transient)."""
    status = getattr(e, "status_code", None)  # nc_py_api NextcloudException
    if not status:
        resp = getattr(e, "response", None)   # niquests/requests HTTPError (dav.py raise_for_status)
        status = getattr(resp, "status_code", None)
    if status:
        return status in TRANSIENT_HTTP_STATUSES
    # Deliberately NOT bare OSError: PIL raises OSError subclasses for corrupt images/frames,
    # and those are the file's fault, not the network's.
    if isinstance(e, (ConnectionError, TimeoutError)):
        return True
    mod = type(e).__module__ or ""
    return mod.startswith(("niquests", "urllib3", "http.client", "ssl", "socket"))


def _requeue(row: dict, error: str = "") -> None:
    """Put a claimed job back to pending WITHOUT burning an attempt (infrastructure outage,
    not a job problem). Bumping updated_at sends it to the back of the queue, so one
    backend-crashing file rotates behind every other pending job instead of head-blocking.
    The error text is recorded so endlessly-rotating jobs stay visible on the dashboard.
    No-op if the row is no longer this worker's claim (see _claim)."""
    with _connect() as con:
        con.execute(
            "UPDATE jobs SET status='pending', error=?, updated_at=? "
            "WHERE user_id=? AND file_id=? AND status='processing' AND updated_at=?",
            (error[:1000], int(time.time()), row["user_id"], row["file_id"], row["claim_ts"]),
        )


def _finish(row: dict, status_: str, error: str = "") -> None:
    """Complete the claimed attempt. No-op if the row is no longer this worker's claim (see _claim)."""
    with _connect() as con:
        con.execute(
            "UPDATE jobs SET status=?, attempts=attempts+1, error=?, updated_at=? "
            "WHERE user_id=? AND file_id=? AND status='processing' AND updated_at=?",
            (status_, error[:1000], int(time.time()), row["user_id"], row["file_id"],
             row["claim_ts"]),
        )


def reap_stuck_jobs(max_age: int = STUCK_JOB_TIMEOUT) -> int:
    """Requeue jobs wedged in 'processing' (dead/blocked worker); fail those out of attempts.

    Runtime counterpart to the startup-only reset in ``init_db``: lets a stalled job self-heal without
    a container restart. Returns the number of rows reset.
    """
    cutoff = int(time.time()) - max_age
    with _connect() as con:
        cur = con.execute(
            "UPDATE jobs SET "
            "  status=CASE WHEN attempts + 1 < ? THEN 'pending' ELSE 'failed' END, "
            "  attempts=attempts + 1, "
            "  error='reaped: stuck in processing', "
            "  updated_at=? "
            "WHERE status='processing' AND updated_at < ?",
            (MAX_ATTEMPTS, int(time.time()), cutoff),
        )
        return cur.rowcount


# The running pool (set by Workers.start), for the dashboard's live engine status.
ACTIVE: "Workers | None" = None


def engine_status(user_id: str | None = None, include_details: bool = False) -> dict:
    """Queue counts + live engine verdict (see activity.engine_status)."""
    counts = status(user_id=user_id)
    w = ACTIVE
    eng = activity.engine_status(
        counts=status(user_id=None),  # health is about the shared engine, not one user's slice
        throughput=throughput(),
        workers_alive=w.alive() if w else 0,
        concurrency=w.concurrency if w else 0,
        include_details=include_details,
    )
    counts["engine"] = eng
    return counts


class Workers:
    """Owns the worker threads plus a supervisor that respawns dead workers and reaps stuck jobs."""

    def __init__(self):
        self._stop = threading.Event()
        # One thread per slot 0..concurrency-1. A slot >= the target concurrency retires itself
        # after its current job, so the pool can shrink without interrupting work.
        self._threads: dict[int, threading.Thread] = {}
        self._concurrency = 0
        self._lock = threading.Lock()
        self._supervisor: threading.Thread | None = None
        self._outage_reason = ""
        self._last_transient = ""

    def start(self, concurrency: int) -> None:
        global ACTIVE
        ACTIVE = self
        self._stop.clear()
        self.set_concurrency(concurrency)
        if self._supervisor is None or not self._supervisor.is_alive():
            self._supervisor = threading.Thread(target=self._supervise, name="recognize-llm-supervisor", daemon=True)
            self._supervisor.start()

    @property
    def concurrency(self) -> int:
        return self._concurrency

    def set_concurrency(self, concurrency: int) -> bool:
        """Grow or shrink the pool to *concurrency* (min 1). Returns True if the target changed."""
        concurrency = max(1, int(concurrency))
        changed = concurrency != self._concurrency
        self._concurrency = concurrency
        self._ensure_workers()
        return changed

    def alive(self) -> int:
        return sum(1 for slot, t in self._threads.items() if slot < self._concurrency and t.is_alive())

    def _ensure_workers(self) -> None:
        """Drop dead threads and (re)spawn any missing slot below the target concurrency."""
        if self._stop.is_set():
            return
        with self._lock:
            self._threads = {slot: t for slot, t in self._threads.items() if t.is_alive()}
            for slot in range(self._concurrency):
                if slot not in self._threads:
                    t = threading.Thread(target=self._loop, args=(slot,),
                                         name=f"recognize-llm-worker-{slot}", daemon=True)
                    t.start()
                    self._threads[slot] = t

    def _supervise(self) -> None:
        """Every 60s: respawn any worker that died, and requeue jobs wedged in 'processing'."""
        nc = NextcloudApp()
        while not self._stop.wait(60):
            try:
                before = self.alive()
                self._ensure_workers()
                if before < self._concurrency:
                    _safe_log(nc, f"recognize_llm: supervisor respawned worker(s) ({before}/{self._concurrency} alive)")
                reaped = reap_stuck_jobs()
                if reaped:
                    _safe_log(nc, f"recognize_llm: supervisor requeued {reaped} stuck job(s)")
            except Exception as e:
                _safe_log(nc, f"recognize_llm: supervisor error: {e}")

    def stop(self) -> None:
        self._stop.set()

    def _loop(self, slot: int = 0) -> None:
        activity.bind_slot(slot)
        try:
            self._loop_inner(slot)
        finally:
            activity.clear_slot(slot)

    def _loop_inner(self, slot: int) -> None:
        nc = NextcloudApp()
        idle_marked = False
        idle = 0.0
        fails = 0            # consecutive job failures — a run of these means the nc session went bad
        last_refresh = 0.0
        transient_streak = 0  # consecutive infrastructure failures — drives the escalating backoff
        while not self._stop.is_set():
            if slot >= self._concurrency:
                return  # concurrency was lowered: retire between jobs, never mid-job
            # Outer guard: a failure in _claim / _finish / logging must NEVER kill the worker thread,
            # or the (single) worker dies silently and the queue stalls until a container restart.
            try:
                # Background work never takes the GPU from another tenant: if the broker has given
                # the card to ComfyUI/the audio studio, wait for its give-back instead of sending a
                # generation, which would make the token-logger gate ask the broker to evict them.
                if _has_pending() and self._gpu_busy(nc):
                    self._outage_reason = GPU_YIELD_REASON
                    self._wait_for_vision(nc, slot, yielding=True)
                    continue
                row = _claim()
                if row is None:
                    if not idle_marked:
                        activity.set_slot(slot, activity.IDLE)
                        idle_marked = True
                    idle = min(idle + 0.5, 5.0)
                    time.sleep(idle)
                    continue
                idle = 0.0
                idle_marked = False
                activity.set_slot(slot, activity.PROCESSING, job={
                    "user_id": row["user_id"], "file_id": int(row["file_id"]),
                    "source": row.get("source"), "attempt": int(row["attempts"] or 0) + 1,
                })
                result = self._process_one(nc, row)
                if result == "vision_down":
                    # Backend outage: the job went back to pending un-burned. Without this
                    # pause the queue becomes a failure carousel — every job does an
                    # expensive download+ffmpeg pass just to fail at the vision call, and
                    # after MAX_ATTEMPTS passes the whole queue lands in 'failed'
                    # (the "queue is stuck until someone clicks Retry" pattern).
                    self._wait_for_vision(nc, slot)
                    continue
                if result == "transient":
                    # Infrastructure trouble. The job is already requeued un-burned. Pause with
                    # escalating backoff so the loop cadence leaves the keep-alive danger window,
                    # and start over from a completely fresh session. Worst case the queue retries
                    # every TRANSIENT_BACKOFF_CAP seconds forever — it never freezes.
                    transient_streak += 1
                    pause = min(TRANSIENT_BACKOFF_BASE * (2 ** min(transient_streak - 1, 6)),
                                TRANSIENT_BACKOFF_CAP)
                    _safe_log(nc, f"recognize_llm: transient infra failure #{transient_streak} — "
                                  f"backing off {pause:.0f}s, rebuilding session")
                    activity.set_slot(slot, activity.BACKOFF, detail=self._last_transient[:200],
                                      until=time.time() + pause)
                    try:
                        nc = NextcloudApp()
                    except Exception:
                        pass
                    if self._stop.wait(pause):
                        return
                    continue
                transient_streak = 0
                ok = result == "ok"
                fails = 0 if ok else fails + 1
                # A streak of failures = poisoned session (every by_id/download 400s or hangs).
                # Rebuild the NextcloudApp to get fresh connections + capabilities, like a restart does.
                if fails >= NC_REFRESH_AFTER_FAILURES and (time.time() - last_refresh) > NC_REFRESH_COOLDOWN:
                    _safe_log(nc, f"recognize_llm: {fails} consecutive failures — refreshing Nextcloud session")
                    try:
                        nc = NextcloudApp()
                    except Exception as e:
                        _safe_log(nc, f"recognize_llm: session refresh failed: {e}")
                    last_refresh = time.time()
                    fails = 0
            except Exception as e:
                _safe_log(nc, f"recognize_llm: worker loop error (recovered): {e}")
                time.sleep(2.0)

    def _process_one(self, nc, row: dict) -> str:
        """Process one job. Returns "ok" (done/skipped), "fail", or "vision_down" (backend outage)."""
        import processor
        from vision_client import VisionUnavailable
        try:
            cfg = settings_mod.load(nc)
            activity.request_timeout = cfg.request_timeout
            res = processor.process_file(
                nc, row["user_id"], int(row["file_id"]), cfg, force=bool(row["force"])
            )
            _finish(row, "done" if res.status in ("done", "skipped") else "failed", res.reason)
            if res.status == "done" and res.caption:
                record_recent(
                    row["user_id"], int(row["file_id"]),
                    res.name, res.path,
                    res.caption.description, res.caption.tags,
                )
            return "ok" if res.status in ("done", "skipped") else "fail"
        except VisionUnavailable as e:
            _requeue(row, f"vision backend unavailable: {e}")
            self._outage_reason = str(e)
            return "vision_down"
        except Exception as e:
            if _is_transient_infra_error(e):
                # Not the job's fault: requeue un-burned (rotates to the back of the queue) and let
                # the loop apply backoff + a fresh session. The queue never parks on these.
                _requeue(row, f"transient: {e}")
                self._last_transient = str(e)
                _safe_log(nc, f"recognize_llm: transient infra error on user={row['user_id']} "
                              f"file={row['file_id']} — will retry: {e}")
                return "transient"
            retry = row["attempts"] + 1 < MAX_ATTEMPTS
            _finish(row, "pending" if retry else "failed", str(e))
            _safe_log(nc, f"recognize_llm: job user={row['user_id']} file={row['file_id']} error: {e}")
            if retry:
                time.sleep(2.0)
            return "fail"

    def _gpu_busy(self, nc) -> bool:
        """True only when the gate says the card is with another tenant (or the model is loading).
        A backend that is plain down is not "busy": the job runs, fails with VisionUnavailable and
        takes the outage path, so a real outage still shows red on the dashboard."""
        import vision_client
        try:
            return vision_client.backend_state(settings_mod.load(nc)) == vision_client.GPU_BUSY
        except Exception:
            return False  # can't tell (settings unreadable): let the job run and report the real error

    def _wait_for_vision(self, nc, slot: int = 0, yielding: bool = False) -> None:
        """Hold this worker while the vision backend is down or the GPU broker has the card elsewhere;
        cheap gate-aware probe until the model answers. A broker hand-over is routine, so it only
        shows on the dashboard (no Nextcloud ERROR log) and is polled at a short fixed interval."""
        delay = GPU_YIELD_POLL if yielding else 15.0
        activity.set_slot(slot, activity.WAITING_GPU if yielding else activity.WAITING_VISION,
                          detail=self._outage_reason[:200])
        if yielding:
            activity.event("GPU with another tenant (broker): queue yields until it is handed back")
        else:
            _safe_log(nc, f"recognize_llm: vision backend down — pausing queue ({self._outage_reason})")
        while not self._stop.is_set():
            if self._stop.wait(delay):
                return
            try:
                cfg = settings_mod.load(nc)
                if _vision_reachable(cfg):
                    if yielding:
                        activity.event("GPU back with the LLM: resuming queue")
                    else:
                        _safe_log(nc, "recognize_llm: vision backend reachable again — resuming queue")
                    return
            except Exception:
                pass  # can't even load settings (NC down too?) — keep waiting
            if not yielding:
                delay = min(delay * 2, 300.0)
