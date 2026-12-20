# -*- coding: utf-8 -*-

"""Reading a job's folder, including the iterations archived in zip files.

A loop that has run many iterations can leave hundreds of thousands of small files.
To keep a job's folder small, the iterations of a finished loop can be archived:
the iteration folders in ``<loop folder>`` are replaced by one zip file,
``<loop folder>/seamm_iterations.zip``, whose members are paths relative to the
loop folder (``iter_12/3/mopac.out``).

The rule for readers is simple: *the members of* ``<dir>/seamm_iterations.zip``
*appear as if they were in* ``<dir>``. :class:`JobFolder` applies it, so that code
reading a job's files does not need to know which are archived::

    from seamm_util.job_files import JobFolder

    with JobFolder("/path/to/Job_001164") as job:
        for entry in job.listdir("7"):
            print(entry.name, entry.type, entry.size)
        text = job.read_bytes("7/iter_12/3/mopac.out").decode()

Members are read straight from the zip and are never extracted to disk just to be
read. Use :meth:`JobFolder.extract` when a real file is needed, for instance to
hand to an external program.

A path is found by going down the real folders as far as they exist, then looking
in the zip of the nearest folder above that has one. A folder's listing merges its
real entries with those of that zip; where both have the same name, the real one
is used. So a folder left behind by an interrupted archiving run hides nothing.

References to a job's files (``job:NAME``, ``job:///NAME`` and ``job://<n>/NAME``)
are handled here too, for every step and script: :func:`parse_job_reference`,
:func:`find_job`, and :func:`job_reference_path` or :func:`readable_path`, which
give a path on disk for another job's file, copying an archived one into the job
asking for it.
:func:`unarchive` restores a job's folders, as resuming the job needs.

Paths are always relative to the job's folder, with "/" as the separator. A path
that would leave the job's folder (an absolute path, "..", or a symbolic link that
points outside) raises :class:`PermissionError`.
"""

import argparse
import bisect
from collections import OrderedDict
from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import shutil
import sys
import threading
import time
from typing import Optional
import zipfile

#: The name of the zip file holding a loop folder's archived iterations
ARCHIVE_NAME = "seamm_iterations.zip"


@dataclass(frozen=True)
class Entry:
    """A file or folder of a job, on disk or in an archive."""

    #: The last part of the path
    name: str
    #: The path relative to the job's folder, with "/" separators
    path: str
    #: "file" or "dir"
    type: str
    #: The size in bytes of a file; None for a folder
    size: Optional[int] = None
    #: The modification time, in seconds since the epoch; None if not known
    mtime: Optional[float] = None
    #: The path, relative to the job's folder, of the zip file holding the entry;
    #: None for an entry on disk
    archive: Optional[str] = None

    @property
    def is_dir(self):
        return self.type == "dir"

    @property
    def is_file(self):
        return self.type == "file"


class _Archive:
    """An open zip file and a sorted list of its members' names.

    A folder's children are found by binary search in the sorted names, jumping
    over each child's subtree, so listing a folder costs about the number of its
    children times the logarithm of the number of members. No index of folders is
    built: a zip of a long loop has hundreds of thousands of members.
    """

    def __init__(self, path):
        self.path = path
        self.key = _stat_key(path)
        self.zipfile = zipfile.ZipFile(path)
        names = []
        for name in self.zipfile.NameToInfo:
            stripped = name.rstrip("/")
            if not _safe_member(stripped):
                continue
            if stripped.rpartition("/")[2] == ARCHIVE_NAME:
                continue  # a zip never holds another
            names.append(name)
        names.sort()
        self.names = names

    def _first(self, prefix):
        return bisect.bisect_left(self.names, prefix)

    def is_dir(self, member):
        """Whether a folder is in the zip ("" is its top)."""
        if member == "":
            return True
        prefix = member + "/"
        i = self._first(prefix)
        return i < len(self.names) and self.names[i].startswith(prefix)

    def lookup(self, member):
        """The ZipInfo of a file, None for a folder; KeyError if neither."""
        if self.is_dir(member):
            return None
        if member.rpartition("/")[2] != ARCHIVE_NAME:
            info = self.zipfile.NameToInfo.get(member)
            if info is not None:
                return info
        raise KeyError(member)

    def children(self, member):
        """``{name: ZipInfo for a file, or None for a folder}`` in a folder."""
        prefix = member + "/" if member else ""
        names = self.names
        n = len(names)
        result = {}
        i = self._first(prefix)
        while i < n and names[i].startswith(prefix):
            head, separator, _ = names[i][len(prefix) :].partition("/")
            if not head:
                i += 1  # the folder's own entry
                continue
            if separator:
                result[head] = None
                # "0" follows "/": jump past everything under this child
                i = self._first(prefix + head + "0")
                continue
            if head not in result:
                result[head] = self.zipfile.NameToInfo[names[i]]
            i += 1
        return result

    def close(self):
        self.zipfile.close()


