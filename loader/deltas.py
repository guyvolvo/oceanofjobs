"""Changed-company results as small S3 fragments, instead of partition rewrites.

The sweep's write cost was the thing blocking single-digit-minute
freshness. Polling every company is cheap now (mostly bodiless 304s), but
persisting the result meant a 48MB pull-modify-push per partition the
sweep touched, at 50-170s each. A run that wanted 18 of them completed 1
and threw the rest away.

Polling and writing scale differently, and partitions only ever made
sense for writing. A fragment holds the companies that actually
changed on one sweep, plus a small stub for each board that was read
unchanged or failed, so it is kilobytes in steady state and the sweep
never opens a database at all.

Ordering is by key. Fragment names are {iso-timestamp}-{run}.json, which
sorts chronologically as a string, so the applier replays them in the
order they were produced. That matters: two sweeps can both carry the
same company, and the later one has to win.

Fragments are deleted only after the applier has successfully pushed a
snapshot containing them. A crash mid-apply leaves them in place to be
retried, so the failure mode is doing the same work twice rather than
losing a listing. Re-applying is harmless: load_resolved is an upsert.
"""

import gzip
import json
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import boto3

PREFIX = "deltas/"
WORKERS = 8

# One applier pass will not swallow more than this. A backlog bigger than
# it simply carries over, keeping any single run bounded rather than
# letting a long outage produce one enormous unschedulable catch-up.
MAX_FRAGMENTS_PER_RUN = 400

# A fragment used to be "whatever one sweep found", which made its size a
# function of how busy the cycle was: 13MB on a quiet one, 50MB on a
# normal one, and about 100MB the morning of 2026-09-11 when the sweep
# came back from an hour of downtime and re-verified everything at once.
# The applier parses a fragment whole, so that variance landed directly
# on its 2GB ceiling: it OOM'd repeatedly, and because a failed apply
# deletes nothing, every retry faced a bigger backlog than the last.
#
# Chunking here instead makes the applier's memory a property of this
# constant rather than of the weather. Both limits matter: companies
# alone is a poor proxy for bytes, since one company with a thousand
# listings outweighs fifty with five, and it was exactly that skew that
# produced a 50MB fragment from only 57 companies.
MAX_FRAGMENT_COMPANIES = 25
MAX_FRAGMENT_BYTES = 12 * 1024 * 1024


def _chunks(payload: list[dict]):
    """Split into fragments small enough to be applied whole.

    Each company is serialized once here and the bytes reused, so the
    cost is one encode rather than one per candidate chunk. A single
    company larger than the budget still goes out on its own: it cannot
    be split without breaking the upsert's per-company shape, and the
    applier always takes at least one fragment for the same reason.
    """
    batch: list[bytes] = []
    size = listed = 0
    for company in payload:
        blob = json.dumps(company, ensure_ascii=False).encode("utf-8")
        # Stubs (see _stub) carry no jobs, so only the byte budget counts them.
        too_many = listed >= MAX_FRAGMENT_COMPANIES
        too_big = batch and size + len(blob) > MAX_FRAGMENT_BYTES
        if too_many or too_big:
            yield batch
            batch, size, listed = [], 0, 0
        batch.append(blob)
        size += len(blob)
        listed += "jobs" in company
    if batch:
        yield batch


GZIP_MAGIC = bytes((0x1F, 0x8B))


def unpack(body: bytes) -> bytes:
    """A fragment's JSON bytes, gzipped or not. JSON never starts with the
    gzip magic, so plain fragments written before the switch still read."""
    return gzip.decompress(body) if body[:2] == GZIP_MAGIC else body


def unpacked_size(path) -> int:
    """Bytes of JSON a spooled fragment holds, which is what an apply has to
    fit in memory. A gzip member ends with that size mod 2**32; fragments
    are capped far below 4 GB."""
    with open(path, "rb") as fh:
        if fh.read(2) != GZIP_MAGIC:
            return fh.seek(0, 2)
        fh.seek(-4, 2)
        return int.from_bytes(fh.read(4), "little")


# What the loader reads from an unchanged or failed read. Its unchanged
# branch moves companies.last_checked, which is confirmed_open_at in the
# API; its failed-read branch sets companies.error, which nulls it, and
# leaves last_checked alone.
STUB_KEYS = ("domain", "ats", "token", "job_count", "tried", "error", "retryable", "unchanged", "observed_at")


def _stub(r: dict) -> dict | None:
    """A changed board whole, an unchanged or failed read as a stub with no
    jobs, anything else (a board never asked, a confident miss) nothing."""
    if r.get("deferred"):
        return None
    if r.get("ats") and not r.get("unchanged"):
        return r
    if r.get("unchanged") or r.get("retryable"):
        return {k: r[k] for k in STUB_KEYS if r.get(k) is not None}
    return None


