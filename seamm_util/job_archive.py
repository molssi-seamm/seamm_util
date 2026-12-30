# -*- coding: utf-8 -*-

"""Archive the iterations of a job's loops, one zip per loop folder.

A loop leaves one folder per iteration, and a long loop leaves hundreds of thousands
of small files. The iterations of each loop that succeeded are packed into
``<loop folder>/seamm_iterations.zip`` and their folders deleted. The members are
paths relative to the loop folder, and every SEAMM reader
(:mod:`seamm_util.job_files`) shows them as if they were still in that folder.

It is done by the job itself when it ends, for the loops that ask for it
(:func:`archive_loops`, called by seamm-exec), or later for whole jobs by
``seamm-manager archive-jobs`` (:func:`archive_job`).

The rules:

* A loop's iterations are found from what the Loop step writes, never from their
  names: an iteration folder holds ``iteration.out``, and a failed one also
  ``stderr.out``.
* The zip is made at the outermost loop: a successful iteration goes into it
  whole, with the iterations of any loop inside it.
* A failed iteration stays a folder, and the loops inside it are archived the
  same way.
* A zip never holds another: an inner ``seamm_iterations.zip`` found in an
  iteration being packed has its members copied in, under its folder.
* Each path is in one place: a real folder, or the zip of the nearest real folder
  above it. Nothing is deleted until the new zip has been checked against the
  files it replaces.
* Resuming a job restores its archived iterations first
  (:func:`seamm_util.job_files.unarchive`).
"""

import os
from pathlib import Path
import shutil
import stat
import zipfile
import zlib

from .job_files import ARCHIVE_NAME

PARTIAL = ARCHIVE_NAME + ".partial"
ITERATION_MARKER = "iteration.out"
FAILED_MARKER = "stderr.out"
#: A rough compression ratio for the estimate in a dry run (Hydrocarbons: 3.0)
ESTIMATED_RATIO = 3.0


class ArchiveError(Exception):
    """A loop folder could not be archived; nothing in it was changed."""


class Totals:
    """What was, or would be, archived."""

    def __init__(self):
        self.n_loops = 0
        self.n_iterations = 0
        self.n_files = 0
        self.n_entries = 0
        self.n_bytes = 0
        self.zip_bytes = 0
        self.n_failed = 0

    def add(self, other):
        for key, value in vars(other).items():
            setattr(self, key, getattr(self, key) + value)

    def describe(self, dry_run):
        loops = _count(self.n_loops, "loop")
        iterations = _count(self.n_iterations, "iteration")
        if dry_run:
            return (
                f"{loops}, {iterations} to archive "
                f"({self.n_failed} failed stay), {self.n_entries} entries, "
                f"{_size(self.n_bytes)} -> ~{_size(self.n_bytes / ESTIMATED_RATIO)}"
            )
        zips = "zip" if self.n_loops == 1 else "zips"
        return (
            f"{loops}, {iterations} archived "
            f"({self.n_failed} failed kept), {self.n_entries} entries removed, "
            f"{_size(self.n_bytes)} in {_size(self.zip_bytes)} of {zips}"
        )


def _count(n, what):
    return f"{n} {what}" if n == 1 else f"{n} {what}s"


