"""The right pane's file list stays inside the session folder."""
import subprocess

from backend import workspace


def _tree(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n")
    (tmp_path / "README.md").write_text("hi\n")
    (tmp_path / ".env").write_text("SECRET=1\n")
    return tmp_path


def test_lists_folders_first_and_hides_dotfiles(tmp_path):
    out = workspace.list_dir(str(_tree(tmp_path)))
    assert [e["name"] for e in out["entries"]] == ["src", "README.md"]
    assert out["entries"][0]["dir"] is True
    assert out["entries"][1]["size"] == 3
    assert out["hidden"] == 1
    assert out["rel"] == ""


def test_shows_dotfiles_on_request(tmp_path):
    out = workspace.list_dir(str(_tree(tmp_path)), show_hidden=True)
    assert ".env" in [e["name"] for e in out["entries"]]


def test_sub_folder(tmp_path):
    out = workspace.list_dir(str(_tree(tmp_path)), "src")
    assert out["rel"] == "src"
    assert [e["name"] for e in out["entries"]] == ["a.py"]


def test_refuses_paths_outside_the_folder(tmp_path):
    (tmp_path / "proj").mkdir()
    root = _tree(tmp_path / "proj")
    (tmp_path / "outside.txt").write_text("no\n")
    assert "error" in workspace.list_dir(str(root), "..")
    assert "error" in workspace.list_dir(str(root), "/etc")  # leading slash is stripped, then missing
    (root / "escape").symlink_to(tmp_path)
    assert "error" in workspace.list_dir(str(root), "escape")


def test_caps_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "MAX_ENTRIES", 3)
    for i in range(5):
        (tmp_path / f"f{i}").write_text("")
    out = workspace.list_dir(str(tmp_path))
    assert len(out["entries"]) == 3 and out["total"] == 5 and out["truncated"]


def test_git_info(tmp_path):
    assert workspace.git_info(str(tmp_path)) == {}
    subprocess.run(["git", "init", "-q", "-b", "feat/x", str(tmp_path)], check=True)
    (tmp_path / "new.txt").write_text("1\n")
    workspace._git_cache.clear()  # the non-git answer above is cached
    info = workspace.git_info(str(tmp_path))
    assert info["branch"] == "feat/x"
    assert info["changed"] == 1
    assert info["detached"] is False