def put_fragment(bucket: str, results: list[dict]) -> list[str]:
    """Write one sweep's results. Returns the keys written.

    Changed companies go whole. Unchanged and failed reads go as stubs of
    a couple hundred bytes, so the loader records that the board was read
    without any jobs to apply.

    results may be any iterable, including a generator reading a file one
    company at a time: nothing here holds more than one fragment's worth.
    """
    if not bucket:
        return []
    payload = (s for s in map(_stub, results) if s)

    s3 = None
    keys: list[str] = []
    for i, batch in enumerate(_chunks(payload)):
        if s3 is None:
            s3 = boto3.client("s3")
        # The index keeps one sweep's own fragments in the order they
        # were produced. Keys sort lexicographically and the applier
        # relies on that ordering, and a bare microsecond stamp can
        # collide across a fast loop.
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
        key = f"{PREFIX}{stamp}-{i:03d}-{uuid.uuid4().hex[:8]}.json"
        # Joined from the per-company bytes rather than re-serializing
        # the batch, which would double this function's peak memory on
        # the very machine whose memory is the point of the exercise.
        # Gzipped: the box downloads every fragment, ~10x fewer bytes.
        # Readers take either form (unpack), so the key keeps .json.
        body = gzip.compress(b"[" + b",".join(batch) + b"]", 6)
        s3.put_object(Bucket=bucket, Key=key, Body=body,
                      ContentType="application/gzip")
        keys.append(key)
    return keys


def list_fragments(bucket: str, limit: int = MAX_FRAGMENTS_PER_RUN) -> list[str]:
    """Pending fragment keys, oldest first."""
    if not bucket:
        return []
    s3 = boto3.client("s3")
    keys: list[str] = []
    token = None
    while len(keys) < limit:
        kw = {"Bucket": bucket, "Prefix": PREFIX, "MaxKeys": 1000}
        if token:
            kw["ContinuationToken"] = token
        resp = s3.list_objects_v2(**kw)
        keys += [o["Key"] for o in resp.get("Contents", []) if o["Key"].endswith(".json")]
        if not resp.get("IsTruncated"):
            break
        token = resp["NextContinuationToken"]
    return sorted(keys)[:limit]


def list_fragments_sized(bucket: str, limit: int = MAX_FRAGMENTS_PER_RUN) -> list[tuple[str, int]]:
    """Pending fragments as (key, bytes), oldest first.

    Same listing as above, keeping the size S3 already returns. The
    applier budgets by bytes rather than by count because a fragment is
    as big as whatever the sweep found: 13MB on a quiet cycle and 100MB
    after an outage, and it is the bytes that decide whether the apply
    fits in memory.
    """
    if not bucket:
        return []
    s3 = boto3.client("s3")
    out: list[tuple[str, int]] = []
    token = None
    while len(out) < limit:
        kw = {"Bucket": bucket, "Prefix": PREFIX, "MaxKeys": 1000}
        if token:
            kw["ContinuationToken"] = token
        resp = s3.list_objects_v2(**kw)
        out += [(o["Key"], o.get("Size", 0)) for o in resp.get("Contents", [])
                if o["Key"].endswith(".json")]
        if not resp.get("IsTruncated"):
            break
        token = resp["NextContinuationToken"]
    return sorted(out)[:limit]


def read_fragments(bucket: str, keys: list[str]) -> tuple[list[dict], list[str]]:
    """Every result across these fragments, in key order, and the keys
    that were read. Only those may be deleted after the apply: one that
    failed to read was never applied.

    Concatenated rather than merged: load_resolved is an upsert keyed on
    job id, so replaying an older entry before a newer one for the same
    company lands on the newer one, which is what key order guarantees.
    """
    if not keys:
        return [], []
    s3 = boto3.client("s3")

    def read(key: str) -> tuple[str, list[dict] | None]:
        try:
            return key, json.loads(unpack(s3.get_object(Bucket=bucket, Key=key)["Body"].read()))
        except Exception as e:
            print(f"couldn't read {key} (skipped): {e!r}", file=sys.stderr)
            return key, None

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        by_key = dict(pool.map(read, keys))
    out: list[dict] = []
    for key in keys:            # keys are already sorted; preserve that order
        out.extend(by_key[key] or [])
    return out, [k for k in keys if by_key[k] is not None]


def delete_fragments(bucket: str, keys: list[str]) -> int:
    """Drop fragments the applier has finished with. Called only after a
    snapshot containing them is safely pushed.
    """
    if not bucket or not keys:
        return 0
    s3 = boto3.client("s3")
    deleted = 0
    for i in range(0, len(keys), 1000):        # DeleteObjects' own hard limit
        chunk = keys[i:i + 1000]
        try:
            resp = s3.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": k} for k in chunk]})
            deleted += len(resp.get("Deleted", []))
        except Exception as e:
            print(f"couldn't delete {len(chunk)} fragments (they'll be retried): {e!r}", file=sys.stderr)
    return deleted
