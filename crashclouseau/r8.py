# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""Fenix Java stacks rebuilt from the build's R8 ``mapping.txt`` (bug 2095548).

The mapping is the ``public/build/mapping.txt`` artifact of the ``build-apk-fenix-*`` task
behind the indexed signing task (``tcindex``). Retracing is ``rs-retrace``, byte-identical
to R8's ``retrace`` on 30,554 stacks (``spike/r8``).
"""

from collections import OrderedDict
from datetime import datetime, timedelta, timezone
import gzip
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time

import rs_retrace

from . import config, net, tcindex
from .logger import logger

PRODUCTS = tcindex.PRODUCTS
MAPPING_ARTIFACT = "public/build/mapping.txt"
CACHE_DIR = os.environ.get("CLOUSEAU_R8_CACHE", "") or os.path.join(
    tempfile.gettempdir(), "clouseau-r8")
# ~17 MB per gzipped mapping on disk; ~86 MB per loaded Retracer in memory. One loaded: the
# web dyno retraces too (a trigger scores its stack), and a reload from disk is ~1.5 s. The
# disk keeps the builds a tick's Java clustering walks (`datacollector.get_uuids_java`, one
# mapping per build), so they are not downloaded again every 20 minutes.
DISK_MAX = int(os.environ.get("CLOUSEAU_R8_DISK_MAX") or 32)
LOADED_MAX = 1
# Mappings are 17 MB gzipped (221 MB plain): anything far above is not one.
MAX_DOWNLOAD = 100 * 1024 * 1024
DOWNLOAD_TIMEOUT = (10, 60)
# Wall clock for one download (the read timeout above is per chunk): ~2.5 s when healthy.
DOWNLOAD_DEADLINE = 90
# A build without a mapping is asked again after this long (a transient failure looks alike).
MISS_TTL = 3600

_LOCK = threading.RLock()
_LOADED = OrderedDict()  # build task id -> rs_retrace.Retracer
_BUILDS = {}  # (channel, buildid) -> _Build
_MISSES = {}  # (channel, buildid) -> time of the miss


# ------------------------------------------------------------------ finding the mapping


class _Build(object):
    """A build's ``build-apk-*`` task and the window its versionCode hour must fall in. ``end``
    None is a status not read yet (``asked`` when it was last tried), never "no bound"."""

    __slots__ = ("task", "pushed", "end", "asked")

    def __init__(self, task, pushed, end, asked=0.0):
        self.task, self.pushed, self.end, self.asked = task, pushed, end, asked


# How often a build whose end could not be read is asked again.
END_RETRY = 60


def version_code_hour(code):
    """UTC hour encoded in a Fenix versionCode (``ApplicationBuildID``), or None."""
    try:
        code = int(code)
    except (TypeError, ValueError):
        return None
    if code >> 20 != 0x782:
        return None
    epoch = datetime(2014, 12, 28, tzinfo=timezone.utc)
    return epoch + timedelta(hours=(code - 0x78200000) >> 3)


def _get_json(url):
    r = tcindex._request(net.get, url)
    return tcindex._json(r) if r.status_code == 200 else None


def _resolve_build(channel, buildid):
    """The ``_Build`` of (channel, buildid) from TaskCluster, or None."""
    served = tcindex._served(channel, "Fenix")
    if served is None or not re.match(r"^\d{14}$", buildid or ""):
        return None
    repo, leaf = served
    pushed = datetime.strptime(buildid, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    signing = tcindex._leaf(repo, pushed, buildid, leaf)
    if not signing:
        return None
    task = _get_json("{}/task/{}".format(tcindex.QUEUE, signing)) or {}
    upstream = [u.get("taskId") for u in (task.get("payload") or {}).get("upstreamArtifacts") or ()
                if u.get("taskType") == "build"]
    for tid in upstream or task.get("dependencies") or ():
        build = _get_json("{}/task/{}".format(tcindex.QUEUE, tid)) or {}
        if not (build.get("metadata") or {}).get("name", "").startswith("build-apk-"):
            continue
        return _Build(tid, pushed, _build_end(tid), time.time())
    return None


def _build_end(task_id):
    """When the build task's last run resolved, or None (not read, or not resolved)."""
    status = _get_json("{}/task/{}/status".format(tcindex.QUEUE, task_id)) or {}
    runs = (status.get("status") or {}).get("runs") or []
    resolved = (runs[-1].get("resolved") if runs else None) or ""
    return datetime.fromisoformat(resolved.replace("Z", "+00:00")) if resolved else None