def _stat_key(path):
    st = os.stat(path)
    return (st.st_size, st.st_mtime_ns, st.st_ino)


def _safe_member(name):
    """Whether a member's name is a plain relative path."""
    if not name or name.startswith("/") or "\\" in name:
        return False
    return all(part not in ("", ".", "..") for part in name.split("/"))


def _zip_mtime(info):
    try:
        return time.mktime(info.date_time + (0, 0, -1))
    except (OverflowError, ValueError):
        return None


class ArchiveCache:
    """The most recently used zip files, kept open with their sorted names.

    Opening the zip of a long loop (hundreds of thousands of members) takes about
    a second and some 200 MB, mostly Python's own ``zipfile`` index, so the open
    zips are kept for the next request. A zip is reopened if its size,
    modification time or inode changes. A zip dropped from the cache is closed
    when nothing still reads from it.
    """

    def __init__(self, size=4):
        self.size = max(1, size)
        self._archives = OrderedDict()
        self._lock = threading.Lock()

    def __len__(self):
        return len(self._archives)

    def get(self, path):
        """The open zip file at ``path``, opening it if needed."""
        try:
            key = _stat_key(path)
        except OSError:
            key = None
        with self._lock:
            archive = self._archives.get(path)
            if archive is not None and archive.key == key:
                self._archives.move_to_end(path)
                return archive
        # Opened outside the lock, so that other requests are not held up
        archive = _Archive(path)
        with self._lock:
            self._archives[path] = archive
            self._archives.move_to_end(path)
            while len(self._archives) > self.size:
                self._archives.popitem(last=False)
        return archive

    def clear(self):
        """Forget all the open zips."""
        with self._lock:
            self._archives.clear()


#: The cache shared by every JobFolder that is not given its own
shared_cache = ArchiveCache()


