"""
Import scraped Imgur data

It's prohibitively difficult to scrape data from Imgur within 4CAT itself due
to its aggressive rate limiting. Instead, import data collected elsewhere.
"""
from datetime import datetime

from backend.lib.search import Search
from common.lib.item_mapping import MappedItem, MissingMappedField
from common.lib.helpers import readable_url

class SearchImgur(Search):
    """
    Import scraped Imgur data
    """
    type = "imgur-search"  # job ID
    category = "Search"  # category
    title = "Import scraped Imgur data"  # title displayed in UI
    description = "Import Imgur data collected with an external tool such as Zeeschuimer."  # description displayed in UI
    extension = "ndjson"  # extension of result file, used internally and in UI
    is_from_zeeschuimer = True

    # not available as a processor for existing datasets
    accepts = [None]
    references = [
        "[Zeeschuimer browser extension](https://github.com/digitalmethodsinitiative/zeeschuimer)",
        "[Worksheet: Capturing TikTok data with Zeeschuimer and 4CAT](https://tinyurl.com/nmrw-zeeschuimer-tiktok)"
    ]

    def get_items(self, query):
        """
        Run custom search

        Not available for Imgur
        """
        raise NotImplementedError("Imgur datasets can only be created by importing data from elsewhere")

    @staticmethod
    def map_item(item):
        """
        Map an Imgur post to a 4CAT item

        Posts from Imgur's search results are read from the page's HTML, and
        have much less data than posts from elsewhere on Imgur, which come as
        JSON.

        :param dict item:  Imgur post
        :return MappedItem:  Mapped item
        """
        if item.get("_zs-origin") == "html":
            return SearchImgur.map_item_from_html(item)
        else:
            return SearchImgur.map_item_from_json(item)

    @staticmethod
    def map_item_from_json(item):
        """
        Map an Imgur post from JSON to a 4CAT item

        :param dict item:  Imgur post
        :return MappedItem:  Mapped item
        """
        post_timestamp = datetime.strptime(item["created_at"], "%Y-%m-%dT%H:%M:%SZ")

        return MappedItem({
            "collected_from_url": readable_url(item.get("__import_meta", {}).get("source_platform_url", "")),  # Zeeschuimer metadata
            "id": item["id"],
            "subject": item["title"],
            "body": item["description"],
            "timestamp": post_timestamp.strftime("%Y-%m-%d %H:%M:%S"),
            "author": item["account_id"],
            "author_username": MissingMappedField(""),
            "type": item["cover"]["type"],
            "media_url": item["cover"]["url"],
            "post_url": item["url"],
            # posts on a tag page, and some on the front page, come without their tags
            "tags": ",".join(tag["tag"] for tag in item["tags"]) if item.get("tags") is not None else MissingMappedField(""),
            "album_media": item["image_count"],
            "is_ad": "no" if not item["is_ad"] else "yes",
            "is_album": "no" if not item["is_album"] else "yes",
            "is_mature": "no" if not item["is_mature"] else "yes",
            "is_viral": "no" if not item["in_most_viral"] else "yes",
            "views": item["view_count"],
            "upvotes": item["upvote_count"],
            "downvotes": item["downvote_count"],
            "score": item["point_count"],
            "comments": item["comment_count"],
            "favourites": item["favorite_count"],
            "virality_score": item["virality"],
            "unix_timestamp": int(post_timestamp.timestamp()),
        })

    @staticmethod
    def map_item_from_html(item):
        """
        Map an Imgur post from search results to a 4CAT item

        Search results show no date, description or comment count, and the
        image is a small thumbnail. Imgur shows them in one of two layouts: in
        the thumbnail layout a post has its votes, media type and tags, in the
        list layout its author's username. What the layout did not show is
        None, and missing here.

        :param dict item:  Imgur post, as read from the page by Zeeschuimer
        :return MappedItem:  Mapped item
        """
        def missing_if_none(value):
            return MissingMappedField("") if value is None else value

        # album, animated or image
        media_type = item["media_type"]

        return MappedItem({
            "collected_from_url": readable_url(item.get("__import_meta", {}).get("source_platform_url", "")),  # Zeeschuimer metadata
            "id": item["id"],
            "subject": item["title"],
            "body": MissingMappedField(""),
            "timestamp": MissingMappedField(""),
            "author": MissingMappedField(""),
            "author_username": missing_if_none(item["account_username"]),
            "type": MissingMappedField(""),
            "media_url": missing_if_none(item["thumbnail_url"]),
            "post_url": missing_if_none(item["url"]),
            # the page writes a tag with spaces for underscores ("front page"
            # for front_page); undo that, so tags read as in the JSON
            "tags": ",".join(tag.replace(" ", "_") for tag in item["tags"]) if item["tags"] is not None else MissingMappedField(""),
            "album_media": MissingMappedField(""),
            "is_ad": MissingMappedField(""),
            "is_album": MissingMappedField("") if media_type is None else ("yes" if media_type == "album" else "no"),
            "is_mature": MissingMappedField(""),
            "is_viral": MissingMappedField(""),
            "views": missing_if_none(item["view_count"]),
            "upvotes": missing_if_none(item["upvote_count"]),
            "downvotes": missing_if_none(item["downvote_count"]),
            "score": missing_if_none(item["point_count"]),
            "comments": MissingMappedField(""),
            "favourites": MissingMappedField(""),
            "virality_score": MissingMappedField(""),
            "unix_timestamp": MissingMappedField(""),
        })