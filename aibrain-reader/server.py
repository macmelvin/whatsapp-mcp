"""AI-Brain reader: a READ-ONLY MCP server for /Users/melvin/AI-Brain.

It can only list folders and read text files inside that one folder.
There is no tool that writes, moves, renames or deletes anything.
"""
import os
import stat
from datetime import datetime, timezone
from pathlib import Path

from mcp.server.fastmcp import FastMCP

ROOT = Path("/Users/melvin/AI-Brain").resolve()
SKIP_NAMES = {".DS_Store", "__pycache__", ".claude", ".git", "node_modules", ".venv"}
MAX_ENTRIES = 2000
MAX_FILE_BYTES = 1_000_000
TEXT_EXTS = {".md", ".txt", ".py", ".json", ".csv", ".yaml", ".yml", ".toml", ".html", ".css", ".js", ".ts", ".sql", ".ini", ".cfg", ".log"}

mcp = FastMCP("aibrain")


def _safe(rel: str) -> Path:
    """Resolve a path relative to ROOT and refuse anything outside it (including via symlinks)."""
    rel = (rel or "").strip().lstrip("/")
    p = (ROOT / rel).resolve()
    if p != ROOT and ROOT not in p.parents:
        raise ValueError("Path is outside the AI-Brain folder.")
    return p


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


@mcp.tool()
def list_tree(path: str = "", max_depth: int = 5) -> dict:
    """List files and folders inside the AI-Brain folder (read-only).

    path: folder relative to AI-Brain ("" for the top). max_depth: 1-8.
    Returns entries with relative path, type (file/dir), size in bytes and modified time (UTC ISO).
    Skips .DS_Store, __pycache__, .claude, .git, node_modules, .venv.
    """
    base = _safe(path)
    if not base.is_dir():
        raise ValueError("Not a folder inside AI-Brain.")
    depth_limit = max(1, min(int(max_depth or 5), 8))
    out, truncated = [], False
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        d = Path(dirpath)
        depth = len(d.relative_to(base).parts)
        dirnames[:] = sorted(n for n in dirnames if n not in SKIP_NAMES)
        if depth >= depth_limit:
            dirnames[:] = []
        for name in dirnames:
            st = os.lstat(d / name)
            out.append({"path": str((d / name).relative_to(ROOT)), "type": "dir", "modified": _iso(st.st_mtime)})
        for name in sorted(filenames):
            if name in SKIP_NAMES:
                continue
            st = os.lstat(d / name)
            if not stat.S_ISREG(st.st_mode):
                continue
            out.append({"path": str((d / name).relative_to(ROOT)), "type": "file", "size": st.st_size, "modified": _iso(st.st_mtime)})
        if len(out) >= MAX_ENTRIES:
            truncated = True
            break
    return {"root": str(ROOT), "entries": out[:MAX_ENTRIES], "truncated": truncated}