def _version_code_fits(build, version_code):
    """Whether a REPORT's versionCode hour is in its build's [push hour, build end]: the hour
    is gradle's, neither the push nor the build task's start (11-26: push 19:31, code 20:00,
    build 22:03-22:12). True with no code; False before the push; None when the end is not
    known yet (the report is then not retraced: a wrong mapping is worse than none)."""
    hour = version_code_hour(version_code)
    if hour is None:
        return True
    if hour < build.pushed.replace(minute=0, second=0) or (build.end and hour > build.end):
        logger.warning("r8: versionCode %s (%s) is not build task %s (%s-%s)", version_code,
                       hour, build.task, build.pushed, build.end)
        return False
    return True if build.end else None


def _copy(chunks, sink, deadline):
    size = 0
    for chunk in chunks:
        size += len(chunk)
        if size > MAX_DOWNLOAD:
            raise ValueError("mapping larger than {} bytes".format(MAX_DOWNLOAD))
        if time.monotonic() > deadline:
            raise ValueError("mapping download over {} s".format(DOWNLOAD_DEADLINE))
        sink.write(chunk)


def _download(task_id, path):
    """The gzipped mapping of *task_id* at *path*; False when there is none. Never raises:
    an interrupted stream (urllib3's ``ProtocolError`` escapes ``r.raw``) costs the mapping,
    not the caller's tick."""
    url = "{}/task/{}/artifacts/{}".format(tcindex.QUEUE, task_id, MAPPING_ARTIFACT)
    tmp = path + ".part"
    deadline = time.monotonic() + DOWNLOAD_DEADLINE
    try:
        with net.get(url, stream=True, timeout=DOWNLOAD_TIMEOUT,
                     headers={"Accept-Encoding": "gzip"}) as r:
            if r.status_code != 200:
                if r.status_code != 404:
                    logger.warning("r8: %s -> %d", url, r.status_code)
                return False
            with open(tmp, "wb") as out:
                # Stored gzipped: keep the bytes as served, or gzip a plain answer.
                if r.headers.get("Content-Encoding") == "gzip":
                    _copy(r.raw.stream(1 << 20, decode_content=False), out, deadline)
                else:
                    with gzip.open(out, "wb", 6) as plain:
                        _copy(r.iter_content(1 << 20), plain, deadline)
        os.replace(tmp, path)
        return True
    except Exception as exc:
        logger.warning("r8: mapping of %s not downloaded: %s", task_id, exc)
        if os.path.exists(tmp):
            os.remove(tmp)
        return False


def _evict():
    files = sorted((os.path.join(CACHE_DIR, f) for f in os.listdir(CACHE_DIR)
                    if f.endswith(".mapping.gz")), key=os.path.getmtime)
    for f in files[:max(0, len(files) - DISK_MAX)]:
        os.remove(f)


def _load(task_id, download=True):
    """A Retracer for *task_id* (downloaded, cached on disk, kept in memory), or None.
    ``download`` False only uses what is already on disk or loaded."""
    if task_id in _LOADED:
        _LOADED.move_to_end(task_id)
        return _LOADED[task_id]
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = os.path.join(CACHE_DIR, task_id + ".mapping.gz")
    if not os.path.exists(path):
        if not download or not _download(task_id, path):
            return None
        _evict()
    os.utime(path)
    # Loading by PATH peaks at ~98 MB; from bytes it is 480 MB (spike/r8/README.md).
    fd, plain = tempfile.mkstemp(dir=CACHE_DIR, suffix=".txt")
    try:
        with gzip.open(path, "rb") as src, os.fdopen(fd, "wb") as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
        retracer = rs_retrace.Retracer(Path(plain))
    except Exception as exc:
        logger.warning("r8: mapping of %s unreadable: %s", task_id, exc)
        os.remove(path)
        return None
    finally:
        if os.path.exists(plain):
            os.remove(plain)
    _LOADED[task_id] = retracer
    while len(_LOADED) > LOADED_MAX:
        _LOADED.popitem(last=False)
    return retracer


def retracer_for(product, channel, buildid, version_code=None, download=True):
    """``(build task id, Retracer)`` for a Fenix build, or ``(None, None)``; never raises.

    The BUILD is cached (its task, its versionCode window); each REPORT's versionCode is
    checked against it, so one report can neither warm nor poison the build for the others.
    ``download`` False makes no network call at all (a web request's title)."""
    if product not in PRODUCTS or not config.java_retrace():
        return None, None
    key = (channel, str(buildid or ""))
    try:
        with _LOCK:
            build = _BUILDS.get(key)
            if build is None:
                if not download or time.time() - _MISSES.get(key, 0) < MISS_TTL:
                    return None, None
                build = _resolve_build(channel, key[1])
                if build is None:
                    _MISSES[key] = time.time()
                    return None, None
                _BUILDS[key] = build
            if build.end is None and download and time.time() - build.asked >= END_RETRY:
                # A status that failed once is asked again, not trusted as "no bound".
                build.end, build.asked = _build_end(build.task), time.time()
            if not _version_code_fits(build, version_code):
                return None, None
            # A recent failed download of a resolved build: not retried every report.
            if download and time.time() - _MISSES.get(key, 0) < MISS_TTL:
                return None, None
            retracer = _load(build.task, download)
            if retracer is None:
                if download:
                    _MISSES[key] = time.time()
                return None, None
            return build.task, retracer
    except Exception:
        logger.warning("r8: no mapping for %s/%s", channel, buildid, exc_info=True)
        return None, None