class JobFolder:
    """A job's folder, with the members of its archives shown in place.

    Parameters
    ----------
    root : str or pathlib.Path
        The job's folder.
    cache : ArchiveCache, optional
        Where the open zip files are kept. By default the cache shared by all
        JobFolders in the process, so that a server reading the same job for one
        request after another opens each zip once.
    """

    def __init__(self, root, cache=None):
        self.root = Path(root)
        self._base = os.path.realpath(root)
        self._cache = shared_cache if cache is None else cache

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        """Forget the open zips, unless they are in the shared cache."""
        if self._cache is not shared_cache:
            self._cache.clear()

    # ------------------------------------------------------------------ paths

    def _parts(self, path):
        """The parts of a path relative to the job's folder."""
        if path is None:
            return []
        text = str(path).replace(os.sep, "/") if os.sep != "/" else str(path)
        if text.startswith("/"):
            raise PermissionError(f"Not a path in the job's folder: {path}")
        parts = [p for p in PurePosixPath(text).parts if p not in ("", ".")]
        if ".." in parts:
            raise PermissionError(f"Not a path in the job's folder: {path}")
        return parts

    def _contained(self, path):
        real = os.path.realpath(path)
        if real != self._base and not real.startswith(self._base + os.sep):
            raise PermissionError(f"Outside the job's folder: {path}")
        return real

    def _scan(self, parts):
        """Go down the real folders of a path.

        Returns ``(kind, real, archive)``: ``kind`` is "dir" or "file" when the
        whole path is on disk (``real`` is then its real path), or "archived" when
        it is not, ``real`` then being the deepest real folder. ``archive`` is
        ``(zip path, depth)`` for the nearest zip above, ``depth`` being the number
        of parts of the path to its folder, or None.
        """
        current = self._base
        archive = None
        last = len(parts) - 1
        for i, part in enumerate(parts):
            candidate = os.path.join(current, ARCHIVE_NAME)
            if os.path.isfile(candidate):
                archive = (candidate, i)
            following = os.path.join(current, part)
            if os.path.isdir(following) and not os.path.islink(following):
                current = following
                continue
            if os.path.isdir(following):
                # A link to a folder: only if it stays within the job
                current = self._contained(following)
                continue
            if i == last and os.path.isfile(following):
                return "file", self._contained(following), archive
            return "archived", current, archive
        candidate = os.path.join(current, ARCHIVE_NAME)
        if os.path.isfile(candidate):
            archive = (candidate, len(parts))
        return "dir", current, archive

    def _archive(self, path):
        """The open zip file at ``path``, from the cache if it has not changed."""
        return self._cache.get(path)

    def _relative(self, real):
        return Path(os.path.relpath(real, self._base)).as_posix()

    def _locate(self, path):
        """Where a path is: ``(parts, kind, real, archive, member, info)``.

        ``kind`` is "dir" or "file" on disk, or "member-dir" / "member-file" in a
        zip, whose index is ``archive`` and the member's name ``member``.
        """
        parts = self._parts(path)
        kind, real, found = self._scan(parts)
        if kind != "archived":
            return parts, kind, real, found, None, None
        if found is None:
            raise FileNotFoundError(f"No such file or folder in the job: {path}")
        zip_path, depth = found
        archive = self._archive(zip_path)
        member = "/".join(parts[depth:])
        try:
            info = archive.lookup(member)
        except KeyError:
            raise FileNotFoundError(f"No such file or folder in the job: {path}")
        kind = "member-dir" if info is None else "member-file"
        return parts, kind, real, (archive, depth), member, info

    # ------------------------------------------------------------- the public

    def listdir(self, path=""):
        """The entries of a folder of the job, sorted by name.

        Real entries and the members of the nearest zip above are merged; a real
        entry wins over a member with the same name. Symbolic links to folders are
        left out, as are entries that cannot be read.

        Returns
        -------
        [Entry]
        """
        parts, kind, real, found, member, info = self._locate(path)
        if kind in ("file", "member-file"):
            raise NotADirectoryError(f"Not a folder: {path}")
        prefix = "/".join(parts)
        entries = {}
        if kind == "dir":
            try:
                with os.scandir(real) as it:
                    scanned = list(it)
            except OSError:
                scanned = []
            for item in scanned:
                try:
                    if item.is_dir(follow_symlinks=False):
                        entries[item.name] = Entry(
                            item.name, _join(prefix, item.name), "dir"
                        )
                    elif item.is_file():
                        st = item.stat()
                        entries[item.name] = Entry(
                            item.name,
                            _join(prefix, item.name),
                            "file",
                            st.st_size,
                            st.st_mtime,
                        )
                except OSError:
                    continue
            if found is not None:
                zip_path, depth = found
                found = (self._archive(zip_path), depth)
                member = "/".join(parts[depth:])
        if found is not None:
            archive, depth = found
            children = archive.children(member)
            where = self._relative(archive.path)
            for name, item in children.items():
                if name in entries:
                    continue
                if item is None:
                    entries[name] = Entry(
                        name, _join(prefix, name), "dir", archive=where
                    )
                else:
                    entries[name] = Entry(
                        name,
                        _join(prefix, name),
                        "file",
                        item.file_size,
                        _zip_mtime(item),
                        where,
                    )
        return [entries[name] for name in sorted(entries)]

    def stat(self, path):
        """The :class:`Entry` of a file or folder of the job."""
        parts, kind, real, found, member, info = self._locate(path)
        name = parts[-1] if parts else ""
        relative = "/".join(parts)
        if kind == "dir":
            return Entry(name, relative, "dir", None, os.stat(real).st_mtime)
        if kind == "file":
            st = os.stat(real)
            return Entry(name, relative, "file", st.st_size, st.st_mtime)
        archive, _ = found
        where = self._relative(archive.path)
        if kind == "member-dir":
            return Entry(name, relative, "dir", archive=where)
        return Entry(name, relative, "file", info.file_size, _zip_mtime(info), where)

    def exists(self, path):
        """Whether a file or folder exists in the job."""
        try:
            self._locate(path)
        except (FileNotFoundError, PermissionError, NotADirectoryError):
            return False
        return True

    def is_dir(self, path):
        """Whether a folder exists in the job."""
        try:
            return self._locate(path)[1] in ("dir", "member-dir")
        except (FileNotFoundError, PermissionError, NotADirectoryError):
            return False

    def is_file(self, path):
        """Whether a file exists in the job."""
        try:
            return self._locate(path)[1] in ("file", "member-file")
        except (FileNotFoundError, PermissionError, NotADirectoryError):
            return False

    def real_path(self, path):
        """The path on disk of a file or folder, or None if it is archived."""
        parts, kind, real, *_ = self._locate(path)
        return Path(real) if kind in ("dir", "file") else None

    def open(self, path):
        """Open a file of the job for reading, as binary.

        A member of a zip is read straight from it. Its stream can be read
        forwards cheaply; seeking backwards means decompressing again from its
        start.
        """
        parts, kind, real, found, member, info = self._locate(path)
        if kind == "file":
            return open(real, "rb")
        if kind == "member-file":
            archive, _ = found
            return archive.zipfile.open(info)
        raise IsADirectoryError(f"A folder, not a file: {path}")

    def read_bytes(self, path):
        """The contents of a file of the job."""
        with self.open(path) as fd:
            return fd.read()

    def read_text(self, path, encoding="utf-8", errors="strict"):
        """The contents of a file of the job, as text."""
        return self.read_bytes(path).decode(encoding, errors)

    def walk(self, path="", max_depth=None, max_entries=None):
        """The files under a folder of the job, as :class:`Entry`, in sorted order.

        It is a generator, so a caller that wants only the first files stops the
        walk there. ``max_depth`` 1 gives only the files in the folder itself;
        ``max_entries`` stops after that many files.
        """
        count = 0
        for entry in self._walk(path, max_depth, 1):
            yield entry
            count += 1
            if max_entries is not None and count >= max_entries:
                return

    def _walk(self, path, max_depth, level):
        for entry in self.listdir(path):
            if entry.is_dir:
                if max_depth is None or level < max_depth:
                    yield from self._walk(entry.path, max_depth, level + 1)
            else:
                yield entry

    def extract(self, path, destination):
        """Copy a file of the job to ``destination``, keeping its modification time.

        Returns the destination as a :class:`pathlib.Path`. Its folder is created
        if needed.
        """
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        entry = self.stat(path)
        if entry.is_dir:
            raise IsADirectoryError(f"A folder, not a file: {path}")
        with self.open(path) as source, open(destination, "wb") as target:
            shutil.copyfileobj(source, target, 1 << 20)
        if entry.mtime is not None:
            os.utime(destination, (entry.mtime, entry.mtime))
        return destination

    def local_path(self, path, destination):
        """A path on disk for a file or folder of the job, for code that needs one.

        A file or folder on disk is its own path. An archived file is copied to
        ``<destination>/<path>``, and an archived folder with all its files; a
        copy made before is used again if it has the same size and time. A real
        folder is returned as it is, without the archived members inside it.

        Raises FileNotFoundError if there is no such file or folder.
        """
        parts, kind, real, *_ = self._locate(path)
        if kind in ("dir", "file"):
            return Path(real)
        relative = "/".join(parts)
        target = Path(destination).joinpath(*parts)
        if kind == "member-file":
            self._copy(self.stat(relative), target)
        else:
            target.mkdir(parents=True, exist_ok=True)
            for entry in self.walk(relative):
                self._copy(entry, Path(destination).joinpath(*entry.path.split("/")))
        return target

    def _copy(self, entry, target):
        """Copy a file to ``target`` unless a copy with its size and time is there."""
        try:
            st = target.stat()
        except FileNotFoundError:
            st = None
        if (
            st is not None
            and st.st_size == entry.size
            and entry.mtime is not None
            and abs(st.st_mtime - entry.mtime) < 1
        ):
            return
        tmp = target.with_name(target.name + ".copying")
        self.extract(entry.path, tmp)
        os.replace(tmp, target)


