import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from zipfile import ZipFile

import pytest

from core.engine import SevenZipEngine, create_engine, list_available_engines
from core.exceptions import SandboxError
from core.pipeline import ExtractionPipeline
from core.sandbox import SandboxManager, get_part_group


def test_concurrent_delivery(tmp_path):
    workers = 8
    barrier = Barrier(workers)
    existing = tmp_path / "game"
    existing.mkdir()
    (existing / "data").write_bytes(b"existing")

    def deliver(i):
        sandbox = tmp_path / str(i)
        output = sandbox / "output"
        output.mkdir(parents=True)
        (output / "data").write_bytes(bytes([i]))
        barrier.wait(timeout=10)
        return Path(SandboxManager.deliver_to_target(tmp_path / "game.zip", sandbox, tmp_path))

    with ThreadPoolExecutor(workers) as pool:
        paths = list(pool.map(deliver, range(workers)))
    assert len(set(paths)) == workers
    assert (existing / "data").read_bytes() == b"existing"
    assert [(p / "data").read_bytes() for p in paths] == [bytes([i]) for i in range(workers)]


def test_metadata_only_rejected(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    (output / "Thumbs.db").touch()
    with pytest.raises(SandboxError):
        SandboxManager.deliver_to_target(tmp_path / "game.zip", tmp_path, tmp_path)
    assert not (tmp_path / "game").exists()


@pytest.mark.parametrize("main,letter", [("rar", "r"), ("zip", "z")])
def test_classic_cleanup(tmp_path, main, letter):
    src, part, unrelated = [tmp_path / f"a.{ext}" for ext in (main, letter + "01", letter + "1")]
    for p in (src, part, unrelated):
        p.touch()
    assert set(get_part_group(src)) == {src, part}
    ExtractionPipeline(config={"delete_source_mode": "permanent"}).handle_delete_source("id", src)
    assert unrelated.exists() and not src.exists() and not part.exists()


@pytest.mark.parametrize("mutation", ["replace", "add", "change_mode", "none"])
def test_pipeline_cleanup_snapshot(tmp_path, mutation):
    exe = Path(__file__).resolve().parents[1] / "assets/bin/7z.exe"
    if os.name != "nt" or not exe.exists():
        pytest.skip("需要内置 7-Zip")
    src = tmp_path / "archive.mp4"
    with ZipFile(src, "w") as archive:
        archive.writestr("empty.txt", b"")
    cfg = {"delete_source_mode": "permanent"}

    class ChangingSandbox(SandboxManager):
        def deliver_to_target(self, src_path, sandbox_dir, target_dir=None):
            dest = super().deliver_to_target(src_path, sandbox_dir, target_dir)
            if mutation == "replace":
                before = src.stat()
                other = tmp_path / "new"
                other.write_bytes(b"x" * before.st_size)
                os.utime(other, ns=(before.st_atime_ns, before.st_mtime_ns))
                other.replace(src)
            elif mutation == "add":
                (tmp_path / "archive.z01").touch()
            elif mutation == "change_mode":
                cfg["delete_source_mode"] = "keep"
            return dest

    if mutation == "add":
        src = src.rename(tmp_path / "archive.zip")
    pipeline = ExtractionPipeline(engine=SevenZipEngine(exe), sandbox=ChangingSandbox(), config=cfg)
    assert pipeline.process("delivery", str(src))
    assert (tmp_path / "archive/empty.txt").read_bytes() == b""
    assert src.exists() == (mutation != "none")
    if mutation == "add":
        assert (tmp_path / "archive.z01").exists()


def test_real_engines_deliver_same_name(tmp_path):
    """本机可用引擎同时解压同名 ZIP，核对每个任务各自的内容和源文件。"""
    engines = list_available_engines({})
    assert engines
    barrier = Barrier(len(engines))
    target = tmp_path / "results"

    def extract(info):
        kind, exe, name = info
        source = tmp_path / kind.name / "同名.zip"
        source.parent.mkdir()
        with ZipFile(source, "w") as archive:
            archive.writestr("payload.txt", kind.name)
        events = []
        pipeline = ExtractionPipeline(
            engine=create_engine(exe, kind),
            engine_name=name,
            config={"delete_source_mode": "keep"},
            on_status_changed=lambda *args: events.append(args),
            output_dir_override=str(target),
        )
        barrier.wait(timeout=15)
        assert pipeline.process(kind.name, str(source)), events
        assert source.exists()
        path = Path(events[-1][-1])
        assert path.parent == target
        assert (path / "payload.txt").read_text() == kind.name
        return path

    with ThreadPoolExecutor(max_workers=len(engines)) as pool:
        assert len(set(pool.map(extract, engines))) == len(engines)
