# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from pathlib import Path


MAPPING = Path(__file__).with_name("mapping.txt")
SIGNATURE = "java.lang.RuntimeException: at og4.onShutdown(R8$$SyntheticClass:5)"
DEOBFUSCATED = ("java.lang.RuntimeException: at mozilla.components.browser.engine.gecko."
                "GeckoEngine._init_$lambda$1(GeckoEngine.kt:188)")


def frame(module, function, filename, lineno, **metadata):
    return dict(module=module, function=function, filename=filename, lineno=lineno, **metadata)


def exception_value(name, *frames):
    module, _, kind = name.rpartition(".")
    return {"stacktrace": {"module": module, "type": kind, "frames": list(frames)}}


def java_exception(*values, **metadata):
    return dict(exception={"values": list(values)}, **metadata)
