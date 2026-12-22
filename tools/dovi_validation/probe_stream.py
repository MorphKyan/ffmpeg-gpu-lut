# SPDX-License-Identifier: LGPL-2.1-or-later
"""Bounded, fail-closed reading of the local ffprobe process (POSIX)."""

import codecs
import json
import os
import selectors
import subprocess
from contextlib import contextmanager

CHUNK = 64 * 1024
MAX_RECORD = 4 * 1024 * 1024  # cap on one ffprobe object, not on the video duration


@contextmanager
def probe_chunks(ffprobe, options, path, timeout):
    """Yield an iterator; reject decoder error diagnostics even with exit code zero."""
    args = [ffprobe, "-v", "error", "-protocol_whitelist", "file", "-f", "mov",
            *options, "-of", "json=compact=1:string_validation=fail", "-i", str(path)]
    p = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE)
    try:
        def chunks():
            with selectors.DefaultSelector() as ready:
                ready.register(p.stdout, selectors.EVENT_READ)
                ready.register(p.stderr, selectors.EVENT_READ)
                while ready.get_map():
                    events = ready.select(timeout)
                    if not events:
                        raise TimeoutError(f"ffprobe: no progress for {timeout:g}s: {path.name}")
                    for key, _ in events:
                        data = os.read(key.fd, CHUNK)
                        if not data:
                            ready.unregister(key.fd)
                        elif key.fileobj is p.stderr:
                            raise ValueError(f"{path.name}: ffprobe: {data[:1000].decode(errors='replace').strip()}")
                        else:
                            yield data
            if p.wait(timeout) != 0:
                raise ValueError(f"{path.name}: ffprobe exited {p.returncode}")
        yield chunks()
    finally:
        if p.poll() is None:
            p.kill()
        p.wait()
        p.stdout.close()
        p.stderr.close()


def bounded_json(chunks):
    data = bytearray()
    for chunk in chunks:
        if len(data) + len(chunk) > MAX_RECORD:
            raise ValueError("ffprobe stream info exceeds metadata bound")
        data.extend(chunk)
    return json.loads(data)


class _Reader:
    """Consume the JSON envelope separately instead of materializing its array."""
    def __init__(self, chunks):
        self.chunks = iter(chunks)
        self.text = ""
        self.pos = 0
        self.eof = False
        self.utf8 = codecs.getincrementaldecoder("utf8")()
        self.json = json.JSONDecoder()

    def more(self):
        if self.eof:
            return
        chunk = next(self.chunks, None)
        self.eof = chunk is None
        self.text = self.text[self.pos:] + self.utf8.decode(chunk or b"", final=self.eof)
        self.pos = 0

    def peek(self):
        while True:
            while self.pos < len(self.text):
                ch = self.text[self.pos]
                if ch not in " \n\r\t":
                    return ch
                self.pos += 1
            if self.eof:
                return ""
            self.more()

    def token(self, wanted):
        if self.peek() != wanted:
            raise ValueError(f"ffprobe JSON: expected {wanted!r}")
        self.pos += 1

    def value(self):
        self.peek()
        while True:
            try:
                value, end = self.json.raw_decode(self.text, self.pos)
            except json.JSONDecodeError as e:
                if self.eof or len(self.text) - self.pos >= MAX_RECORD:
                    raise ValueError("malformed, truncated or oversized ffprobe record") from e
                self.more()
            else:
                if end - self.pos > MAX_RECORD:
                    raise ValueError("oversized ffprobe record")
                self.pos = end
                return value


def records(chunks, key="packets_and_frames"):
    src = _Reader(chunks)
    src.token("{")
    if src.value() != key:
        raise ValueError(f"expected ffprobe {key}")
    src.token(":")
    src.token("[")
    if src.peek() != "]":
        while True:
            record = src.value()
            if not isinstance(record, dict):
                raise ValueError("invalid ffprobe record type")
            yield record
            if src.peek() != ",":
                break
            src.token(",")
    src.token("]")
    src.token("}")
    if src.peek():
        raise ValueError("trailing data from ffprobe")