# ----------------------------------------------------------------------------
# References to a job's files: job:NAME, job:///NAME and job://<n>/NAME
# ----------------------------------------------------------------------------


def parse_job_reference(text):
    """Parse a ``job:`` reference into ``(job number, path)``.

    ``job:NAME`` and ``job:///NAME`` name a file of this job, giving
    ``(None, "NAME")``; ``job://<n>/NAME`` names a file of job ``n``, giving
    ``(n, "NAME")``. Returns None if the text is not a ``job:`` reference at all,
    and raises ValueError if it is a malformed one.
    """
    if not text.startswith("job:"):
        return None
    rest = text[4:]
    if rest.startswith("//"):
        after = rest[2:]
        if after.startswith("/"):
            return None, after[1:]
        number, separator, tail = after.partition("/")
        if not separator:
            raise ValueError(f"Malformed job reference '{text}'.")
        try:
            job_no = int(number)
        except ValueError:
            raise ValueError(
                f"Malformed job reference '{text}': '{number}' is not a job number."
            )
        return job_no, tail
    if rest.startswith("/"):
        raise ValueError(f"Malformed job reference '{text}'.")
    return None, rest


def jobs_root(job_directory):
    """The ``Jobs`` folder of an installation, from the folder of one of its jobs
    (``Jobs/projects/<project>/Job_NNNNNN``). Raises ValueError if the layout is
    not that.
    """
    root = Path(job_directory).parent.parent.parent
    if root.name != "Jobs":
        raise ValueError(
            f"Could not find the 'Jobs' folder above the job '{job_directory}' "
            f"('{root}' is not named 'Jobs'): referring to another job by number "
            "needs SEAMM's Jobs/<project>/Job_NNNNNN layout."
        )
    return root


