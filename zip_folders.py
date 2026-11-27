#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把根目录下的每个「第一层文件夹」分别压缩成一个同名 zip 包。

后端
  * 默认自动查找本机 7-Zip（7z.exe），找到就用它压缩：比 Python 自带的
    zipfile + zlib 快约 3-4 倍（实测 560 MB / 3300 个文件：27s -> 6.8s）
  * 找不到 7-Zip 时自动回退到纯 Python 实现（仅依赖标准库）
  * 可用 --backend python / --backend 7z 强制选择，--seven-zip 指定 7z.exe

默认行为
  * 根目录：当前工作目录（可用第一个位置参数覆盖）
  * 输出：根目录下的 <文件夹名>.zip，已存在则直接覆盖
  * 包内保留顶层目录名（folder1/a.txt），--no-top-dir 可去掉
  * 空目录、空子目录也会写入 zip，保证解压后结构不丢
  * 先写 <name>.zip.tmp，成功后原子改名：既不会留下半截包，
    也不会出现「追加」导致的旧文件残留（7z a 默认是往旧包里追加）
  * Python 后端会跳过符号链接 / Windows 联接点（junction）；
    7-Zip 后端跟随链接（与资源管理器行为一致），仅在极端情况下会成环

示例
  python zip_folders.py
  python zip_folders.py D:\\data --out-dir D:\\backup -v
  python zip_folders.py --dry-run
  python zip_folders.py --seven-zip "C:\\Program Files\\7-Zip\\7z.exe"
