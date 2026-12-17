"""Verify the installed console entry point and bundled resources in Python isolated mode."""
import sys
from importlib.metadata import distributions
from pathlib import Path


def check(root: Path) -> None:
    sys.path.insert(0, str(root))
    package = next(
        dist for dist in distributions(path=[str(root)])
        if dist.name.lower() == "shellbreaker"
    )
    entry = next(ep for ep in package.entry_points if ep.name == "shellbreaker")
    start = entry.load()
    from core.version import __version__
    from ui.main_window import MainWindow

    assert MainWindow and package.version == __version__
    assert Path(sys.modules[entry.module].__file__).resolve().is_relative_to(root)
    assert start(["shellbreaker", "--version"]) == 0
    for asset in ("app_icon.ico", "app_icon.png", "bin/7z.exe", "bin/7z.dll", "bin/License.txt"):
        assert (root / "assets" / asset).stat().st_size > 0
    assert {p.name for p in (root / "data").glob("*.json")} == {"config.example.json"}


if __name__ == "__main__":
    check(Path(sys.argv[1]).resolve())