# ------------------------------------------------------------------ retracing


_FRAME = re.compile(r"^\s*(<OR>\s+)?at (\S+)\.([^.\s(]+)\((.*)\)\s*$")


def _split_module(frame):
    """(class, method); ``CrashReporterUnableToRestoreException`` frames put both in
    ``module`` with an empty ``function``."""
    module, function = frame.get("module") or "", frame.get("function") or ""
    if not function and "." in module:
        module, function = module.rsplit(".", 1)
    return module, function


def _render_frame(frame):
    module, function = _split_module(frame)
    line = frame.get("lineno")
    filename = frame.get("filename") or "Unknown Source"
    if line == -2:
        loc = "Native Method"
    elif isinstance(line, int) and line > 0:
        loc = "{}:{}".format(filename, line)
    else:
        loc = filename
    return "\tat {}.{}({})".format(module, function, loc)


def _parse_frame(line):
    """A Socorro-shaped frame from one retraced ``at`` line, or None."""
    m = _FRAME.match(line)
    if not m:
        return None
    alt, module, function, loc = m.groups()
    frame = {"module": module, "function": function, "retraced": True}
    if loc == "Native Method":
        frame["lineno"] = -2
    elif loc != "Unknown Source":
        name, _, num = loc.rpartition(":")
        if name and num.isdigit():
            frame["filename"], frame["lineno"] = name, int(num)
        else:
            frame["filename"] = loc
    return frame, bool(alt)


def _retrace_value(retracer, value):
    """One ``java_exception`` value retraced; frames R8 leaves alone are kept verbatim.

    R8 streams line by line, so the output for frames 0..k extends the one for 0..k-1: what
    a frame adds is exactly its own lines (a frame may become several, or none)."""
    st = value.get("stacktrace") or {}
    module = value.get("module") or st.get("module") or ""
    typ = value.get("type") or st.get("type") or ""
    header = "{}.{}".format(module, typ) if module else typ
    frames = st.get("frames") or []
    lines = [header] + [_render_frame(f) for f in frames]
    prev = retracer.retrace(header).splitlines()
    out_frames = []
    for k, frame in enumerate(frames, start=1):
        cur = retracer.retrace("\n".join(lines[:k + 1])).splitlines()
        if cur[:len(prev)] != prev:
            raise ValueError("retrace output is not a prefix")
        added, prev = cur[len(prev):], cur
        if [a.strip() for a in added] == [lines[k].strip()]:
            out_frames.append(frame)
            continue
        for a in added:
            parsed = _parse_frame(a)
            if parsed is None:
                continue
            f, alternative = parsed
            if alternative:
                if out_frames:
                    out_frames[-1]["ambiguous"] = True
                continue
            out_frames.append(f)
    head = (prev[0] if prev else header).strip().split(":", 1)[0].strip()
    new_st = dict(st, frames=out_frames)
    if "." in head:
        new_st["module"], new_st["type"] = head.rsplit(".", 1)
    elif head:
        new_st["module"], new_st["type"] = "", head
    new = dict(value, stacktrace=new_st)
    for key in ("module", "type"):
        if key in value:
            new[key] = new_st.get(key, value[key])
    return new


def retrace_text(retracer, text):
    """*text* (a ``java_stack_trace``) retraced, or None (no retracer, no text, an error)."""
    if retracer is None or not text:
        return None
    try:
        return retracer.retrace(text)
    except Exception:
        logger.warning("r8: a stack trace was not retraced", exc_info=True)
        return None


def retrace_exception(retracer, java_exception):
    """Socorro's ``java_exception`` with every value retraced (order kept: cause first) and
    ``r8_retraced`` set: its lines are source lines, including the frames R8 left alone
    (framework and library code it never rewrote)."""
    values = ((java_exception or {}).get("exception") or {}).get("values") or []
    exc = dict(java_exception["exception"], values=[_retrace_value(retracer, v) for v in values])
    return dict(java_exception, exception=exc, r8_retraced=True)


def retraced(raw_crash):
    """Whether this processed crash's Java stacks were retraced (``deobfuscate``)."""
    return bool((raw_crash or {}).get("r8_mapping_task"))


# ------------------------------------------------------------------ Socorro's signature


_JAVA_LINE_NUMBER = re.compile(r"\.java\:\d+\)$")
_JAVA_HEX_ADDR = re.compile(r"@[0-9a-f]{8}")
_SIGNATURE_MAX = 255


