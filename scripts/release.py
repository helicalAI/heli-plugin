"""Release tooling: package each plugin as an OpenAI submission zip, and decide
which plugins a merge to main releases. See DEVELOPING.md.

Standard library only, like the test suite: the repo has no dependencies.
"""

import argparse
import json
import re
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

# Left out of every zip: OpenAI does not read them. This has to be a pathspec on
# `git archive`, because a root .gitattributes export-ignore does not apply when
# archiving a subtree.
EXCLUDED = ("tests",)

# OpenAI's limits for a plugin ZIP ("Plugin submission errors" in their docs).
MAX_ZIP_BYTES = 100 * 1024 * 1024
MAX_ZIP_ENTRIES = 5000

# OpenAI reads mcp.json as an agent-plugins file only when it names this schema;
# without it, it finds no server and refuses plugin-level test_cases. The Anthropic
# Directory refuses the same field from organizations it has not verified, so the
# repo's mcp.json leaves it out and build_zip adds it to the OpenAI zip only.
MCP_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"

# The Anthropic Directory refuses, in a new plugin, any image other than the icon at
# CLAUDE_ICON, and counts that icon too when other text points to it. OpenAI reads its
# logo and composer icon from the interface in plugin.json. So the repo keeps the one
# icon and no OpenAI icon fields, and build_zip adds a copy at assets/icon.png and both
# fields to the OpenAI zip only.
CLAUDE_ICON = ".claude-plugin/icon.png"

# The version becomes part of a git tag, so it has to be a plain semantic version.
SEMVER = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?")


class ReleaseError(Exception):
    """A problem the person running the release has to fix."""


class GitError(ReleaseError):
    """A git command failed; the message carries git's own stderr."""


@dataclass(frozen=True)
class Plugin:
    name: str
    version: str
    path: str  # repo-relative, e.g. "plugins/helical-platform"

    @property
    def tag(self) -> str:
        return f"{self.name}-v{self.version}"

    @property
    def zip_name(self) -> str:
        return f"{self.name}-{self.version}.zip"


def git(repo: Path, *args: str) -> str:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
        ).stdout
    except subprocess.CalledProcessError as e:
        raise GitError(f"git {' '.join(args)}: {e.stderr.strip()}") from e


def discover_plugins(repo: Path, ref: str = "HEAD") -> list[Plugin]:
    """Every folder under plugins/ in the committed tree at `ref`; files there are
    ignored. That tree is what gets packaged, so reading the working tree instead
    would name a zip after an uncommitted version bump."""
    plugins = []
    for directory in git(repo, "ls-tree", "-d", "--name-only", f"{ref}:plugins").splitlines():
        path = f"plugins/{directory}"
        try:
            text = git(repo, "show", f"{ref}:{path}/plugin.json")
        except GitError as e:
            # Skipping it would leave the plugin unpackaged and its version unchecked.
            raise ReleaseError(
                f"{path}/ has no plugin.json; every folder under plugins/ must be a plugin"
            ) from e
        try:
            data = json.loads(text)
            plugin = Plugin(data["name"], data["version"], path)
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            raise ReleaseError(f'{path}/plugin.json needs "name" and "version": {e}') from e
        if not SEMVER.fullmatch(plugin.version):
            raise ReleaseError(
                f"{path}/plugin.json: version {plugin.version!r} is not a semantic version"
            )
        plugins.append(plugin)
    if not plugins:
        raise ReleaseError(f"no plugins/*/plugin.json at {ref}")
    return plugins


def build_zip(repo: Path, plugin: Plugin, dist: Path, ref: str = "HEAD") -> Path:
    """`git archive` takes only tracked files, so caches and local .env files never
    reach the zip. Archiving a tree rather than a commit stamps entries with the
    build time, so --mtime pins them to the last commit that changed the plugin.
    The zip uploaded to OpenAI from the PR and the one released after the merge are
    built on different commits, but that last change is the same, so they are the
    same bytes."""
    out = dist / plugin.zip_name
    committed = git(repo, "log", "-1", "--format=%cI", ref, "--", plugin.path).strip()
    pathspecs = [f":!{excluded}" for excluded in EXCLUDED]
    virtual = []
    mcp_json = openai_mcp_json(repo, plugin, ref)
    if mcp_json is not None:
        # OpenAI needs $schema in mcp.json and the Anthropic Directory refuses it in the
        # repo (see MCP_SCHEMA). So the committed mcp.json is excluded, and a virtual
        # file takes its place: git writes it into the zip from the given text, with
        # no copy on disk or in git. --prefix does not apply to it, so its path
        # includes the plugin root.
        pathspecs.append(":!mcp.json")
        virtual.append(f"--add-virtual-file={plugin.name}/mcp.json:{mcp_json}")
    # Same swap for plugin.json (see CLAUDE_ICON). The icon is binary, so it goes in
    # with --add-file, which names the entry after the last --prefix before it and the
    # file's basename, and stamps it with --mtime like the rest.
    manifest, icon = openai_icon(repo, plugin, ref)
    pathspecs.append(":!plugin.json")
    virtual.append(f"--add-virtual-file={plugin.name}/plugin.json:{manifest}")
    with tempfile.TemporaryDirectory() as tmp:
        icon_file = Path(tmp) / "icon.png"
        icon_file.write_bytes(icon)
        git(
            repo, "archive", "--format=zip", f"--mtime={committed}", *virtual,
            f"--prefix={plugin.name}/assets/", f"--add-file={icon_file}",
            f"--prefix={plugin.name}/", "-o", str(out), f"{ref}:{plugin.path}", *pathspecs,
        )
    return out


