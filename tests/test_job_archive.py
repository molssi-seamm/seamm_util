# -*- coding: utf-8 -*-

"""Archiving the loops a job asks for (archive_loops). Whole jobs, and the details of
the packing, are tested in seamm_manager (archive-jobs)."""

import os
import zipfile

import pytest

from seamm_util import job_archive
from seamm_util.job_archive import ARCHIVE_NAME, archive_loops
from seamm_util.job_files import JobFolder, unarchive


def iteration(path, failed=False):
    (path / "1").mkdir(parents=True)
    (path / "iteration.out").write_text(f"{path.name}\n")
    (path / "1" / "step.out").write_text(f"{path}\n" * 20)
    if failed:
        (path / "stderr.out").write_text("Traceback\n")
    return path


@pytest.fixture()
def job(tmp_path):
    """Loop 3 has two iterations, one failed, each with a loop at 2; loop 5 has two."""
    for name, failed in (("iter_1", False), ("iter_2", True)):
        outer = iteration(tmp_path / "3" / name, failed)
        for inner in ("a", "b"):
            iteration(outer / "2" / inner, failed=failed and inner == "b")
    for name in ("x", "y"):
        iteration(tmp_path / "5" / name)
    return tmp_path


def contents(job):
    with JobFolder(job) as folder:
        return {
            e.path: folder.read_bytes(e.path) for e in folder.walk() if not e.is_dir
        }


def files(job):
    return sorted(str(p.relative_to(job)) for p in job.rglob("*") if p.is_file())


def test_only_the_loops_asked_for(job):
    before = contents(job)
    other = [f for f in files(job) if f.startswith("5/")]
    totals, problems = archive_loops(job, ["3"])
    assert problems == []
    assert (totals.n_iterations, totals.n_failed) == (2, 2)
    after = {k: v for k, v in contents(job).items() if ARCHIVE_NAME not in k}
    assert after == before
    assert [f for f in files(job) if f.startswith("5/")] == other
    # The failed iteration stays, with the loop in it archived the same way
    assert not (job / "3" / "iter_1").exists()
    assert (job / "3" / "iter_2" / "stderr.out").exists()
    assert (job / "3" / "iter_2" / "2" / ARCHIVE_NAME).exists()
    assert (job / "3" / "iter_2" / "2" / "b" / "stderr.out").exists()
    unarchive(job)
    assert contents(job) == before


def test_inner_loops_only(job):
    """The loop around them keeps its folders: one zip for each of its iterations."""
    before = contents(job)
    totals, problems = archive_loops(job, ["3/iter_1/2", "3/iter_2/2", "3/iter_1/2"])
    assert problems == []
    assert (totals.n_loops, totals.n_iterations) == (2, 3)
    assert (job / "3" / "iter_1" / "2" / ARCHIVE_NAME).exists()
    assert (job / "3" / "iter_1" / "iteration.out").exists()
    after = {k: v for k, v in contents(job).items() if ARCHIVE_NAME not in k}
    assert after == before


def test_a_loop_inside_another_goes_into_its_zip(job):
    totals, problems = archive_loops(job, ["3/iter_1/2", "3/iter_2/2", "3"])
    assert problems == []
    with zipfile.ZipFile(job / "3" / ARCHIVE_NAME) as zf:
        assert "iter_1/2/a/1/step.out" in zf.namelist()
        assert not any(n.endswith(".zip") for n in zf.namelist())


def test_a_problem_leaves_that_loop_and_not_the_others(job):
    os.symlink("step.out", job / "3" / "iter_1" / "1" / "link")
    before = files(job)
    totals, problems = archive_loops(job, ["3", "5", "9", "../elsewhere"])
    assert len(problems) == 1 and "link" in problems[0]
    assert totals.n_loops == 1
    assert (job / "5" / ARCHIVE_NAME).exists()
    assert [f for f in files(job) if f[0] == "3"] == [f for f in before if f[0] == "3"]


def test_outside_the_job(job, tmp_path_factory):
    other = tmp_path_factory.mktemp("other")
    iteration(other / "iter_1")
    _, problems = archive_loops(job, [str(other)])
    assert len(problems) == 1
    assert (other / "iter_1").exists()


def test_a_full_disk_costs_nothing(job, monkeypatch):
    before = files(job)

    def full(*args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(job_archive, "_check_zip", full)
    _, problems = archive_loops(job, ["3", "5"])
    assert len(problems) == 2
    assert files(job) == before


def test_a_folder_that_differs_from_the_zip_is_kept(job):
    """The same size is not enough to delete it."""
    archive_loops(job, ["5"])
    path = iteration(job / "5" / "x")
    text = (path / "1" / "step.out").read_text()
    (path / "1" / "step.out").write_text(text.replace("x", "z"))
    _, problems = archive_loops(job, ["5"])
    assert len(problems) == 1 and "differs" in problems[0]
    assert "z" in (path / "1" / "step.out").read_text()
