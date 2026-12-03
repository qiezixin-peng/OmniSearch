import pytest

from omnisearch.extractors.wikipedia import (
    build_wikipedia_api_url,
    parse_wikipedia_api_payload,
    parse_wikipedia_url,
)


def test_parse_wikipedia_url_filters_namespaces_and_edit_links() -> None:
    assert parse_wikipedia_url("https://en.wikipedia.org/wiki/Audio_watermark") == (
        "en",
        "Audio watermark",
    )
    zh_url = "https://zh.m.wikipedia.org/wiki/%E4%BA%BA%E5%B7%A5%E6%99%BA%E8%83%BD"
    assert parse_wikipedia_url(zh_url) == ("zh", "人工智能")
    assert parse_wikipedia_url("https://en.wikipedia.org/wiki/Special:Search") is None
    assert parse_wikipedia_url("https://en.wikipedia.org/wiki/File:Logo.png") is None
    assert parse_wikipedia_url("https://en.wikipedia.org/wiki/Python?action=edit") is None
    assert parse_wikipedia_url("https://en.wikipedia.org/wiki/Python?action=history") is None
    assert parse_wikipedia_url("https://en.wikipedia.org/wiki/Python?action=raw") is None
    assert parse_wikipedia_url("https://en.wikipedia.org/wiki/Python?oldid=987654") is None
    assert parse_wikipedia_url("https://en.wikipedia.org/wiki/Python?diff=123") is None
    assert parse_wikipedia_url("https://example.com/wiki/Python") is None


def test_build_wikipedia_api_url_and_parse_payload() -> None:
    api_url = build_wikipedia_api_url("en", "Python (programming language)")
    assert api_url.startswith("https://en.wikipedia.org/w/api.php?")
    assert "titles=Python_%28programming_language%29" in api_url

    markdown, meta = parse_wikipedia_api_payload(
        {
            "query": {
                "pages": [
                    {
                        "pageid": 23862,
                        "title": "Python (programming language)",
                        "canonicalurl": "https://en.wikipedia.org/wiki/Python_(programming_language)",
                        "categories": [{"title": "Category:Programming languages"}],
                        "extract": (
                            "Python is a high-level programming language.\n\n"
                            "== History ==\n\nCreated in 1991.\n\n"
                            "=== Early releases ===\n\nVersion 1.0."
                        ),
                    }
                ]
            }
        }
    )
    assert markdown.startswith("# Python (programming language)\n\n")
    assert "## History" in markdown
    assert "### Early releases" in markdown
    assert meta["extraction_strategy"] == "wikipedia_api"
    assert meta["page_id"] == 23862
    assert meta["categories"] == ["Programming languages"]

    with pytest.raises(ValueError, match="not found"):
        parse_wikipedia_api_payload({"query": {"pages": [{"missing": True}]}})
    with pytest.raises(ValueError, match="no pages"):
        parse_wikipedia_api_payload({"query": None})
