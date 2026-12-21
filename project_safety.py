"""File-only safeguards for REAPER snapshots and short synchronous publication."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path


MEDIA = re.compile(r'(?m)^([ \t]+FILE[ \t]+)(?:"([^"\r\n]+)"|([^ \t\r\n]+))')


def rebase(data: bytes, src: Path, dest: Path) -> tuple[bytes, int]:
    """Rebase FILE fields only. Preserve opaque ARA/FX data and line endings."""
    count = 0

    def change(m):
        nonlocal count
        value = Path(m[2] or m[3])
        media = value if value.is_absolute() else src / value
        if not media.is_file():
            raise FileNotFoundError(f"找不到备份引用的素材 {media}")
        count += 1
        if value.is_absolute() and not value.is_relative_to(src):
            return m[0]
        return m[1] + '"' + os.path.relpath(media, dest) + '"'

    text = MEDIA.sub(change, data.decode("utf-8"))
    return text.encode("utf-8"), count


def backup(data: bytes, root: Path, out: Path) -> int:
    payload, count = rebase(data, root, out.parent)
    if not count:
        raise ValueError("备份未找到音频素材引用")
    out.parent.mkdir(exist_ok=True, parents=True)
    if out.exists():
        if out.read_bytes() != payload:
            raise FileExistsError(out)
    else:
        with out.open("xb") as f:
            f.write(payload)
    if out.read_bytes() != payload:
        raise OSError("备份写入不完整")
    rebase(payload, out.parent, out.parent)
    return count


def repair_legacy(path: Path) -> tuple[Path, int]:
    if path.parent.name != "制作记录" or not re.fullmatch(r"melodyne_bak_[a-f0-9]{12}\.rpp", path.name):
        raise ValueError(path)
    out = path.parent / "可直接打开" / path.name
    return out, backup(path.read_bytes(), path.parent.parent, out)


def publish(folder: Path) -> None:
    """Called synchronously by the live Lua script only after checking the active tab."""
    spec = json.loads((folder / "job.json").read_text(encoding="utf8"))
    result = json.loads((folder / "result.json").read_text(encoding="utf8"))
    project = Path(spec["project_rpp"])
    data = (folder / "candidate.bin").read_bytes()
    if (not result.get("ok") or hashlib.sha256(data).hexdigest() != result["candidate_sha256"]
            or result["track_guid"].encode() not in data or not data.rstrip().endswith(b">")):
        raise ValueError("修音副本校验失败")
    initial = (folder / "disk.bin").read_bytes()
    with tempfile.NamedTemporaryFile(dir=project.parent, delete=False, suffix=".tmp") as f:
        tmp = Path(f.name)
    try:
        tmp.write_bytes(data)
        if project.read_bytes() != initial or Path(spec["cancel_file"]).exists():
            raise RuntimeError("任务已取消或主工程已变更")
        os.replace(tmp, project)
    finally:
        tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    publish(Path(sys.argv[1]))
