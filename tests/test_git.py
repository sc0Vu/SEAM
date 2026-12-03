import pytest

from seam_merge.engine.errors import GitError
from seam_merge.engine.git import SEAM_IDENTITY, GitRepo, Identity
from tests.gitfixture import branch_with, commit_files, git, make_repo


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path, {"a.py": "A = 1\n", "b.py": "B = 1\n"})


def test_clean_merge_tree_then_commit_and_export(repo, tmp_path):
    g = GitRepo(repo)
    branch_with(repo, "t1", {"a.py": "A = 2\n"})
    branch_with(repo, "t2", {"b.py": "B = 2\n"})
    base = g.rev_parse("main")
    first = g.merge_tree(base, "t1")
    assert first.conflicts == ()
    m1 = g.commit_tree(first.tree, [base, g.rev_parse("t1")], "merge t1")
    second = g.merge_tree(m1, "t2")
    assert second.conflicts == ()
    m2 = g.commit_tree(second.tree, [m1, g.rev_parse("t2")], "merge t2")

    out = tmp_path / "out"
    out.mkdir()
    g.export(m2, out)
    assert (out / "a.py").read_text() == "A = 2\n"
    assert (out / "b.py").read_text() == "B = 2\n"
    assert not (out / ".git").exists()


def test_textual_conflict_names_the_files(repo):
    g = GitRepo(repo)
    branch_with(repo, "t1", {"a.py": "A = 'branch'\n"})
    branch_with(repo, "other", {"a.py": "A = 'main'\n"})
    git(repo, "update-ref", "refs/heads/main", g.rev_parse("other"))
    assert g.merge_tree(g.rev_parse("main"), "t1").conflicts == ("a.py",)


def test_update_branch_is_compare_and_swap(repo):
    g = GitRepo(repo)
    base = g.rev_parse("main")
    new = branch_with(repo, "t1", {"a.py": "A = 2\n"})
    assert not g.update_branch("main", new, expected=new)  # wrong expectation
    assert g.rev_parse("main") == base
    assert g.update_branch("main", new, expected=base)
    assert g.rev_parse("main") == new


def test_is_ancestor(repo):
    g = GitRepo(repo)
    base = g.rev_parse("main")
    side = branch_with(repo, "t1", {"a.py": "A = 2\n"})
    assert g.is_ancestor(base, "t1")
    assert not g.is_ancestor(side, "main")


def test_checked_out_in(repo, tmp_path):
    g = GitRepo(repo)
    assert g.checked_out_in("main") == []
    wt = tmp_path / "task-wt"
    g.add_worktree(wt, "seam/task-1", "main")
    assert g.checked_out_in("seam/task-1") == [str(wt.resolve())]
    commit_files(wt, {"c.py": "C = 1\n"})
    g.remove_worktree(wt)
    assert g.checked_out_in("seam/task-1") == []


def test_unknown_ref_raises(repo):
    with pytest.raises(GitError):
        GitRepo(repo).rev_parse("nope")


def test_diff_and_changed_files_are_branch_only(repo):
    g = GitRepo(repo)
    branch_with(repo, "t1", {"new.py": "N = 1\n", "a.py": "A = 2\n"})
    # main moves on independently; three-dot diff must not include main's change.
    branch_with(repo, "side", {"b.py": "B = 9\n"})
    git(repo, "update-ref", "refs/heads/main", g.rev_parse("side"))
    assert sorted(g.changed_files("main", "t1")) == ["a.py", "new.py"]
    d = g.diff("main", "t1")
    assert "+N = 1" in d and "B = 9" not in d


def test_stage_and_commit_in_worktree(repo, tmp_path):
    g = GitRepo(repo)
    wt = tmp_path / "wt"
    g.add_worktree(wt, "seam/task-1", "main")
    w = GitRepo(wt)
    assert w.stage_all() == ""
    (wt / "c.py").write_text("C = 1\n")
    assert "+C = 1" in w.stage_all()
    head = w.commit_staged("task 1")
    assert g.rev_parse("seam/task-1") == head
    assert g.changed_files("main", "seam/task-1") == ["c.py"]


def test_stage_all_skips_interpreter_byproducts(repo, tmp_path):
    g = GitRepo(repo)
    wt = tmp_path / "wt"
    g.add_worktree(wt, "seam/task-1", "main")
    for junk in ("__pycache__/a.cpython-313.pyc", "pkg/__pycache__/b.pyc",
                 ".pytest_cache/v/cache/nodeids", "stray.pyc"):
        (wt / junk).parent.mkdir(parents=True, exist_ok=True)
        (wt / junk).write_text("junk")
    w = GitRepo(wt)
    assert w.stage_all() == ""  # tests ran, nothing was authored
    (wt / "pkg" / "c.py").write_text("C = 1\n")
    w.stage_all()
    w.commit_staged("task 1")
    assert g.changed_files("main", "seam/task-1") == ["pkg/c.py"]


OPERATOR = Identity("Ada Operator", "ada@example.com")


def who(repo, ref):
    return git(repo, "log", "-1", "--format=%an <%ae>|%cn <%ce>", ref).split("|")