def find_job(job_no, root):
    """The folder of job number ``job_no`` under the ``Jobs`` folder ``root``.

    Raises ValueError if there is none, or more than one.
    """
    paths = [*Path(root).glob(f"*/*/Job_{job_no:06d}")]
    if len(paths) == 0:
        raise ValueError(f"Could not find job '{job_no}'.")
    if len(paths) > 1:
        listing = "\n\t".join(str(p) for p in paths)
        raise ValueError(f"Found multiple matches for job {job_no}:\n\t{listing}")
    return paths[0]


def job_reference_path(job_no, path, job_directory, copies=None):
    """A path on disk for a file or folder of another job, ``job://<n>/<path>``.

    ``job_directory`` is the folder of the job asking, which finds the other job
    in the same installation. A file on disk is its own path. One archived in a
    ``seamm_iterations.zip`` is copied into ``copies`` (by default
    ``<job_directory>/job_refs/<n>``): a job reads another job's files but never
    writes into it. A path that does not exist is returned as it would be on
    disk, for the caller to report.
    """
    other = find_job(job_no, jobs_root(job_directory))
    if copies is None:
        copies = Path(job_directory) / "job_refs" / str(job_no)
    return readable_path(other, path, copies)


def readable_path(job_directory, path, copies):
    """A path on disk for a file or folder of a job: its own if it is on disk,
    else a copy in ``copies`` of the archived one. A path that does not exist is
    returned as it would be on disk.
    """
    on_disk = Path(job_directory) / path
    if on_disk.exists():
        return on_disk
    folder = JobFolder(job_directory)
    try:
        if folder.exists(path):
            return folder.local_path(path, copies)
    except PermissionError:
        pass
    return on_disk


# ----------------------------------------------------------------------------
# Restoring archived iterations
# ----------------------------------------------------------------------------


