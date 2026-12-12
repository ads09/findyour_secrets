"""Fungsi murni untuk menghitung kemiripan antar repository dan menerapkan filter."""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Iterable

_WORD_RE = re.compile(r"[a-z0-9]+")
_MD_NOISE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)|<[^>]+>|https?://\S+")


def normalize_name(name: str) -> str:
    """'My-Cool_Repo' -> 'mycoolrepo' (mengabaikan pemisah & huruf besar)."""
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def tokens(text: str) -> list[str]:
    return _WORD_RE.findall((text or "").lower())


def jaccard(a: Iterable, b: Iterable) -> float:
    sa, sb = set(a), set(b)
    if not sa and not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def name_similarity(a: str, b: str) -> float:
    na, nb = normalize_name(a), normalize_name(b)
    if not na or not nb:
        return 0.0
    return SequenceMatcher(None, na, nb).ratio()


def shingles(text: str, k: int = 5) -> set[tuple[str, ...]]:
    """Set k-gram kata; dipakai untuk mendeteksi teks README yang disalin."""
    words = tokens(_MD_NOISE_RE.sub(" ", text or ""))
    if len(words) < k:
        return {tuple(words)} if words else set()
    return {tuple(words[i : i + k]) for i in range(len(words) - k + 1)}


def text_similarity(a: str | None, b: str | None) -> float | None:
    """None jika salah satu teks tidak ada (sinyal tidak tersedia)."""
    if not a or not b:
        return None
    return jaccard(shingles(a), shingles(b))


def tree_similarity(a: list[str] | None, b: list[str] | None) -> float | None:
    """Kemiripan struktur file berdasarkan path relatif."""
    if not a or not b:
        return None
    return jaccard(a, b)


# SHA git untuk file KOSONG — tidak membawa informasi apa pun.
_EMPTY_BLOB = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
# File boilerplate yang byte-nya sering identik di banyak repo tak berhubungan
# (lisensi standar, gitignore template, dll). Diabaikan agar tidak menggelembungkan skor isi.
_BOILERPLATE = {
    ".gitignore", ".gitattributes", ".gitkeep", ".editorconfig", ".dockerignore",
    ".npmignore", ".prettierrc", ".prettierignore", "py.typed",
    "license", "license.md", "license.txt", "licence", "copying", "unlicense",
    "requirements.txt", "makefile",
}


def _significant_blobs(blobs: dict[str, str]) -> dict[str, str]:
    """Buang file kosong & boilerplate yang byte-nya umum identik di repo tak berhubungan."""
    return {
        p: sha for p, sha in blobs.items()
        if sha and sha != _EMPTY_BLOB and posixpath.basename(p).lower() not in _BOILERPLATE
    }


def content_similarity(a: dict[str, str] | None, b: dict[str, str] | None) -> float | None:
    """
    Kemiripan isi: Jaccard atas himpunan blob SHA. Dua file dengan byte identik punya SHA sama,
    walau nama/lokasinya berbeda. Lebih kuat dari kemiripan path untuk mendeteksi salinan.
    File kosong & boilerplate (lisensi, gitignore, …) diabaikan agar tidak menipu.
    """
    sa = set(_significant_blobs(a or {}).values())
    sb = set(_significant_blobs(b or {}).values())
    if not sa or not sb:  # SHA tidak tersedia / hanya boilerplate → sinyal tak bisa dihitung
        return None
    return jaccard(sa, sb)


def shared_blob_paths(a: dict[str, str] | None, b: dict[str, str] | None, limit: int = 50) -> list[str]:
    """Path file non-boilerplate yang isinya identik (blob SHA sama) di kedua repo, dari sisi `a`."""
    sa, sb = _significant_blobs(a or {}), _significant_blobs(b or {})
    if not sa or not sb:
        return []
    other = set(sb.values())
    out = sorted(p for p, sha in sa.items() if sha in other)
    return out[:limit]


# Bobot tiap sinyal. Sinyal yang tidak tersedia (None) dikeluarkan lalu bobot dinormalisasi ulang.
# `content` (isi file identik) diberi bobot tertinggi; `tree` (struktur path) melengkapi.
WEIGHTS = {"content": 0.35, "readme": 0.25, "tree": 0.15, "name": 0.1, "description": 0.15}