def openai_mcp_json(repo: Path, plugin: Plugin, ref: str = "HEAD") -> str | None:
    """The plugin's committed mcp.json with MCP_SCHEMA added, for the zip to carry in
    place of the committed file. None when there is no mcp.json or it already names a
    schema: then the committed file is packaged as it is."""
    try:
        config = json.loads(git(repo, "show", f"{ref}:{plugin.path}/mcp.json"))
    except GitError:
        return None
    if "$schema" in config:
        return None
    return json.dumps({"$schema": MCP_SCHEMA, **config}, indent=2) + "\n"


def openai_icon(repo: Path, plugin: Plugin, ref: str = "HEAD") -> tuple[str, bytes]:
    """The plugin's committed plugin.json with the OpenAI icon fields pointing at
    assets/icon.png, and the bytes of the icon at CLAUDE_ICON to package there."""
    try:
        icon = subprocess.run(
            ["git", "-C", str(repo), "show", f"{ref}:{plugin.path}/{CLAUDE_ICON}"],
            check=True, capture_output=True,
        ).stdout
    except subprocess.CalledProcessError as e:
        raise ReleaseError(f"{plugin.path}/{CLAUDE_ICON}: {e.stderr.decode().strip()}") from e
    manifest = json.loads(git(repo, "show", f"{ref}:{plugin.path}/plugin.json"))
    manifest["extensions"]["com.openai"]["interface"].update(
        composerIcon="./assets/icon.png", logo="./assets/icon.png"
    )
    return json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", icon


def asset_refs(value: object) -> set[str]:
    """Every "./assets/..." string anywhere in a manifest."""
    if isinstance(value, str):
        return {value} if value.startswith("./assets/") else set()
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return {ref for item in value for ref in asset_refs(item)}
    return set()


def check_zip(path: Path, name: str) -> list[str]:
    """What OpenAI's validator would reject, or what means the wrong files were
    packaged. Empty when the zip is fine."""
    problems = []
    if path.stat().st_size > MAX_ZIP_BYTES:
        problems.append(f"larger than {MAX_ZIP_BYTES // (1024 * 1024)} MB")
    root = f"{name}/"
    with zipfile.ZipFile(path) as zf:
        infos = zf.infolist()
        names = {info.filename for info in infos}
        if len(infos) > MAX_ZIP_ENTRIES:
            problems.append(f"{len(infos)} entries, more than {MAX_ZIP_ENTRIES}")
        beside = sorted(n for n in names if not n.startswith(root))
        if beside:
            problems.append(f"entries beside {root}: {', '.join(beside)}")
        if f"{root}plugin.json" not in names:
            problems.append(f"{root}plugin.json is missing")
        else:
            manifest = json.loads(zf.read(f"{root}plugin.json"))
            for ref in sorted(asset_refs(manifest)):
                if root + ref.removeprefix("./") not in names:
                    problems.append(f"plugin.json references {ref}, which is not in the zip")
        if f"{root}mcp.json" in names and "$schema" not in json.loads(zf.read(f"{root}mcp.json")):
            problems.append(f"{root}mcp.json has no $schema, so OpenAI finds no MCP server in it")
        for excluded in EXCLUDED:
            if any(n.startswith(f"{root}{excluded}/") for n in names):
                problems.append(f"{root}{excluded}/ should not be packaged")
        # The high 16 bits of external_attr hold the Unix st_mode; 0o170000 masks the file type, 0o120000 is a symlink.
        links = sorted(i.filename for i in infos if (i.external_attr >> 16) & 0o170000 == 0o120000)
        if links:
            problems.append(f"symlinks are rejected by OpenAI: {', '.join(links)}")
        skills = f"{root}skills/"
        children = {n[len(skills):].split("/", 1)[0] for n in names if n.startswith(skills)} - {""}
        for child in sorted(children):
            if f"{skills}{child}/SKILL.md" not in names:
                problems.append(f"{skills}{child} is not a skill directory with a SKILL.md")
    return problems


