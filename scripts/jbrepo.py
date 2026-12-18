#!/usr/bin/env python3
"""Maintain the APT repository in this directory.

  build   Generate the static site (APT index, depictions, web pages).
  og      Draw the link-preview cards with Chrome.
  ingest  Import the .deb files of a GitHub release of a registered source.
  sync    Import missing releases from all registered sources.
  add     Import a local .deb file.

Only the Python standard library, dpkg-deb and (for ingest/sync) the gh CLI
are needed. Run from anywhere: paths are resolved from this file.
"""

from __future__ import annotations

import argparse
import base64
import bz2
import dataclasses
import datetime as dt
import gzip
import hashlib
import html
import json
import lzma
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.parse
from contextlib import contextmanager
from email.utils import formatdate
from functools import cmp_to_key
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEBS = ROOT / "debs"
PACKAGES = ROOT / "packages"
SITE = ROOT / "site"
LANGS = ("en", "ja")
OUTPUT_DIR: Path | None = None  # set by build(), for cards drawn into the output

PACKAGE_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]+$")
VERSION_RE = re.compile(r"^(?:[0-9]+:)?[0-9][A-Za-z0-9.+~-]*$")
SOURCE_RE = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")
JAILBREAK = {"iphoneos-arm64": "Rootless", "iphoneos-arm64e": "Roothide", "iphoneos-arm": "Rootful"}


class RepoError(Exception):
    pass


def log(message: str) -> None:
    print(message, file=sys.stderr)


# --------------------------------------------------------------------------
# Debian versions and control files


def _order(c: str) -> int:
    if not c or c.isdigit():
        return 0
    if c.isascii() and c.isalpha():
        return ord(c)
    if c == "~":
        return -1
    return ord(c) + 256


def _verrevcmp(a: str, b: str) -> int:
    """dpkg's verrevcmp(): compare upstream versions or revisions."""
    i = j = 0
    while i < len(a) or j < len(b):
        first_diff = 0
        while (i < len(a) and not a[i].isdigit()) or (j < len(b) and not b[j].isdigit()):
            ac = _order(a[i] if i < len(a) else "")
            bc = _order(b[j] if j < len(b) else "")
            if ac != bc:
                return ac - bc
            i += 1
            j += 1
        while i < len(a) and a[i] == "0":
            i += 1
        while j < len(b) and b[j] == "0":
            j += 1
        while i < len(a) and j < len(b) and a[i].isdigit() and b[j].isdigit():
            if not first_diff:
                first_diff = ord(a[i]) - ord(b[j])
            i += 1
            j += 1
        if i < len(a) and a[i].isdigit():
            return 1
        if j < len(b) and b[j].isdigit():
            return -1
        if first_diff:
            return first_diff
    return 0


def _split_version(v: str) -> tuple[int, str, str]:
    epoch, _, rest = v.partition(":") if ":" in v else ("0", "", v)
    upstream, _, revision = rest.rpartition("-") if "-" in rest else (rest, "", "")
    return int(epoch or 0), upstream, revision


def compare_versions(a: str, b: str) -> int:
    ea, ua, ra = _split_version(a)
    eb, ub, rb = _split_version(b)
    if ea != eb:
        return ea - eb
    return _verrevcmp(ua, ub) or _verrevcmp(ra, rb)


version_key = cmp_to_key(compare_versions)