def unarchive(directory):
    """Restore the folders of every ``seamm_iterations.zip`` in a job, then delete
    the zips. Returns the number of files restored.

    Each member is written beside its final name and renamed into place once its
    size is checked, with its time and permissions; a real file of the same name
    is kept. A run that is interrupted can simply be run again. Resuming a job
    whose iterations were archived does this first.
    """
    directory = Path(directory)
    n = 0
    zips = sorted(directory.rglob(ARCHIVE_NAME), key=lambda p: len(p.parts))
    for zip_path in zips:
        n += _unarchive_folder(zip_path.parent)
    return n


def _unarchive_folder(folder):
    folder = Path(folder)
    zip_path = folder / ARCHIVE_NAME
    n = 0
    with zipfile.ZipFile(zip_path) as zf:
        infos = zf.infolist()
        for info in infos:
            if not _safe_member(info.filename.rstrip("/")):
                raise ValueError(f"{zip_path} has an unsafe member '{info.filename}'")
        for info in infos:
            target = folder / info.filename
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if target.name == ARCHIVE_NAME:
                continue  # never a zip in a zip; readers ignore it too
            if target.exists():
                continue  # a real file wins
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".unarchiving")
            with zf.open(info) as source, open(tmp, "wb") as out:
                shutil.copyfileobj(source, out, 1 << 20)
            mode = (info.external_attr >> 16) & 0o7777
            if mode:
                os.chmod(tmp, mode)
            when = _zip_mtime(info)
            if when is not None:
                os.utime(tmp, (when, when))
            if tmp.stat().st_size != info.file_size:
                raise OSError(f"{target} was not restored whole")
            os.replace(tmp, target)
            n += 1
        # Folders' times, deepest first, after their contents
        for info in sorted(
            (i for i in infos if i.is_dir()), key=lambda i: -i.filename.count("/")
        ):
            when = _zip_mtime(info)
            if when is not None:
                os.utime(folder / info.filename, (when, when))
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    zip_path.unlink()
    return n


def _join(prefix, name):
    return f"{prefix}/{name}" if prefix else name


def _size(n):
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000


def main(argv=None):
    """``seamm-job-files``: list, print or extract the files of a job."""
    parser = argparse.ArgumentParser(
        prog="seamm-job-files",
        description=(
            "Read a job's files, including iterations archived in "
            f"{ARCHIVE_NAME}, as if they were all on disk."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    ls = subparsers.add_parser("ls", help="list a folder of the job")
    ls.add_argument("job", help="the job's folder")
    ls.add_argument("path", nargs="?", default="", help="the folder in the job")
    ls.add_argument("-l", action="store_true", help="show sizes and archives")
    ls.add_argument(
        "-R", action="store_true", help="list the files under the folder, recursively"
    )
    cat = subparsers.add_parser("cat", help="print a file of the job")
    cat.add_argument("job", help="the job's folder")
    cat.add_argument("path", help="the file in the job")
    extract = subparsers.add_parser("extract", help="copy a file out of the job")
    extract.add_argument("job", help="the job's folder")
    extract.add_argument("path", help="the file in the job")
    extract.add_argument("destination", help="where to write it")
    args = parser.parse_args(argv)

    try:
        with JobFolder(args.job) as job:
            if args.command == "ls":
                entries = job.walk(args.path) if args.R else job.listdir(args.path)
                for entry in entries:
                    name = entry.path if args.R else entry.name
                    if entry.is_dir:
                        name += "/"
                    if args.l:
                        size = "" if entry.size is None else _size(entry.size)
                        where = f"  [{entry.archive}]" if entry.archive else ""
                        print(f"{size:>10}  {name}{where}")
                    else:
                        print(name)
            elif args.command == "cat":
                with job.open(args.path) as fd:
                    shutil.copyfileobj(fd, sys.stdout.buffer, 1 << 20)
            else:
                job.extract(args.path, args.destination)
    except (OSError, zipfile.BadZipFile) as e:
        print(f"seamm-job-files: {e}", file=sys.stderr)
        return 1
    except BrokenPipeError:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
