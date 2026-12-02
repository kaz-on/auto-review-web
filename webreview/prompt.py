"""codex に渡すレビューの指示と起動引数。

Web アプリ (review) とローカル版 (local) の両方が使い、どちらでも同じ指示で
レビューさせる。ローカル版を venv なしで動かせるよう、標準ライブラリにしか依存しない。

codex review の --base はプロンプトと同時には渡せない (codex 0.173.0 で確認)。
そのため、比較対象のコミットはプロンプトの中で指定する。
"""

from __future__ import annotations

__all__ = ["QUALITY_PROMPT", "codex_args", "instructions"]

# codex の既定のレビュー指針は「一般的なコード品質の指摘」を明示的に除外している。
# 品質改善を含めるレビューでは、その除外だけを打ち消し、他の条件 (この変更で入った
# ものに限る・既存コードの厳密さに合わせる) は残す。ファイルと行範囲を必ず付けさせる
# のは、findings が行コメントに変換できる書式に揃えるため。
QUALITY_PROMPT = """\
For this review, do not limit findings to correctness bugs. This instruction \
overrides the default review guidelines where they exclude general code quality \
concerns and non-blocking issues.

Also report discrete, actionable improvements that the author would likely make \
before merging, including:

- readability and clarity problems
- unnecessary complexity
- misleading or weak naming
- poor separation of responsibilities
- duplication introduced by the change
- maintainability problems
- API or interface design problems
- brittle or unnecessarily implementation-coupled tests
- missing tests for important behavior
- code that is substantially harder to understand than a simpler equivalent

Treat these as valid findings even when the current behavior is technically correct.

Every other part of the review guidelines still applies: report only issues \
introduced by this change, not pre-existing ones; match the rigor level of the \
existing codebase; and anchor each finding to a specific file and line range, as \
with any other finding. Do not report purely subjective formatting preferences or \
trivial style nits. Only report an improvement when it is concrete, localized, \
actionable, and would materially improve the changed code.

Use [P3] for non-blocking quality improvements unless their impact warrants a \
higher priority. Quality findings must not by themselves make the overall \
correctness verdict negative.
"""


def instructions(base_ref: str, base_commit: str, include_quality: bool = False) -> str:
    """プロンプトの指示の部分。変更の説明 (PR の本文など) はこのあとに続ける。

    指示はすべて先に置き、作者が書いた文章は末尾に回す。base ブランチの先端ではなく
    base_commit と比べる。三点ドットなので、そこから枝分かれした地点 (merge-base)
    からの差分になる。
    """
    text = (
        f"Review the code changes against the target branch '{base_ref}'. "
        f"The merge target commit for this comparison is {base_commit}. "
        f"Run `git diff {base_commit}...HEAD` to inspect the changes relative to {base_ref}.\n"
        "Provide prioritized, actionable findings. Write review comments in Japanese.\n"
    )
    if include_quality:
        text += "\n" + QUALITY_PROMPT
    return text


def codex_args(
    codex_bin: str, model: str, reasoning_effort: str, prompt: str
) -> list[str]:
    """codex の起動引数を組み立てる。prompt に "-" を渡すと stdin から読ませる。

    非対話で実行するので、承認待ちで止まらない設定を固定で渡す。サンドボックスは
    workspace-write にして、レビュー中の動作確認で一時ファイルやビルド成果物を作業ツリーに
    置けるようにする (read-only だと、codex はメモリ上の fd を使う回りくどい方法で
    実行を試みる)。.git は codex が書き込み禁止にするので、次に動かす git に hook や
    設定を仕込まれることはない。ネットワークは既定でも拒否だが、~/.codex/config.toml の
    設定で開かないよう明示する。推論サマリはレビュー本文に混ざるノイズなので抑制する。
    reasoning_effort が空ならオプション自体を渡さず、モデル/codex 側の既定に従う。
    """
    args = [codex_bin, "--model", model]
    if reasoning_effort:
        args += ["--config", f"model_reasoning_effort={reasoning_effort}"]
    args += [
        "--sandbox", "workspace-write",
        "--config", "sandbox_workspace_write.network_access=false",
        "--ask-for-approval", "never",
        "--config", "model_reasoning_summary=none",
        "review", prompt,
    ]
    return args
