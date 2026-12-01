"""File-backed output spool: a ring of the newest bytes of tagged command output.

The writer (the runner) and any number of readers (CLI, Workspace service, the
model's poll) may be different processes. Every operation holds an advisory
``fcntl.flock`` on a sidecar ``<path>.lock`` file (the data file itself is
replaced during compaction), so a reader never sees a torn record or a header
that disagrees with the data.

Offsets are absolute payload-byte counts: ``total`` is the number of payload
bytes ever written, and ``offset`` is a position in that stream. Tag prefixes
``[tag] `` are display only: they are added to ``data`` where a record begins and
count in neither offsets nor ``total``. To resume exactly, pass the returned
``offset`` (the next payload position) back to ``read``. ``limit`` counts payload
bytes and is clamped to ``POLL_LIMIT``; ``data`` may exceed ``limit`` only by the
tag prefixes it contains. Reading from the middle of a record yields no prefix for
that partial record. Only the newest ``cap`` payload bytes stay readable; an older
``offset`` is served from the oldest retained byte with ``truncated`` true.

File layout: 28-byte header (``FXS2``, ``start``, ``total``, ``end`` as u64) and
records ``tag\\0len\\0bytes``. The header is rewritten last, so bytes past ``end``
are an uncommitted torn tail that the next write overwrites. A record cut at the
start of the retained window has a ``\\x01`` marker before its tag and gets no
prefix. Writes are split into records of at most ``cap`` bytes. Compaction runs
when the file exceeds 3*cap bytes: it merges adjacent records with the same tag
(so older record boundaries, and their prefixes, may merge), keeps at most the
newest ``cap`` payload bytes and at most 2*cap file bytes, writes a temporary
file, fsyncs it and atomically replaces the data file; a crash at any point leaves
either the old or the new complete file. Holders of the old file notice the new
inode and reopen. If many alternating tiny records would exceed 2*cap file bytes,
the retained window shrinks below ``cap`` payload bytes (reported via ``truncated``).
"""
import fcntl
import os
from pathlib import Path
import struct

MAGIC = b"FXS2"
HEADER = struct.Struct(">4sQQQ")  # magic, start, total, end (committed file length)
CONT = b"\x01"
POLL_LIMIT = 65536
BLOCK = 65536


def _frame(tag, data, cont=False):
    return (CONT if cont else b"") + tag + b"\0" + str(len(data)).encode() + b"\0" + data