"""

from __future__ import annotations

import argparse
import locale
import os
import shutil
import stat
import subprocess
import sys
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
DEFAULT_LEVEL = 6


def human_size(num: int) -> str:
    value = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{num} B"


def is_reparse_point(entry: os.DirEntry, st: os.stat_result) -> bool:
    """符号链接或 Windows 重解析点（junction / mount point）。"""
    if entry.is_symlink():
        return True
    return bool(getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT)


def is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def find_7zip(explicit: str | None = None) -> Path | None:
    """按 PATH -> 常见安装目录 -> 注册表 的顺序查找 7z.exe。"""
    if explicit:
        path = Path(explicit).expanduser()
        if path.is_file():
            return path
        if path.is_dir() and (path / "7z.exe").is_file():
            return path / "7z.exe"
        return None

    for name in ("7z", "7zz", "7za"):
        found = shutil.which(name)
        if found:
            return Path(found)

    bases = [
        os.environ.get("ProgramW6432"),
        os.environ.get("ProgramFiles"),
        os.environ.get("ProgramFiles(x86)"),
        os.environ.get("LOCALAPPDATA"),
    ]
    for base in bases:
        if not base:
            continue
        for sub in (Path("7-Zip"), Path("Programs", "7-Zip")):
            candidate = Path(base) / sub / "7z.exe"
            try:
                if candidate.is_file():
                    return candidate
            except OSError:
                continue

    try:
        import winreg
    except ImportError:
        return None
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(hive, r"SOFTWARE\7-Zip") as key:
                install, _ = winreg.QueryValueEx(key, "Path")
        except OSError:
            continue
        candidate = Path(install) / "7z.exe"
        if candidate.is_file():
            return candidate
    return None


@dataclass
class Scan:
    files: list = field(default_factory=list)    # [(Path, parts, size)]
    dirs: list = field(default_factory=list)     # [(Path, parts)]
    nonempty: set = field(default_factory=set)   # 含子项的目录 parts
    skipped: list = field(default_factory=list)  # [(path, reason)]


def scan_folder(folder: Path) -> Scan:
    scan = Scan()
    stack = [(folder, ())]
    while stack:
        path, parts = stack.pop()
        scan.dirs.append((path, parts))
        try:
            with os.scandir(path) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            scan.skipped.append((str(path), f"无法列目录: {exc}"))
            continue
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                scan.skipped.append((entry.path, f"无法读取属性: {exc}"))
                continue
            if is_reparse_point(entry, st):
                scan.skipped.append((entry.path, "符号链接/联接点，已跳过"))
                continue
            child_parts = parts + (entry.name,)
            if entry.is_dir(follow_symlinks=False):
                scan.nonempty.add(parts)
                stack.append((Path(entry.path), child_parts))
            elif entry.is_file(follow_symlinks=False):
                scan.nonempty.add(parts)
                scan.files.append((Path(entry.path), child_parts, st.st_size))
            else:
                scan.skipped.append((entry.path, "非常规文件/目录，已跳过"))
    return scan


def arc_name(top: str, parts: tuple, keep_top: bool) -> str:
    segs = ([top] if keep_top else []) + list(parts)
    return "/".join(segs)


@dataclass
class Result:
    folder: str
    out_zip: Path
    files: int = 0
    dirs: int = 0
    raw_bytes: int = 0
    zip_bytes: int = 0
    seconds: float = 0.0
    skipped: list = field(default_factory=list)
    errors: list = field(default_factory=list)


def compress_with_7zip(
    seven: Path, folder: Path, out_zip: Path, *, keep_top: bool, level: int, verbose: bool
) -> Result:
    started = time.perf_counter()
    scan = scan_folder(folder)
    result = Result(folder=folder.name, out_zip=out_zip)
    result.raw_bytes = sum(size for _, _, size in scan.files)
    result.dirs = sum(1 for _, parts in scan.dirs if parts and parts not in scan.nonempty)

    tmp = out_zip.with_name(out_zip.name + ".tmp")
    try:
        tmp.unlink(missing_ok=True)
    except OSError as exc:
        result.errors.append(f"无法清理临时文件 {tmp}: {exc}")
        return result

    command = [str(seven), "a", "-tzip", f"-mx={level}", "-mmt=on", "-y", "-bso0", "-bsp0", str(tmp)]
    if keep_top:
        # cwd=根目录 + 参数=文件夹名 -> 包内是 folder1/...
        workdir = folder.parent
        arg = folder.name
        if arg.startswith(("-", "@")):
            arg = "." + os.sep + arg
        command.append(arg)
    else:
        # cwd=该文件夹 + 参数=* -> 包内不含顶层目录
        workdir = folder
        command.append("*")

    try:
        proc = subprocess.run(
            command,
            cwd=str(workdir),
            capture_output=True,
            text=True,
            encoding=locale.getpreferredencoding(False) or "utf-8",
            errors="replace",
        )
    except OSError as exc:
        result.errors.append(f"无法启动 7-Zip（{seven}）: {exc}")
        return result

    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode >= 2:
        result.errors.append(f"7-Zip 退出码 {proc.returncode}: {output[-800:] or '无输出'}")
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return result
    if proc.returncode == 1:
        # 个别文件被占用/无权限时 7-Zip 仍会生成包，只是给出警告
        result.skipped.append(("7-Zip 警告", output[-500:] or "部分文件被跳过"))

    if verbose:
        for path, parts, size in sorted(scan.files, key=lambda item: item[1]):
            print(f"    + {arc_name(folder.name, parts, keep_top)}  ({human_size(size)})")

    try:
        os.replace(tmp, out_zip)
    except OSError as exc:
        result.errors.append(f"无法写入 {out_zip}: {exc}")
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return result

    result.files = len(scan.files)
    result.seconds = time.perf_counter() - started
    try:
        result.zip_bytes = out_zip.stat().st_size
    except OSError:
        pass
    return result


def compress_with_python(
    folder: Path, out_zip: Path, *, keep_top: bool, level: int, verbose: bool
) -> Result:
    started = time.perf_counter()
    scan = scan_folder(folder)
    result = Result(folder=folder.name, out_zip=out_zip)
    result.skipped = list(scan.skipped)
    result.raw_bytes = sum(size for _, _, size in scan.files)

    tmp = out_zip.with_name(out_zip.name + ".tmp")
    try:
        tmp.unlink(missing_ok=True)
    except OSError as exc:
        result.errors.append(f"无法清理临时文件 {tmp}: {exc}")
        return result

    try:
        with zipfile.ZipFile(
            tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=level, allowZip64=True
        ) as zf:
            for path, parts in scan.dirs:
                if parts in scan.nonempty:
                    continue
                arc = arc_name(folder.name, parts, keep_top)
                if not arc:
                    continue
                info = zipfile.ZipInfo(arc + "/")
                info.create_system = 0
                info.external_attr = 0x10  # FILE_ATTRIBUTE_DIRECTORY
                info.compress_type = zipfile.ZIP_STORED
                try:
                    mtime = os.stat(path).st_mtime
                except OSError:
                    mtime = time.time()
                stamp = time.localtime(mtime)
                info.date_time = (
                    max(stamp.tm_year, 1980),
                    stamp.tm_mon,
                    stamp.tm_mday,
                    stamp.tm_hour,
                    stamp.tm_min,
                    stamp.tm_sec,
                )
                zf.writestr(info, b"")
                result.dirs += 1

            for path, parts, size in sorted(scan.files, key=lambda item: item[1]):
                arc = arc_name(folder.name, parts, keep_top)
                try:
                    zf.write(path, arc)
                except OSError as exc:
                    result.errors.append(f"{path}: {exc}")
                    continue
                result.files += 1
                if verbose:
                    print(f"    + {arc}  ({human_size(size)})")

        os.replace(tmp, out_zip)
    except Exception as exc:  # noqa: BLE001 - 单目录失败不应中断整体
        result.errors.append(f"压缩失败: {exc}")
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return result

    result.seconds = time.perf_counter() - started
    try:
        result.zip_bytes = out_zip.stat().st_size
    except OSError:
        pass
    return result


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="zip_folders.py",
        description="把根目录下的每个第一层文件夹分别压缩成同名 zip（优先调用本机 7-Zip）。",
    )
    parser.add_argument("root", nargs="?", help="根目录，默认当前工作目录")
    parser.add_argument("--out-dir", help="zip 输出目录，默认与根目录相同")
    parser.add_argument(
        "--backend", choices=("auto", "7z", "python"), default="auto",
        help="压缩后端：auto=有 7-Zip 就用，否则回退 Python（默认）",
    )
    parser.add_argument("--seven-zip", metavar="PATH", help="7z.exe 的路径（默认自动查找）")
    parser.add_argument(
        "--level", type=int, default=DEFAULT_LEVEL, choices=range(0, 10),
        metavar="{0-9}", help=f"压缩级别 0-9，默认 {DEFAULT_LEVEL}",
    )
    parser.add_argument("--no-top-dir", action="store_true", help="包内不保留顶层目录名")
    parser.add_argument("--skip-existing", action="store_true", help="已存在的 zip 跳过而不是覆盖")
    parser.add_argument("--dry-run", action="store_true", help="只打印计划，不写任何文件")
    parser.add_argument("-v", "--verbose", action="store_true", help="打印每个被压缩的文件")
    args = parser.parse_args(argv)

    root = Path(args.root).expanduser().resolve() if args.root else Path.cwd().resolve()
    if not root.is_dir():
        print(f"错误：根目录不存在或不是目录：{root}", file=sys.stderr)
        return 2

    seven: Path | None = None
    backend = args.backend
    if backend in ("auto", "7z"):
        seven = find_7zip(args.seven_zip)
        if seven is None:
            if args.seven_zip:
                print(f"错误：指定的 7-Zip 不存在：{args.seven_zip}", file=sys.stderr)
                return 2
            if backend == "7z":
                print("错误：没有找到 7-Zip，请用 --seven-zip 指定 7z.exe 路径。", file=sys.stderr)
                return 2
            backend = "python"
        else:
            backend = "7z"
    if backend == "python" and args.seven_zip:
        print("提示：--backend python 时 --seven-zip 被忽略。")

    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else root
    keep_top = not args.no_top_dir

    folders: list = []
    skipped_top: list = []
    try:
        with os.scandir(root) as it:
            for entry in it:
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    skipped_top.append((entry.path, f"无法读取属性: {exc}"))
                    continue
                if is_reparse_point(entry, st):
                    skipped_top.append((entry.path, "符号链接/联接点，已跳过"))
                elif entry.is_dir(follow_symlinks=False):
                    folders.append(Path(entry.path))
    except OSError as exc:
        print(f"错误：无法读取根目录 {root}: {exc}", file=sys.stderr)
        return 2
    folders.sort(key=lambda p: p.name)

    if out_dir != root:
        kept = []
        for folder in folders:
            if folder == out_dir:
                skipped_top.append((str(folder), "输出目录本身，已跳过"))
            else:
                kept.append(folder)
        folders = kept

    print(f"根目录: {root}")
    print(f"输出目录: {out_dir}")
    if backend == "7z":
        backend_desc = f"7-Zip（{seven}）"
    elif args.backend == "python":
        backend_desc = "Python zipfile（--backend python 强制）"
    else:
        backend_desc = "Python zipfile（未找到 7-Zip，速度较慢）"
    print(f"后端: {backend_desc}")
    print(f"包内结构: {'保留顶层目录' if keep_top else '不保留顶层目录'}，"
          f"已存在的 zip 将被{'覆盖' if not args.skip_existing else '跳过'}")
    for path, reason in skipped_top:
        print(f"  - 跳过顶层项 {path}: {reason}")

    if not folders:
        print("没有第一层文件夹，无需压缩。")
        return 0

    if args.dry_run:
        for folder in folders:
            print(f"[dry-run] {folder.name}{os.sep}  ->  {out_dir / (folder.name + '.zip')}")
        print(f"共 {len(folders)} 个文件夹（--dry-run，未写入任何文件）。")
        return 0

    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"错误：无法创建输出目录 {out_dir}: {exc}", file=sys.stderr)
        return 2

    started = time.perf_counter()
    results: list = []
    failures = 0

    for index, folder in enumerate(folders, 1):
        out_zip = out_dir / (folder.name + ".zip")
        print(f"[{index}/{len(folders)}] {folder.name}{os.sep} -> {out_zip.name}")
        if is_within(out_zip, folder):
            print("    ! 输出路径位于被压缩文件夹内部，已跳过（避免自我包含）")
            failures += 1
            continue
        if args.skip_existing and out_zip.exists():
            print("    已存在，按 --skip-existing 跳过")
            continue

        if backend == "7z" and seven is not None:
            result = compress_with_7zip(
                seven, folder, out_zip, keep_top=keep_top, level=args.level, verbose=args.verbose
            )
        else:
            result = compress_with_python(
                folder, out_zip, keep_top=keep_top, level=args.level, verbose=args.verbose
            )
        results.append(result)
        ratio = (result.zip_bytes / result.raw_bytes * 100) if result.raw_bytes else 0.0
        print(
            f"    完成: {result.files} 个文件, {result.dirs} 个空目录, "
            f"{human_size(result.raw_bytes)} -> {human_size(result.zip_bytes)} "
            f"({ratio:.1f}%), {result.seconds:.2f}s"
        )
        for path, reason in result.skipped[:20]:
            print(f"    - 跳过 {path}: {reason}")
        if len(result.skipped) > 20:
            print(f"    - 另有 {len(result.skipped) - 20} 项被跳过")
        for err in result.errors:
            print(f"    ! {err}", file=sys.stderr)
        failures += len(result.errors)

    elapsed = time.perf_counter() - started
    total_files = sum(r.files for r in results)
    total_dirs = sum(r.dirs for r in results)
    raw = sum(r.raw_bytes for r in results)
    zipped = sum(r.zip_bytes for r in results)
    print(
        f"\n汇总: {len(results)} 个 zip, {total_files} 个文件, {total_dirs} 个空目录, "
        f"{human_size(raw)} -> {human_size(zipped)}, 用时 {elapsed:.2f}s"
    )
    if failures:
        print(f"有 {failures} 处失败，请检查上面的错误信息。", file=sys.stderr)
        return 1
    print("全部完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
