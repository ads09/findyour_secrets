from app.scanner import parse_target
from app.similarity import (
    build_haystack,
    combined_score,
    name_similarity,
    passes_keyword_filters,
    text_similarity,
    tree_similarity,
)
import pytest


def test_name_similarity_ignores_separators_and_case():
    assert name_similarity("My-Cool_Repo", "mycoolrepo") == 1.0
    assert name_similarity("fastapi", "django") < 0.5


def test_text_similarity_detects_copied_readme():
    a = "# Awesome Tool\nThis tool scans repositories and finds duplicated code across GitHub quickly."
    b = "# My Tool\nThis tool scans repositories and finds duplicated code across GitHub quickly."
    assert text_similarity(a, b) > 0.6
    assert text_similarity(a, "completely different words about cooking pasta at home tonight") == 0.0
    assert text_similarity(a, None) is None


def test_tree_similarity():
    assert tree_similarity(["a.py", "b.py"], ["a.py", "b.py"]) == 1.0
    assert tree_similarity(["a.py", "b.py"], ["a.py", "c.py"]) == pytest.approx(1 / 3)
    assert tree_similarity([], ["a.py"]) is None


def test_combined_score_renormalises_missing_signals():
    # name-only: dinormalisasi ke 1.0 lalu DIBATASI 0.6 (nama saja = bukti lemah)
    s = combined_score(name=1.0, description=None, readme=None, tree=None)
    assert s == 0.6
    # dengan sinyal substantif (README), normalisasi penuh berlaku
    assert combined_score(name=1.0, description=None, readme=1.0, tree=None) == 1.0
    s = combined_score(name=0.0, description=0.0, readme=0.0, tree=0.0, shared_commit=True)
    assert s == 0.95
    s = combined_score(name=0.0, description=0.0, readme=0.0, tree=0.0, is_fork=True)
    assert s == 0.9


@pytest.mark.parametrize(
    "include,exclude,mode,expected",
    [
        ([], [], "any", True),
        (["fastapi"], [], "any", True),
        (["fastapi", "django"], [], "any", True),
        (["fastapi", "django"], [], "all", False),
        (["fastapi", "scanner"], [], "all", True),
        ([], ["tutorial"], "any", True),
        ([], ["SCANNER"], "any", False),  # case-insensitive
        (["fastapi"], ["scanner"], "any", False),  # exclude menang
        (["  "], [""], "any", True),  # keyword kosong diabaikan
    ],
)
def test_keyword_filters(include, exclude, mode, expected):
    hay = build_haystack(
        {"full_name": "joe/scanner", "description": "Built with FastAPI", "topics": ["github"]},
        ["name", "description", "topics", "readme"],
        readme="readme text",
    )
    ok, _ = passes_keyword_filters(hay, include, exclude, mode)
    assert ok is expected


def test_haystack_respects_fields():
    repo = {"full_name": "joe/x", "description": "secret", "topics": []}
    assert "secret" not in build_haystack(repo, ["name"], readme="readme")
    assert "readme" in build_haystack(repo, ["readme"], readme="readme")


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("tiangolo/fastapi", "tiangolo/fastapi"),
        ("https://github.com/tiangolo/fastapi", "tiangolo/fastapi"),
        ("https://github.com/tiangolo/fastapi.git", "tiangolo/fastapi"),
        ("git@github.com:tiangolo/fastapi.git", "tiangolo/fastapi"),
        ("github.com/tiangolo/fastapi/tree/master", "tiangolo/fastapi"),
    ],
)
def test_parse_target(raw, expected):
    assert parse_target(raw) == expected


def test_parse_target_invalid():
    with pytest.raises(ValueError):
        parse_target("not a repo")