def _size(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1000


def is_iteration(path):
    """Whether a folder is a loop iteration: the Loop step writes iteration.out."""
    return (Path(path) / ITERATION_MARKER).is_file()


def is_failed(path):
    """Whether a loop iteration failed: the Loop step writes its error to stderr.out"""
    return (Path(path) / FAILED_MARKER).exists()


def find_loop_folders(directory):
    """The outermost loop folders under a job directory, as ``(folder, iterations,
    failed)``, and those inside failed iterations, outermost first.

    A loop folder is one with iteration folders in it. Successful iterations are
    not looked into: they go into the zip whole.
    """
    result = []

    def visit(folder):
        subfolders = []
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    subfolders.append(Path(entry.path))
        iterations = sorted(p for p in subfolders if is_iteration(p))
        failed = [p for p in iterations if is_failed(p)]
        succeeded = [p for p in iterations if p not in failed]
        if iterations or (Path(folder) / ARCHIVE_NAME).exists():
            result.append((Path(folder), succeeded, failed))
        for sub in sorted(subfolders):
            if sub in succeeded:
                continue
            visit(sub)

    visit(directory)
    return result


def _members_of(folder, base):
    """``[(path, arcname, is_dir)]`` of a folder's contents, relative to ``base``,
    with the inner zips as ``(zip path, folder arcname, None)``.

    Raises ArchiveError for anything but files and folders (links, sockets, ...).
    """
    result = []
    stack = [Path(folder)]
    while stack:
        current = stack.pop()
        arcdir = current.relative_to(base).as_posix()
        with os.scandir(current) as it:
            entries = sorted(it, key=lambda e: e.name)
        if not entries:
            result.append((current, arcdir, True))  # an empty folder
        for entry in entries:
            path = Path(entry.path)
            mode = entry.stat(follow_symlinks=False).st_mode
            if stat.S_ISLNK(mode):
                raise ArchiveError(f"{path} is a link; links are not archived")
            if stat.S_ISDIR(mode):
                stack.append(path)
            elif stat.S_ISREG(mode):
                if entry.name == ARCHIVE_NAME:
                    result.append((path, arcdir, None))
                elif entry.name == PARTIAL:
                    continue  # left by an interrupted run inside; never trusted
                else:
                    result.append((path, f"{arcdir}/{entry.name}", False))
            else:
                raise ArchiveError(f"{path} is not a file or folder")
    return result


class LoopResult(Totals):
    pass


def archive_job(directory, dry_run=False, report=print):
    """Archive every loop of one job. Returns the totals."""
    totals = LoopResult()
    for folder, succeeded, failed in find_loop_folders(directory):
        totals.n_failed += len(failed)
        if not succeeded:
            continue
        totals.n_loops += 1
        result = archive_loop(folder, succeeded, dry_run=dry_run)
        totals.add(result)
    return totals


def archive_loop(folder, iterations, dry_run=False):
    """Pack the given iteration folders of one loop folder into its zip, check
    the zip, then delete the folders.

    An existing zip (from an interrupted run, or one made at the end of the loop)
    is copied and added to. An iteration that is both a folder and in the zip is
    checked against the zip and, if it matches, only deleted.
    """
    folder = Path(folder)
    zip_path = folder / ARCHIVE_NAME
    partial = folder / PARTIAL
    result = LoopResult()

    existing = {}
    if zip_path.exists():
        with zipfile.ZipFile(zip_path) as zf:
            for info in zf.infolist():
                existing[info.filename] = info

    in_existing = {name.split("/", 1)[0] for name in existing}
    plan = []  # (iteration, members, already in the zip)
    for iteration in iterations:
        members = _members_of(iteration, folder)
        in_zip = iteration.name in in_existing
        plan.append((iteration, members, in_zip))
        result.n_iterations += 1
        for path, arcname, kind in members:
            if kind is None:
                with zipfile.ZipFile(path) as inner:
                    infos = [i for i in inner.infolist() if not i.is_dir()]
                result.n_files += len(infos)
                result.n_bytes += sum(i.file_size for i in infos)
                result.n_entries += 1
            elif kind:
                pass  # an empty folder, counted with the folders below
            else:
                result.n_files += 1
                result.n_entries += 1
                result.n_bytes += path.stat().st_size
        result.n_entries += _count_folders(iteration)

    if dry_run:
        return result

    partial.unlink(missing_ok=True)  # never trusted
    if zip_path.exists():
        shutil.copyfile(zip_path, partial)
        mode = "a"
    else:
        mode = "w"
    expected = {}  # arcname -> (size, crc or None)
    try:
        with zipfile.ZipFile(
            partial, mode, compression=zipfile.ZIP_DEFLATED, allowZip64=True
        ) as zf:
            for iteration, members, in_zip in plan:
                if in_zip:
                    _check_against_zip(iteration, members, existing)
                    continue
                names = {arcname for _, arcname, kind in members if kind is not None}
                for path, arcname, kind in members:
                    if kind is None:
                        _copy_inner_zip(zf, path, arcname, names, expected)
                    elif kind:
                        zf.write(path, arcname)  # stored as "arcname/"
                        expected[arcname + "/"] = (0, None)
                    else:
                        zf.write(path, arcname)
                        expected[arcname] = (path.stat().st_size, None)
        _check_zip(partial, expected)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    _fsync(partial)
    os.replace(partial, zip_path)
    _fsync(folder)
    for iteration, _, _ in plan:
        shutil.rmtree(iteration)
    _fsync(folder)
    result.zip_bytes = zip_path.stat().st_size
    return result


def _count_folders(path):
    n = 0
    for _, dirnames, _ in os.walk(path):
        n += len(dirnames)
    return n + 1


def _copy_inner_zip(zf, path, arcdir, names, expected):
    """Copy the members of an inner zip into ``zf`` under ``arcdir``. Real files
    win over members of the same name."""
    with zipfile.ZipFile(path) as inner:
        for info in inner.infolist():
            member = info.filename
            if not _safe(member):
                raise ArchiveError(f"{path} has an unsafe member '{member}'")
            arcname = f"{arcdir}/{member}"
            if arcname.rstrip("/") in names:
                continue
            new = zipfile.ZipInfo(arcname, date_time=info.date_time)
            new.external_attr = info.external_attr
            new.compress_type = zipfile.ZIP_DEFLATED
            if info.is_dir():
                zf.writestr(new, b"")
                expected[arcname] = (0, None)
            else:
                with inner.open(info) as source, zf.open(
                    new, "w", force_zip64=True
                ) as out:
                    shutil.copyfileobj(source, out, 1 << 20)
                expected[arcname] = (info.file_size, info.CRC)


def _safe(member):
    parts = member.rstrip("/").split("/")
    return not member.startswith("/") and ".." not in parts and "" not in parts


def _check_against_zip(iteration, members, existing):
    """An iteration both on disk and in the zip must match it to be deleted."""
    for path, arcname, kind in members:
        if kind is None:
            raise ArchiveError(
                f"{iteration} is already in the zip but holds {path}; not changed"
            )
        info = existing.get(arcname + "/" if kind else arcname)
        if info is None:
            raise ArchiveError(
                f"{iteration} is already in the zip, but {arcname} is not; not changed"
            )
        if kind:
            continue
        if info.file_size != path.stat().st_size or info.CRC != _crc(path):
            raise ArchiveError(
                f"{iteration} is already in the zip, but {arcname} differs; not changed"
            )


def _crc(path):
    """The checksum of a file, as a zip records it."""
    value = 0
    with open(path, "rb") as fd:
        while chunk := fd.read(1 << 20):
            value = zlib.crc32(chunk, value)
    return value


def _check_zip(path, expected):
    """Every expected member is in the zip with its size (and CRC), and every
    member's data is intact."""
    with zipfile.ZipFile(path) as zf:
        infos = zf.NameToInfo
        for name, (size, crc) in expected.items():
            info = infos.get(name)
            if info is None:
                raise ArchiveError(f"{name} is missing from {path}")
            if info.file_size != size:
                raise ArchiveError(f"{name} has the wrong size in {path}")
            if crc is not None and info.CRC != crc:
                raise ArchiveError(f"{name} has the wrong checksum in {path}")
        bad = zf.testzip()
        if bad is not None:
            raise ArchiveError(f"{bad} is corrupt in {path}")


def _fsync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def archive_loops(job_directory, folders):
    """Archive some loops of a job, as the job does for them when it ends.

    Parameters
    ----------
    job_directory : str or pathlib.Path
        The job's directory.
    folders : [str]
        The loops' folders, relative to the job's directory. Those no longer there
        (in an iteration that was removed, or already packed with the loop around
        it) are passed over.

    Returns
    -------
    (Totals, [str])
        What was archived, and for each loop that could not be, why. Such a loop
        keeps its folders: failing to archive never costs any files.
    """
    root = Path(job_directory).resolve()
    totals = LoopResult()
    problems = []
    seen = set()
    # Outermost first, so that a loop inside another goes into its zip
    for name in sorted(folders, key=lambda f: (len(Path(f).parts), str(f))):
        folder = (root / name).resolve()
        if folder in seen or not folder.is_dir():
            continue
        seen.add(folder)
        if root not in folder.parents:
            problems.append(f"{name}: it is not in the job's directory")
            continue
        try:
            totals.add(archive_job(folder))
        except (ArchiveError, OSError, zipfile.BadZipFile) as e:
            problems.append(f"{name}: {e}")
    return totals, problems
