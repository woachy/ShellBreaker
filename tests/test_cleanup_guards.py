"""真实临时源文件的交付与清理边界，绝不调用系统回收站。"""
import os
import shutil
import subprocess
from pathlib import Path
from zipfile import ZipFile

import pytest

import core.pipeline as pipeline
from core.engine import SevenZipEngine
from core.pipeline import ExtractionPipeline
from core.sandbox import SandboxManager, check_volume_completeness, get_part_group


@pytest.mark.parametrize("names", [
    ("a.7z.001", "a.7z.002", "a.7z.2"),
    ("a.zip.001", "a.zip.002", "a.zip.0002"),
    ("a.rar.001", "a.rar.002", "a.rar.02"),
    ("a.part1.rar", "a.part01.rar", "a.part2.rar"),
    ("a.zip", "a.z01", "a.z001"),
    ("a.rar", "a.r00", "a.r000"),
])
def test_duplicate_number_keeps_every_source(tmp_path, names):
    files = [tmp_path / name for name in names]
    for p in files:
        p.write_bytes(p.name.encode())
    assert check_volume_completeness(files[0]) == (True, [])
    assert set(get_part_group(files[0], strict=True)) == set(files)
    assert not pipeline._source_snapshot(files[0])
    ExtractionPipeline(config={"delete_source_mode": "permanent"}).handle_delete_source("dup", files[0])
    assert all(p.read_bytes() == p.name.encode() for p in files)


def test_natural_digit_growth_allows_cleanup(tmp_path):
    files = [tmp_path / f"pack.part{i}.rar" for i in range(1, 13)]
    for p in files:
        p.touch()
    assert set(pipeline._source_snapshot(files[0])) == set(files)
    ExtractionPipeline(config={"delete_source_mode": "permanent"}).handle_delete_source("ok", files[0])
    assert not any(p.exists() for p in files)


@pytest.mark.parametrize("mode", ["permanent", "recycle_bin"])
def test_failed_first_delete_stops_group(tmp_path, monkeypatch, mode):
    parts = [tmp_path / f"x.7z.00{i}" for i in (1, 2, 3)]
    for p in parts:
        p.write_bytes(b"content")
    calls = []

    def refuse(path, *args):
        calls.append(path)
        if mode == "permanent":
            raise PermissionError("locked")
        return False

    monkeypatch.setattr(pipeline, "_delete_verified_file", refuse)
    monkeypatch.setattr(pipeline, "send_to_recycle_bin", refuse)
    ExtractionPipeline(config={"delete_source_mode": mode}).handle_delete_source("locked", parts[0])
    assert calls == parts[:1]
    assert all(p.is_file() for p in parts)