def test_commits_are_authored_by_the_operator_and_committed_by_seam(repo, tmp_path):
    g = GitRepo(repo, author=OPERATOR)
    g.add_worktree(tmp_path / "wt", "seam/task-1", "main")
    w = GitRepo(tmp_path / "wt", author=OPERATOR)
    (tmp_path / "wt" / "c.py").write_text("C = 1\n")
    w.stage_all()
    task = w.commit_staged("task 1")
    merge = g.commit_tree(g.merge_tree(g.rev_parse("main"), task).tree,
                          [g.rev_parse("main"), task], "merge task 1")
    for sha in (task, merge):
        assert who(repo, sha) == ["Ada Operator <ada@example.com>",
                                  "SEAM merge engine <seam@localhost>"]


def test_without_an_operator_seam_is_author_and_committer(repo):
    g = GitRepo(repo)
    sha = g.commit_tree(git(repo, "rev-parse", "main^{tree}"), [g.rev_parse("main")], "m")
    assert who(repo, sha) == [str(SEAM_IDENTITY)] * 2


def test_configured_identity_reads_git_config(repo, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    g = GitRepo(repo)
    assert g.configured_identity() is None
    git(repo, "config", "user.name", "Ada Operator")
    assert g.configured_identity() is None  # name without email is not an identity
    git(repo, "config", "user.email", "ada@example.com")
    assert g.configured_identity() == OPERATOR


@pytest.mark.parametrize("text, expected", [
    ("Ada Operator <ada@example.com>", OPERATOR),
    ("  claude-opus-5-5   <noreply@anthropic.com> ",
     Identity("claude-opus-5-5", "noreply@anthropic.com")),
])
def test_identity_parses_name_and_email(text, expected):
    assert Identity.parse(text) == expected


@pytest.mark.parametrize("name, email", [
    ("Ada", "ada@example.com>\nCo-Authored-By: x <y@z"),  # trailer injection
    ("Ada\nSEAM-Task: 9", "ada@example.com"),
    ("", "ada@example.com"),
    ("Ada", ""),
    ("Ada <x>", "ada@example.com"),
    ("Ada\rX", "ada@example.com"),
])
def test_identity_rejects_anything_that_could_forge_a_header(name, email):
    with pytest.raises(ValueError):
        Identity(name, email)
    with pytest.raises(ValueError):
        Identity.parse(f"{name} <{email}>")


def test_add_worktree_reattaches_an_existing_branch(repo, tmp_path):
    """A resumed task whose worktree was removed keeps its commits."""
    g = GitRepo(repo)
    g.add_worktree(tmp_path / "wt", "seam/ns/task-1", "main")
    (tmp_path / "wt" / "c.py").write_text("C = 1\n")
    w = GitRepo(tmp_path / "wt")
    w.stage_all()
    head = w.commit_staged("task 1")
    g.remove_worktree(tmp_path / "wt")
    g.add_worktree(tmp_path / "wt2", "seam/ns/task-1", "main")
    assert GitRepo(tmp_path / "wt2").rev_parse("HEAD") == head


def test_only_a_fully_merged_branch_is_deleted(repo):
    g = GitRepo(repo)
    branch_with(repo, "t1", {"a.py": "A = 2\n"})
    assert not g.delete_merged_branch("t1", "main") and g.has_branch("t1")  # not merged
    git(repo, "update-ref", "refs/heads/main", g.rev_parse("t1"))
    assert g.delete_merged_branch("t1", "main") and not g.has_branch("t1")
    assert not g.delete_merged_branch("t1", "main")  # already gone


def test_current_branch(repo, tmp_path):
    g = GitRepo(repo)
    assert g.current_branch() is None  # the fixture leaves HEAD detached
    g.add_worktree(tmp_path / "wt", "seam/ns/task-3", "main")
    assert GitRepo(tmp_path / "wt").current_branch() == "seam/ns/task-3"


def test_an_empty_repository(tmp_path):
    repo = tmp_path / "empty"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    g = GitRepo(repo)
    assert not g.has_commit("main")
    git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    assert g.has_commit("main") and not g.has_commit("nope")
    out = tmp_path / "out"
    out.mkdir()
    g.export(g.rev_parse("main"), out)  # an empty tree: nothing written, no error
    assert list(out.iterdir()) == []


def test_replay_carries_binary_files_deletions_and_modes(tmp_path):
    """A rebase without a working tree must reproduce every kind of change exactly:
    the replayed tip's tree equals what a merge would have produced."""
    repo = make_repo(tmp_path, {"a.txt": "a\n", "gone.txt": "bye\n", "run.sh": "echo\n"})
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "task", str(wt), "main")
    (wt / "img.bin").write_bytes(bytes(range(256)) * 4)
    (wt / "gone.txt").unlink()
    (wt / "run.sh").chmod(0o755)
    commit_files(wt, {"a.txt": "a2\n"}, "mixed change")
    git(repo, "worktree", "remove", "--force", str(wt))
    branch_with(repo, "moved", {"other.txt": "o\n"})
    g = GitRepo(repo)
    base = g.rev_parse("moved")
    out = g.replay(base, "task", tmp_path)
    assert out.tip and out.conflicts == ()
    assert g.tree_of(out.tip) == g.merge_tree(base, "task").tree
    assert git(repo, "rev-list", "--parents", "-n1", out.tip).split()[1:] == [base]
    assert g.rev_parse("refs/heads/moved") == base  # no ref moved