def combined_score(
    *,
    name: float,
    description: float | None,
    readme: float | None,
    tree: float | None,
    content: float | None = None,
    shared_commit: bool = False,
    is_fork: bool = False,
) -> float:
    signals = {"name": name, "description": description, "readme": readme,
               "tree": tree, "content": content}
    available = {k: v for k, v in signals.items() if v is not None}
    total_w = sum(WEIGHTS[k] for k in available)
    score = sum(WEIGHTS[k] * v for k, v in available.items()) / total_w if total_w else 0.0
    # Nama/deskripsi saja = bukti lemah untuk "salinan" (banyak repo senama/berdeskripsi mirip).
    # Tanpa sinyal substantif (isi file / README / struktur), batasi skor agar tidak jadi 100%.
    if not any(signals[k] is not None for k in ("content", "readme", "tree")):
        score = min(score, 0.6)
    # Commit awal yang sama / fork = bukti kuat bahwa repo adalah salinan.
    if shared_commit:
        score = max(score, 0.95)
    if is_fork:
        score = max(score, 0.9)
    return round(min(score, 1.0), 4)


# ---------------------------------------------------------------- filter keyword


def _contains(haystack: str, keyword: str) -> bool:
    kw = keyword.strip().lower()
    return bool(kw) and kw in haystack


import fnmatch
import posixpath

# Penanda file env "contoh"/placeholder — aman dibaca isinya (bukan rahasia asli).
ENV_EXAMPLE_MARKERS = (".example", ".sample", ".template", ".dist", ".defaults", ".tpl")
DEFAULT_ENV_PATTERNS = (".env", ".env.*")


def env_kind(path: str) -> str:
    """'example' untuk file contoh/placeholder, 'secret' untuk file env asli."""
    base = posixpath.basename(path).lower()
    return "example" if any(m in base for m in ENV_EXAMPLE_MARKERS) else "secret"


def match_env_files(paths: Iterable[str] | None, patterns: Iterable[str]) -> list[dict]:
    """Cari file env di daftar path berdasarkan pola (fnmatch pada nama file, abaikan huruf besar)."""
    pats = [p.strip().lower() for p in patterns if p and p.strip()] or list(DEFAULT_ENV_PATTERNS)
    out: list[dict] = []
    for path in paths or []:
        base = posixpath.basename(path).lower()
        if any(fnmatch.fnmatch(base, p) for p in pats):
            out.append({"path": path, "kind": env_kind(path)})
    out.sort(key=lambda e: (e["kind"] != "secret", e["path"]))  # file rahasia didahulukan
    return out


def build_haystack(
    repo: dict,
    fields: Iterable[str],
    *,
    readme: str | None = None,
    commits: str | None = None,
    files: Iterable[str] | None = None,
    env_paths: Iterable[str] | None = None,
    env_text: str | None = None,
) -> str:
    parts: list[str] = []
    fields = set(fields)
    if "name" in fields:
        parts.append(repo.get("full_name") or "")
    if "description" in fields:
        parts.append(repo.get("description") or "")
    if "topics" in fields:
        parts.append(" ".join(repo.get("topics") or []))
    if "readme" in fields and readme:
        parts.append(readme)
    if "commits" in fields and commits:
        parts.append(commits)
    if "files" in fields and files:
        parts.append("\n".join(files))
    if "env" in fields:
        # Nama file env selalu boleh dicocokkan; isi hanya dari file contoh (placeholder).
        parts.extend(env_paths or [])
        if env_text:
            parts.append(env_text)
    return "\n".join(parts).lower()


def passes_keyword_filters(
    haystack: str,
    include: list[str],
    exclude: list[str],
    include_mode: str = "any",
) -> tuple[bool, str | None]:
    """Kembalikan (lolos?, alasan_ditolak)."""
    for kw in exclude:
        if _contains(haystack, kw):
            return False, f"mengandung exclude '{kw.strip()}'"
    inc = [k for k in include if k.strip()]
    if inc:
        hits = [k for k in inc if _contains(haystack, k)]
        if include_mode == "all" and len(hits) != len(inc):
            missing = [k.strip() for k in inc if k not in hits]
            return False, f"tidak memuat include: {', '.join(missing)}"
        if include_mode != "all" and not hits:
            return False, "tidak memuat satupun include keyword"
    return True, None
