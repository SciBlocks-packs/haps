#!/usr/bin/env python3
"""Name the image by its digest, in the two files that name it.

    python services/asymille/image/pin.py sha256:0123…            pin
    python services/asymille/image/pin.py --show                  what is named now

`service.toml` ([image] source: what `haps pull` fetches) and `asymille.xml`
(<code>: what a job's record says ran) must name the SAME image. This rewrites
both in one gesture; a test holds them together. The workflow that builds the
image runs it with the digest the registry gave; by hand, give the digest shown
by the registry or by `docker buildx imagetools inspect`.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

SERVICE = Path(__file__).resolve().parents[1]
FILES = (SERVICE / "service.toml", SERVICE / "asymille.xml")
IMAGE = "docker://ghcr.io/sciblocks-packs/asymille-job"
NAMED = re.compile(re.escape(IMAGE) + r"(@sha256:[0-9a-f]{64})?")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def named(files=FILES) -> set[str]:
    return {m.group(0) for path in files for m in NAMED.finditer(Path(path).read_text(encoding="utf-8"))}


def pin(digest: str, files=FILES) -> list[Path]:
    """Rewrite every reference to the image as IMAGE@digest; the files that changed."""
    if not DIGEST.fullmatch(digest):
        raise ValueError(f"{digest!r} is not a digest: sha256: and 64 hexadecimal digits")
    changed = []
    for path in map(Path, files):
        text = path.read_text(encoding="utf-8")
        if not NAMED.search(text):
            raise ValueError(f"{path} does not name {IMAGE}")
        new = NAMED.sub(f"{IMAGE}@{digest}", text)
        if new != text:
            path.write_text(new, encoding="utf-8")
            changed.append(path)
    return changed


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        sys.stderr.write(__doc__.split("\n\n")[1] + "\n")
        return 2
    if argv[1] == "--show":
        print("\n".join(sorted(named())))
        return 0
    try:
        changed = pin(argv[1])
    except ValueError as exc:
        sys.stderr.write(f"[ERROR] {exc}\n")
        return 2
    print("\n".join(f"pinned in {p.relative_to(SERVICE.parents[1])}" for p in changed) or "already pinned to this digest")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
