# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""Retrace Fenix Java stacks with their build's R8 mapping (bug 2095548).

The indexed signing task points to the build task that publishes ``public/build/mapping.txt``.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import gzip
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
import zlib

import rs_retrace

from . import config, net, tcindex
from .logger import logger

PRODUCTS = tcindex.PRODUCTS
MAPPING_ARTIFACT = "public/build/mapping.txt"
CACHE_DIR = os.environ.get("CLOUSEAU_R8_CACHE", "") or os.path.join(
    tempfile.gettempdir(), "clouseau-r8")
DISK_MAX = int(os.environ.get("CLOUSEAU_R8_DISK_MAX") or 32)
MAX_DOWNLOAD = 100 * 1024 * 1024
DOWNLOAD_TIMEOUT = (10, 60)
# Check the elapsed time between chunks, in addition to the request's read timeout.
DOWNLOAD_DEADLINE = 90
MISS_TTL = 3600
END_RETRY = 60

_LOCK = threading.Lock()
_loaded = (None, frozenset(), None)  # task ID, classes kept, retracer
_BUILDS = {}  # (channel, buildid) -> _Build
_MISSES = {}  # (channel, buildid) -> retry deadline


@dataclass(slots=True)
class _Build:
    task: str
    pushed: datetime
    end: datetime | None = None
    retry_status_at: float = 0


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
    """Find the APK build task through the indexed signing task."""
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
        end = _build_end(tid)
        return _Build(tid, pushed, end, time.monotonic() + END_RETRY)
    return None


def _build_end(task_id):
    """Return the last run's resolution time if available."""
    status = _get_json("{}/task/{}/status".format(tcindex.QUEUE, task_id)) or {}
    runs = (status.get("status") or {}).get("runs") or []
    resolved = (runs[-1].get("resolved") if runs else None) or ""
    return datetime.fromisoformat(resolved.replace("Z", "+00:00")) if resolved else None


def _version_code_fits(build, version_code, download):
    """If the versionCode encodes an hour, require it to fall within the build window."""
    hour = version_code_hour(version_code)
    if hour is None:
        return True
    if hour >= build.pushed.replace(minute=0, second=0):
        if build.end is None and download and time.monotonic() >= build.retry_status_at:
            build.retry_status_at = time.monotonic() + END_RETRY
            build.end = _build_end(build.task)
        if build.end is None:
            return False
        if hour <= build.end:
            return True
    logger.warning("r8: versionCode %s (%s) is outside build task %s (%s to %s)", version_code,
                   hour, build.task, build.pushed, build.end)
    return False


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
    """Download a gzipped mapping and publish it atomically in the disk cache."""
    url = "{}/task/{}/artifacts/{}".format(tcindex.QUEUE, task_id, MAPPING_ARTIFACT)
    deadline = time.monotonic() + DOWNLOAD_DEADLINE
    tmp = None
    try:
        with net.get(url, stream=True, timeout=DOWNLOAD_TIMEOUT,
                     headers={"Accept-Encoding": "gzip"}) as r:
            if r.status_code != 200:
                if r.status_code != 404:
                    logger.warning("r8: %s -> %d", url, r.status_code)
                return False
            with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".part", delete=False) as out:
                tmp = Path(out.name)
                if r.headers.get("Content-Encoding") == "gzip":
                    _copy(r.raw.stream(1 << 20, decode_content=False), out, deadline)
                else:
                    with gzip.open(out, "wb", 6) as plain:
                        _copy(r.iter_content(1 << 20), plain, deadline)
        os.replace(tmp, path)
        return True
    except Exception as exc:
        logger.warning("r8: mapping of %s not downloaded: %s", task_id, exc)
        return False
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _evict(cache_dir):
    # Other worker processes can evict between listing, stat and unlink.
    files = []
    for path in cache_dir.glob("*.mapping.gz"):
        try:
            files.append((path.stat().st_mtime, path))
        except FileNotFoundError:
            continue
    for _, path in sorted(files)[:max(0, len(files) - DISK_MAX)]:
        path.unlink(missing_ok=True)