def parse_control(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    key = None
    for line in text.splitlines():
        if line[:1] in (" ", "\t") and key:
            fields[key] += "\n" + line
        elif line.strip():
            name, sep, value = line.partition(":")
            if not sep:
                raise RepoError(f"bad control line: {line!r}")
            key = name.strip()
            fields[key] = value.strip()
    return fields


def read_control(deb: Path) -> dict[str, str]:
    result = subprocess.run(["dpkg-deb", "-f", str(deb)], capture_output=True, text=True)
    if result.returncode:
        raise RepoError(f"{deb.name}: not a readable .deb: {result.stderr.strip()}")
    control = parse_control(result.stdout)
    for field in ("Package", "Version", "Architecture"):
        if not control.get(field):
            raise RepoError(f"{deb.name}: control has no {field}")
    return control


def deb_filename(control: dict[str, str]) -> str:
    version = control["Version"].split(":", 1)[-1]
    return f"{control['Package']}_{version}_{control['Architecture']}.deb"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# --------------------------------------------------------------------------
# Configuration


def load_toml(path: Path) -> dict:
    with path.open("rb") as f:
        return tomllib.load(f)


def load_repo() -> dict:
    repo = load_toml(ROOT / "repo.toml")
    repo["url"] = repo["url"].rstrip("/") + "/"
    return repo


def load_packages() -> dict[str, dict]:
    metas = {}
    for path in sorted(PACKAGES.glob("*/package.toml")):
        meta = load_toml(path)
        pid = path.parent.name
        source = meta.get("source")
        if source and not SOURCE_RE.match(source):
            raise RepoError(f"{path}: bad source {source!r}")
        metas[pid] = meta
    return metas


def release_records(pid: str) -> dict[str, dict]:
    records = {}
    for path in (PACKAGES / pid / "releases").glob("*.json"):
        record = json.loads(path.read_text())
        records[record["version"]] = record
    return records


def record_path(pid: str, version: str) -> Path:
    return PACKAGES / pid / "releases" / f"{version.replace(':', '%3a')}.json"


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


# --------------------------------------------------------------------------
# Importing packages


def gh(*args: str, binary: bool = False) -> str | bytes | None:
    """Run gh; None on HTTP 404."""
    result = subprocess.run(["gh", *args], capture_output=True, text=not binary)
    if result.returncode:
        stderr = result.stderr if isinstance(result.stderr, str) else result.stderr.decode(errors="replace")
        if "HTTP 404" in stderr:
            return None
        raise RepoError(f"gh {' '.join(args)}: {stderr.strip()}")
    return result.stdout


def gh_json(path: str):
    out = gh("api", path)
    return None if out is None else json.loads(out)


def changelog_section(text: str, version: str) -> str | None:
    """The body of the "## <version>" section of a changelog."""
    heading = re.compile(r"^##\s+\[?v?" + re.escape(version) + r"\]?(?:\s|$|[(:])")
    body: list[str] | None = None
    for line in text.splitlines():
        if re.match(r"^#{1,2}\s", line):
            if body is not None:
                break
            if heading.match(line):
                body = []
        elif body is not None:
            body.append(line)
    if body is None:
        return None
    return "\n".join(body).strip() or None


def release_notes(source: str, tag: str, version: str, meta: dict, body: str) -> dict[str, str]:
    notes = {}
    for lang, path in (meta.get("changelog") or {}).items():
        quoted = urllib.parse.quote(path)
        text = gh("api", "-H", "Accept: application/vnd.github.raw+json",
                  f"repos/{source}/contents/{quoted}?ref={urllib.parse.quote(tag)}")
        section = changelog_section(text, version) if text else None
        if section:
            notes[lang] = section
        else:
            log(f"::warning::{source}@{tag}: no '## {version}' section in {path}")
    body = re.sub(r"(?m)^\*\*Full Changelog\*\*:.*$", "", body).strip()
    if "en" not in notes and body:
        notes["en"] = body
    return notes


def place_deb(deb: Path, repo: dict, metas: dict[str, dict], force: bool,
              source: str | None = None) -> tuple[dict[str, str], dict, bool] | None:
    """Copy a verified .deb into debs/. None when its package is not ours."""
    control = read_control(deb)
    pid, version, arch = control["Package"], control["Version"], control["Architecture"]
    if not PACKAGE_RE.match(pid) or not VERSION_RE.match(version):
        raise RepoError(f"{deb.name}: bad Package or Version: {pid} {version}")
    meta = metas.get(pid)
    if meta is None:
        log(f"::notice::{deb.name}: {pid} has no packages/{pid}/package.toml; skipped")
        return None
    if source is not None and meta.get("source") != source:
        log(f"::notice::{deb.name}: {pid} is not published from {source}; skipped")
        return None
    if arch not in repo["architectures"]:
        raise RepoError(f"{deb.name}: architecture {arch} is not accepted (repo.toml)")
    digest = sha256_file(deb)
    target = DEBS / pid / deb_filename(control)
    # The history survives pruning and still pins the original bytes.
    history = record_path(pid, version)
    if history.exists() and not force:
        previous = json.loads(history.read_text()).get("files", {}).get(arch)
        if previous is not None and previous["sha256"] != digest:
            raise RepoError(f"{pid} {version} ({arch}): published sha256 differs")
    if target.exists():
        if sha256_file(target) == digest:
            log(f"{target.relative_to(ROOT)} already published")
            return control, {"filename": target.relative_to(ROOT).as_posix(), "sha256": digest,
                             "size": deb.stat().st_size}, False
        if not force:
            raise RepoError(f"{target.relative_to(ROOT)} exists with different contents. "
                            "A published version must not change; bump the version or pass --force.")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(deb, target)
    log(f"added {target.relative_to(ROOT)}")
    return control, {"filename": target.relative_to(ROOT).as_posix(), "sha256": digest,
                     "size": deb.stat().st_size}, True


def record_release(pid: str, version: str, arch: str, file_info: dict, extra: dict) -> None:
    path = record_path(pid, version)
    record = json.loads(path.read_text()) if path.exists() else {"version": version}
    for key, value in extra.items():
        if value:
            record[key] = value
    record.setdefault("files", {})[arch] = file_info
    write_json(path, record)


def prune(pid: str, keep: int) -> list[str]:
    if keep <= 0:
        return []
    by_arch: dict[str, list[tuple[str, Path]]] = {}
    for deb in (DEBS / pid).glob("*.deb"):
        control = read_control(deb)
        by_arch.setdefault(control["Architecture"], []).append((control["Version"], deb))
    removed = []
    for debs in by_arch.values():
        debs.sort(key=lambda item: version_key(item[0]), reverse=True)
        for _, deb in debs[keep:]:
            deb.unlink()
            removed.append(deb.name)
            log(f"removed {deb.relative_to(ROOT)} (keep_versions = {keep})")
    return removed


def ingest(source: str, tag: str | None, force: bool = False) -> list[str]:
    """Import a release; returns one summary line per changed file."""
    if not SOURCE_RE.match(source):
        raise RepoError(f"bad source repository {source!r}")
    repo, metas = load_repo(), load_packages()
    ours = {pid: meta for pid, meta in metas.items() if meta.get("source") == source}
    if not ours:
        raise RepoError(f"no packages/*/package.toml has source = \"{source}\"")
    path = f"repos/{source}/releases/" + (f"tags/{urllib.parse.quote(tag, safe='')}" if tag else "latest")
    release = gh_json(path)
    if release is None:
        raise RepoError(f"{source}: release {tag or 'latest'} not found")
    if tag and release["tag_name"] != tag:
        raise RepoError(f"{source}: unexpected release tag")
    tag = release["tag_name"]
    if release.get("draft"):
        raise RepoError(f"{source}@{tag} is a draft")
    if release.get("prerelease") and not any(m.get("prerelease") for m in ours.values()):
        log(f"::notice::{source}@{tag} is a prerelease; skipped (set prerelease = true to accept)")
        return []
    if release.get("prerelease"):
        metas = {pid: m for pid, m in ours.items() if m.get("prerelease")}
    assets = {a["name"]: a for a in release.get("assets", [])}
    debs = [a for name, a in assets.items() if name.endswith(".deb")]
    if not debs:
        raise RepoError(f"{source}@{tag} has no .deb asset")

    changes: list[str] = []
    placed: dict[str, dict[str, str]] = {}
    with tempfile.TemporaryDirectory(prefix="jbrepo-") as tmp:
        patterns = [p for a in debs for p in ("-p", a["name"])]
        sidecars = [p for a in debs if a["name"] + ".sha256" in assets for p in ("-p", a["name"] + ".sha256")]
        gh("release", "download", tag, "-R", source, "-D", tmp, *patterns, *sidecars)
        for asset in debs:
            deb = Path(tmp) / asset["name"]
            digest = sha256_file(deb)
            expected = []
            if (asset.get("digest") or "").startswith("sha256:"):
                expected.append(asset["digest"].split(":", 1)[1])
            sidecar = Path(tmp) / (asset["name"] + ".sha256")
            if sidecar.name in assets:
                fields = sidecar.read_text().split() if sidecar.is_file() else []
                if not fields:
                    raise RepoError(f"{source}@{tag}: missing or empty {sidecar.name}")
                expected.append(fields[0])
            if any(e.lower() != digest for e in expected):
                raise RepoError(f"{source}@{tag}: {asset['name']} does not match its sha256")
            result = place_deb(deb, repo, metas, force, source=source)
            if result is None:
                continue
            control, file_info, changed = result
            pid = control["Package"]
            placed[pid] = control
            if control["Version"].split(":", 1)[-1] not in (tag, tag.removeprefix("v")):
                log(f"::warning::{asset['name']}: version {control['Version']} differs from tag {tag}")
            extra = {"source": source, "tag": tag, "url": release.get("html_url"),
                     "date": release.get("published_at")}
            if not record_path(pid, control["Version"]).exists() or changed:
                extra["notes"] = release_notes(source, tag, control["Version"], metas[pid], release.get("body") or "")
            record_release(pid, control["Version"], control["Architecture"], file_info, extra)
            if changed:
                changes.append(f"{pid} {control['Version']} ({control['Architecture']}) from {source}@{tag}")
    if not placed:
        raise RepoError(f"{source}@{tag}: no .deb belongs to a package registered for this source")
    for pid in placed:
        changes += [f"remove {name}" for name in prune(pid, int(repo.get("keep_versions", 0)))]
    return changes


@contextmanager
def release_transaction(pids: list[str]):
    """Undo changes to this source, including pruning, before continuing sync."""
    tmp = Path(tempfile.mkdtemp(dir=ROOT, prefix=".sync-"))
    preserve = False
    try:
        paths = []
        for pid in pids:
            for path in (DEBS / pid, PACKAGES / pid / "releases"):
                backup = tmp / path.relative_to(ROOT)
                paths.append((path, backup))
                if path.exists():
                    # Non-force imports never overwrite existing .debs.
                    shutil.copytree(path, backup, copy_function=(
                        os.link if path.parent == DEBS else shutil.copy2))
        try:
            yield
        except Exception:
            try:
                for path, backup in paths:
                    if path.exists():
                        shutil.rmtree(path)
                    if backup.exists():
                        backup.rename(path)
            except OSError as error:
                # Never let CI commit a partially restored checkout.
                preserve = True
                raise RuntimeError(f"sync rollback failed; backups in {tmp}") from error
            raise
    finally:
        if not preserve:
            shutil.rmtree(tmp)


def missing_tags(source: str, known: set[str], prerelease: bool) -> list[str]:
    tags = []
    page = 1
    while True:
        releases = gh_json(f"repos/{source}/releases?per_page=100&page={page}")
        if not isinstance(releases, list):
            raise RepoError(f"cannot list releases on page {page}")
        for release in releases:
            if release.get("draft") or (release.get("prerelease") and not prerelease):
                continue
            tag = release["tag_name"]
            if not isinstance(tag, str) or not tag:
                raise RepoError("invalid release tag")
            if tag not in known:
                tags.append(tag)
                known.add(tag)
        if len(releases) < 100:
            return tags
        page += 1


def sync() -> tuple[list[str], list[str]]:
    packages = load_packages()
    sources = sorted({m["source"] for m in packages.values() if m.get("source")})
    changes, failures = [], []
    for source in sources:
        pids = [pid for pid, m in packages.items() if m.get("source") == source]
        known = {r["tag"] for pid in pids for r in release_records(pid).values()
                 if r.get("source") == source and r.get("tag")}
        try:
            tags = missing_tags(source, known, any(packages[p].get("prerelease") for p in pids))
        except (RepoError, ValueError, KeyError, TypeError, AttributeError) as error:
            log(f"::error::{source}: {error}")
            failures.append(source)
            continue
        for tag in reversed(tags):
            try:
                with release_transaction(pids):
                    imported = ingest(source, tag)
                changes.extend(imported)
            except (RepoError, ValueError, KeyError, TypeError, AttributeError, FileNotFoundError) as error:
                log(f"::error::{source}@{tag}: {error}")
                failures.append(f"{source}@{tag}")
    return changes, failures


def add_local(deb: Path, notes: str | None, force: bool) -> list[str]:
    repo, metas = load_repo(), load_packages()
    result = place_deb(deb, repo, metas, force)
    if result is None:
        raise RepoError(f"{deb.name}: register the package in packages/<id>/package.toml first")
    control, file_info, changed = result
    extra = {"date": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
    if notes:
        extra["notes"] = {"en": notes}
    record_release(control["Package"], control["Version"], control["Architecture"], file_info, extra)
    changes = [f"{control['Package']} {control['Version']} ({control['Architecture']})"] if changed else []
    return changes + [f"remove {n}" for n in prune(control["Package"], int(repo.get("keep_versions", 0)))]


# --------------------------------------------------------------------------
# Markdown (small, safe subset used by release notes and descriptions)


def _emphasis(s: str) -> str:
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    return re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<em>\1</em>", s)


_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)|(https?://[^\s<>()\"]*[^\s<>()\".,;:!?])")


def _inline_text(s: str) -> str:
    out, pos = [], 0
    for m in _LINK.finditer(s):
        out.append(_emphasis(html.escape(s[pos:m.start()], quote=False)))
        if m.group(1) is not None:
            label = _emphasis(html.escape(m.group(1), quote=False))
            url = m.group(2)
            out.append(f'<a href="{html.escape(url)}">{label}</a>' if url.startswith(("https://", "http://")) else label)
        else:
            out.append(f'<a href="{html.escape(m.group(3))}">{html.escape(m.group(3))}</a>')
        pos = m.end()
    out.append(_emphasis(html.escape(s[pos:], quote=False)))
    return "".join(out)


def inline_md(s: str) -> str:
    parts = re.split(r"(`[^`]+`)", s)
    return "".join(f"<code>{html.escape(p[1:-1])}</code>" if p.startswith("`") and p.endswith("`") and len(p) > 1
                   else _inline_text(p) for p in parts)


def markdown(md: str, heading_base: int = 3) -> str:
    out: list[str] = []
    para: list[str] = []
    items: list[str] = []
    list_tag = None
    blank = False
    code: list[str] | None = None

    def flush_para():
        if para:
            out.append("<p>" + inline_md(" ".join(para)) + "</p>")
            para.clear()

    def flush_list():
        nonlocal list_tag
        if items:
            out.append(f"<{list_tag}>" + "".join(f"<li>{inline_md(i)}</li>" for i in items) + f"</{list_tag}>")
            items.clear()
        list_tag = None

    for line in md.replace("\r\n", "\n").split("\n"):
        if code is not None:
            if line.strip().startswith("```"):
                out.append("<pre><code>" + html.escape("\n".join(code)) + "</code></pre>")
                code = None
            else:
                code.append(line)
            continue
        if line.strip().startswith("```"):
            flush_para(); flush_list()
            code = []
            continue
        heading = re.match(r"^(#{1,6})\s+(.*?)\s*#*\s*$", line)
        item = re.match(r"^\s{0,3}([-*+]|\d+[.)])\s+(.*)$", line)
        if heading:
            flush_para(); flush_list()
            level = min(len(heading.group(1)) + heading_base - 1, 6)
            out.append(f"<h{level}>{inline_md(heading.group(2))}</h{level}>")
        elif item:
            flush_para()
            tag = "ol" if item.group(1)[0].isdigit() else "ul"
            if tag != list_tag:
                flush_list()
                list_tag = tag
            items.append(item.group(2).strip())
        elif not line.strip():
            flush_para()
            blank = True
            continue
        elif items and (line.startswith((" ", "\t")) or not blank):
            items[-1] += " " + line.strip()
        else:
            flush_list()
            para.append(line.strip())
        blank = False
    if code is not None:
        out.append("<pre><code>" + html.escape("\n".join(code)) + "</code></pre>")
    flush_para(); flush_list()
    return "\n".join(out)


# --------------------------------------------------------------------------
# Site generation


@dataclasses.dataclass
class Deb:
    path: Path
    control: dict[str, str]
    size: int
    md5: str
    sha1: str
    sha256: str

    @property
    def filename(self) -> str:
        return self.path.relative_to(ROOT).as_posix()


@dataclasses.dataclass
class Package:
    pid: str
    meta: dict
    debs: list[Deb]  # newest first
    records: dict[str, dict]

    @property
    def latest(self) -> Deb:
        return self.debs[0]

    @property
    def name(self) -> str:
        return self.latest.control.get("Name") or self.meta.get("name") or self.pid

    def text(self, lang: str, key: str) -> str:
        value = (self.meta.get(lang) or {}).get(key) or (self.meta.get("en") or {}).get(key)
        if value:
            return value
        if key == "tagline":
            return self.latest.control.get("Description", "").split("\n")[0]
        return ""

    def has(self, key: str) -> bool:
        return bool(self.meta.get(key)) and (PACKAGES / self.pid / self.meta[key]).is_file()

    def versions(self) -> list[str]:
        seen = []
        for deb in self.debs:
            if deb.control["Version"] not in seen:
                seen.append(deb.control["Version"])
        for version in sorted(self.records, key=version_key, reverse=True):
            if version not in seen:
                seen.append(version)
        return sorted(seen, key=version_key, reverse=True)

    def date(self, version: str) -> str:
        return (self.records.get(version, {}).get("date") or "")[:10]

    def notes(self, version: str, lang: str) -> str:
        notes = self.records.get(version, {}).get("notes") or {}
        return notes.get(lang) or notes.get("en") or ""


def collect() -> tuple[dict, list[Package]]:
    repo, metas = load_repo(), load_packages()
    grouped: dict[str, list[Deb]] = {}
    for path in sorted(DEBS.glob("*/*.deb")):
        control = read_control(path)
        if control["Package"] != path.parent.name:
            raise RepoError(f"{path.relative_to(ROOT)}: Package is {control['Package']}")
        data = path.read_bytes()
        grouped.setdefault(control["Package"], []).append(Deb(
            path, control, len(data), hashlib.md5(data).hexdigest(),
            hashlib.sha1(data).hexdigest(), hashlib.sha256(data).hexdigest()))
    packages = []
    for pid, debs in sorted(grouped.items()):
        debs.sort(key=lambda d: (version_key(d.control["Version"]), d.control["Architecture"]), reverse=True)
        packages.append(Package(pid, metas.get(pid, {}), debs, release_records(pid)))
    return repo, packages


def image_size(path: Path) -> tuple[int, int] | None:
    """Width and height of a PNG or JPEG file."""
    data = path.read_bytes()
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            length = int.from_bytes(data[i + 2:i + 4], "big")
            if marker in (0xC0, 0xC1, 0xC2):
                return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
            i += 2 + length
    return None


def screenshot_attrs(pkg: "Package", file: str) -> str:
    size = image_size(PACKAGES / pkg.pid / file)
    if not size:
        return 'class="portrait"'
    w, h = size
    return f'class="{"landscape" if w > h else "portrait"}" width="{w}" height="{h}" style="aspect-ratio: {w} / {h}"'


OG_SIZE = (1200, 630)
CHROME_CANDIDATES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
                     "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")


def find_chrome() -> str | None:
    for name in [os.environ.get("CHROME", "")] + list(CHROME_CANDIDATES):
        if name and (shutil.which(name) or Path(name).is_file()):
            return shutil.which(name) or name
    return None


def data_uri(path: Path) -> str:
    kind = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".svg": "image/svg+xml"}[path.suffix.lower()]
    return f"data:{kind};base64," + base64.b64encode(path.read_bytes()).decode()


