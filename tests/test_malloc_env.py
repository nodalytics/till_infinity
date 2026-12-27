"""The image's glibc settings stop large hourly buffers from pinning the heap.

A 16 MB blob replaced each hour, with small objects allocated after it, is room's
history save; the same happens to each hourly instrument reload. The control is
the same churn under glibc's defaults, which must still pin it, or the test is blind.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"

CHURN = """
from array import array
def anon():
    return int([l for l in open('/proc/self/status') if l.startswith('RssAnon')][0].split()[1])
coins = [array('d', [1.0] * 2000) for _ in range(1000)]
general, keep, seen = {}, [], []
for hour in range(10):
    for _ in range(2):
        general['bars'] = b''.join(a.tobytes() for a in coins)
        keep.append([str(i) * 3 for i in range(2000)])
    seen.append(anon())
print((seen[-1] - seen[0]) // 1024)
"""


def _image_env() -> dict[str, str]:
    """The `MALLOC_*` variables the runtime stage sets."""
    runtime = DOCKERFILE.read_text().split("AS runtime", 1)[1]
    return dict(re.findall(r"^\s*(MALLOC_[A-Z_]+)=(\S+?)\s*\\?$", runtime, re.M))


def _growth_mb(extra: dict[str, str]) -> int:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MALLOC_")} | extra
    out = subprocess.run(
        [sys.executable, "-c", CHURN], env=env, capture_output=True, text=True, check=True
    )
    return int(out.stdout.strip())


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="glibc and /proc only")
def test_the_image_returns_hourly_buffers_to_the_system():
    """With the image's settings the heap grows by the small objects alone (~3 MB);
    under the defaults the replaced blob pins tens of MB."""
    env = _image_env()
    assert set(env) == {"MALLOC_ARENA_MAX", "MALLOC_MMAP_THRESHOLD_", "MALLOC_TRIM_THRESHOLD_"}
    assert _growth_mb({}) > 20, "glibc's defaults no longer pin the blob: the settings may be moot"
    assert _growth_mb(env) < 10