def trace_classes(traces):
    """Collect frame classes from each readable trace."""
    classes = set()
    for trace in traces:
        if not trace:
            continue
        try:
            classes |= rs_retrace.trace_classes(trace)
        except Exception:
            logger.warning("r8: the classes of a stack trace were not read", exc_info=True)
    return frozenset(classes)


def _load_mapping(task_id, classes, download):
    """Load a mapping from disk or Taskcluster, keeping members for *classes*."""
    cache_dir = Path(CACHE_DIR)
    path = cache_dir / (task_id + ".mapping.gz")
    if not path.exists():
        if not download:
            return None
        cache_dir.mkdir(parents=True, exist_ok=True)
        if not _download(task_id, path):
            return None
        _evict(cache_dir)
    # Pass a path so Python does not hold the entire decompressed mapping in memory.
    try:
        with gzip.open(path, "rb") as src, tempfile.NamedTemporaryFile(
                dir=cache_dir, suffix=".txt", delete_on_close=False) as plain:
            os.utime(src.fileno())
            shutil.copyfileobj(src, plain, 1 << 20)
            plain.close()
            return rs_retrace.Retracer(Path(plain.name), classes=classes)
    except (EOFError, ValueError, gzip.BadGzipFile, zlib.error) as exc:
        logger.warning("r8: mapping of %s unreadable: %s", task_id, exc)
        path.unlink(missing_ok=True)
        return None


def retracer_for(product, channel, buildid, version_code=None, download=True, traces=()):
    """Return the build task ID and retracer, or ``(None, None)``.

    The in-memory retracer retains members for classes seen across requests for its task.
    ``download=False`` uses the in-memory or disk cache."""
    global _loaded
    if product not in PRODUCTS or not config.java_retrace():
        return None, None
    key = (channel, str(buildid or ""))
    try:
        classes = trace_classes(traces)
        with _LOCK:
            deadline = _MISSES.get(key)
            cooling_down = download and deadline is not None and time.monotonic() < deadline
            build = _BUILDS.get(key)
            if build is None:
                if not download or cooling_down:
                    return None, None
                build = _resolve_build(channel, key[1])
                if build is not None:
                    _BUILDS[key] = build
            if build is not None:
                cached_task, cached_classes, cached_retracer = _loaded
                same_task = build.task == cached_task
                warm = same_task and classes <= cached_classes
                if cooling_down and not warm:
                    return None, None
                if not _version_code_fits(build, version_code, download):
                    return None, None
                if warm:
                    return build.task, cached_retracer
                if same_task:
                    classes |= cached_classes
                retracer = _load_mapping(build.task, classes, download)
                if retracer is not None:
                    _loaded = (build.task, classes, retracer)
                    _MISSES.pop(key, None)
                    return build.task, retracer
            if download:
                _MISSES[key] = time.monotonic() + MISS_TTL
    except Exception:
        logger.warning("r8: no mapping for %s/%s", channel, buildid, exc_info=True)
    return None, None


_FRAME = re.compile(r"^\s*(<OR>\s+)?at (\S+)\.([^.\s(]+)\((.*)\)\s*$")


def _render_frame(frame):
    module, function = frame.get("module") or "", frame.get("function") or ""
    # A frame with an empty function can carry the full class and method in module.
    name = module if not function and "." in module else f"{module}.{function}"
    line = frame.get("lineno")
    filename = frame.get("filename") or "Unknown Source"
    if line == -2:
        loc = "Native Method"
    elif isinstance(line, int) and line > 0:
        loc = "{}:{}".format(filename, line)
    else:
        loc = filename
    return f"\tat {name}({loc})"