@pytest.mark.parametrize("change", ["replace", "abort", "keep"])
def test_final_delete_rechecks_identity_and_policy(tmp_path, monkeypatch, change):
    src = tmp_path / "sample.zip"
    src.write_bytes(b"old")
    snapshot = pipeline._source_snapshot(src)
    cfg = {"delete_source_mode": "permanent"}
    aborted = False
    original = pipeline._delete_verified_file

    def before_commit(path, stamp, allowed):
        nonlocal aborted
        if change == "replace":
            other = tmp_path / "replacement"
            other.write_bytes(b"new")
            stat = src.stat()
            os.utime(other, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            other.replace(src)
        elif change == "abort":
            aborted = True
        else:
            cfg["delete_source_mode"] = "keep"
        return original(path, stamp, allowed)

    monkeypatch.setattr(pipeline, "_delete_verified_file", before_commit)
    pipe = ExtractionPipeline(config=cfg, is_aborted=lambda _: aborted)
    pipe.handle_delete_source("race", src, snapshot=snapshot, initial_mode="permanent")
    assert src.read_bytes() == (b"new" if change == "replace" else b"old")


@pytest.mark.skipif(os.name != "nt", reason="Windows 文件句柄共享模式")
def test_locked_first_volume_stops_permanent_cleanup(tmp_path):
    first, second = tmp_path / "x.7z.001", tmp_path / "x.7z.002"
    first.write_bytes(b"one")
    second.write_bytes(b"two")
    pipe = ExtractionPipeline(config={"delete_source_mode": "permanent"})
    with first.open("rb"):
        pipe.handle_delete_source("locked", first)
        assert first.exists() and second.exists()
    pipe.handle_delete_source("unlocked", first)
    assert not first.exists() and not second.exists()


@pytest.mark.skipif(os.name != "nt", reason="需要内置 7-Zip")
@pytest.mark.parametrize("case", ["metadata", "unwrap_error", "lost_item"])
def test_delivery_requires_all_business_items(tmp_path, monkeypatch, case):
    src = tmp_path / "sample.zip"
    with ZipFile(src, "w") as z:
        z.writestr("a.txt", "A")
        if case == "metadata":
            z.writestr("__MACOSX", "B")
            z.writestr("Thumbs.db/b.txt", "C")
        else:
            z.writestr("_tmp_customer/b.txt", "B")
    before = src.read_bytes()
    manager = SandboxManager()
    deliver = manager.deliver_to_target
    move = shutil.move
    injected = []

    def fail_move(source, target, *args, **kwargs):
        if Path(source).name == "b.txt":
            injected.append(case)
            raise OSError("simulated write failure")
        return move(source, target, *args, **kwargs)

    def lose_one(source, sandbox, target_dir=None):
        path = deliver(source, sandbox, target_dir)
        (Path(path) / "b.txt").unlink()
        injected.append(case)
        return path

    if case == "unwrap_error":
        monkeypatch.setattr(shutil, "move", fail_move)
    elif case == "lost_item":
        monkeypatch.setattr(manager, "deliver_to_target", lose_one)
    engine = SevenZipEngine(Path(__file__).resolve().parents[1] / "assets/bin/7z.exe")
    pipe = ExtractionPipeline(engine=engine, sandbox=manager, config={"delete_source_mode": "permanent"})
    success = pipe.process(case, str(src))
    out = tmp_path / "sample"
    if case == "metadata":
        assert success and not src.exists()
        assert (out / "__MACOSX").read_bytes() == b"B"
        assert (out / "Thumbs.db/b.txt").read_bytes() == b"C"
    else:
        assert injected == [case]
        assert not success and src.read_bytes() == before


@pytest.mark.skipif(os.name != "nt", reason="需要内置 7-Zip")
@pytest.mark.parametrize("nested", [False, True])
def test_real_four_volumes_with_duplicate(tmp_path, nested):
    exe = Path(__file__).resolve().parents[1] / "assets/bin/7z.exe"
    pool = tmp_path / "parts"
    pool.mkdir()
    payload = b"ABCD" * 850
    (pool / "body.bin").write_bytes(payload)
    subprocess.run(
        [str(exe), "a", "-t7z", "-mx=0", "-v1024b", "pack.7z", "body.bin"],
        cwd=pool, stdin=subprocess.DEVNULL, capture_output=True, check=True,
        timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert len(list(pool.glob("pack.7z.*"))) == 4
    (pool / "pack.7z.2").write_bytes(b"not a volume")
    group = {p: p.read_bytes() for p in pool.glob("pack.7z.*")}
    src = pool / "pack.7z.001"
    if nested:
        src = tmp_path / "outer.zip"
        with ZipFile(src, "w") as z:
            for part, data in group.items():
                z.writestr(part.name, data)
        before = src.read_bytes()

    events = []
    pipe = ExtractionPipeline(
        engine=SevenZipEngine(exe), config={"delete_source_mode": "permanent"},
        on_status_changed=lambda *e: events.append(e),
        output_dir_override=str(tmp_path / "out"),
    )
    success = pipe.process("four", str(src))
    if nested:
        assert not success and src.read_bytes() == before
        assert "重复卷号" in events[-1][-1]
    else:
        assert success and (Path(events[-1][-1]) / "body.bin").read_bytes() == payload
        assert all(p.read_bytes() == data for p, data in group.items())