def card_html(title: str, subtitle: str, icon: Path, tint: str, footer: str) -> str:
    """1200x630 link-preview card: icon, name, tagline and the repository URL."""
    size = max(52, min(84, int(640 / (max(len(title), 1) * 0.56))))
    squircle = data_uri(SITE / "squircle.svg")
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>
html, body {{ margin: 0; width: 1200px; height: 630px; overflow: hidden; }}
body {{ font-family: -apple-system, "SF Pro Display", "Helvetica Neue", Inter, "Noto Sans", "DejaVu Sans", sans-serif;
  background: radial-gradient(1000px 640px at 88% 0%, color-mix(in srgb, {tint} 24%, white), white 72%); }}
.card {{ position: absolute; inset: 0 0 80px; display: flex; align-items: center; gap: 64px; padding: 0 96px; }}
.shadow {{ flex: none; filter: drop-shadow(0 22px 44px rgba(0, 0, 0, 0.18)); }}
.icon {{ width: 300px; height: 300px; -webkit-mask: url("{squircle}") center / 100% 100% no-repeat;
  mask: url("{squircle}") center / 100% 100% no-repeat; }}
.icon img {{ display: block; width: 100%; height: 100%; }}
h1 {{ margin: 0; color: #000; font-size: {size}px; line-height: 1.05; font-weight: 800; letter-spacing: -0.02em; }}
p {{ margin: 22px 0 0; color: rgba(60, 60, 67, 0.78); font-size: 38px; line-height: 1.3; font-weight: 500; }}
.foot {{ position: absolute; left: 96px; bottom: 58px; display: flex; align-items: center; gap: 16px;
  color: rgba(60, 60, 67, 0.72); font-size: 30px; font-weight: 600; }}
.foot img {{ width: 46px; height: 46px; border-radius: 11px; }}
</style></head><body>
<div class="card"><div class="shadow"><div class="icon"><img src="{data_uri(icon)}" alt=""></div></div>
<div><h1>{e(title)}</h1><p>{e(subtitle)}</p></div></div>
<div class="foot"><img src="{data_uri(SITE / "CydiaIcon.png")}" alt="">{e(footer)}</div>
</body></html>"""


def render_card(html_text: str, out: Path, chrome: str) -> bool:
    with tempfile.TemporaryDirectory(prefix="jbrepo-og-") as tmp:
        page = Path(tmp) / "card.html"
        page.write_text(html_text)
        shot = Path(tmp) / "card.png"
        subprocess.run([chrome, "--headless", "--disable-gpu", "--hide-scrollbars", "--force-device-scale-factor=1",
                        f"--user-data-dir={tmp}/profile", f"--window-size={OG_SIZE[0]},{OG_SIZE[1]}",
                        f"--screenshot={shot}", page.as_uri()], capture_output=True, timeout=120)
        if not shot.is_file() or image_size(shot) != OG_SIZE:
            return False
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(shot, out)
    return True


def repo_card(repo: dict) -> str:
    host = urllib.parse.urlsplit(repo["url"]).netloc
    return card_html(repo["name"], (repo.get("en") or {}).get("description", ""), SITE / "CydiaIcon.png",
                     repo.get("tint") or "#007aff", host)


def package_card(repo: dict, pkg: "Package") -> str | None:
    if not pkg.has("icon"):
        return None
    host = urllib.parse.urlsplit(repo["url"]).netloc
    return card_html(pkg.name, pkg.text("en", "tagline"), PACKAGES / pkg.pid / pkg.meta["icon"],
                     pkg.meta.get("tint") or repo.get("tint") or "#007aff", host)


def make_cards(force: bool) -> list[str]:
    """Write packages/<id>/og.png and site/og.png for link previews."""
    chrome = find_chrome()
    if not chrome:
        raise RepoError("Chrome or Chromium is needed to draw the preview cards (set CHROME to its path)")
    repo, packages = collect()
    jobs = [(SITE / "og.png", repo_card(repo))]
    jobs += [(PACKAGES / pkg.pid / "og.png", package_card(repo, pkg)) for pkg in packages]
    made = []
    for out, html_text in jobs:
        if html_text is None or (out.exists() and not force):
            continue
        if not render_card(html_text, out, chrome):
            raise RepoError(f"could not draw {out.relative_to(ROOT)}")
        made.append(out.relative_to(ROOT).as_posix())
        log(f"drew {out.relative_to(ROOT)}")
    return made


def og_meta(url: str, site_name: str, title: str, description: str, image: str | None,
            size: tuple[int, int] | None, alt: str) -> str:
    """Open Graph and Twitter tags, so links unfurl with a picture in Discord, X and others."""
    tags = [
        f'<link rel="canonical" href="{e(url)}">',
        '<meta property="og:type" content="website">',
        f'<meta property="og:site_name" content="{e(site_name)}">',
        f'<meta property="og:title" content="{e(title)}">',
        f'<meta property="og:description" content="{e(description)}">',
        f'<meta property="og:url" content="{e(url)}">',
    ]
    large = bool(size and size[0] >= 600 and size[0] > size[1])
    if image:
        tags.append(f'<meta property="og:image" content="{e(image)}">')
        if size:
            tags += [f'<meta property="og:image:width" content="{size[0]}">',
                     f'<meta property="og:image:height" content="{size[1]}">']
        tags.append(f'<meta property="og:image:alt" content="{e(alt)}">')
    tags.append(f'<meta name="twitter:card" content="{"summary_large_image" if large else "summary"}">')
    return "\n".join(tags) + "\n"


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1000 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return ""


def compatibility(pkg: Package, lang: str) -> str:
    custom = (pkg.meta.get(lang) or {}).get("compatibility") or (pkg.meta.get("en") or {}).get("compatibility")
    if custom:
        return custom
    lo = hi = None
    for m in re.finditer(r"firmware\s*\(\s*(>=|<<|<=)\s*([0-9.]+)\s*\)", pkg.latest.control.get("Depends", "")):
        if m.group(1) == ">=":
            lo = m.group(2)
        else:
            hi = (m.group(1), m.group(2))
    if lo and hi:
        if hi[0] == "<=":
            return f"iOS {lo} – {hi[1]}"
        return f"iOS {lo}+ (< {hi[1]})" if lang == "en" else f"iOS {lo} 以上 {hi[1]} 未満"
    if lo:
        return f"iOS {lo}+" if lang == "en" else f"iOS {lo} 以降"
    if hi:
        return f"iOS < {hi[1]}" if lang == "en" else f"iOS {hi[1]} 未満"
    return ""


def latest_archs(pkg: Package) -> list[str]:
    return sorted({d.control["Architecture"] for d in pkg.debs if d.control["Version"] == pkg.latest.control["Version"]})


def jailbreak(pkg: Package) -> str:
    return ", ".join(f"{JAILBREAK.get(a, a)} ({a})" for a in latest_archs(pkg))


def jailbreak_short(pkg: Package) -> str:
    return " / ".join(JAILBREAK.get(a, a) for a in latest_archs(pkg))


def url_of(repo: dict, *parts: str) -> str:
    return repo["url"] + "/".join(urllib.parse.quote(p) for p in parts)


def i18n(en: str, ja: str, tag: str = "span") -> str:
    """Both languages in the markup; CSS shows the active one."""
    if en == ja:
        return en
    return f'<{tag} class="i-en" lang="en">{en}</{tag}><{tag} class="i-ja" lang="ja">{ja}</{tag}>'


def e(s: str) -> str:
    return html.escape(s)


HEAD = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{title}</title>
<meta name="description" content="{description}">
{meta}<meta name="theme-color" content="#ffffff" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#000000" media="(prefers-color-scheme: dark)">
<link rel="icon" href="{root}favicon.png" type="image/png">
<link rel="apple-touch-icon" href="{root}apple-touch-icon.png">
<link rel="stylesheet" href="{root}style.css">
<script>
(function () {{
  var d = document.documentElement, l;
  var q = /[?&]lang=(en|ja)(?:&|$)/.exec(location.search);
  try {{ l = q ? q[1] : localStorage.getItem("lang"); }} catch (e) {{}}
  if (l !== "en" && l !== "ja") {{
    l = ((navigator.languages && navigator.languages[0]) || navigator.language || "en").toLowerCase().indexOf("ja") === 0 ? "ja" : "en";
  }}
  d.setAttribute("data-lang", l); d.lang = l; d.classList.add("js");
}})();
</script>
<script src="{root}app.js" defer></script>
</head>
<body class="{body_class}"{body_style}>
"""

# SF Symbols-like glyphs, drawn inline so they follow the text color.
SYM_CHEVRON = ('<svg class="sym chevron" viewBox="0 0 8 14" aria-hidden="true"><path d="M1.6 1.6 6.4 7l-4.8 5.4" '
               'fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>')
SYM_CHEVRON_DOWN = ('<svg class="sym chevron-down" viewBox="0 0 14 8" aria-hidden="true"><path d="M1.5 1.5 7 6.5l5.5-5" '
                    'fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>')
SYM_BACK = ('<svg class="sym back" viewBox="0 0 12 20" aria-hidden="true"><path d="M10 2 2 10l8 8" fill="none" '
            'stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/></svg>')
SYM_EXTERNAL = ('<svg class="sym external" viewBox="0 0 14 14" aria-hidden="true"><path d="M4.5 2.5h7v7M11.2 2.8 2.6 11.4" '
                'fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>')
SYM_PERSON = ('<svg class="sym glyph" viewBox="0 0 26 26" aria-hidden="true"><rect x="1.5" y="1.5" width="23" height="23" rx="5" '
              'fill="none" stroke="currentColor" stroke-width="2"/><circle cx="13" cy="10.5" r="3.6" fill="currentColor"/>'
              '<path d="M6.5 20.5c.9-3.3 3.4-5 6.5-5s5.6 1.7 6.5 5" fill="currentColor"/></svg>')
SYM_CATEGORY = ('<svg class="sym glyph" viewBox="0 0 26 26" aria-hidden="true"><g fill="none" stroke="currentColor" '
                'stroke-width="2"><rect x="2" y="2" width="9.5" height="9.5" rx="2.6"/><rect x="14.5" y="2" width="9.5" '
                'height="9.5" rx="2.6"/><rect x="2" y="14.5" width="9.5" height="9.5" rx="2.6"/><rect x="14.5" y="14.5" '
                'width="9.5" height="9.5" rx="2.6"/></g></svg>')
SYM_PHONE = ('<svg class="sym phone" viewBox="0 0 14 22" aria-hidden="true"><rect x="1" y="1" width="12" height="20" rx="2.6" '
             'fill="none" stroke="currentColor" stroke-width="1.6"/><path d="M5.2 3.2h3.6" stroke="currentColor" '
             'stroke-width="1.6" stroke-linecap="round"/></svg>')

SEGMENTED = """<div class="segmented glass" role="group" aria-label="Language">
        <button type="button" data-set-lang="en">EN</button><button type="button" data-set-lang="ja">日本語</button>
      </div>"""


def navbar(leading: str = "", title: str = "", trailing: str = "") -> str:
    return f"""<header class="navbar">
  <div class="navbar-inner">
    <div class="navbar-leading">{leading}</div>
    <div class="navbar-title" aria-hidden="true">{title}</div>
    <div class="navbar-trailing">
      {SEGMENTED}
      {trailing}
    </div>
  </div>
</header>
"""


def app_icon(src: str, size: int, cls: str = "") -> str:
    return (f'<span class="app-icon {cls}" style="--size: {size}px"><img src="{e(src)}" alt="" '
            f'width="{size}" height="{size}" loading="lazy"></span>')


def package_icon(pkg: Package, prefix: str, size: int) -> str:
    if pkg.has("icon"):
        return app_icon(prefix + pkg.meta["icon"], size)
    return f'<span class="app-icon placeholder" style="--size: {size}px"></span>'


SYM_COPY = ('<svg class="sym copy" viewBox="0 0 22 22" aria-hidden="true"><g fill="none" stroke="currentColor" '
            'stroke-width="1.8"><rect x="7" y="7" width="12.5" height="12.5" rx="3"/><path d="M15 4.6A2.8 2.8 0 0 0 '
            '12.3 2.5H5.3A2.8 2.8 0 0 0 2.5 5.3v7A2.8 2.8 0 0 0 4.6 15"/></g></svg>')


def manager_icon(root: str, name: str) -> str:
    """App icon of Sileo or Zebra (site/icons/)."""
    return f'<img class="manager-icon" src="{root}icons/{name}.png" alt="" width="22" height="22">'


def install_button(pkg: Package, root: str, cls: str = "gray") -> str:
    return (f'<a class="capsule with-icon {cls}" href="sileo://package/{e(pkg.pid)}">{manager_icon(root, "sileo")}'
            f'{i18n("Install", "インストール")}</a>')


def split_button(menu_id: str, href: str, label: str, root: str, items: list) -> str:
    """A filled capsule for the main action, with a pull-down for the others."""
    rows = []
    for item in items:
        if item is None:
            rows.append('<div class="menu-separator" role="separator"></div>')
            continue
        label_html, target, icon = item
        if target.startswith("copy:"):
            text = target.removeprefix("copy:")
            rows.append(f'<button type="button" class="menu-item" role="menuitem" data-copy="{e(text)}">'
                        f'<span><span class="copy-idle">{label_html}</span><span class="copy-done">'
                        f'{i18n("Copied", "コピーしました")}</span></span>{icon}</button>')
        else:
            rows.append(f'<a class="menu-item" role="menuitem" href="{e(target)}"><span>{label_html}</span>{icon}</a>')
    return f"""<div class="split" data-menu>
          <a class="split-main" href="{e(href)}">{manager_icon(root, "sileo")}<span>{label}</span></a>
          <button type="button" class="split-toggle" aria-haspopup="menu" aria-expanded="false" aria-controls="{menu_id}">
            <span class="visually-hidden">{i18n("More options", "その他の操作")}</span>{SYM_CHEVRON_DOWN}
          </button>
          <div class="menu" id="{menu_id}" role="menu">{''.join(rows)}</div>
        </div>"""


def app_rows(packages: list[Package], prefix: str) -> str:
    """App Store style rows: icon, name, subtitle and an install button."""
    rows = []
    for pkg in packages:
        rows.append(f"""<li class="app-row">
          <a class="app-row-link" href="{prefix}depictions/{e(pkg.pid)}/">
            {package_icon(pkg, f"{prefix}depictions/{pkg.pid}/", 64)}
            <span class="app-row-text">
              <span class="app-row-title">{e(pkg.name)}</span>
              <span class="app-row-subtitle">{i18n(e(pkg.text('en', 'tagline')), e(pkg.text('ja', 'tagline')))}</span>
            </span>
          </a>
          {install_button(pkg, prefix)}
        </li>""")
    return f'<ul class="app-list">{"".join(rows)}</ul>'


def render_index(repo: dict, packages: list[Package]) -> str:
    url = repo["url"]
    desc = {lang: (repo.get(lang) or {}).get("description", "") for lang in LANGS}
    by_date = sorted(packages, key=lambda p: p.date(p.latest.control["Version"]), reverse=True)
    by_name = sorted(packages, key=lambda p: p.name.lower())
    shelves = ""
    if packages:
        shelves = f"""<section class="section shelf">
    <h2 class="section-title">{i18n("Latest Releases", "最新リリース")}</h2>
    {app_rows(by_date[:3], "")}
  </section>
  <section class="section shelf">
    <h2 class="section-title">{i18n("Packages", "パッケージ")}</h2>
    {app_rows(by_name, "")}
  </section>"""
    else:
        shelves = f'<p class="empty">{i18n("No packages yet.", "まだパッケージはありません。")}</p>'
    github = repo.get("github")
    links = [f'<a href="https://github.com/{e(github)}">GitHub</a>'] if github else []
    links += ['<a href="Packages">Packages</a>', '<a href="Release">Release</a>']
    title = app_icon("CydiaIcon.png", 36)
    if (SITE / "og.png").is_file():
        image, image_size_ = url + "og.png", image_size(SITE / "og.png")
    else:
        image, image_size_ = url + "CydiaIcon.png", image_size(SITE / "CydiaIcon.png")
    meta = og_meta(url, repo["name"], repo["name"], " / ".join(d for d in (desc["en"], desc["ja"]) if d),
                   image, image_size_, repo["name"])
    return HEAD.format(title=e(repo["name"]), description=e(desc["en"]), meta=meta, root="", body_class="home",
                       body_style="") + navbar(title=title) + f"""<main class="content">
  <header class="product">
    {app_icon("CydiaIcon.png", 118)}
    <div class="product-text">
      <h1 data-large-title>{e(repo['name'])}</h1>
      <p class="subtitle">{i18n(e(desc['en']), e(desc['ja']))}</p>
      <div class="product-actions">
        {split_button("source-menu", f"sileo://source/{url}", i18n("Add to Sileo", "Sileo に追加"), "", [
            (i18n("Add to Zebra", "Zebra に追加"), f"zbra://sources/add/{url}", manager_icon("", "zebra")),
            None,
            (i18n("Copy URL", "URL をコピー"), f"copy:{url}", SYM_COPY),
        ])}
      </div>
    </div>
  </header>
  <div class="notice">
    <p class="notice-text" translate="no">{e(url)}</p>
    <button type="button" class="notice-link" data-copy="{e(url)}">
      <span class="copy-idle">{i18n("Copy URL", "URL をコピー")}</span><span class="copy-done">{i18n("Copied", "コピーしました")}</span>
    </button>
  </div>
  {shelves}
</main>
<footer class="footer">
  <p>{i18n("Packages are built by GitHub Actions from public repositories.",
           "パッケージは公開リポジトリのソースから GitHub Actions でビルドしています。")}</p>
  <p class="footer-links">{' · '.join(links)}</p>
  <p class="live" aria-live="polite"></p>
</footer>
</body>
</html>
"""


def dependencies(pkg: Package) -> str:
    deps = [d.strip() for d in pkg.latest.control.get("Depends", "").split(",") if d.strip()]
    return ", ".join(re.sub(r"\s+", " ", d) for d in deps if not d.startswith("firmware"))


def clamp(content: str, lines: int = 3) -> str:
    """Text cut after a few lines with a "more" button, like the App Store."""
    return (f'<div class="clamp" style="--lines: {lines}">{content}'
            f'<button type="button" class="more" hidden>{i18n("more", "さらに表示")}</button></div>')


def render_depiction(repo: dict, pkg: Package, others: list[Package]) -> str:
    latest = pkg.latest
    version = latest.control["Version"]
    tint = pkg.meta.get("tint") or repo.get("tint") or "#007aff"
    source = pkg.meta.get("source") or (pkg.records.get(version) or {}).get("source")
    date = pkg.date(version)
    size_value, _, size_unit = human_size(latest.size).partition(" ")
    author = re.sub(r"\s*<[^>]*>", "", latest.control.get("Author") or latest.control.get("Maintainer") or "")
    section = latest.control.get("Section", "")
    archs = latest_archs(pkg)

    def both(key: str) -> str:
        return i18n(e(pkg.text("en", key)), e(pkg.text("ja", key)))

    def notes_html(v: str, base: int) -> str:
        en_notes, ja_notes = pkg.notes(v, "en"), pkg.notes(v, "ja")
        if en_notes == ja_notes:
            return f'<div class="md">{markdown(en_notes, base)}</div>'
        return (f'<div class="md i-en" lang="en">{markdown(en_notes, base)}</div>'
                f'<div class="md i-ja" lang="ja">{markdown(ja_notes, base)}</div>')

    # Summary strip
    min_ios = re.search(r"firmware\s*\(\s*>=\s*([0-9.]+)\s*\)", latest.control.get("Depends", ""))
    max_ios = re.search(r"firmware\s*\(\s*(<<|<=)\s*([0-9.]+)\s*\)", latest.control.get("Depends", ""))
    compat_sub = "iOS"
    if max_ios and max_ios.group(1) == "<<":
        compat_sub = i18n(f"iOS, below {e(max_ios.group(2))}", f"iOS（{e(max_ios.group(2))} 未満）")
    elif max_ios:
        compat_sub = i18n(f"iOS, up to {e(max_ios.group(2))}", f"iOS（{e(max_ios.group(2))} まで）")
    compat_custom = (pkg.meta.get("en") or {}).get("compatibility")
    stats = [
        (i18n("Version", "バージョン"), e(version), e(date) if date else "&nbsp;"),
        (i18n("Compatibility", "互換性"),
         e(compat_custom) if compat_custom or not min_ios else e(min_ios.group(1)) + "+", compat_sub),
        (i18n("Jailbreak", "脱獄環境"), e(jailbreak_short(pkg)), e(", ".join(a.removeprefix("iphoneos-") for a in archs))),
    ]
    if section:
        stats.append((i18n("Category", "カテゴリ"), SYM_CATEGORY, e(section)))
    stats.append((i18n("Size", "サイズ"), e(size_value), e(size_unit)))
    if author:
        stats.append((i18n("Developer", "デベロッパ"), SYM_PERSON, e(author)))
    stats_html = "".join(f'<li><span class="stat-caption">{c}</span><span class="stat-value">{v}</span>'
                         f'<span class="stat-sub">{s}</span></li>' for c, v, s in stats)

    # Screenshots
    shots = []
    for lang in LANGS:
        items = (pkg.meta.get(lang) or {}).get("screenshots") or []
        if items:
            imgs = "".join(f'<li><img src="{e(s["file"])}" alt="{e(s.get("alt", ""))}" '
                           f'{screenshot_attrs(pkg, s["file"])} loading="lazy"></li>' for s in items)
            shots.append((lang, f'<ul class="carousel">{imgs}</ul>'))
    shots_html = ""
    if shots:
        shots_html = shots[0][1] if len(shots) == 1 else "".join(
            h.replace('<ul class="carousel">', f'<ul class="carousel i-{lang}" lang="{lang}">', 1) for lang, h in shots)
    device = (f'<p class="device-row">{SYM_PHONE}<span>iPhone · {i18n(e(compatibility(pkg, "en")), e(compatibility(pkg, "ja")))}'
              f' · {e(jailbreak_short(pkg))}</span></p>')

    # Description
    descriptions = [(lang, (pkg.meta.get(lang) or {}).get("description")) for lang in LANGS]
    descriptions = [(lang, text) for lang, text in descriptions if text]
    if len(descriptions) > 1:
        desc_html = "".join(f'<div class="md i-{lang}" lang="{lang}">{markdown(text)}</div>' for lang, text in descriptions)
    elif descriptions:
        desc_html = f'<div class="md">{markdown(descriptions[0][1])}</div>'
    else:
        desc_html = f'<div class="md"><p>{e(latest.control.get("Description", ""))}</p></div>'
    developer_row = ""
    if author:
        owner = source.split("/")[0] if source else ""
        tag, href = ("a", f' href="https://github.com/{e(owner)}"') if owner else ("div", "")
        developer_row = (f'<{tag} class="developer-row"{href}><span><span class="developer-name">{e(author)}</span>'
                         f'<span class="developer-caption">{i18n("Developer", "デベロッパ")}</span></span>'
                         f'{SYM_CHEVRON if owner else ""}</{tag}>')

    sections = []
    if pkg.notes(version, "en"):
        sections.append(f"""<section class="section">
    <div class="section-head">
      <h2 class="section-title">{i18n("What’s New", "新機能")}</h2>
      <a class="section-link" href="#history">{i18n("Version History", "バージョン履歴")}</a>
    </div>
    <p class="section-meta"><span>{i18n("Version " + e(version), "バージョン " + e(version))}</span>{f"<time>{e(date)}</time>" if date else ""}</p>
    {clamp(notes_html(version, 4), 4)}
  </section>""")

    compat_detail = [
        (i18n("iOS", "iOS"), i18n(e(compatibility(pkg, "en")), e(compatibility(pkg, "ja")))),
        (i18n("Jailbreak", "脱獄環境"), e(jailbreak(pkg))),
    ]
    if dependencies(pkg):
        compat_detail.append((i18n("Dependencies", "依存パッケージ"), e(dependencies(pkg))))
    compat_rows = "".join(f"<div><dt>{k}</dt><dd>{v}</dd></div>" for k, v in compat_detail)
    info = []
    if author:
        info.append(f'<li class="info-row"><span class="info-key">{i18n("Developer", "デベロッパ")}</span>'
                    f'<span class="info-value">{e(author)}</span></li>')
    info.append(f'<li class="info-row"><span class="info-key">{i18n("Size", "サイズ")}</span>'
                f'<span class="info-value">{e(human_size(latest.size))}</span></li>')
    if section:
        info.append(f'<li class="info-row"><span class="info-key">{i18n("Category", "カテゴリ")}</span>'
                    f'<span class="info-value">{e(section)}</span></li>')
    info.append(f"""<li><details class="info-details">
        <summary class="info-row"><span class="info-key">{i18n("Compatibility", "互換性")}</span>
          <span class="info-value">{i18n(e(compatibility(pkg, "en")), e(compatibility(pkg, "ja")))}{SYM_CHEVRON_DOWN}</span></summary>
        <dl class="info-more">{compat_rows}</dl>
      </details></li>""")
    info.append(f'<li class="info-row"><span class="info-key">{i18n("Version", "バージョン")}</span>'
                f'<span class="info-value">{e(version)}</span></li>')
    info.append(f'<li class="info-row"><span class="info-key">{i18n("Package ID", "パッケージ ID")}</span>'
                f'<span class="info-value" translate="no">{e(pkg.pid)}</span></li>')
    if source:
        info.append(f'<li><a class="info-row info-link" href="https://github.com/{e(source)}">'
                    f'<span>{i18n("Source Code", "ソースコード")}</span>{SYM_EXTERNAL}</a></li>')
    sections.append(f"""<section class="section">
    <h2 class="section-title">{i18n("Information", "情報")}</h2>
    <ul class="info-list">{''.join(info)}</ul>
  </section>""")

    history = []
    for v in pkg.versions()[:20]:
        if not pkg.notes(v, "en"):
            continue
        d = pkg.date(v)
        history.append(f"""<li><details class="info-details">
        <summary class="info-row"><span class="info-key version-key">{e(v)}</span>
          <span class="info-value">{e(d)}{SYM_CHEVRON_DOWN}</span></summary>
        <div class="history-notes">{notes_html(v, 4)}</div>
      </details></li>""")
    files = pkg.meta.get("changelog") or {}
    if source and files:
        first = next(iter(files.values()))
        history.append(i18n(
            f'<a class="info-row info-link" href="https://github.com/{e(source)}/blob/HEAD/{e(files.get("en", first))}">'
            f'<span>Full Changelog</span>{SYM_EXTERNAL}</a>',
            f'<a class="info-row info-link" href="https://github.com/{e(source)}/blob/HEAD/{e(files.get("ja", first))}">'
            f'<span>すべての変更履歴</span>{SYM_EXTERNAL}</a>', "li"))
    if history:
        sections.append(f"""<section class="section" id="history">
    <h2 class="section-title">{i18n("Version History", "バージョン履歴")}</h2>
    <ul class="info-list">{''.join(history)}</ul>
  </section>""")

    if others:
        sections.append(f"""<section class="section shelf">
    <a class="section-title linked" href="../../">{i18n("More from " + e(repo["name"]), e(repo["name"]) + " のその他のパッケージ")}{SYM_CHEVRON}</a>
    {app_rows(others, "../../")}
  </section>""")

    if pkg.has("banner"):
        hero = f'<div class="hero"><img src="{e(pkg.meta["banner"])}" alt=""></div>'
    else:
        hero = '<div class="hero-spacer"></div>'
    page = url_of(repo, "depictions", pkg.pid) + "/"
    image = size = None
    drawn = OUTPUT_DIR / "depictions" / pkg.pid / "og.png" if OUTPUT_DIR else None
    for candidate in ("og.png", pkg.meta.get("banner") if pkg.has("banner") else None,
                      pkg.meta.get("icon") if pkg.has("icon") else None):
        if not candidate:
            continue
        source = PACKAGES / pkg.pid / candidate
        if not source.is_file() and candidate == "og.png" and drawn and drawn.is_file():
            source = drawn
        if source.is_file():
            image, size = page + urllib.parse.quote(candidate), image_size(source)
            break
    taglines = [pkg.text("en", "tagline"), pkg.text("ja", "tagline")]
    meta = og_meta(page, repo["name"], pkg.name, " / ".join(dict.fromkeys(t for t in taglines if t)), image, size,
                   pkg.name)
    back = f'<a class="glass glass-button" href="../../" aria-label="{e(repo["name"])}">{SYM_BACK}</a>'
    return HEAD.format(title=f"{e(pkg.name)} · {e(repo['name'])}", description=e(pkg.text("en", "tagline")),
                       meta=meta, root="../../", body_class="depiction" + (" has-hero" if pkg.has("banner") else ""),
                       body_style=f' style="--tint: {e(tint)}"') \
        + navbar(back, package_icon(pkg, "", 36), install_button(pkg, "../../", "filled nav-get")) + f"""{hero}
<main class="content">
  <header class="product">
    {package_icon(pkg, "", 118)}
    <div class="product-text">
      <h1 data-large-title>{e(pkg.name)}</h1>
      <p class="subtitle">{both("tagline")}</p>
      <div class="product-actions" data-get>
        {split_button("install-menu", f"sileo://package/{pkg.pid}", i18n("Install with Sileo", "Sileo でインストール"),
                      "../../", [
            (i18n("View in Zebra", "Zebra で表示"), f"zbra://packages/{pkg.pid}", manager_icon("../../", "zebra")),
            None,
            (i18n("Add Source to Sileo", "Sileo にソースを追加"), f"sileo://source/{repo['url']}", manager_icon("../../", "sileo")),
            (i18n("Add Source to Zebra", "Zebra にソースを追加"), f"zbra://sources/add/{repo['url']}", manager_icon("../../", "zebra")),
        ])}
      </div>
    </div>
  </header>
  <div class="notice">
    <p class="notice-text">{i18n(f"Add {e(repo['name'])} to Sileo or Zebra to install this package.",
                               f"Sileo か Zebra に {e(repo['name'])} を追加すると、このパッケージをインストールできます。")}</p>
  </div>
  <ul class="stats" aria-label="Summary">{stats_html}</ul>
  <section class="media">
    {shots_html}
    {device}
  </section>
  <section class="section description">
    {clamp(desc_html, 3)}
    {developer_row}
  </section>
  {''.join(sections)}
</main>
<footer class="footer">
  <p><a href="../../">{e(repo['name'])}</a></p>
  <p translate="no">{e(repo['url'])}</p>
</footer>
</body>
</html>
"""


def sileo_depiction(repo: dict, pkg: Package) -> dict:
    version = pkg.latest.control["Version"]
    base = url_of(repo, "depictions", pkg.pid) + "/"
    source = pkg.meta.get("source") or (pkg.records.get(version) or {}).get("source")

    def screenshots(lang: str) -> list[dict]:
        items = (pkg.meta.get(lang) or {}).get("screenshots") or []
        if not items:
            return []
        size = image_size(PACKAGES / pkg.pid / items[0]["file"]) or (9, 16)
        width = 160 if size[0] <= size[1] else 300
        item_size = "{%d, %d}" % (width, round(width * size[1] / size[0]))
        return [{"class": "DepictionScreenshotsView", "itemCornerRadius": 12, "itemSize": item_size,
                 "screenshots": [{"url": base + urllib.parse.quote(s["file"]), "accessibilityText": s.get("alt", "")}
                                 for s in items]}]

    def description(lang: str) -> list[dict]:
        text = (pkg.meta.get(lang) or {}).get("description") or pkg.latest.control.get("Description", "")
        return [{"class": "DepictionMarkdownView", "markdown": text.strip(), "useSpacing": True}]

    def changelog(lang: str, limit: int) -> list[dict]:
        views = []
        for v in pkg.versions()[:limit]:
            notes = pkg.notes(v, lang)
            if not notes:
                continue
            if views:
                views.append({"class": "DepictionSeparatorView"})
            date = pkg.date(v)
            views.append({"class": "DepictionSubheaderView", "title": f"{v}  ·  {date}" if date else v,
                          "useBoldText": True, "useBottomMargin": False})
            views.append({"class": "DepictionMarkdownView", "markdown": notes, "useSpacing": True})
        return views

    def row(title: str, text: str) -> dict:
        return {"class": "DepictionTableTextView", "title": title, "text": text}

    details = description("en") + screenshots("en") + [{"class": "DepictionSeparatorView"}]
    details += [row("Version", version), row("Compatibility", compatibility(pkg, "en")),
                row("Jailbreak", jailbreak(pkg)), row("Size", human_size(pkg.latest.size))]
    if pkg.date(version):
        details.append(row("Updated", pkg.date(version)))
    if source:
        details.append({"class": "DepictionTableButtonView", "title": "Source Code",
                        "action": f"https://github.com/{source}"})
    tabs = [{"tabname": "Details", "class": "DepictionStackView", "views": details}]
    changes = changelog("en", 10)
    if changes:
        tabs.append({"tabname": "Changelog", "class": "DepictionStackView", "views": changes})
    if pkg.meta.get("ja"):
        ja = description("ja") + screenshots("ja") + [{"class": "DepictionSeparatorView"}]
        ja += [row("バージョン", version), row("互換性", compatibility(pkg, "ja"))]
        ja_changes = changelog("ja", 5)
        if ja_changes:
            ja += [{"class": "DepictionSeparatorView"},
                   {"class": "DepictionHeaderView", "title": "変更履歴", "useBoldText": True}] + ja_changes
        tabs.append({"tabname": "日本語", "class": "DepictionStackView", "views": ja})
    depiction = {"minVersion": "0.4", "class": "DepictionTabView",
                 "tintColor": pkg.meta.get("tint") or repo.get("tint") or "#007aff", "tabs": tabs}
    if pkg.has("banner"):
        depiction["headerImage"] = base + urllib.parse.quote(pkg.meta["banner"])
    return depiction


def packages_index(repo: dict, packages: list[Package]) -> str:
    stanzas = []
    for pkg in packages:
        base = url_of(repo, "depictions", pkg.pid) + "/"
        for deb in pkg.debs:
            fields = dict(deb.control)
            if pkg.has("icon"):
                fields["Icon"] = base + urllib.parse.quote(pkg.meta["icon"])
            fields.update({
                "Filename": deb.filename, "Size": str(deb.size),
                "MD5sum": deb.md5, "SHA1": deb.sha1, "SHA256": deb.sha256,
                "Depiction": base, "SileoDepiction": base + "sileo.json",
            })
            if pkg.has("banner"):
                fields["Header"] = base + urllib.parse.quote(pkg.meta["banner"])
            stanzas.append("".join(f"{k}: {v}\n" for k, v in fields.items()))
    return "\n".join(stanzas)


def compressed(data: bytes) -> dict[str, bytes]:
    out = {"Packages": data, "Packages.gz": gzip.compress(data, 9, mtime=0),
           "Packages.bz2": bz2.compress(data, 9), "Packages.xz": lzma.compress(data, preset=9)}
    try:
        from compression import zstd  # Python 3.14+
        out["Packages.zst"] = zstd.compress(data, level=19)
    except ImportError:
        if shutil.which("zstd"):
            out["Packages.zst"] = subprocess.run(["zstd", "-19", "-q", "-c"], input=data,
                                                 capture_output=True, check=True).stdout
    return out


def release_file(repo: dict, files: dict[str, bytes]) -> str:
    lines = [
        f"Origin: {repo['name']}", f"Label: {repo['name']}", "Suite: stable", "Version: 1.0",
        "Codename: ios", "Architectures: " + " ".join(sorted(repo["architectures"])), "Components: main",
        f"Description: {(repo.get('en') or {}).get('description', repo['name'])}",
        "Date: " + formatdate(usegmt=True),
    ]
    for title, algo in (("MD5Sum", hashlib.md5), ("SHA1", hashlib.sha1), ("SHA256", hashlib.sha256)):
        lines.append(f"{title}:")
        lines += [f" {algo(data).hexdigest()} {len(data):>10} {name}" for name, data in sorted(files.items())]
    return "\n".join(lines) + "\n"


def build(out: Path) -> None:
    global OUTPUT_DIR
    OUTPUT_DIR = out
    repo, packages = collect()
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(SITE, out)
    (out / ".nojekyll").write_text("")
    for pkg in packages:
        for deb in pkg.debs:
            target = out / deb.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(deb.path, target)
        dest = out / "depictions" / pkg.pid
        source_dir = PACKAGES / pkg.pid
        if source_dir.is_dir():
            shutil.copytree(source_dir, dest, ignore=shutil.ignore_patterns("*.toml", "releases"))
        dest.mkdir(parents=True, exist_ok=True)
        if not (PACKAGES / pkg.pid / "og.png").is_file() and (chrome := find_chrome()):
            card = package_card(repo, pkg)
            if card and render_card(card, dest / "og.png", chrome):
                log(f"drew {dest.relative_to(out)}/og.png")
        (dest / "index.html").write_text(render_depiction(repo, pkg, [p for p in packages if p is not pkg]))
        write_json(dest / "sileo.json", sileo_depiction(repo, pkg))

    files = compressed(packages_index(repo, packages).encode())
    for name, data in files.items():
        (out / name).write_bytes(data)
    (out / "Release").write_text(release_file(repo, files))

    banners = [{"url": url_of(repo, "depictions", p.pid, p.meta["banner"]), "title": p.name,
                "package": p.pid, "hideShadow": False}
               for p in packages if p.meta.get("featured") and p.has("banner")]
    write_json(out / "sileo-featured.json", {"class": "FeaturedBannersView", "itemSize": "{263, 148}",
                                             "itemCornerRadius": 10, "banners": banners})
    (out / "index.html").write_text(render_index(repo, packages))
    count = sum(len(p.debs) for p in packages)
    log(f"built {out} ({len(packages)} packages, {count} files)")


# --------------------------------------------------------------------------


def write_summary(path: str | None, changes: list[str]) -> None:
    for line in changes:
        print(line)
    if path:
        with open(path, "a") as f:
            f.writelines(line + "\n" for line in changes)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("build", help="generate the static site")
    p.add_argument("--out", type=Path, default=ROOT / "_site")
    p = sub.add_parser("ingest", help="import a GitHub release")
    p.add_argument("--source", required=True, help="owner/repo")
    p.add_argument("--tag", help="release tag (default: latest release)")
    p.add_argument("--force", action="store_true", help="replace a published file with the same version")
    p.add_argument("--summary", help="append one line per change to this file")
    p = sub.add_parser("sync", help="ingest new releases of every registered source")
    p.add_argument("--summary")
    p = sub.add_parser("og", help="draw the link-preview cards (packages/<id>/og.png, site/og.png)")
    p.add_argument("--force", action="store_true", help="redraw existing cards")
    p = sub.add_parser("add", help="import a local .deb")
    p.add_argument("deb", type=Path)
    p.add_argument("--notes", help="release notes (markdown)")
    p.add_argument("--force", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "build":
            build(args.out.resolve())
        elif args.command == "ingest":
            write_summary(args.summary, ingest(args.source, args.tag or None, args.force))
        elif args.command == "sync":
            changes, failures = sync()
            write_summary(args.summary, changes)
            if failures:
                log("::error::sync failed for " + ", ".join(failures))
                return 3  # Only completed releases remain. CI can commit and report separately.
        elif args.command == "og":
            write_summary(None, make_cards(args.force))
        elif args.command == "add":
            write_summary(None, add_local(args.deb.resolve(), args.notes, args.force))
    except RepoError as error:
        log(f"::error::{error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