def _parse_frame(line):
    """A Socorro-shaped frame from one retraced ``at`` line, or None."""
    m = _FRAME.match(line)
    if not m:
        return None
    alt, module, function, loc = m.groups()
    frame = {"module": module, "function": function}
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
    """Retrace one exception value while preserving its frame metadata where possible."""
    st = value.get("stacktrace") or {}
    module = value.get("module") or st.get("module") or ""
    typ = value.get("type") or st.get("type") or ""
    header = "{}.{}".format(module, typ) if module else typ
    trace = header
    prev = retracer.retrace(trace).splitlines()
    out_frames = []
    for frame in st.get("frames") or ():
        line = _render_frame(frame)
        trace += "\n" + line
        # Retrace the prefix to keep context, then attribute its new lines to this frame.
        cur = retracer.retrace(trace).splitlines()
        if cur[:len(prev)] != prev:
            raise ValueError("retrace output is not a prefix")
        added, prev = cur[len(prev):], cur
        if len(added) == 1 and added[0].strip() == line.strip():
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


def _exception_frames(java_exception):
    """Render the structured frames for class collection before retracing."""
    values = ((java_exception or {}).get("exception") or {}).get("values") or ()
    return "\n".join(_render_frame(frame) for value in values
                     for frame in (value.get("stacktrace") or {}).get("frames") or ())


def retrace_exception(retracer, java_exception):
    """Retrace each exception value in input order and mark the result as retraced."""
    exception = java_exception["exception"]
    values = [_retrace_value(retracer, value) for value in exception.get("values") or ()]
    return dict(java_exception, exception=dict(exception, values=values), r8_retraced=True)


def retraced(raw_crash):
    """Whether this processed crash's Java stacks were retraced (``deobfuscate``)."""
    return bool((raw_crash or {}).get("r8_mapping_task"))


# Java signature rules


_JAVA_LINE_NUMBER = re.compile(r"\.java\:\d+\)$")
_JAVA_HEX_ADDR = re.compile(r"@[0-9a-f]{8}")
_SIGNATURE_MAX = 255


def _join(sep, parts):
    return sep.join(p for p in parts if p)


def _java_signature_parts(text):
    """Return the reconstructed signature and its retained message, or None."""
    lines = (text or "").splitlines()
    if not lines:
        return None
    cls, _, desc = lines[0].partition(":")
    cls, desc = cls.strip(), _JAVA_HEX_ADDR.sub("@<addr>", desc).strip()
    method = _JAVA_LINE_NUMBER.sub(".java)", lines[1].strip()) if len(lines) > 1 else ""
    if desc.endswith("<addr>"):
        sig = _join(": ", (cls, desc, method))
    else:
        sig = _join(": ", (cls, _join(" ", (desc, method))))
    if len(sig) > _SIGNATURE_MAX:
        sig, desc = ": ".join((cls, method)), ""
    return sig, desc


def java_signature(text):
    """Reconstruct the Java signature from stack text."""
    parts = _java_signature_parts(text)
    return parts[0] if parts else None


def java_exception_head(retraced_header, original):
    """Use the original trace to decide whether the message fits the signature limit."""
    cls = retraced_header.partition(":")[0].strip()
    parts = _java_signature_parts(original)
    return _join(": ", (cls, parts[1] if parts else ""))


def java_exception_signature(java_exception):
    """Reconstruct the Java signature from the first structured exception value."""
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


def deobfuscate(data, download=True):
    """Retrace the processed crash and keep the original stacks under ``*_obfuscated``.

    Set ``deobfuscated_signature`` only if the signature rule reproduces Socorro's
    signature from the original stack. Return the original crash if retracing fails."""
    text, exc = data.get("java_stack_trace"), data.get("java_exception")
    applicable = (text or exc) and data.get("product") in PRODUCTS
    if not applicable or "r8_mapping_task" in data or not config.java_retrace():
        return data
    try:
        task_id, retracer = retracer_for(data.get("product"), data.get("release_channel"),
                                         data.get("build"), data.get("application_build_id"),
                                         download=download,
                                         traces=(text, exc and _exception_frames(exc)))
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
    """Prefer the matching crash's retraced signature for the title.

    The lookup uses cached mappings. The callers keep the original signature in
    ``cf_crash_signature``."""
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
