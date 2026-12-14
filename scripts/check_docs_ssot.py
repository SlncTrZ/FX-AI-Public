"""Read-only structural SSOT gate. Standard library; no product import or runtime I/O."""
from __future__ import annotations

import argparse
import ast
import fnmatch
import json
from pathlib import Path
import re
import subprocess
import sys
import tomllib
import unicodedata
from urllib.parse import unquote


def render_index(mapping):
    lines = ["<!-- BEGIN SSOT INDEX (generated from SSOT_MAP.json) -->",
             "| Domain | Document | Class |", "|---|---|---|"]
    for item in mapping["entries"]:
        p = item["path"]
        if p == "docs/INDEX.md":
            continue
        target = p.removeprefix("docs/") if p.startswith("docs/") else "../" + p
        lines.append(f'| {item["domain"]} | [{Path(p).name}]({target}) | {item["kind"]} |')
    lines += ["", "Historical release notes: [docs/releases/](releases/). Package evidence remains with its manifest.",
              "<!-- END SSOT INDEX -->"]
    return "\n".join(lines)


def markdown_lines(text):
    fence = None
    for i, line in enumerate(text.splitlines(), 1):
        m = re.match(r"^\s*(\x60{3,}|~{3,})", line)
        if m:
            marker = m.group(1)
            if fence is None:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence):
                fence = None
            continue
        if fence is None:
            yield i, line


def anchors(text):
    found, counts = set(), {}
    for _, line in markdown_lines(text):
        m = re.match(r"^#{1,6}\s+(.+?)\s*#*$", line)
        if not m:
            continue
        slug = m.group(1).strip().lower().replace(" ", "-")
        slug = "".join(c for c in slug if c in "_-" or unicodedata.category(c)[0] in "LMN")
        n = counts.get(slug, 0)
        counts[slug] = n + 1
        found.add(slug if n == 0 else f"{slug}-{n}")
    return found


def local_links(text):
    for number,line in markdown_lines(text):
        for m in re.finditer(r"(?<!\!)\[[^\]\n]+\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)",line):
            link=m.group(1).strip("<>")
            if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:",link) and not link.startswith("//"):
                yield number,link


def check_private(root,mapping):
    """Explicit local-only check; ignored private files never required by CI."""
    errors=[]
    expected={Path(p).name for p in mapping["private_roles"]}
    allowed_dirs=set(mapping.get("private_dirs",["evidence"]))
    directory=root/"_private"
    if not directory.is_dir():
        return ["private directory missing"]
    for p in directory.iterdir():
        if p.name not in expected | allowed_dirs:
            errors.append("unexpected private entry: "+p.name)
        elif p.name in allowed_dirs and not p.is_dir():
            errors.append("expected private directory: "+p.name)
    for name in expected:
        if not (directory/name).is_file():
            errors.append("missing private control: "+name)
    for name,pattern,label in (
        ("DEVELOP_PLAN.md",r"^\| (WP\d+\.\d+) \|","WP"),
        ("TECH_DEBT.md",r"^\| ((?:(?:SSOT|CERT|ISO|PKG|RET|CAP|A|M)-\d+)|F\d+) \|","finding"),
    ):
        p=directory/name
        if p.is_file():
            ids=re.findall(pattern,p.read_text(encoding="utf-8"),re.M)
            if len(ids)!=len(set(ids)):
                errors.append("duplicate "+label+" identity in "+name)
    return errors


