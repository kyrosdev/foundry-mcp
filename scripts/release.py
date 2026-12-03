"""Cut a Foundry MCP release in one command.

    python scripts/release.py 1.1.7 --notes notes.md [--install C:\\Tools\\Foundry-MCP] [--no-publish]

Works in a temporary git worktree taken from HEAD, so uncommitted work in your checkout is never touched:
bumps the version (version.py, Cargo.toml, Cargo.lock, README), regenerates the catalogs, runs the tests,
builds the launcher, commits "Release X", and builds the Windows zip (forward-slash entries, same layout as
before). Unless --no-publish: pushes that commit to origin/main, creates the GitHub release with the zip and
the unchanged Blender add-on from the previous release, fast-forwards your local main, and with --install runs
that installation's updater to check it stages the new version.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
ZIP_ROOT = "Foundry-MCP"
SHIPPED = ["LICENSE", "Open Monitor.cmd", "README.md", "enhanced"]
CATALOGS = {"enhanced/workbench_catalog.json", "enhanced/bootstrap_catalog.json"}


def run(command, cwd=ROOT, capture=False, check=True, env=None):
    print("+", " ".join(str(part) for part in command), flush=True)
    result = subprocess.run([str(part) for part in command], cwd=cwd, env=env, check=False,
                            capture_output=capture, text=True, encoding="utf-8", errors="replace")
    if check and result.returncode:
        if capture:
            sys.stderr.write(result.stdout + result.stderr)
        raise SystemExit(f"Command failed ({result.returncode}): {command[0]}")
    return result


def git(*args, cwd=ROOT, check=True):
    return run(["git", *args], cwd=cwd, capture=True, check=check).stdout.strip()


def replace_once(path, pattern, replacement):
    text = path.read_text(encoding="utf-8")
    updated, count = re.subn(pattern, replacement, text, count=1, flags=re.MULTILINE)
    if count != 1:
        raise SystemExit(f"Could not find the version in {path}")
    path.write_text(updated, encoding="utf-8", newline="")


def bump(tree, old, new):
    replace_once(tree / "enhanced/version.py", r'^VERSION = "[^"]+"', f'VERSION = "{new}"')
    replace_once(tree / "enhanced/bootstrap/Cargo.toml", r'^version = "[^"]+"', f'version = "{new}"')
    replace_once(tree / "enhanced/bootstrap/Cargo.lock",
                 r'(name = "foundry-bootstrap"\r?\nversion = )"[^"]+"', rf'\g<1>"{new}"')
    # Only the download name and the release links, not every string that happens to match.
    readme = tree / "README.md"
    text = readme.read_text(encoding="utf-8")
    updated = text.replace(f"Foundry-MCP-{old}-", f"Foundry-MCP-{new}-").replace(f"v{old}", f"v{new}")
    if updated == text:
        raise SystemExit("README does not mention the current version " + old)
    readme.write_text(updated, encoding="utf-8", newline="")


def build_zip(tree, commit, out):
    staging = Path(tempfile.mkdtemp(prefix="foundry-zip-"))
    try:
        archive = staging / "source.tar"
        with open(archive, "wb") as handle:
            subprocess.run(["git", "archive", "--format=tar", commit, *SHIPPED], cwd=tree, stdout=handle, check=True)
        target = staging / ZIP_ROOT
        target.mkdir()
        with tarfile.open(archive) as tar:
            tar.extractall(target, filter="data")
        shutil.rmtree(target / "enhanced" / "bootstrap")
        # Python zipfile writes '/' separators; PowerShell 5.1 Compress-Archive writes '\', which breaks extraction.
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as bundle:
            for folder, _, files in os.walk(target):
                for name in sorted(files):
                    path = Path(folder) / name
                    bundle.write(path, path.relative_to(staging).as_posix())
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return hashlib.sha256(out.read_bytes()).hexdigest()


def fast_forward_local_main(commit):
    """Move the local main to the release commit, keeping uncommitted work (catalog conflicts are regenerated)."""
    if git("rev-parse", "--abbrev-ref", "HEAD") != "main":
        print("Local checkout is not on main; fast-forward it yourself with: git merge --ff-only", commit)
        return
    if run(["git", "merge-base", "--is-ancestor", "HEAD", commit], capture=True, check=False).returncode:
        print("Local main moved since the release started; merge it yourself: git merge", commit)
        return
    dirty = bool(git("status", "--porcelain"))
    if dirty:
        git("stash", "push", "-u", "-m", "foundry release " + commit[:8])
    git("merge", "--ff-only", commit)
    if not dirty:
        return
    popped = run(["git", "stash", "pop"], capture=True, check=False)
    if popped.returncode == 0:
        return
    conflicts = set(git("diff", "--name-only", "--diff-filter=U").splitlines())
    if conflicts and conflicts <= CATALOGS:
        git("checkout", "--theirs", *conflicts)
        run([sys.executable, "enhanced/generate_workbench_catalog.py"])
        git("reset", "-q")
        git("stash", "drop")
        print("Restored your uncommitted work; catalogs regenerated from the merged code.")
    else:
        print("Uncommitted work conflicts outside the catalogs:", ", ".join(sorted(conflicts)) or "unknown")
        print("Your work is still in the stash (git stash list). Resolve, then git stash drop.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("version", help="New version, e.g. 1.1.7")
    parser.add_argument("--notes", type=Path, help="Markdown release notes (the zip SHA-256 is appended)")
    parser.add_argument("--install", type=Path, help="A Foundry installation to update-check after publishing")
    parser.add_argument("--no-publish", action="store_true", help="Build and test only: no push, no release")
    parser.add_argument("--out", type=Path, default=ROOT / "dist", help="Folder for the zip (default: dist)")
    args = parser.parse_args()
    new = args.version
    if not re.fullmatch(r"\d+\.\d+\.\d+", new):
        raise SystemExit("Version must look like 1.2.3")
    if not args.no_publish and (not args.notes or not args.notes.is_file()):
        raise SystemExit("Publishing needs --notes with a Markdown file")
    old = re.search(r'VERSION = "([^"]+)"', (ROOT / "enhanced/version.py").read_text(encoding="utf-8")).group(1)
    if tuple(map(int, new.split("."))) <= tuple(map(int, old.split("."))):
        raise SystemExit(f"{new} is not newer than {old}")

    head = git("rev-parse", "HEAD")
    if not args.no_publish:
        git("fetch", "-q", "origin", "main")
        if run(["git", "merge-base", "--is-ancestor", "origin/main", head], capture=True, check=False).returncode:
            raise SystemExit("HEAD does not contain origin/main: pull first so the release push is a fast-forward")

    work = Path(tempfile.mkdtemp(prefix="foundry-release-"))
    tree = work / "tree"
    git("worktree", "add", "--detach", str(tree), head)
    try:
        bump(tree, old, new)
        run([sys.executable, "enhanced/generate_workbench_catalog.py"], cwd=tree)
        run([sys.executable, "-m", "unittest", "discover", "-s", "tests"], cwd=tree)
        env = {**os.environ, "CARGO_TARGET_DIR": str(work / "target")}
        run(["cargo", "build", "--locked", "--release", "--manifest-path", "enhanced/bootstrap/Cargo.toml"], cwd=tree, env=env)
        shutil.copy2(work / "target" / "release" / "foundry-bootstrap.exe", tree / "enhanced" / "foundry-bootstrap.exe")
        git("add", "-A", cwd=tree)
        git("commit", "-q", "-m", f"Release {new}", cwd=tree)
        commit = git("rev-parse", "HEAD", cwd=tree)
        args.out.mkdir(parents=True, exist_ok=True)
        bundle = args.out / f"Foundry-MCP-{new}-windows-x64.zip"
        sha = build_zip(tree, commit, bundle)
        print(f"\nBuilt {bundle} (SHA-256 {sha}) from {commit[:8]}")
        if args.no_publish:
            print("--no-publish: nothing pushed. The commit stays reachable as", commit)
            return

        notes = work / "notes.md"
        notes.write_text(args.notes.read_text(encoding="utf-8").rstrip() + f"\n\nZIP SHA-256: `{sha}`\n", encoding="utf-8")
        assets = [bundle]
        # Fetch the previous release's Blender add-on before pushing, so a gh problem stops us early.
        previous = run(["gh", "release", "view", "--json", "assets"], capture=True, check=False)
        listed = json.loads(previous.stdout)["assets"] if previous.returncode == 0 else []
        blender = next((asset["name"] for asset in listed if asset["name"].startswith("Foundry-Blender-Bridge-")), None)
        if blender:
            run(["gh", "release", "download", "-p", blender, "-D", str(work), "--clobber"])
            assets.append(work / blender)
        else:
            print("No previous release with a Blender add-on: publishing the Windows zip only.")
        git("push", "origin", f"{commit}:refs/heads/main")
        created = run(["gh", "release", "create", f"v{new}", "--target", "main", "--title", f"Foundry MCP {new}",
                       "--notes-file", str(notes), *assets], check=False)
        if created.returncode:
            kept = args.out / notes.name
            shutil.copy2(notes, kept)
            raise SystemExit(f"main already has {commit[:8]} but the release was not created. Retry with:\n"
                             f'  gh release create v{new} --target main --title "Foundry MCP {new}" --notes-file "{kept}" "{bundle}"')
        fast_forward_local_main(commit)
        if args.install:
            # Not isolated (-I): the updater imports version.py from its own folder.
            status = run([sys.executable, str(args.install / "enhanced" / "stable_update.py"), "--check-now"],
                         capture=True, check=False)
            print("Updater:", (status.stdout + status.stderr).strip()[-400:])
    finally:
        git("worktree", "remove", "--force", str(tree), check=False)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
