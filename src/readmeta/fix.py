"""Build-time rewriting of broken README references (``--fix``).

v0.1 only *checked* the built artifact's ``long_description`` for references
that break on PyPI (relative images/links, raw SVGs, dead anchors). v0.2 adds
``--fix``: rewrite the fixable references to absolute URLs **at build time**
and emit fixed artifacts.

Why build-time, not source-time? Two constraints:

* The build artifact is derived output — editing ``dist/*.whl`` by hand is
  not a repeatable pipeline step.
* Baking absolute URLs into the *source* README is wrong for GitHub: a
  tag-pinned ``raw.githubusercontent.com`` URL 404s until the tag exists
  (chicken-and-egg), and a branch-pinned URL drifts. The source README should
  keep working relative paths for GitHub; the *build pipeline* rewrites them
  for PyPI.

So the flow is: ``python -m build`` → ``readmeta check dist/* --fix ...`` →
upload the ``*.fixed.*`` artifacts. Source files are never touched.

What ``--fix`` rewrites (relative-image / relative-link / relative-svg
findings): every relative URL becomes absolute, resolved against
``--base-url`` or derived from ``--repo OWNER/NAME [--ref REF]``:

* images (incl. ``.svg``) → ``https://raw.githubusercontent.com/<repo>/<ref>/<path>``
* other relative links → ``https://github.com/<repo>/blob/<ref>/<path>``
* with ``--base-url`` → ``urljoin(base_url, path)`` for everything

What it cannot rewrite: broken in-page anchors (``#anchor``) — there is no
sensible absolute form, so they are reported as remaining issues.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import copy
import io
import re
import tarfile
import zipfile
from dataclasses import dataclass
from urllib.parse import urljoin, quote

from .check import (
    _url_spans,
    _html_spans,
    _MD_INLINE,
    _MD_REFDEF,
    _RST_IMAGE,
    _RST_LINK,
    _is_external,
    _line_of,
    _mask_spans,
    _pick_shallowest,
    _strip_code,
    check_description,
    read_artifact,
)

_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")

# Image extensions that always resolve to the raw-content host in --repo mode.
_IMAGE_EXTS = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp",
    ".bmp", ".ico", ".avif", ".tif", ".tiff",
)


@dataclass
class Rewrite:
    kind: str      # relative-image | relative-link | relative-svg
    old: str       # original relative URL
    new: str       # rewritten absolute URL
    context: str = ""  # e.g. "dist/foo-1.0.whl:12"


def _join(base: str, url: str) -> str:
    """Join a relative README path onto a base URL.

    A leading ``/`` or ``./`` in a README means "repo root", not "URL host
    root", so strip it before joining; ``..`` segments are normalized by
    ``urljoin``.
    """
    u = url.strip()
    while u.startswith("./"):
        u = u[2:]
    u = u.lstrip("/")
    if not base.endswith("/"):
        base += "/"
    if re.match(r"^[A-Za-z]:", u):
        u = "./" + u
    return urljoin(base, quote(u, safe="/%:?&=#@+;,~!$'()*[]-._"))


def _resolve(
    url: str,
    *,
    base_url: str | None,
    repo: str | None,
    ref: str,
    is_image: bool,
) -> str:
    u = url.strip()
    if base_url:
        return _join(base_url, u)
    assert repo is not None  # validated by the CLI
    stem = u.lower().split("?")[0].split("#")[0]
    if is_image or stem.endswith(_IMAGE_EXTS):
        root = f"https://raw.githubusercontent.com/{repo}/{ref}/"
    else:
        root = f"https://github.com/{repo}/blob/{ref}/"
    return _join(root, u)


def _fixable(url: str) -> bool:
    u = url.strip()
    return bool(u) and not u.startswith("#") and not _is_external(u)


def _classify(url: str, is_image: bool) -> str:
    stem = url.strip().lower().split("?")[0].split("#")[0]
    if stem.endswith(".svg"):
        return "relative-svg"
    return "relative-image" if is_image else "relative-link"


# ---------------------------------------------------------------------------
# Text mode (Markdown / RST raw source)
# ---------------------------------------------------------------------------

def fix_text(
    text: str,
    source: str = "<text>",
    *,
    base_url: str | None = None,
    repo: str | None = None,
    ref: str = "main",
) -> tuple[str, list[Rewrite]]:
    """Rewrite relative URLs in a Markdown/RST description.

    Matches are located on the code-masked text (so fenced code blocks and
    inline code spans are never rewritten) and applied at the same offsets in
    the original text — masking preserves positions.
    """
    masked = _strip_code(text)
    edits: list[tuple[int, int, str, str, str]] = []  # (start, end, old, new, kind)

    def consider(url: str, start: int, end: int, is_image: bool) -> None:
        if not _fixable(url):
            return
        new = _resolve(url, base_url=base_url, repo=repo, ref=ref, is_image=is_image)
        if new != url.strip():
            edits.append((start, end, url.strip(), new, _classify(url, is_image)))

    for url, start, end, is_image in _url_spans(masked):
        consider(url, start, end, is_image)

    return _apply_edits(text, source, edits)


def _apply_edits(
    text: str, source: str, edits: list[tuple[int, int, str, str, str]]
) -> tuple[str, list[Rewrite]]:
    edits = sorted(edits, key=lambda e: e[0])
    parts: list[str] = []
    rewrites: list[Rewrite] = []
    pos = 0
    for start, end, old, new, kind in edits:
        if start < pos:
            continue  # overlapping match; keep the first
        parts.append(text[pos:start])
        parts.append(new)
        rewrites.append(
            Rewrite(kind, old, new, f"{source}:{_line_of(text, start)}")
        )
        pos = end
    parts.append(text[pos:])
    return "".join(parts), rewrites


# ---------------------------------------------------------------------------
# HTML mode (for text/html long descriptions)
# ---------------------------------------------------------------------------


def fix_html(
    html: str,
    source: str = "<html>",
    *,
    base_url: str | None = None,
    repo: str | None = None,
    ref: str = "main",
) -> tuple[str, list[Rewrite]]:
    """Rewrite relative URLs in an HTML description (<pre>/<code> masked)."""
    masked = _mask_spans(r"<!--.*?-->", html, re.S)
    masked = _mask_spans(r"<pre\b.*?</pre>", masked, re.S | re.I)
    masked = _mask_spans(r"<code\b.*?</code>", masked, re.S | re.I)
    edits = []
    for url, start, end, is_image in _html_spans(masked):
        if _fixable(url):
            new = _resolve(url, base_url=base_url, repo=repo, ref=ref, is_image=is_image)
            edits.append((start, end, url, new, _classify(url, is_image)))

    return _apply_edits(html, source, edits)


# ---------------------------------------------------------------------------
# Description-level entry point
# ---------------------------------------------------------------------------

def fix_description(
    content_type: str,
    description: str,
    source: str = "<description>",
    *,
    base_url: str | None = None,
    repo: str | None = None,
    ref: str = "main",
) -> tuple[str, list[Rewrite]]:
    """Rewrite fixable references; returns (new_description, rewrites)."""
    if "html" in content_type.lower():
        return fix_html(description, source, base_url=base_url, repo=repo, ref=ref)
    return fix_text(description, source, base_url=base_url, repo=repo, ref=ref)


# ---------------------------------------------------------------------------
# Artifact rewriting (build-time output: fixed artifacts, sources untouched)
# ---------------------------------------------------------------------------

def _replace_body(raw: str, new_desc: str) -> str:
    """Swap the long_description body of METADATA/PKG-INFO text, keeping headers."""
    m = re.search(r"\r?\n\r?\n", raw)
    head = raw[:m.start()] if m else raw.rstrip("\r\n")
    head = re.sub(r"(?im)^Description:.*(?:\r?\n[ \t].*)*\r?\n?", "", head).rstrip("\r\n")
    body = new_desc if new_desc.endswith("\n") else new_desc + "\n"
    return head + "\n\n" + body


def _metadata_member(path: str, names: list[str]) -> str:
    if str(path).lower().endswith(".whl"):
        return _pick_shallowest(
            [n for n in names if n.endswith(".dist-info/METADATA")],
            path, ".dist-info/METADATA",
        )
    return _pick_shallowest(
        [n for n in names if n.endswith("PKG-INFO")], path, "PKG-INFO"
    )


def _rewrite_zip_artifact(src: str, dst: str, new_desc: str) -> None:
    with zipfile.ZipFile(src) as zin:
        infos = zin.infolist()
        member = _metadata_member(src, list(dict.fromkeys(i.filename for i in infos)))
        selected = next(i for i in reversed(infos) if i.filename == member)
        new_raw = _replace_body(zin.read(selected).decode("utf-8", "replace"), new_desc).encode("utf-8")
        record = member.rsplit('/', 1)[0] + '/RECORD' if src.lower().endswith('.whl') else None
        with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in infos:
                data = zin.read(item)
                if item is selected:
                    data = new_raw
                elif item.filename == record:
                    lines = data.decode('utf-8').splitlines(keepends=True)
                    inp = io.StringIO(''.join(lines), newline='')
                    reader = csv.reader(inp)
                    digest = base64.urlsafe_b64encode(hashlib.sha256(new_raw).digest()).rstrip(b'=').decode('ascii')
                    pieces = []
                    previous = 0
                    for row in reader:
                        end = reader.line_num
                        original = ''.join(lines[previous:end])
                        previous = end
                        if row and row[0] == member:
                            out = io.StringIO(newline='')
                            ending = '\r\n' if original.endswith('\r\n') else '\n' if original.endswith('\n') else ''
                            csv.writer(out, lineterminator=ending or '\n').writerow([member, 'sha256=' + digest, str(len(new_raw))])
                            original = out.getvalue() if ending else out.getvalue().rstrip('\n')
                        pieces.append(original)
                    data = ''.join(pieces).encode('utf-8')
                zout.writestr(item, data)


def _rewrite_tar_artifact(src: str, dst: str, new_desc: str) -> None:
    with tarfile.open(src, "r:*") as tin:
        members = tin.getmembers()
        name = _metadata_member(src, list(dict.fromkeys(m.name for m in members if m.isfile())))
        selected = next(m for m in reversed(members) if m.name == name and m.isfile())
        new_raw = _replace_body(tin.extractfile(selected).read().decode('utf-8', 'replace'), new_desc).encode('utf-8')
        low = src.lower()
        mode = 'w:gz' if low.endswith(('.tar.gz', '.tgz')) else 'w:bz2' if low.endswith('.tar.bz2') else 'w:xz' if low.endswith('.tar.xz') else 'w:'
        with tarfile.open(dst, mode) as tout:
            for member in members:
                item = copy.copy(member)
                if member.isfile():
                    data = new_raw if member is selected else tin.extractfile(member).read()
                    item.size = len(data)
                    tout.addfile(item, io.BytesIO(data))
                else:
                    tout.addfile(item)


def rewrite_artifact(
    path: str,
    out_path: str,
    *,
    base_url: str | None = None,
    repo: str | None = None,
    ref: str = "main",
) -> tuple[str, str, str, str, list[Rewrite]]:
    """Rewrite an artifact's long_description and write the fixed artifact.

    Returns (name, version, content_type, new_description, rewrites).
    The input artifact is never modified.
    """
    name, version, ctype, desc = read_artifact(path)
    new_desc, rewrites = fix_description(
        ctype, desc, path, base_url=base_url, repo=repo, ref=ref
    )
    if str(path).lower().endswith((".whl", ".zip")):
        _rewrite_zip_artifact(path, out_path, new_desc)
    elif str(path).lower().endswith((".tar.gz", ".tgz", ".tar.bz2", ".tar.xz", ".tar")):
        _rewrite_tar_artifact(path, out_path, new_desc)
    else:  # pragma: no cover - read_artifact already rejects these
        raise ValueError(f"unsupported artifact: {path}")
    return name, version, ctype, new_desc, rewrites


def fixed_artifact_name(filename: str) -> str:
    """foo-1.0-py3-none-any.whl -> foo-1.0-py3-none-any.fixed.whl."""
    for ext in (".tar.gz", ".tar.bz2", ".tar.xz", ".tgz", ".tar", ".whl", ".zip"):
        if filename.lower().endswith(ext):
            return filename[:-len(ext)] + ".fixed" + filename[-len(ext):]
    return filename