def _join(sep, parts):
    return sep.join(p for p in parts if p)


def _java_signature_parts(text):
    """``(signature, exception class, description kept in it)`` per Socorro's
    ``JavaSignatureTool``, or None for an empty text."""
    lines = [x.strip() for x in (text or "").splitlines()]
    if not lines:
        return None
    if ":" in lines[0]:
        cls, desc = lines[0].split(":", 1)
        cls, desc = cls.strip(), _JAVA_HEX_ADDR.sub("@<addr>", desc).strip()
    else:
        cls, desc = lines[0], ""
    method = _JAVA_LINE_NUMBER.sub(".java)", lines[1]) if len(lines) > 1 else ""
    if desc.endswith("<addr>"):
        sig = _join(": ", (cls, desc, method))
    else:
        sig = _join(": ", (cls, _join(" ", (desc, method))))
    if len(sig) > _SIGNATURE_MAX:
        sig, desc = ": ".join((cls, method)), ""
    return sig, cls, desc


def java_signature(text):
    """Socorro's ``JavaSignatureTool`` on a ``java_stack_trace`` text."""
    parts = _java_signature_parts(text)
    return parts[0] if parts else None


def java_exception_head(text, original=None):
    """The exception part of Socorro's signature: the class of *text*, and the description
    Socorro's signature keeps (``@<addr>``-normalised, dropped past 255 characters). Socorro
    decided that on the ORIGINAL trace: retraced names are longer and would push a kept
    message over the limit, so with *original* the description is the one it kept there."""
    parts = _java_signature_parts(text)
    if not parts:
        return ""
    _, cls, desc = parts
    if original is not None:
        kept = _java_signature_parts(original)
        desc = kept[2] if kept else ""
    return _join(": ", (cls, desc))


def java_exception_signature(java_exception):
    """Socorro's ``JavaExceptionSignatureTool`` (used when there is no text)."""
    values = ((java_exception or {}).get("exception") or {}).get("values") or []
    st = (values[0].get("stacktrace") if values else None) or {}
    if not st:
        return None
    module, typ = st.get("module", ""), st.get("type", "Unknown")
    cls = "{}.{}".format(module, typ) if module and typ else typ
    frames = st.get("frames") or []
    if not frames:
        return cls
    f = frames[0]
    name = _join(".", (f.get("module", ""), f.get("function", ""))) or "unknown"
    if f.get("filename") and name != "unknown":
        name = "{}({})".format(name, f["filename"])
    return "{}: at {}".format(cls, name)


def _signature_of(text, java_exception):
    return java_signature(text) if text else java_exception_signature(java_exception)


# ------------------------------------------------------------------ entry points


def deobfuscate(data, download=True):
    """The processed crash with its Java stacks retraced, or *data* itself when not
    applicable. The originals stay under ``*_obfuscated``; ``deobfuscated_signature`` is
    Socorro's signature rule on the retraced stack, set only when the same rule on the
    original reproduces Socorro's ``signature``."""
    text, exc = data.get("java_stack_trace"), data.get("java_exception")
    applicable = (text or exc) and data.get("product") in PRODUCTS
    if not applicable or "r8_mapping_task" in data or not config.java_retrace():
        return data
    try:
        task_id, retracer = retracer_for(data.get("product"), data.get("release_channel"),
                                         data.get("build"), data.get("application_build_id"),
                                         download=download)
        if retracer is None:
            return data
        out = dict(data, r8_mapping_task=task_id)
        if text:
            out["java_stack_trace_obfuscated"] = text
            out["java_stack_trace"] = retracer.retrace(text)
        if exc:
            out["java_exception_obfuscated"] = exc
            out["java_exception"] = retrace_exception(retracer, exc)
        if _signature_of(text, exc) == data.get("signature"):
            out["deobfuscated_signature"] = _signature_of(out.get("java_stack_trace"),
                                                          out.get("java_exception"))
        return out
    except Exception:
        logger.warning("r8: %s not retraced", data.get("uuid"), exc_info=True)
        return data


def title_signature(signature, raw_crash=None, uuid=None, product=None):
    """The signature a bug TITLE shows: the deobfuscated one of this crash when there is
    one, else *signature* (``cf_crash_signature`` always keeps Socorro's). Looked up with no
    mapping download (a web preview has 30 s): the filer runs where the analysis just
    retraced this crash, a cold web dyno shows Socorro's signature."""
    raw = raw_crash
    if raw is None and uuid and product in PRODUCTS and config.java_retrace():
        from . import inspector

        try:
            raw = inspector.get_crash_data(uuid, download=False)
        except Exception:
            logger.warning("r8: crash %s unreadable for the title", uuid, exc_info=True)
            raw = None
    raw = raw or {}
    if (raw.get("signature") or "").strip() != (signature or "").strip():
        return signature
    return raw.get("deobfuscated_signature") or signature
