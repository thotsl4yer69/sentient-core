"""sc-feed: a private, local "timeline" of world news and AI releases.

Sources (RSS/Atom, Hacker News, Hugging Face papers, Bluesky) are fetched on a
cycle, embedded with the same MiniLM sc-core uses, clustered into stories, and
each story is posted by a synthetic account. The post text is written by the
local model through sc-core's background lane (people always come first) and
checked against the source text; anything it can't ground falls back to the
source headline. A small PWA serves the timeline over sc-core's tokens.
"""
