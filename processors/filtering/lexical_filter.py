"""
Filter posts by lexicon
"""
import re

from processors.filtering.base_filter import BaseFilter
from common.lib.compatibility import Compatibility
from common.lib.exceptions import QueryParametersException
from common.lib.helpers import UserInput, TermMatcher, get_term_match_option

__author__ = "Stijn Peeters"
__credits__ = ["Stijn Peeters"]
__maintainer__ = "Stijn Peeters"
__email__ = "4cat@oilab.eu"


class LexicalFilter(BaseFilter):
    """
    Retain only posts matching a given lexicon
    """
    type = "lexical-filter"  # job type ID
    category = "Filtering"  # category
    title = "Filter by words or phrases"  # title displayed in UI
    description = "Retains posts that contain selected words or phrases, including preset word lists. " \
                  "This creates a new dataset."  # description displayed in UI

    # Allow on top-level CSV/NDJSON datasets
    compatibility = Compatibility(top_dataset_only=True, extensions={"csv", "ndjson"})

    references = [
        "[Regex101](https://regex101.com/)"
    ]

    @classmethod
    def get_options(cls, parent_dataset=None, config=None) -> dict:
        """
        Get processor options

        :param parent_dataset DataSet:  An object representing the dataset that
            the processor would be or was run on. Can be used, in conjunction with
            config, to show some options only to privileged users.
        :param config ConfigManager|None config:  Configuration reader (context-aware)
        :return dict:   Options for this processor
        """
        return {
            "lexicon-custom": {
                "type": UserInput.OPTION_TEXT,
                "default": "",
                "mandatory": True,
                "help": "Custom word list (separate with commas)"
            },
            "as_regex": {
                "type": UserInput.OPTION_TOGGLE,
                "default": False,
                "help": "Interpret custom word list as a regular expression",
                "tooltip": "Regular expressions are parsed with Python"
            },
            "match": get_term_match_option(),
            "exclude": {
                "type": UserInput.OPTION_TOGGLE,
                "default": False,
                "help": "Should not include the above word(s)",
                "tooltip": "Only posts that do not match the above words are retained"
            },
            "case-sensitive": {
                "type": UserInput.OPTION_TOGGLE,
                "default": False,
                "help": "Case sensitive"
            }
        }

    @staticmethod
    def compile_lexicon(words, as_regex=False, case_sensitive=False, match="word"):
        """
        Build the matcher that finds a word list's words in a text

        Used both to check the words before the job is queued and to do the
        filtering itself, so that what is checked is exactly what will be used.
        Accepts the words as the user wrote them or as a collection

        The words are joined into a single expression, so they have to be
        checked together: a word can be a valid expression on its own but not
        once joined with the others.

        :param words:  The words, comma-separated or as a collection
        :param bool as_regex:  Read the words as regular expressions? If not,
          they are escaped, and then any text is safe to use
        :param bool case_sensitive:  Match capitals exactly?
        :param str match:  Where to find the words: "word", "start" or
          "anywhere", as for `TermMatcher`
        :return TermMatcher|None:  The matcher, or None if there are no words
        :raises QueryParametersException:  If the words are not a usable
          expression
        """
        if isinstance(words, str):
            words = words.split(",")

        phrases = [word.strip() for word in words if word and word.strip()]
        if not phrases:
            return None

        if not as_regex:
            phrases = [re.escape(phrase) for phrase in phrases]

        try:
            return TermMatcher(phrases, match=match, flags=0 if case_sensitive else re.IGNORECASE)
        except re.error as e:
            raise QueryParametersException(f"The word list is not a valid regular expression ({e}).")

    @staticmethod
    def validate_query(query, request, config):
        """
        Check that the word list works as a regular expression

        This only fails when the words are meant to be read as regular
        expressions; they are otherwise escaped before use.

        :param dict query:  Query parameters, from client-side.
        :param request:  Flask request
        :param ConfigManager|None config:  Configuration reader (context-aware)
        :return dict:  Safe query parameters
        """
        LexicalFilter.compile_lexicon(
            query.get("lexicon-custom", ""), query.get("as_regex"), query.get("case-sensitive"),
            match=query.get("match", "word"))

        return query

    def filter_items(self):
        """
        Create a generator to iterate through items that can be passed to create either a csv or ndjson. Use
        `for original_item, mapped_item in self.source_dataset.iterate_mapped_items(self)` to iterate through items
        and yield `original_item`.

        :return generator:
        """
        exclude = self.parameters.get("exclude", False)
        case_sensitive = self.parameters.get("case-sensitive", False)

        custom_lexicon = self.parameters.get("lexicon-custom", "")
        if not custom_lexicon:
            self.dataset.finish_with_error("No lexicon provided")
            return

        # load lexicons from word lists
        lexicons = {}
        # add user-defined words
        custom_id = "user-defined"
        if custom_id not in lexicons:
            lexicons[custom_id] = set()

        custom_lexicon = set(
            [word.strip() for word in custom_lexicon.split(",") if word.strip()])
        lexicons[custom_id] |= custom_lexicon

        # compile into regex for quick matching. the words are checked when the
        # job is queued, but jobs started by presets and other code do not go
        # through that check, so build them the same way here
        lexicon_matchers = {}
        for lexicon_id in lexicons:
            if not lexicons[lexicon_id]:
                continue

            try:
                lexicon_matchers[lexicon_id] = self.compile_lexicon(
                    lexicons[lexicon_id], self.parameters.get("as_regex"), case_sensitive,
                    match=self.parameters.get("match", "word"))
            except QueryParametersException as e:
                self.dataset.finish_with_error(str(e))
                return

        # now for the real deal
        self.dataset.update_status("Reading source file")
        # keep some stats
        processed = 0
        matching_items = 0
        for mapped_item in self.source_dataset.iterate_items(processor=self):
            if not mapped_item.get("body", None):
                continue

            if processed % 2500 == 0:
                self.dataset.update_status("Processed %i posts (%i matching)" % (processed, matching_items))
                self.dataset.update_progress(processed / self.source_dataset.num_rows)

            # if 'partition' is false, there will just be one combined
            # lexicon, but else we'll have different ones we can
            # check separately
            matching_lexicons = set()
            for lexicon_id in lexicons:
                if lexicon_id not in lexicon_matchers:
                    continue

                # check if we match
                found = lexicon_matchers[lexicon_id].found_in(mapped_item["body"])
                if not found and not exclude:
                    continue
                elif found and exclude:
                    continue

                matching_lexicons.add(lexicon_id)

            # if none of the lexicons match, the post is not retained
            processed += 1
            if not matching_lexicons:
                continue

            # if one does, record which match, and save it to the output
            # TODO: this is a conversion and will not show via map_items() for NDJSONs. Change to annotation!
            mapped_item.original["4cat_matching_lexicons"] = ",".join(matching_lexicons)

            matching_items += 1
            yield mapped_item
