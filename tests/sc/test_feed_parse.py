"""sc-feed: parsers, text helpers, grounding, config."""

from __future__ import annotations

import json

import pytest

from sc.feed.config import load_feed_settings
from sc.feed.sources import ParseError, parse_bsky, parse_feed, parse_hf_papers, parse_hn, safe_xml
from sc.feed.store import ItemRow
from sc.feed.text import canonical_url, overlap, parse_date, plain, salient_tokens, url_hash
from sc.feed.writer import build_messages, clean_post, ungrounded

RSS2 = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/" xmlns:dc="http://purl.org/dc/elements/1.1/">
<channel><title>Example</title>
<item><title>Gemma 4 &amp; friends</title><link>https://example.com/a?utm_source=x</link>
<description>&lt;p&gt;Open &lt;b&gt;weights&lt;/b&gt;&lt;script&gt;alert(1)&lt;/script&gt; now.&lt;/p&gt;</description>
<pubDate>Tue, 01 Dec 2026 10:00:00 +1100</pubDate><dc:creator>Jo</dc:creator></item>
<item><title>No link but permalink guid</title><guid>https://example.com/b</guid>
<content:encoded><![CDATA[<div>Body <i>text</i></div>]]></content:encoded></item>
<item><title>guid not a permalink</title><guid isPermaLink="false">tag:abc</guid></item>
<item><title></title><link>https://example.com/no-title</link></item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom">
<entry><title type="html">v0.12 &lt;b&gt;released&lt;/b&gt;</title>
<link rel="self" href="https://example.com/self"/><link rel="alternate" href="https://github.com/x/y/releases/tag/v0.12"/>
<updated>2026-12-01T09:30:00Z</updated><content type="html">&lt;ul&gt;&lt;li&gt;faster&lt;/li&gt;&lt;/ul&gt;</content>
<author><name>octo</name></author></entry>
<entry><title>Bare</title><id>https://example.com/bare</id><published>2026-12-01T09:30:00.123456789+10:00</published></entry>
</feed>"""

RDF = b"""<?xml version="1.0"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/"
 xmlns:dc="http://purl.org/dc/elements/1.1/">