@mcp.tool()
def read_text(path: str, max_chars: int = 8000, tail_lines: int = 0) -> dict:
    """Read a text file inside the AI-Brain folder (read-only).

    path: file relative to AI-Brain, e.g. "INDEX.md" or "02-Projects/PriceWatch/README.md".
    max_chars: cap on characters returned (max 20000). tail_lines: if > 0, return only the last N lines.
    Only text files up to 1 MB are read; binary files (images, PDFs, databases, spreadsheets) are refused.
    """
    p = _safe(path)
    if p.is_symlink() or not p.is_file():
        raise ValueError("Not a regular file inside AI-Brain.")
    if p.suffix.lower() not in TEXT_EXTS:
        raise ValueError(f"Only text files can be read ({p.suffix or 'no extension'} refused).")
    st = p.stat()
    if st.st_size > MAX_FILE_BYTES:
        raise ValueError("File is larger than 1 MB.")
    with open(p, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    if tail_lines and tail_lines > 0:
        text = "\n".join(text.splitlines()[-int(tail_lines):])
    cap = max(100, min(int(max_chars or 8000), 20000))
    return {"path": str(p.relative_to(ROOT)), "modified": _iso(st.st_mtime), "size": st.st_size,
            "text": text[:cap], "truncated": len(text) > cap}


# ---------- ChatGPT export reader (read-only) ----------
import json as _json, re as _re, struct as _struct, zipfile as _zipfile, zlib as _zlib, time as _time
_SG = timezone(__import__("datetime").timedelta(hours=8))


def _conv_files(zpath: Path):
    """Yield (name, bytes) for conversations*.json inside a ChatGPT export, even if the zip is truncated."""
    try:
        with _zipfile.ZipFile(zpath) as z:
            for n in z.namelist():
                if _re.fullmatch(r"conversations(-\d+)?\.json", n.split("/")[-1]):
                    yield n, z.read(n)
        return
    except _zipfile.BadZipFile:
        pass
    # Truncated download: walk local file headers from the start.
    with open(zpath, "rb") as f:
        pos, size = 0, zpath.stat().st_size
        while pos + 30 <= size:
            f.seek(pos)
            h = f.read(30)
            if h[:4] != b"PK\x03\x04":
                break
            _, flag, comp, _, _, crc, cs, us, nl, el = _struct.unpack("<HHHHHIIIHH", h[4:30])
            name = f.read(nl).decode("utf-8", "replace")
            f.read(el)
            start = pos + 30 + nl + el
            if flag & 0x08 and cs == 0:
                break  # sizes unknown (data descriptor); stop rather than guess
            if _re.fullmatch(r"conversations(-\d+)?\.json", name.split("/")[-1]):
                data = f.read(cs)
                out = _zlib.decompress(data, -15) if comp == 8 else data
                if (_zlib.crc32(out) & 0xFFFFFFFF) == crc:
                    yield name, out
            pos = start + cs


def _text(m):
    c = (m or {}).get("content") or {}
    s = " ".join(p for p in (c.get("parts") or []) if isinstance(p, str))
    if not s and isinstance(c.get("text"), str):
        s = c["text"]
    return _re.sub(r"\s+", " ", s).strip()


def _day(t):
    return datetime.fromtimestamp(t, tz=_SG).strftime("%Y-%m-%d") if t else None


@mcp.tool()
def chatgpt_export(path: str, updated_after: str = "", offset: int = 0, max_items: int = 120) -> dict:
    """Read a ChatGPT data-export .zip inside AI-Brain (read-only) and return a compact index.

    path: zip relative to AI-Brain, e.g. "01-Inbox/<name>.zip". Works on truncated downloads too.
    updated_after: "YYYY-MM-DD"; only conversations updated on/after this date are returned in items ("" = all).
    offset/max_items: page through items (newest first, max_items up to 200).
    Returns totals for the whole export plus items: {id, title, created, updated, turns, asked, lastAsked, answerStart}.
    """
    p = _safe(path)
    if not p.is_file() or p.suffix.lower() != ".zip":
        raise ValueError("Not a .zip file inside AI-Brain.")
    convs = []
    for _, raw in _conv_files(p):
        convs += _json.loads(raw)
    if not convs:
        raise ValueError("No conversations found in this zip (is it a ChatGPT export?).")
    rows = []
    for c in convs:
        msgs = []
        for node in (c.get("mapping") or {}).values():
            m = node.get("message")
            role = ((m or {}).get("author") or {}).get("role")
            if role in ("user", "assistant"):
                t = _text(m)
                if t:
                    msgs.append((m.get("create_time") or 0, role, t))
        msgs.sort(key=lambda x: x[0])
        users = [t for _, r, t in msgs if r == "user"]
        asst = [t for _, r, t in msgs if r == "assistant"]
        rows.append({"id": c.get("id") or c.get("conversation_id"), "title": (c.get("title") or "Untitled")[:120],
                     "created": _day(c.get("create_time")), "updated": _day(c.get("update_time")),
                     "turns": len(users), "asked": users[0][:220] if users else "",
                     "lastAsked": users[-1][:160] if len(users) > 1 else "", "answerStart": asst[0][:160] if asst else ""})
    rows.sort(key=lambda r: r["updated"] or "", reverse=True)
    m = _re.search(r"(20\d\d-\d\d-\d\d)", p.name)
    exported = m.group(1) if m else _day(p.stat().st_mtime)
    now = _time.time()
    sel = [r for r in rows if not updated_after or (r["updated"] or "") >= updated_after]
    lim = max(1, min(int(max_items or 120), 200))
    off = max(0, int(offset or 0))
    return {"zip": p.name, "exportedAt": exported, "conversations": len(rows),
            "last30d": sum(1 for c in convs if (c.get("update_time") or 0) > now - 30 * 86400),
            "firstDate": min((r["created"] for r in rows if r["created"]), default=None),
            "lastDate": max((r["updated"] for r in rows if r["updated"]), default=None),
            "matched": len(sel), "offset": off, "items": sel[off:off + lim], "more": off + lim < len(sel)}


if __name__ == "__main__":
    mcp.run(transport="stdio")
