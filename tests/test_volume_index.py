import os
import zipfile
from pathlib import Path

import pytest

from core.sandbox import check_volume_completeness, is_secondary_volume
from core.task_queue import TaskQueue
from core.volumes import VolumeIndex


@pytest.mark.parametrize("first,last,missing", [
    ("a.part1.rar", "A.PART003.RAR", "part002"),
    ("a.7z.1", "A.7Z.003", "002"),
    ("a.tar.001", "A.TAR.3", "002"),
    ("a.zip.001", "A.ZIP.003", "002"),
    ("a.rar.001", "A.RAR.003", "002"),
    ("a.001", "A.003", "002"),
    ("a.rar", "A.R01", "r00"),
    ("a.zip", "A.Z02", "z01"),
])
def test_index_and_raw_siblings(tmp_path, first, last, missing):
    paths = [tmp_path / name for name in (first, last, "a.0002", "ab.002")]
    for path in paths:
        path.touch()
    (tmp_path / "a.002").mkdir()
    with os.scandir(tmp_path) as entries:
        for siblings in (VolumeIndex(paths), list(tmp_path.iterdir()), list(entries), None):
            assert check_volume_completeness(paths[0], siblings) == (False, [missing])
            assert is_secondary_volume(paths[1], siblings)
            assert not is_secondary_volume(paths[2], siblings)


def test_sparse_volume_numbers_bound_missing_labels():
    index = VolumeIndex([Path("a.part1.rar"), Path("a.part999999999999999999999.rar")])
    complete, missing = index.check("a.part1.rar")
    assert not complete
    assert missing[:2] == ["part2", "part3"]
    assert len(missing) == 129 and missing[-1] == "…"


def test_directory_index_reused_without_restat(tmp_path, monkeypatch):
    for name in ("a.001", "a.003", "b.zip", "c.zip"):
        with zipfile.ZipFile(tmp_path / name, "w") as archive:
            archive.writestr("sample", b"hello")

    queue = TaskQueue()
    submissions = []
    monkeypatch.setattr(queue, "_is_file_too_small", lambda path: False)
    monkeypatch.setattr(queue, "submit_existing", lambda tid, path, siblings, **kw:
                        submissions.append((Path(path).name, siblings)))
    try:
        with monkeypatch.context() as patch:
            patch.setattr(Path, "is_file", lambda path: pytest.fail(f"重复检查 {path}"))
            queue.scan_directory(str(tmp_path), defer_start=True)
        assert [name for name, _ in submissions] == ["b.zip", "c.zip"]
        assert isinstance(submissions[0][1], VolumeIndex)
        assert submissions[0][1] is submissions[1][1]
    finally:
        queue.shutdown(wait=True)


def test_numeric_volume_requires_ascii_first(tmp_path):
    from core.sandbox import get_part_group

    paths = [tmp_path / name for name in ("foo.００１", "foo.003")]
    for path in paths:
        path.touch()
    index = VolumeIndex(paths)
    assert not is_secondary_volume(paths[1], index)
    assert check_volume_completeness(paths[1], index) == (True, [])
    assert get_part_group(paths[1]) == [paths[1]]