def check(root):
    mapping = json.loads((root / "docs/SSOT_MAP.json").read_text(encoding="utf-8"))
    errors = []
    if mapping.get("schema_version") != 1:
        errors.append("unsupported SSOT map schema")
    entries = mapping["entries"]
    by_path = {e["path"]: e for e in entries}
    if len(by_path) != len(entries):
        errors.append("duplicate document path")
    contracts = [e["domain"] for e in entries if e["kind"] == "contract"]
    if len(set(contracts)) != len(contracts):
        errors.append("duplicate canonical domain")
    allowed = {"contract","guide","derived","historical","evidence","index"}
    for e in entries:
        p = root / e["path"]
        if e["kind"] not in allowed or not p.is_file() or p.is_symlink():
            errors.append(f"invalid map entry: {e['path']}")
            continue
        text = p.read_text(encoding="utf-8")
        for authority in e["authority"]:
            if authority not in by_path or by_path[authority]["kind"] not in {"contract","index"}:
                errors.append(f"invalid authority reference: {e['path']} -> {authority}")
            # Guides use direct hyperlinks, not duplicated policy.
            targets={(p.parent/unquote(link.partition("#")[0])).resolve()
                     for _,link in local_links(text) if link.partition("#")[0]}
            if e["kind"] not in {"historical","evidence"} and (root/authority).resolve() not in targets:
                errors.append(f"missing canonical reference: {e['path']} -> {authority}")
    for fact in mapping["facts"]:
        for path in fact["paths"]:
            if not (root / path).is_file():
                errors.append(f"missing fact source: {path}")
    tracked = subprocess.check_output(["git","--no-optional-locks","-c","core.fsmonitor=false","ls-files","--cached","--others","--exclude-standard","-z"],
                                      cwd=root).decode("utf-8").split("\0")
    docs = {p for p in tracked if Path(p).suffix.lower()==".md" and (root/p).is_file()}
    # Git-aware: ignored private/evidence never enters the public gate.
    for path in sorted(docs):
        if path not in by_path:
            matches = [p for p in mapping["patterns"] if fnmatch.fnmatchcase(path,p["pattern"])]
            if len(matches) != 1 or matches[0]["kind"] not in {"historical","evidence"}:
                errors.append(f"unclassified document: {path}")
    for path in sorted(docs | set(by_path)):
        p = root / path
        if not p.is_file():
            continue
        # Historical release/research links need not remain executable today.
        kind = by_path.get(path, {}).get("kind")
        if kind in {"historical","evidence"} or path not in by_path:
            continue
        for number, line in markdown_lines(p.read_text(encoding="utf-8")):
            for m in re.finditer(r"(?<!\!)\[[^\]\n]+\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)",line):
                link = m.group(1).strip("<>")
                if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:",link) or link.startswith("//"):
                    continue
                name, _, fragment = link.partition("#")
                target = (p.parent / unquote(name)).resolve() if name else p.resolve()
                if not target.is_relative_to(root.resolve()) or not target.exists():
                    errors.append(f"{path}:{number}: missing or out-of-root link: {link}")
                elif fragment and target.suffix == ".md" and unquote(fragment).lower() not in anchors(target.read_text(encoding="utf-8")):
                    errors.append(f"{path}:{number}: unknown heading: {link}")
    index = (root/"docs/INDEX.md").read_text(encoding="utf-8")
    if render_index(mapping) not in index or index.count("<!-- BEGIN SSOT INDEX") != 1:
        errors.append("INDEX generated table differs from SSOT_MAP.json")
    # These are source facts, never a claim about installed/live state.
    package = tomllib.loads((root/"pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    versions = [package, json.loads((root/"dashboard/ui/package.json").read_text())["version"],
                json.loads((root/"dashboard/ui/package-lock.json").read_text())["version"],
                json.loads((root/"release_manifest.json").read_text())["version"].removeprefix("v")]
    tree = ast.parse((root/"src/forex_ai/__init__.py").read_text())
    versions.extend(ast.literal_eval(n.value) for n in tree.body if isinstance(n,ast.Assign)
                    and any(isinstance(t,ast.Name) and t.id=="__version__" for t in n.targets))
    owner=json.loads((root/"owner_manifest.json").read_text(encoding="utf-8"))
    versions.extend(owner.get(key,"").removeprefix("v") for key in ("release_tag","backend_release","monitor_release"))
    if len(versions)!=8 or len(set(versions))!=1:
        errors.append("version metadata drift")
    for p in ("docs/CI_CD.md","docs/UPDATE_RUNBOOK.md","docs/VERSION_CONTROL.md"):
        for i,line in enumerate((root/p).read_text(encoding="utf-8").splitlines(),1):
            if re.search(r"(?:sync_version_metadata\(|git\s+push\s+origin\s+|tag_release\.py).*?v\d+\.\d+\.\d+",line):
                errors.append(f"{p}:{i}: hardcoded mutation version")
    return errors, len(docs | set(by_path))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root",type=Path,default=Path(__file__).resolve().parents[1])
    parser.add_argument("--print-index",action="store_true")
    parser.add_argument("--private",action="store_true",help="also verify local ignored control ledger structure")
    args = parser.parse_args()
    root = args.root.resolve()
    if args.print_index:
        print(render_index(json.loads((root/"docs/SSOT_MAP.json").read_text(encoding="utf-8"))))
        return 0
    errors, count = check(root)
    if args.private:
        errors.extend(check_private(root,json.loads((root/"docs/SSOT_MAP.json").read_text(encoding="utf-8"))))
    for err in errors:
        print(err,file=sys.stderr)
    print(f"SSOT structural check: {count} Markdown documents, {len(errors)} errors")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
