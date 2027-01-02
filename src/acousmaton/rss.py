"""Private RSS 2.0 feeds with Apple Podcasts extensions."""

import re
from datetime import UTC, datetime
from email.utils import format_datetime
from xml.etree.ElementTree import Element, SubElement, tostring

from .audio import mp3_length
from .chapters import chapter_markers, chapter_tag, chapter_version
from .library import Feed, FeedSummary

CHAPTERS_TYPE = "application/json+chapters"
INVALID_XML = re.compile("[^\t\n\r\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def feed_url(base: str, slug: str) -> str:
    return f"{base}/feeds/{slug}.xml"


def thumbnail(video_id: str) -> str:
    return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"


def cover(feed: FeedSummary) -> str:
    return feed.artwork or thumbnail(feed.first_video_id)


def _text(parent: Element, tag: str, value: str) -> None:
    SubElement(parent, tag).text = INVALID_XML.sub("", value)


def _date(timestamp: int) -> str:
    return format_datetime(datetime.fromtimestamp(timestamp, UTC))


def render(feed: Feed, base: str, *, slug: str, embed_mp3_chapters: bool = True) -> bytes:
    """Use the validated subscription URL, even when a private feed is also listed."""
    rss = Element(
        "rss",
        {
            "version": "2.0",
            "xmlns:itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd",
            "xmlns:atom": "http://www.w3.org/2005/Atom",
            "xmlns:content": "http://purl.org/rss/1.0/modules/content/",
            "xmlns:podcast": "https://podcastindex.org/namespace/1.0",
        },
    )
    channel = SubElement(rss, "channel")
    data = feed.collection
    _text(channel, "title", data.title)
    _text(channel, "link", feed.url)
    _text(channel, "description", data.description or data.title)
    _text(channel, "language", "en")
    # The ETag covers the rendered feed. Poll times would invalidate it on every refresh.
    _text(channel, "ttl", str(feed.interval))
    _text(channel, "generator", "Acousmaton")
    _text(channel, "itunes:author", data.author)
    _text(channel, "itunes:block", "Yes")
    _text(channel, "itunes:type", "episodic")
    SubElement(channel, "itunes:image", href=cover(feed))
    SubElement(
        channel, "atom:link", href=feed_url(base, slug), rel="self", type="application/rss+xml"
    )
    image = SubElement(channel, "image")
    _text(image, "url", cover(feed))
    _text(image, "title", data.title)
    _text(image, "link", feed.url)

    for episode in data.episodes:
        item = SubElement(channel, "item")
        _text(item, "title", episode.title)
        watch = f"https://www.youtube.com/watch?v={episode.id}"
        _text(item, "link", watch)
        notes = episode.watch_description
        if notes is None:
            notes = episode.description
        _text(item, "description", notes or f"{episode.title}\n\n{watch}")
        if episode.author:
            _text(item, "itunes:author", episode.author)
        _text(item, "pubDate", _date(episode.published))
        SubElement(item, "guid", isPermaLink="false").text = f"acousmaton-{feed.id}-{episode.id}"
        SubElement(item, "itunes:image", href=thumbnail(episode.id))
        if episode.duration:
            _text(item, "itunes:duration", str(episode.duration))
        markers = chapter_markers(episode)
        if markers:
            SubElement(
                item,
                "podcast:chapters",
                url=f"{base}/chapters/{slug}/{episode.id}.json",
                type=CHAPTERS_TYPE,
            )
        # Switch URLs, never the bytes at a URL that players could still be resuming.
        tag = chapter_tag(episode, markers) if embed_mp3_chapters else b""
        audio = f"{base}/audio/{slug}/{episode.id}.mp3"
        SubElement(
            item,
            "enclosure",
            url=audio + (f"?chapters={chapter_version(tag)}" if tag else ""),
            length=str(mp3_length(episode.duration, tag)),
            type="audio/mpeg",
        )
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + tostring(rss, encoding="utf-8")