def needs_release(repo: Path, plugin: Plugin, ref: str = "HEAD") -> bool:
    """True when the plugin's tag does not exist yet; False when it exists and the
    plugin is unchanged since. A change under the same version raises: the Anthropic
    Directory would ship it under a version number that is already released."""
    tagged = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--quiet", "--verify", f"refs/tags/{plugin.tag}"],
        capture_output=True,
    ).returncode == 0
    if not tagged:
        return True
    diff = subprocess.run(
        ["git", "-C", str(repo), "diff", "--quiet", plugin.tag, ref, "--", plugin.path],
        capture_output=True, text=True,
    )
    if diff.returncode == 0:
        return False
    if diff.returncode == 1:
        raise ReleaseError(
            f"{plugin.name} changed since {plugin.tag} but version is still "
            f"{plugin.version}; bump version in both plugin.json files"
        )
    raise ReleaseError(f"git diff {plugin.tag} {ref} failed: {diff.stderr.strip()}")


def create_release_plan(
    repo: Path, dist: Path, ref: str = "HEAD", fetch: bool = False
) -> list[Plugin]:
    """The plugins to release, also written to dist/release-plan as "<name> <version>"
    lines for the release job. Raises, and writes no plan, when a plugin changed
    without a version bump. Fetching first means a clone missing a tag that origin
    has cannot pass a check CI would fail.

    Only the plan is written here; the release job in release.yml reads it and runs
    `gh release create`. Nothing in this script publishes, so running it on a
    developer's machine can never create a tag or a release."""
    if fetch:
        git(repo, "fetch", "--quiet", "--tags", "origin")
    to_release, problems = [], []
    for plugin in discover_plugins(repo, ref):
        try:
            if needs_release(repo, plugin, ref):
                to_release.append(plugin)
        except ReleaseError as e:
            problems.append(str(e))
    if problems:
        raise ReleaseError("\n".join(problems))
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "release-plan").write_text(
        "".join(f"{plugin.name} {plugin.version}\n" for plugin in to_release)
    )
    return to_release


def package(repo: Path, dist: Path, ref: str = "HEAD") -> list[Path]:
    """One zip per plugin, each checked against OpenAI's rules. No checksum file:
    GitHub computes and shows a SHA-256 for every release asset. Earlier zips are
    removed first so a previous version never ships; dist/release-plan is left for
    the release job."""
    dist.mkdir(parents=True, exist_ok=True)
    for stale in dist.glob("*.zip"):
        stale.unlink()
    zips, problems = [], []
    for plugin in discover_plugins(repo, ref):
        path = build_zip(repo, plugin, dist, ref)
        zips.append(path)
        problems += [f"{path.name}: {problem}" for problem in check_zip(path, plugin.name)]
    if problems:
        raise ReleaseError("\n".join(problems))
    return sorted(zips)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Package plugins and gate releases.")
    # Only for tests/test_release.py, which points the CLI at a throwaway repo and
    # dist/. Hidden from --help: in real use both always default to this checkout.
    parser.add_argument("--repo", type=Path, default=REPO, help=argparse.SUPPRESS)
    parser.add_argument("--dist", type=Path, help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("package", help="build dist/<name>-<version>.zip per plugin")
    plan_command = commands.add_parser(
        "release-plan",
        help="write dist/release-plan; fails if a plugin changed without a version bump",
    )
    plan_command.add_argument("--fetch", action="store_true", help="fetch tags from origin first")
    args = parser.parse_args(argv)
    repo = args.repo.resolve()
    dist = (args.dist or repo / "dist").resolve()
    try:
        if args.command == "package":
            if git(repo, "status", "--porcelain", "--", "plugins").strip():
                print("warning: uncommitted changes under plugins/ are not packaged; "
                      "the zips are built from HEAD", file=sys.stderr)
            for path in package(repo, dist):
                print(f"packaged {path}")
        elif args.command == "release-plan":
            plan = create_release_plan(repo, dist, fetch=args.fetch)
            for plugin in plan:
                print(f"release {plugin.tag}")
            if not plan:
                print("nothing to release")
    except ReleaseError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
