"""ローカルのブランチを、Web アプリと同じ指示で codex にレビューさせる CLI。

    local-review [--base BRANCH] [--no-quality] [--handoff]

レビュー対象は現在の HEAD (コミット済みの変更)。base との差分を、Web アプリが PR を
レビューするときと同じ指示 (prompt) で codex review に渡す。PR のタイトルと本文の
代わりに、ブランチ名と base からのコミットメッセージを渡す。

手元の作業ツリーでは codex を動かさず、一時ディレクトリに HEAD の worktree を作って
そこで動かす。Web アプリと同じ workspace-write のサンドボックスで動作確認をさせても
手元にファイルが残らず、レビュー中も手元で作業を続けられる。その代わり、コミット
していない変更はレビューしない。

Linux と Windows で動くよう、標準ライブラリだけを使う。プロンプトは引数ではなく
stdin で渡す: Windows の codex は npm の codex.cmd 経由で起動することがあり、
cmd.exe を通ると改行を含む引数が壊れるため。
"""

from __future__ import annotations

import argparse
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import config, findings, handoff, prompt
from .errors import ReviewError

__all__ = ["main"]

# base を省略したときに試すブランチ (origin/HEAD が分からないとき)。
_DEFAULT_BASES = ("main", "master")


def main(argv: list[str] | None = None) -> int:
    _setup_streams()
    args = _parse_args(argv)
    try:
        return _review(args)
    except ReviewError as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("中断しました。", file=sys.stderr)
        return 130


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="local-review",
        description=(
            "現在のブランチ (HEAD) を base と比べて、auto-review-web と同じ指示で "
            "codex にレビューさせる。コミットしていない変更は対象外。"
        ),
    )
    parser.add_argument(
        "-C", dest="directory", default=".",
        help="レビューするリポジトリ (既定: カレントディレクトリ)",
    )
    parser.add_argument(
        "--base",
        help="比べる相手のブランチやコミット (既定: origin/HEAD、無ければ main か master)",
    )
    parser.add_argument(
        "--no-quality", dest="include_quality", action="store_false",
        help="指摘をバグに限る (既定では書き方・品質の改善も指摘する)",
    )
    parser.add_argument(
        "--model", default=config.REVIEW_MODEL,
        help=f"codex のモデル (既定: REVIEW_MODEL、未設定なら {config.REVIEW_MODEL})",
    )
    parser.add_argument(
        "--reasoning-effort", default=config.REVIEW_REASONING_EFFORT,
        help="推論の深さ。空文字なら codex の既定 (既定: REVIEW_REASONING_EFFORT)",
    )
    parser.add_argument(
        "--handoff", action="store_true",
        help="レビュー本文の代わりに、指摘を番号付きでまとめた AI エージェント向けの文面を出す",
    )
    parser.add_argument(
        "--quiet", action="store_true",
        help="codex の進捗 (実行したコマンドなど) を表示しない",
    )
    return parser.parse_args(argv)


def _review(args: argparse.Namespace) -> int:
    codex_bin = shutil.which(config.CODEX_BIN)
    if codex_bin is None:
        raise ReviewError(f"codex が見つかりません: {config.CODEX_BIN}")
    if shutil.which(config.GIT_BIN) is None:
        raise ReviewError(f"git が見つかりません: {config.GIT_BIN}")

    top = Path(_git(["rev-parse", "--show-toplevel"], Path(args.directory)))
    base_ref = args.base or _default_base(top)
    base_commit = _git(["rev-parse", "--verify", "--quiet", f"{base_ref}^{{commit}}"], top,
                       error=f"base が見つかりません: {base_ref}")
    head_commit = _git(["rev-parse", "HEAD"], top)
    if not _has_diff(top, base_commit):
        raise ReviewError(f"{base_ref} と HEAD の間に差分がありません。")

    branch = _git(["branch", "--show-current"], top) or "(detached HEAD)"
    _info(f"{branch} ({head_commit[:12]}) を {base_ref} ({base_commit[:12]}) と比べます。")
    if _git(["status", "--porcelain"], top):
        _info("コミットしていない変更があります。レビューするのはコミット済みの HEAD だけです。")
    if (top / ".gitmodules").exists():
        _info("submodule は取得しないので、その中身はレビューに使われません。")

    prompt_text = _build_prompt(top, base_ref, base_commit, branch, args.include_quality)

    # Windows では codex の子プロセスが掴んだファイルが消せないことがあるが、
    # レビューの結果には関わらないので無視する。
    with tempfile.TemporaryDirectory(prefix="local-review-", ignore_cleanup_errors=True) as tmp:
        tree = Path(tmp) / "repo"
        _git(["worktree", "add", "--detach", "--quiet", str(tree), head_commit], top)
        try:
            label = args.model + (
                f", reasoning={args.reasoning_effort}" if args.reasoning_effort else ""
            )
            _info(f"codex レビューを実行します ({label})...")
            body = _run_codex(
                prompt.codex_args(codex_bin, args.model, args.reasoning_effort, "-"),
                prompt_text, tree, Path(tmp) / "codex.log" if args.quiet else None,
            )
        finally:
            _remove_worktree(top, tree)

        roots = [tree, tree.resolve()]
        if args.handoff:
            output = _handoff(body, roots, branch, base_ref, head_commit)
        else:
            output = relativize(body, roots)
    print(output.rstrip("\n"))
    return 0


