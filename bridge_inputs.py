"""Read-only sources for the staged runner."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from core.locks import WorkloadProofLock
from pipeline.stage_b1_filter import triage_diff
from pilot_runner import DEFAULT_REPO_ROOT, build_added_file_diff, load_pilot_samples


def digest(text):
    return hashlib.sha256(text.encode("utf8")).hexdigest()


def git(repo, *args):
    result = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(repo),
            *args,
        ],
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if result.returncode:
        raise ValueError(result.stderr.decode("utf8", "replace"))
    return result.stdout.decode("utf8")


def git_input(repo, revision, worktree):
    if Path(git(repo, "rev-parse", "--show-toplevel").strip()).resolve() != repo:
        raise ValueError("--git-repo 需要工程根目录")
    flags = ("--no-ext-diff", "--no-textconv", "--no-color", "--no-renames")
    if not revision:
        diff = git(repo, "diff", *flags, "HEAD", "--")
        for name in git(repo, "ls-files", "-z", "--others", "--exclude-standard").split(
            "\0"
        ):
            if not name:
                continue
            path = repo / name
            if (
                path.is_symlink()
                or not path.resolve().is_relative_to(repo)
                or not path.is_file()
            ):
                continue
            header = f"diff --git a/{name} b/{name}\n"
            if WorkloadProofLock.extract_diff_files(header, only_code_files=True):
                diff += build_added_file_diff(name, path.read_text(encoding="utf8"))
        if diff.strip() or worktree:
            return diff, "git_worktree"
        revision = "HEAD"
    if revision.startswith("-") or ":" in revision:
        raise ValueError("非法 Git revision")

    def resolve(rev):
        return git(
            repo, "rev-parse", "--verify", "--end-of-options", rev + "^{commit}"
        ).strip()

    sep = "..." if "..." in revision else ".."
    if sep in revision:
        left, right = revision.split(sep)
        spec = resolve(left or "HEAD") + sep + resolve(right or "HEAD")
        return git(repo, "diff", *flags, spec, "--"), "git_commit:" + spec
    sha = resolve(revision)
    return git(
        repo, "show", "--format=", "--first-parent", *flags, sha, "--"
    ), "git_commit:" + sha


def repository_output_guard(path, sources):
    destination = Path(path).resolve()
    protected = [
        DEFAULT_REPO_ROOT.resolve(),
        Path(__file__).resolve().parent / "evidence/phase1",
    ]
    protected.extend(
        Path(s["input_spec"]["git_repo"]).resolve()
        for s in sources
        if s["input_spec"].get("git_repo")
    )
    if any(destination.is_relative_to(root) for root in protected):
        raise ValueError("运行输出不能写入只读靶标或冻结证据目录")


def samples(args):
    if (args.commit or args.worktree) and not args.git_repo:
        raise ValueError("--commit/--worktree 需要 --git-repo")
    if args.source_root and not args.diff_file:
        raise ValueError("--source-root 需要 --diff-file")
    if not (args.git_repo or args.diff_file):
        scenario = args.scenario or "all"
        items = load_pilot_samples(DEFAULT_REPO_ROOT, include_all=scenario != "all")
        if scenario not in ("all", "public-all"):
            items = [s for s in items if s["scenario_id"].endswith(scenario.upper())]
            if len(items) != 1:
                raise ValueError("公开场景不存在或后缀不唯一")
        for item in items:
            item["diff_text"] = build_added_file_diff(
                item["repo_path"], item["source_code"]
            )
            item["input_spec"] = {"scenario": item["scenario_id"]}
        return items
    if args.git_repo:
        root = Path(args.git_repo).resolve(strict=True)
        diff, source = git_input(root, args.commit, args.worktree)
        spec = {
            "git_repo": str(root),
            "commit": source.removeprefix("git_commit:")
            if source.startswith("git_commit:")
            else None,
            "worktree": source == "git_worktree",
        }
    else:
        path = Path(args.diff_file).resolve(strict=True)
        root = Path(args.source_root).resolve(strict=True) if args.source_root else None
        if root and not root.is_dir():
            raise ValueError("源码根必须是目录")
        diff = path.read_bytes().decode("utf8")
        source = "diff_file:" + str(path)
        spec = {"diff_file": str(path), "source_root": str(root) if root else None}
    files = triage_diff(diff).all_changed_files
    if not files or not re.search(
        r"(?m)^(@@ |new file mode |deleted file mode |rename from |Binary files )", diff
    ):
        raise ValueError("空或无效的 Unified Diff")
    sources = {}
    if root:
        for name in files:
            path = (root / name).resolve()
            if ".git" in (
                part.casefold() for part in Path(name).parts
            ) or not path.is_relative_to(root):
                raise ValueError("Diff 路径超出源码根")
            if path.is_file():
                try:
                    sources[name] = path.read_bytes().decode("utf8")
                except UnicodeDecodeError:
                    continue
    single_source = len(files) == len(sources) == 1 and not (
        args.git_repo and source.startswith("git_commit:")
    )
    view = next(iter(sources.values())) if single_source else diff
    sha = digest(diff)
    source_sha = (
        digest(json.dumps(sources, ensure_ascii=False, sort_keys=True))
        if sources and not single_source
        else digest(view)
    )
    return [
        {
            "scenario_id": "diff-" + sha[:16],
            "sample_role": "unlabeled",
            "expected": None,
            "repo_path": ", ".join(files),
            "highlight_lines": [],
            "guard_lines": [],
            "display_kind": "挂载源码" if single_source else "Unified Diff",
            "source_sha256": source_sha,
            "source_code": view,
            "sources": sources,
            "source_root": str(root) if root else None,
            "diff_source": source,
            "diff_text": diff,
            "input_spec": spec,
            "synthetic_change_id": sha[:16],
            "synthetic_patchset": "1",
        }
    ]


def highlighted_diff_lines(diff, locations):
    display_lines = []
    path = line = None
    for index, text in enumerate(diff.splitlines(), 1):
        if text.startswith("diff --git "):
            path = line = None
        elif line is None and text.startswith("+++ b/"):
            path = text[6:]
        elif text.startswith("@@"):
            match = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)", text)
            line = int(match.group(1)) if match else None
        elif line is not None and text.startswith((" ", "+")):
            if (path, line) in locations:
                display_lines.append(index)
            line += 1
    return display_lines