<channel rdf:about="https://arxiv.org/"><title>arXiv</title></channel>
<item rdf:about="https://arxiv.org/abs/2612.00001"><title>A Paper</title>
<description>arXiv:2612.00001v1 Announce Type: new Abstract: We show a thing.</description>
<dc:date>2026-12-01T00:00:00-05:00</dc:date></item>
</rdf:RDF>"""


def test_rss2():
    items = parse_feed(RSS2)
    assert [i.title for i in items] == ["Gemma 4 & friends", "No link but permalink guid"]
    a, b = items
    assert a.summary == "Open weights now."               # tags gone, script dropped
    assert a.author == "Jo"
    assert a.published == parse_date("2026-11-30T23:00:00Z")
    assert b.url == "https://example.com/b" and b.summary == "Body text"


def test_atom_and_rdf():
    a, b = parse_feed(ATOM)
    assert a.url == "https://github.com/x/y/releases/tag/v0.12"
    assert a.title == "v0.12 released" and a.summary == "faster" and a.author == "octo"
    assert b.url == "https://example.com/bare"
    assert b.published == pytest.approx(parse_date("2026-11-30T23:30:00.123456Z"))
    (r,) = parse_feed(RDF)
    assert r.url == "https://arxiv.org/abs/2612.00001"
    assert r.summary == "We show a thing."                # arXiv boilerplate stripped
    assert r.published == parse_date("2026-12-01T05:00:00Z")


@pytest.mark.parametrize("doc", [
    b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;">]><rss><channel/></rss>',
    b'<?xml version="1.0"?><!DOCTYPE r [<!ELEMENT r ANY>]><rss/>',
    b'<?xml version="1.0"?><!DOCTYPE r SYSTEM "file:///etc/passwd"><rss>&xxe;</rss>',
    b"not xml at all",
    b"<html><body>captcha</body></html>",
])
def test_hostile_or_bad_xml_refused(doc):
    with pytest.raises(ParseError):
        parse_feed(doc)


def test_plain_doctype_is_tolerated():
    root = safe_xml(b'<?xml version="1.0"?><!DOCTYPE rss PUBLIC "-//Netscape//DTD RSS 0.91//EN" '
                    b'"http://my.netscape.com/publish/formats/rss-0.91.dtd"><rss version="0.91"/>')
    assert root.tag == "rss"


def test_hn_hf_bsky():
    hn = parse_hn(json.dumps({"hits": [
        {"title": "Show HN: thing", "url": "https://thing.dev", "objectID": "1", "points": 120, "num_comments": 33,
         "created_at_i": 1764540000, "author": "pg"},
        {"title": "Ask HN: no url", "objectID": "2", "points": 5, "num_comments": 1, "created_at": "2026-12-01T00:00:00Z"},
        {"title": None},
    ]}).encode())
    assert [h.url for h in hn] == ["https://thing.dev", "https://news.ycombinator.com/item?id=2"]
    assert hn[0].extra.startswith("120 points · 33 comments on HN · https://news.ycombinator.com/item?id=1")
    assert hn[1].extra == "5 points · 1 comments on HN"
    hf = parse_hf_papers(json.dumps([
        {"paper": {"id": "2612.00002", "title": "Small Models", "summary": "S.", "upvotes": 42},
         "publishedAt": "2026-12-01T01:00:00.000Z"},
        {"paper": {}},
    ]).encode())
    assert hf[0].url == "https://huggingface.co/papers/2612.00002" and hf[0].extra == "42 upvotes on HF Papers"
    bs = parse_bsky(json.dumps({"feed": [
        {"post": {"uri": "at://did:plc:x/app.bsky.feed.post/3abc", "author": {"handle": "karpathy.bsky.social"},
                  "record": {"text": "new video on tokenizers", "createdAt": "2026-12-01T02:00:00Z"},
                  "embed": {"external": {"uri": "https://youtu.be/x", "title": "Tokenizers"}}}},
        {"post": {"uri": "at://did:plc:y/app.bsky.feed.post/9", "author": {"handle": "a.b"},
                  "record": {"text": "repost"}}, "reason": {"$type": "app.bsky.feed.defs#reasonRepost"}},
    ]}).encode())
    assert len(bs) == 1
    assert bs[0].url == "https://bsky.app/profile/karpathy.bsky.social/post/3abc"
    assert bs[0].extra == "links https://youtu.be/x" and "Tokenizers" in bs[0].summary
    with pytest.raises(ParseError):
        parse_hf_papers(b'{"not": "a list"}')


def test_text_helpers():
    assert canonical_url("HTTP://WWW.Example.com/a/?utm_source=x&id=3&fbclid=9#frag") == "https://example.com/a?id=3"
    assert url_hash("http://example.com/a/") == url_hash("https://www.example.com/a?utm_medium=rss")
    assert plain("a" * 50 + " " + "b" * 50, limit=60).endswith("…")
    assert plain("&lt;b&gt;x&lt;/b&gt; &amp; y") == "<b>x</b> & y"   # entities decoded once, not re-parsed
    assert parse_date("garbage") is None and parse_date("") is None
    assert parse_date("2026-12-01") == parse_date("2026-12-01T00:00:00Z")
    t = salient_tokens("Anthropic raises $5bn in new funding")
    assert {"anthropic", "raises", "5", "billion", "funding"} <= t and "new" not in t
    assert overlap(frozenset({"a1", "b2"}), frozenset({"a1"})) == 1.0
    assert overlap(frozenset(), frozenset({"x"})) == 0.0


# ── grounding ───────────────────────────────────────────────────────────

SRC = ("Google DeepMind releases Gemma 4 open-weight models in 2B and 27B sizes. "
       "The company claims a 12.5% gain on MMLU over Gemma 3, according to its blog.")


@pytest.mark.parametrize("post,bad", [
    ("Google DeepMind released Gemma 4 in 2B and 27B sizes, claiming a 12.5% MMLU gain.", []),
    ("Gemma 4 is out. Researchers say it is open-weight.", []),
    ("Gemma 4 ships in 2B, 9B and 27B sizes.", ["9"]),                  # invented number
    ("Gemma 4 beats Llama 4 on MMLU.", ["Llama"]),                     # invented rival
    ("Sundar Pichai announced Gemma 4.", ["Sundar", "Pichai"]),        # invented people
    ("DeepMind's Gemma 4 is out.", []),
])
def test_ungrounded(post, bad):
    assert ungrounded(post, SRC) == bad


def test_clean_post_and_prompt():
    assert clean_post('"Look https://x.y/z #AI now"', 280) == "Look now"
    long = clean_post("word " * 100, 50)
    assert len(long) <= 50 and long.endswith("…")
    item = ItemRow(1, "https://e.com", "T1", "S" * 2000, "9 points · 1 comments on HN · https://news.y/i", "",
                   "hn", "hn_frontpage", 1.0, 1)
    from sc.feed.config import Account
    msgs = build_messages(Account("hn_frontpage", "HN Front Page"), [item], previous="Old post", n_sources=1)
    assert msgs[0]["role"] == "system" and "HN Front Page" in msgs[0]["content"]
    user = msgs[1]["content"]
    assert "UPDATE" in user and "Old post" in user and "S" * 420 in user and "S" * 421 not in user
    assert "https://news.y" not in user                                 # discussion URL not fed to the model


# ── config ──────────────────────────────────────────────────────────────

def test_config(tmp_path):
    cfg = tmp_path / "feed.toml"
    cfg.write_text("""
