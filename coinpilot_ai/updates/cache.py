"""清理更新器生成的平面缓存目录，不递归删除未知文件或链接目标。"""
from pathlib import Path
import re


_INSTALLER = re.compile(r"CoinPilotAI-Setup-(\d+\.\d+\.\d+(?:\.\d+)?)-x64\.exe(\.part)?")
_HELPER = re.compile(r"(?:install-[a-f0-9]{32}\.ps1|[a-f0-9]{32}\.(?:ready|error))")


def _version(value: str) -> tuple[int, ...]:
    parts = tuple(map(int, value.split(".")))
    return parts + (0,) * (4 - len(parts))


def cleanup_update_cache(cache_dir: Path, *, current: str | None = None) -> None:
    """启动时保留未安装的新版本；下载前不传 current，清理以往下载。

    安装助手持有安装包的 Windows 只读共享句柄。先删除安装包，遇到
    占用或权限错误就跳过该目录，保留助手脚本及状态文件供安装交接使用。
    """
    try:
        if cache_dir.is_symlink() or cache_dir.is_junction():
            return
        root = cache_dir.resolve(strict=True)
        folders = list(root.iterdir())
    except OSError:
        return
    for folder in folders:
        try:
            if (not folder.name.startswith("release-") or not folder.is_dir()
                    or folder.is_symlink() or folder.is_junction()
                    or folder.resolve().parent != root):
                continue
            files = list(folder.iterdir())
            preserve = False
            for path in files:
                if (not path.is_file() or path.is_symlink() or path.is_junction()
                        or path.resolve().parent != folder):
                    preserve = True
                    break
                match = _INSTALLER.fullmatch(path.name)
                if match is None:
                    if _HELPER.fullmatch(path.name) is None:
                        preserve = True
                        break
                elif (current is not None and match[2] is None
                      and _version(match[1]) > _version(current)):
                    preserve = True
                    break
            if preserve:
                continue
            # 被安装助手占用时，不能先删除 ready/error 等交接文件。
            for path in sorted(files, key=lambda item: item.suffix != ".exe"):
                path.unlink(missing_ok=True)
            folder.rmdir()
        except OSError:
            # 文件占用、权限不足等不影响启动和下载，下次有机会再清理。
            continue