class Spool:
    def __init__(self, path, cap=1048576, *, create=True):
        """create=False is for readers: a spool that is gone (removed at the task end) raises
        FileNotFoundError instead of being recreated empty, and nothing is written."""
        self.path = Path(path)
        self.cap = int(cap)
        self._hint = (-1, 0, 0)
        flags = os.O_RDWR | (os.O_CREAT if create else 0)
        self._lockfd = os.open(str(self.path) + ".lock", flags, 0o600)
        try:
            fd = os.open(self.path, flags, 0o600)
        except BaseException:
            os.close(self._lockfd)
            raise
        self._f = os.fdopen(fd, "r+b", buffering=0)
        if create:
            with self._lock(fcntl.LOCK_EX):
                self._sync()
                if os.fstat(self._f.fileno()).st_size < HEADER.size:
                    self._put_header(0, 0, HEADER.size)

    def _lock(self, kind):
        spool = self

        class Guard:
            def __enter__(self):
                fcntl.flock(spool._lockfd, kind)
                spool._sync()

            def __exit__(self, *exc):
                fcntl.flock(spool._lockfd, fcntl.LOCK_UN)

        return Guard()

    def _sync(self):
        """Reopen the data file if another process replaced it (lock held)."""
        if self._f.closed:
            raise ValueError("spool is closed")
        if os.stat(self.path).st_ino != os.fstat(self._f.fileno()).st_ino:
            self._reopen()

    def _reopen(self):
        self._f.close()
        self._f = os.fdopen(os.open(self.path, os.O_RDWR), "r+b", buffering=0)
        self._hint = (-1, 0, 0)

    def _put_header(self, start, total, end):
        self._f.seek(0)
        self._f.write(HEADER.pack(MAGIC, start, total, end))

    def _header(self):
        self._f.seek(0)
        raw = self._f.read(HEADER.size)
        if len(raw) < HEADER.size:
            raise ValueError("corrupt spool header")
        magic, start, total, end = HEADER.unpack(raw)
        if magic != MAGIC or end < HEADER.size or total < start:
            raise ValueError("corrupt spool header")
        return start, total, end

    def _records(self, start, end, frm=0, until=None):
        """Committed records overlapping [frm, until) as (abs_start, tag, continued,
        payload); lock held. A per-instance hint (a record boundary at or before
        `frm`) avoids rescanning from the file start, and only the needed range is
        read from the file."""
        h_start, h_file, h_at = self._hint
        if h_start != start or h_at > frm or h_file > end:
            h_file, h_at = HEADER.size, start
        fpos, at, recs, blob, pos = h_file, h_at, [], b"", 0
        self._f.seek(fpos)
        while fpos + pos < end and (until is None or at < until):
            t_end = blob.find(b"\0", pos)
            l_end = blob.find(b"\0", t_end + 1) if t_end >= 0 else -1
            if l_end >= 0:
                n = int(blob[t_end + 1:l_end])
                if len(blob) >= l_end + 1 + n:
                    tag = blob[pos:t_end]
                    nxt = l_end + 1 + n
                    if at + n > frm:
                        cont = tag.startswith(CONT)
                        recs.append((at, tag[1:] if cont else tag, cont,
                                     blob[l_end + 1:nxt]))
                    else:
                        self._hint = (start, fpos + nxt, at + n)
                    pos, at = nxt, at + n
                    continue
            more = self._f.read(max(BLOCK, 0))
            if not more:
                raise ValueError("corrupt spool records")
            if pos:  # drop consumed bytes
                blob, fpos, pos = blob[pos:], fpos + pos, 0
            blob += more
        return recs

    def write(self, tag, data):
        data = bytes(data)
        tagb = tag.encode("utf-8")
        if b"\0" in tagb:
            raise ValueError("tag must not contain NUL")
        with self._lock(fcntl.LOCK_EX):
            for i in range(0, len(data), self.cap):
                chunk = data[i:i + self.cap]
                start, total, end = self._header()
                frame = _frame(tagb, chunk)
                self._f.seek(end)  # a torn tail from a crashed writer is overwritten
                self._f.write(frame)
                self._put_header(start, total + len(chunk), end + len(frame))  # commit
                if end + len(frame) > 3 * self.cap:
                    self._compact()

    def _compact(self):
        start, total, end = self._header()
        merged = []
        for at, tag, cont, d in self._records(start, end):
            if merged and merged[-1][1] == tag and not cont:
                merged[-1][2].append(d)
            else:
                merged.append([at, tag, [d], cont])
        recs = [(at, tag, b"".join(ds), cont) for at, tag, ds, cont in merged]
        keep, size, payload = [], HEADER.size, 0
        for at, tag, d, cont in reversed(recs):
            room = min(self.cap - payload, 2 * self.cap - size - len(tag) - 24)
            if room <= 0:
                break
            if len(d) > room:
                d, cont = d[len(d) - room:], True
            keep.append(_frame(tag, d, cont))
            size += len(keep[-1])
            payload += len(d)
            if cont:
                break
        body = b"".join(reversed(keep))
        tmp = str(self.path) + ".tmp"
        with open(tmp, "wb") as f:
            f.write(HEADER.pack(MAGIC, total - payload, total, HEADER.size + len(body)) + body)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        self._reopen()

    def read(self, offset, limit=POLL_LIMIT):
        limit = min(max(0, int(limit)), POLL_LIMIT)
        with self._lock(fcntl.LOCK_SH):
            start, total, end = self._header()
            oldest = max(start, total - self.cap)
            truncated = offset < oldest
            pos = min(max(offset, oldest), total)
            stop = min(total, pos + limit)
            recs = self._records(start, end, pos, stop)
        out = []
        for at, tag, cont, d in recs:
            lo, hi = max(at, pos), min(at + len(d), stop)
            if lo >= hi:
                continue
            if lo == at and not cont:
                out.append(b"[" + tag + b"] ")
            out.append(d[lo - at:hi - at])
        return {"data": b"".join(out), "offset": stop, "total": total, "truncated": truncated}

    def close(self):
        if not self._f.closed:
            self._f.close()
        if self._lockfd is not None:
            os.close(self._lockfd)
            self._lockfd = None

    def remove(self):
        self.close()
        for p in (self.path, str(self.path) + ".lock", str(self.path) + ".tmp"):
            try:
                os.unlink(p)
            except FileNotFoundError:
                pass