cycle_s = 600
[[sources]]
name = "arXiv cs.AI"
url = "https://rss.arxiv.org/rss/cs.AI"
account = "arxiv_drop"
[[sources]]
name = "HN"
kind = "hn"
[[sources]]
name = "karpathy"
kind = "bsky"
handle = "@karpathy.bsky.social"
weight = 1.5
[accounts.arxiv_drop]
name = "arXiv drop"
voice = "terse"
""")
    s = load_feed_settings(env={"SCF_CONFIG": str(cfg), "SCF_MAX_POSTS_PER_CYCLE": "3"})
    assert s.cycle_s == 600 and s.max_posts_per_cycle == 3
    assert [x.account for x in s.sources] == ["arxiv_drop", "hn", "karpathy"]
    assert s.sources[1].url.startswith("https://hn.algolia.com/")
    assert s.sources[2].handle == "karpathy.bsky.social" and s.sources[2].url == "https://public.api.bsky.app"
    assert s.account("arxiv_drop").voice == "terse" and s.account("hn").name == "hn"


@pytest.mark.parametrize("body,err", [
    ("", "no \\[\\[sources\\]\\]"),
    ('[[sources]]\nname="x"\nurl="ftp://x"\n', "http"),
    ('[[sources]]\nname="x"\nkind="mastodon"\nurl="https://x"\n', "kind"),
    ('[[sources]]\nname="x"\nkind="bsky"\n', "handle"),
    ('[[sources]]\nname="x"\nurl="https://x"\n[[sources]]\nname="x"\nurl="https://y"\n', "duplicate"),
    ('cycle_s = 5\n[[sources]]\nname="x"\nurl="https://x"\n', "cycle_s"),
    ('bind_host = "0.0.0.0"\n[[sources]]\nname="x"\nurl="https://x"\n', "beyond loopback"),
    ('surprise = 1\n[[sources]]\nname="x"\nurl="https://x"\n', "unknown"),
    ('[[sources]]\nname="x"\nurl="https://x"\ncolour="red"\n', "unknown keys"),
])
def test_config_rejects(tmp_path, body, err):
    cfg = tmp_path / "feed.toml"
    cfg.write_text(body)
    with pytest.raises(ValueError, match=err):
        load_feed_settings(env={"SCF_CONFIG": str(cfg)})


def test_shipped_example_config_loads():
    from pathlib import Path
    example = Path(__file__).resolve().parents[2] / "deploy" / "v3" / "feed.toml.example"
    s = load_feed_settings(env={"SCF_CONFIG": str(example)})
    assert s.bind_host == "127.0.0.1" and s.db_path.name == "feed.db"
    enabled = [x for x in s.sources if x.enabled]
    assert len(enabled) >= 10 and {x.kind for x in enabled} == {"rss", "hn", "hf_papers", "bsky"}
    handles = {a.handle for a in s.accounts}
    assert all(x.account in handles for x in s.sources)


def test_tidy_and_skeptic_rules():
    from sc.feed.writer import skeptic_ok, tidy_sentences
    # cut-off tail dropped, repeated sentence dropped (both seen from a real 0.5B model)
    assert tidy_sentences("A magnitude 7.1 earthquake struck off Japan's northeast coast. "
                          "The earthquake occurred off the coast of Japan's northeast coast.") == \
        "A magnitude 7.1 earthquake struck off Japan's northeast coast."
    assert tidy_sentences("Gemma 4 ships in three sizes for laptops and phones. The 27B model sco") == \
        "Gemma 4 ships in three sizes for laptops and phones."
    assert tidy_sentences("Short one.") == "Short one."
    post = "Google DeepMind released Gemma 4, claiming a 12.5% MMLU gain."
    assert skeptic_ok("The 12.5% gain is self-reported.", post, SRC)
    assert skeptic_ok("Only one outlet reports it so far.", post, SRC)
    assert not skeptic_ok("Gemma 4 was released by Google DeepMind.", post, SRC)      # no doubt, restates
    assert not skeptic_ok("SQLite is a widely-used database engine. The 80", post, SRC)  # cut off, no doubt
    assert not skeptic_ok("The 40% gain is self-reported.", post, SRC)                   # invented number


async def test_writer_skeptic_switch():
    from sc.feed.config import Account
    from sc.feed.writer import Writer

    class Core:
        enabled = True

        async def complete(self, *a, **k):
            return json.dumps({"post": "Google DeepMind released Gemma 4 in 2B and 27B sizes.",
                               "skeptic": "The 12.5% MMLU gain is self-reported."}), "ok"

    item = ItemRow(1, "https://e.com", "Gemma 4", SRC, "", "", "blog", "lab_wire", 1.0, 1)
    on = await Writer(Core()).write(Account("lab_wire", "Lab"), [item], previous=None, n_sources=1)
    off = await Writer(Core(), skeptic=False).write(Account("lab_wire", "Lab"), [item], previous=None, n_sources=1)
    assert on.via == off.via == "llm" and on.text == off.text
    assert on.skeptic == "The 12.5% MMLU gain is self-reported." and off.skeptic == ""