def _build_prompt(
    top: Path, base_ref: str, base_commit: str, branch: str, include_quality: bool
) -> str:
    """Web アプリの PR のタイトル・本文の位置に、ブランチ名とコミットメッセージを置く。"""
    messages = _git(["log", "--reverse", "--format=%B", f"{base_commit}..HEAD"], top)
    return (
        f"{prompt.instructions(base_ref, base_commit, include_quality)}\n"
        f"Branch:\n{branch}\n\n"
        f"Commit Messages:\n<COMMIT_MESSAGES>\n{messages}\n</COMMIT_MESSAGES>\n"
    )


def _default_base(top: Path) -> str:
    """base の既定。clone 元の既定ブランチ (origin/HEAD) を優先する。"""
    origin_head = _git_optional(["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"], top)
    if origin_head:
        return origin_head
    for name in _DEFAULT_BASES:
        if _git_optional(["rev-parse", "--verify", "--quiet", f"{name}^{{commit}}"], top):
            return name
    raise ReviewError("base を決められません。--base で比べる相手を指定してください。")


def _has_diff(top: Path, base_commit: str) -> bool:
    proc = subprocess.run(
        [config.GIT_BIN, "diff", "--quiet", f"{base_commit}...HEAD"],
        cwd=top, capture_output=True,
    )
    if proc.returncode not in (0, 1):
        raise ReviewError(
            "git diff が失敗しました:\n" + proc.stderr.decode("utf-8", "replace").strip()
        )
    return proc.returncode == 1


def _run_codex(args: list[str], prompt_text: str, cwd: Path, log: Path | None) -> str:
    """codex を実行して stdout (レビュー本文) を返す。

    stderr (実行したコマンドとその出力) は、log が無ければそのまま端末に流す。
    log があればそこに書き、失敗したときだけ末尾を見せる。
    """
    err = log.open("wb") if log else None
    try:
        proc = subprocess.Popen(
            args, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
        )
        try:
            out, _ = proc.communicate(prompt_text.encode("utf-8"))
        finally:
            # Ctrl+C で抜けたときも、worktree を消す前に codex を終わらせておく。
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    finally:
        if err:
            err.close()

    if proc.returncode != 0:
        detail = _tail(log) if log else "(上の codex の出力を参照)"
        raise ReviewError(f"codex レビューが失敗しました (exit={proc.returncode}):\n{detail}")
    return out.decode("utf-8", errors="replace").strip()


def _remove_worktree(top: Path, tree: Path) -> None:
    proc = subprocess.run(
        [config.GIT_BIN, "worktree", "remove", "--force", str(tree)],
        cwd=top, capture_output=True,
    )
    if proc.returncode != 0:
        # 消せなかったディレクトリは一時ディレクトリごと消える。git 側に残る
        # worktree の記録は、次の prune で片付く。
        _info(f"worktree を外せませんでした。あとで `git worktree prune` を実行してください: {tree}")


def relativize(body: str, roots: list[Path]) -> str:
    """本文中の worktree の絶対パスを、リポジトリのルートからの相対パスにする。

    worktree はレビューのあとで消えるので、絶対パスのままでは辿れない。Windows の
    パスは、区切りが "\\" でも "/" でも、大文字小文字が違っても一致させる。
    """
    for root in sorted({str(r) for r in roots}, key=len, reverse=True):
        windows = bool(re.match(r"^[A-Za-z]:[\\/]", root))
        parts = [re.escape(p) for p in re.split(r"[\\/]+", root.rstrip("\\/"))]
        pattern = r"[\\/]".join(parts) + r"[\\/]" if windows else re.escape(root.rstrip("/")) + "/"
        body = re.sub(pattern, "", body, flags=re.IGNORECASE if windows else 0)
    return body


def _handoff(body: str, roots: list[Path], branch: str, base_ref: str, head_commit: str) -> str:
    """Web アプリの「エージェント用にコピー」と同じ形の文面。

    書式を読み取れる指摘が無ければ、本文をそのまま返す (指摘なしの判定も本文にある)。
    """
    # 説明文の中のパスも直したいので、読み取る前に本文全体を相対パスにする。
    body = relativize(body, roots)
    items = findings.parse(body).items
    if not items:
        return body
    facts = "\n".join([
        f"- ブランチ: {branch}",
        f"- 比べた相手: {base_ref}",
        f"- レビューしたコミット: {head_commit}",
    ])
    parts = [
        "ローカルのブランチの自動レビューで、次の指摘がありました。",
        facts,
        "手元のコードがレビューしたコミットと異なる場合は、現在のコードで確かめてください。",
        *handoff.finding_paragraphs(items, roots),
    ]
    return "\n\n".join(parts)


def _git(args: list[str], cwd: Path, error: str | None = None) -> str:
    proc = subprocess.run(
        [config.GIT_BIN, *args], cwd=cwd, capture_output=True,
        text=True, encoding="utf-8", errors="replace",
    )
    if proc.returncode != 0:
        raise ReviewError(error or f"git {' '.join(args)} が失敗しました:\n{proc.stderr.strip()}")
    return proc.stdout.strip()


def _git_optional(args: list[str], cwd: Path) -> str | None:
    try:
        return _git(args, cwd) or None
    except ReviewError:
        return None


def _tail(path: Path, limit: int = 2000) -> str:
    try:
        data = path.read_bytes()[-limit * 4:]
    except OSError:
        return ""
    return data.decode("utf-8", errors="replace")[-limit:].strip()


def _info(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _setup_streams() -> None:
    """日本語を出力できない端末 (Windows の cp932 など) でも落ちないようにする。

    Windows でパイプやファイルに出すときは UTF-8 にする。AI エージェントが読む場合を含め、
    受け取る側は UTF-8 を前提にしていることが多い。
    """
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            if os.name == "nt" and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
            else:
                stream.reconfigure(errors="replace")


if __name__ == "__main__":
    sys.exit(main())
