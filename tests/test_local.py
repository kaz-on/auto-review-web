"""ローカル版 (local-review) の通し。

本物の git で一時リポジトリを作り、codex だけ代役のスクリプトにする。代役は受け取った
引数とプロンプト (stdin) をファイルに残し、作業ディレクトリの絶対パスを含む本文を返す。
"""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from webreview import config, local, prompt

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git が無い")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path) -> Path:
    """main から feat を切り、1 コミット進めたリポジトリ。"""
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "test")
    _git(path, "config", "user.email", "test@example.com")
    (path / "a.py").write_text("a\n")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "init")
    _git(path, "switch", "-qc", "feat")
    (path / "a.py").write_text("a\nb\n")
    _git(path, "commit", "-qam", "b を足す")
    return path


@pytest.fixture
def fake_codex(tmp_path, monkeypatch) -> Path:
    """codex の代役。受け取ったものを seen.json に残し、指摘 1 件の本文を返す。"""
    seen = tmp_path / "seen.json"
    script = tmp_path / "codex.py"
    script.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import json, os, sys
        json.dump({{
            "argv": sys.argv[1:],
            "prompt": sys.stdin.read(),
            "cwd": os.getcwd(),
            "head": open(os.path.join(os.getcwd(), "a.py")).read(),
        }}, open({str(seen)!r}, "w"))
        print("transcript", file=sys.stderr)
        cwd = os.getcwd()
        print(f"要約。\\n\\n- [P2] 何か — {{cwd}}/a.py:2\\n  {{cwd}}/a.py の説明。")
    """))
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(config, "CODEX_BIN", str(script))
    return seen


def test_head_の_worktree_で_base_との差分をレビューさせる(repo, fake_codex, capsys):
    (repo / "a.py").write_text("コミットしていない変更\n")

    assert local.main(["-C", str(repo), "--model", "m1", "--reasoning-effort", "low"]) == 0

    seen = json.loads(fake_codex.read_text())
    base = _git(repo, "rev-parse", "main")
    # 手元の作業ツリーではなく、HEAD を取り出した別の場所で動く。
    assert Path(seen["cwd"]).resolve() != repo.resolve()
    assert seen["head"] == "a\nb\n"
    assert seen["argv"] == prompt.codex_args("codex", "m1", "low", "-")[1:]
    assert seen["prompt"].startswith(prompt.instructions("main", base, include_quality=True))
    assert "Branch:\nfeat\n" in seen["prompt"]
    assert "<COMMIT_MESSAGES>\nb を足す\n</COMMIT_MESSAGES>" in seen["prompt"]

    out, err = capsys.readouterr()
    # worktree は消えるので、本文のパスはリポジトリからの相対パスにする。
    assert out == "要約。\n\n- [P2] 何か — a.py:2\n  a.py の説明。\n"
    assert "コミットしていない変更があります" in err
    # 手元は触らず、worktree も残さない。
    assert (repo / "a.py").read_text() == "コミットしていない変更\n"
    assert len(_git(repo, "worktree", "list").splitlines()) == 1


def test_品質改善を外せる(repo, fake_codex):
    assert local.main(["-C", str(repo), "--no-quality", "--quiet"]) == 0

    assert prompt.QUALITY_PROMPT not in json.loads(fake_codex.read_text())["prompt"]


def test_handoff_は指摘を番号付きでまとめる(repo, fake_codex, capsys):
    assert local.main(["-C", str(repo), "--handoff", "--quiet"]) == 0

    out, err = capsys.readouterr()
    head = _git(repo, "rev-parse", "HEAD")
    assert out == (
        "ローカルのブランチの自動レビューで、次の指摘がありました。\n\n"
        "- ブランチ: feat\n"
        "- 比べた相手: main\n"
        f"- レビューしたコミット: {head}\n\n"
        "手元のコードがレビューしたコミットと異なる場合は、現在のコードで確かめてください。\n\n"
        "## 1. [P2] 何か\n\n"
        "場所: a.py:2\n\n"
        "a.py の説明。\n"
    )
    # --quiet では codex の stderr を出さない。
    assert "transcript" not in err


def test_origin_head_があれば_base_の既定にする(repo, fake_codex, tmp_path):
    remote = tmp_path / "remote.git"
    _git(tmp_path, "clone", "-q", "--bare", str(repo), str(remote))
    _git(remote, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "fetch", "-q", "origin")
    _git(repo, "remote", "set-head", "origin", "--auto")

    assert local.main(["-C", str(repo), "--quiet"]) == 0

    assert "target branch 'origin/main'" in json.loads(fake_codex.read_text())["prompt"]


def test_差分が無ければ_codex_を呼ばない(repo, fake_codex, capsys):
    _git(repo, "switch", "-q", "main")

    assert local.main(["-C", str(repo)]) == 1

    assert "差分がありません" in capsys.readouterr().err
    assert not fake_codex.exists()


def test_base_が見つからなければエラー(repo, fake_codex, capsys):
    assert local.main(["-C", str(repo), "--base", "no-such-branch"]) == 1

    assert "base が見つかりません: no-such-branch" in capsys.readouterr().err


def test_codex_が失敗したら_log_の末尾を見せて_worktree_を片付ける(repo, tmp_path, monkeypatch, capsys):
    script = tmp_path / "codex.py"
    script.write_text(f"#!{sys.executable}\nimport sys\nprint('boom', file=sys.stderr)\nsys.exit(3)\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(config, "CODEX_BIN", str(script))

    assert local.main(["-C", str(repo), "--quiet"]) == 1

    err = capsys.readouterr().err
    assert "exit=3" in err and "boom" in err
    assert len(_git(repo, "worktree", "list").splitlines()) == 1


# --- パスの書き換え ----------------------------------------------------------
def test_posix_のルートを外す():
    body = "- x — /tmp/r/repo/src/a.py:1\n/tmp/r/repo2/b.py"

    assert local.relativize(body, [Path("/tmp/r/repo")]) == "- x — src/a.py:1\n/tmp/r/repo2/b.py"


def test_windows_のルートは区切りと大文字小文字の違いを許す():
    root = r"C:\Users\me\AppData\Local\Temp\local-review-x\repo"
    body = (
        r"- x — c:/users/me/AppData/Local/Temp/local-review-x/repo/src/a.py:1" "\n"
        r"C:\Users\me\AppData\Local\Temp\local-review-x\repo\b.py"
    )

    # Linux 上では Path が Windows のパスを解釈しないので、文字列の形で渡る経路を確かめる。
    assert local.relativize(body, [Path(root)]) == "- x — src/a.py:1\nb.py"
