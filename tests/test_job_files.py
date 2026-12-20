"""seamm_util.job_files: a job's folder with archived iterations shown in place."""

from concurrent.futures import ThreadPoolExecutor
import os
import time
import zipfile

import pytest

from seamm_util.job_files import (
    ARCHIVE_NAME,
    ArchiveCache,
    JobFolder,
    main,
    shared_cache,
)


def _zip(path, members, directories=()):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name in directories:
            z.writestr(name.rstrip("/") + "/", "")
        for name, data in members.items():
            info = zipfile.ZipInfo(name, date_time=(2026, 12, 19, 12, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, data)


@pytest.fixture
def job(tmp_path):
    """A job whose loop (step 7) has iterations 1 and 2 archived and 3 failed.

    7/iter_1 is also partly on disk, as after an interrupted archiving run, and
    the failed iteration's own inner loop (7/iter_3/3) is archived.
    """
    root = tmp_path / "Job_000001"
    loop = root / "7"
    (loop / "iter_3" / "3").mkdir(parents=True)
    (root / "job.out").write_text("the job\n")
    (loop / "loop.out").write_text("the loop\n")
    (loop / "iter_3" / "stderr.out").write_text("failed\n")
    (loop / "iter_1").mkdir()
    (loop / "iter_1" / "a.out").write_text("on disk\n")
    (loop / "iter_1" / "extra.txt").write_text("extra\n")
    _zip(
        loop / ARCHIVE_NAME,
        {
            "iter_1/a.out": "in the zip\n",
            "iter_1/3/x.out": "x of 1\n",
            "iter_2/a.out": "a of 2\n" * 1000,
            "iter_2/3/4/deep.out": "deep\n",
            "../evil.txt": "escaped",
            "/absolute.txt": "escaped",
            f"iter_2/{ARCHIVE_NAME}": "not a zip in a zip",
        },
        directories=["iter_2/3/empty"],
    )
    _zip(loop / "iter_3" / "3" / ARCHIVE_NAME, {"i1/y.out": "y\n", "i2/y.out": "y2\n"})
    return root


def names(entries):
    return [e.name for e in entries]


def test_top_level(job):
    with JobFolder(job) as folder:
        entries = folder.listdir("")
        assert names(entries) == ["7", "job.out"]
        assert entries[0].is_dir and entries[0].archive is None
        assert entries[1].size == len("the job\n")


def test_loop_folder_merges_the_zip(job):
    with JobFolder(job) as folder:
        entries = {e.name: e for e in folder.listdir("7")}
    assert sorted(entries) == ["iter_1", "iter_2", "iter_3", "loop.out", ARCHIVE_NAME]
    assert entries["iter_1"].archive is None  # on disk wins
    assert entries["iter_2"].archive == f"7/{ARCHIVE_NAME}"
    assert entries["iter_2"].is_dir
    assert entries[ARCHIVE_NAME].is_file  # the zip itself is still a file
    assert entries["iter_2"].path == "7/iter_2"


def test_unsafe_members_are_ignored(job):
    with JobFolder(job) as folder:
        assert not folder.exists("evil.txt")
        assert not folder.exists("7/absolute.txt")
        assert not folder.exists(f"7/iter_2/{ARCHIVE_NAME}")


def test_a_folder_both_on_disk_and_archived(job):
    with JobFolder(job) as folder:
        entries = {e.name: e for e in folder.listdir("7/iter_1")}
        assert sorted(entries) == ["3", "a.out", "extra.txt"]
        assert entries["a.out"].archive is None
        assert entries["3"].archive == f"7/{ARCHIVE_NAME}"
        assert folder.read_text("7/iter_1/a.out") == "on disk\n"
        assert folder.read_text("7/iter_1/3/x.out") == "x of 1\n"


def test_archived_members(job):
    with JobFolder(job) as folder:
        entry = folder.stat("7/iter_2/a.out")
        assert entry.is_file and entry.size == 7000
        assert entry.archive == f"7/{ARCHIVE_NAME}"
        assert entry.mtime == time.mktime((2026, 12, 19, 12, 0, 0, 0, 0, -1))
        assert folder.read_bytes("7/iter_2/a.out") == b"a of 2\n" * 1000
        assert names(folder.listdir("7/iter_2")) == ["3", "a.out"]
        assert names(folder.listdir("7/iter_2/3")) == ["4", "empty"]
        assert folder.listdir("7/iter_2/3/empty") == []
        assert folder.is_dir("7/iter_2/3/4")
        assert folder.is_file("7/iter_2/3/4/deep.out")
        assert folder.real_path("7/iter_2/a.out") is None
        assert folder.real_path("7/loop.out") == job.resolve() / "7" / "loop.out"


def test_failed_iteration_with_its_own_zip(job):
    with JobFolder(job) as folder:
        assert names(folder.listdir("7/iter_3")) == ["3", "stderr.out"]
        entries = {e.name: e for e in folder.listdir("7/iter_3/3")}
        assert sorted(entries) == ["i1", "i2", ARCHIVE_NAME]
        assert entries["i1"].archive == f"7/iter_3/3/{ARCHIVE_NAME}"
        assert folder.read_text("7/iter_3/3/i2/y.out") == "y2\n"
        # The outer zip has no iter_3
        assert not folder.exists("7/iter_3/a.out")


def test_errors(job):
    with JobFolder(job) as folder:
        with pytest.raises(FileNotFoundError):
            folder.listdir("7/iter_9")
        with pytest.raises(FileNotFoundError):
            folder.stat("nothing")
        with pytest.raises(FileNotFoundError):
            folder.stat("7/iter_2/nothing")
        with pytest.raises(NotADirectoryError):
            folder.listdir("7/iter_2/a.out")
        with pytest.raises(NotADirectoryError):
            folder.listdir("job.out")
        with pytest.raises(IsADirectoryError):
            folder.read_bytes("7/iter_2")
        assert not folder.exists("job.out/x")


def test_paths_outside_the_job(job, tmp_path):
    outside = tmp_path / "secret"
    outside.mkdir()
    (outside / "key").write_text("secret\n")
    (job / "link").symlink_to(outside)
    (job / "file_link").symlink_to(outside / "key")
    with JobFolder(job) as folder:
        for path in ("../secret/key", "/etc/passwd", "7/../../secret/key"):
            with pytest.raises(PermissionError):
                folder.stat(path)
        with pytest.raises(PermissionError):
            folder.read_bytes("link/key")
        with pytest.raises(PermissionError):
            folder.read_bytes("file_link")
        assert "link" not in names(folder.listdir(""))  # links to folders left out


def test_walk(job):
    with JobFolder(job) as folder:
        paths = [e.path for e in folder.walk()]
        assert paths == [
            "7/iter_1/3/x.out",
            "7/iter_1/a.out",
            "7/iter_1/extra.txt",
            "7/iter_2/3/4/deep.out",
            "7/iter_2/a.out",
            "7/iter_3/3/i1/y.out",
            "7/iter_3/3/i2/y.out",
            f"7/iter_3/3/{ARCHIVE_NAME}",
            "7/iter_3/stderr.out",
            "7/loop.out",
            f"7/{ARCHIVE_NAME}",
            "job.out",
        ]
        assert [e.path for e in folder.walk("7", max_depth=1)] == [
            "7/loop.out",
            f"7/{ARCHIVE_NAME}",
        ]
        assert len(list(folder.walk(max_entries=3))) == 3
        assert [e.path for e in folder.walk("7/iter_2/3")] == ["7/iter_2/3/4/deep.out"]


def test_extract(job, tmp_path):
    with JobFolder(job) as folder:
        target = folder.extract("7/iter_2/3/4/deep.out", tmp_path / "out" / "deep.out")
    assert target.read_text() == "deep\n"
    assert target.stat().st_mtime == time.mktime((2026, 12, 19, 12, 0, 0, 0, 0, -1))


def test_a_changed_zip_is_reread(job):
    with JobFolder(job) as folder:
        assert not folder.exists("7/iter_4")
        zip_path = job / "7" / ARCHIVE_NAME
        with zipfile.ZipFile(zip_path, "a") as z:
            z.writestr("iter_4/a.out", "a of 4\n")
        st = zip_path.stat()
        os.utime(zip_path, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
        assert folder.read_text("7/iter_4/a.out") == "a of 4\n"


def test_cache_keeps_a_few_zips_open(job):
    cache = ArchiveCache(size=1)
    with JobFolder(job, cache=cache) as folder:
        assert folder.read_text("7/iter_1/3/x.out") == "x of 1\n"
        assert folder.read_text("7/iter_3/3/i1/y.out") == "y\n"
        assert len(cache) == 1
        assert folder.read_text("7/iter_2/3/4/deep.out") == "deep\n"
    assert len(cache) == 0  # a private cache is cleared on closing


def test_the_shared_cache_outlives_a_folder(job):
    shared_cache.clear()
    with JobFolder(job) as folder:
        folder.listdir("7")
    with JobFolder(job) as folder:
        assert len(shared_cache) == 1
        assert folder.is_dir("7/iter_2")
    shared_cache.clear()


def test_reading_from_threads(tmp_path):
    root = tmp_path / "job"
    root.mkdir()
    members = {f"iter_{i}/out.txt": f"iteration {i}\n" * 50 for i in range(200)}
    _zip(root / ARCHIVE_NAME, members)
    with JobFolder(root) as folder:
        with ThreadPoolExecutor(8) as pool:
            texts = list(pool.map(folder.read_text, members))
    assert texts == list(members.values())


def test_command_line(job, tmp_path, capsys):
    assert main(["ls", str(job), "7/iter_2"]) == 0
    assert capsys.readouterr().out == "3/\na.out\n"
    assert main(["ls", "-l", str(job), "7/iter_2"]) == 0
    out = capsys.readouterr().out
    assert f"7.0 kB  a.out  [7/{ARCHIVE_NAME}]" in out
    assert main(["ls", "-R", str(job), "7/iter_2"]) == 0
    assert capsys.readouterr().out == "7/iter_2/3/4/deep.out\n7/iter_2/a.out\n"
    assert main(["cat", str(job), "7/iter_1/3/x.out"]) == 0
    assert capsys.readouterr().out == "x of 1\n"
    target = tmp_path / "x.out"
    assert main(["extract", str(job), "7/iter_1/3/x.out", str(target)]) == 0
    assert target.read_text() == "x of 1\n"
    assert main(["cat", str(job), "7/nothing"]) == 1
    assert "No such file" in capsys.readouterr().err


# --------------------------------------------------------------------------
# job: references, local paths, and unarchiving
# --------------------------------------------------------------------------


def jobs(tmp_path):
    """Two jobs of an installation: job 5 with an archived loop, and job 9."""
    from pathlib import Path

    root = Path(tmp_path) / "Jobs" / "projects"
    five = root / "A" / "Job_000005"
    (five / "7").mkdir(parents=True)
    (five / "structure.sdf").write_text("on disk\n")
    _zip(
        five / "7" / ARCHIVE_NAME,
        {"iter_1/final.sdf": "first\n", "iter_1/3/out.txt": "three\n"},
        directories=["iter_1/empty"],
    )
    nine = root / "B" / "Job_000009"
    nine.mkdir(parents=True)
    return five, nine


def test_parse_job_reference():
    from seamm_util.job_files import parse_job_reference

    assert parse_job_reference("plain.sdf") is None
    assert parse_job_reference("job:a/b.sdf") == (None, "a/b.sdf")
    assert parse_job_reference("job:///a/b.sdf") == (None, "a/b.sdf")
    assert parse_job_reference("job://12/a/b.sdf") == (12, "a/b.sdf")
    for bad in ("job:/a", "job://12", "job://x/a"):
        with pytest.raises(ValueError, match="Malformed"):
            parse_job_reference(bad)


def test_find_job(tmp_path):
    from seamm_util.job_files import find_job, jobs_root

    five, nine = jobs(tmp_path)
    root = jobs_root(nine)
    assert root.name == "Jobs"
    assert find_job(5, root) == five
    with pytest.raises(ValueError, match="Could not find job '6'"):
        find_job(6, root)
    with pytest.raises(ValueError, match="not named 'Jobs'"):
        jobs_root(tmp_path / "x" / "y" / "z" / "Job_000001")


def test_job_reference_on_disk_and_archived(tmp_path):
    from seamm_util.job_files import job_reference_path

    five, nine = jobs(tmp_path)
    # On disk: the other job's own file, nothing copied
    assert job_reference_path(5, "structure.sdf", nine) == five / "structure.sdf"
    assert not (nine / "job_refs").exists()
    # Archived: copied into this job, never written into the other
    path = job_reference_path(5, "7/iter_1/final.sdf", nine)
    assert path == nine / "job_refs" / "5" / "7" / "iter_1" / "final.sdf"
    assert path.read_text() == "first\n"
    assert sorted(p.name for p in (five / "7").iterdir()) == [ARCHIVE_NAME]
    # A second reference uses the copy again
    mtime = path.stat().st_mtime_ns
    path.with_name("marker").write_text("")
    assert job_reference_path(5, "7/iter_1/final.sdf", nine) == path
    assert path.stat().st_mtime_ns == mtime
    # A folder brings all its files
    folder = job_reference_path(5, "7/iter_1", nine)
    assert (folder / "3" / "out.txt").read_text() == "three\n"
    # Missing: the path as it would be, for the caller to report
    assert job_reference_path(5, "7/iter_9/x", nine) == five / "7" / "iter_9" / "x"
    assert job_reference_path(5, "../Job_000009", nine) == five / "../Job_000009"


def test_unarchive(tmp_path):
    from seamm_util.job_files import unarchive

    five, _ = jobs(tmp_path)
    assert unarchive(five) == 2
    assert not (five / "7" / ARCHIVE_NAME).exists()
    assert (five / "7" / "iter_1" / "final.sdf").read_text() == "first\n"
    assert (five / "7" / "iter_1" / "empty").is_dir()
    expected = time.mktime((2026, 12, 19, 12, 0, 0, 0, 0, -1))
    assert (five / "7" / "iter_1" / "final.sdf").stat().st_mtime == expected
    assert unarchive(five) == 0


def test_unarchive_keeps_real_files_and_refuses_unsafe_members(job):
    from seamm_util.job_files import unarchive

    with pytest.raises(ValueError, match="unsafe member"):
        unarchive(job)
    assert (job / "7" / ARCHIVE_NAME).exists()  # nothing changed

    with zipfile.ZipFile(job / "7" / ARCHIVE_NAME) as z:
        safe = {
            i.filename: z.read(i)
            for i in z.infolist()
            if not i.filename.startswith(("..", "/"))
        }
    (job / "7" / ARCHIVE_NAME).unlink()
    _zip(job / "7" / ARCHIVE_NAME, safe)
    unarchive(job)
    assert (job / "7" / "iter_1" / "a.out").read_text() == "on disk\n"  # real wins
    assert (job / "7" / "iter_2" / "3" / "4" / "deep.out").read_text() == "deep\n"
    assert (job / "7" / "iter_3" / "3" / "i2" / "y.out").read_text() == "y2\n"
    assert not (job / "7" / "iter_2" / ARCHIVE_NAME).exists()
    assert not list(job.rglob(ARCHIVE_NAME))
