"""
Over-time trends
"""
import re

from backend.lib.processor import BasicProcessor
from common.lib.compatibility import Compatibility
from common.lib.exceptions import QueryParametersException
from common.lib.helpers import UserInput, get_interval_descriptor, TermMatcher, get_term_match_option

__author__ = "Stijn Peeters"
__credits__ = ["Stijn Peeters"]
__maintainer__ = "Stijn Peeters"
__email__ = "4cat@oilab.eu"


class OvertimeAnalysis(BasicProcessor):
    """
    Show overall activity levels for Telegram datasets
    """
    type = "overtime-vocabulary"  # job type ID
    category = "Metrics"  # category
    title = "Over-time word counts"  # title displayed in UI
    description = "Determines the counts over time of particular set of words or phrases."  # description displayed in UI
    extension = "csv"  # extension of result file, used internally and in UI

    # Allow on top-level CSV/NDJSON datasets
    compatibility = Compatibility(top_dataset_only=True, extensions={"csv", "ndjson"})

    references = [
        "[\"Salvaging the Internet Hate Machine: Using the discourse of radical online subcultures to identify emergent extreme speech\" - Unblished paper detailing the OILab extreme speech lexigon](https://oilab.eu/texts/4CAT_Hate_Speech_WebSci_paper.pdf)",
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
            "timeframe": {
                "type": UserInput.OPTION_CHOICE,
                "default": "month",
                "options": {"all": "Overall", "year": "Year", "month": "Month", "week": "Week", "day": "Day"},
                "help": "Count frequencies per"
            },
            "partition": {
                "type": UserInput.OPTION_TOGGLE,
                "default": False,
                "help": "Track vocabularies separately",
                "tooltip": "Provide separate frequencies per vocabulary."
            },
            "vocabulary": {
                "type": UserInput.OPTION_MULTI,
                "default": [],
                "options": {
                    "oilab-extreme-other": "OILab Extreme Speech Lexicon (other)",
                    "oilab-extreme-anticon": "OILab Extreme Speech Lexicon (anti-conservative)",
                    "oilab-extreme-antileft": "OILab Extreme Speech Lexicon (anti-left)",
                    "oilab-extreme-antilowerclass": "OILab Extreme Speech Lexicon (anti-lowerclass)",
                    "oilab-extreme-antisemitism": "OILab Extreme Speech Lexicon (antisemitic)",
                    "oilab-extreme-antidisability": "OILab Extreme Speech Lexicon (anti-disability)",
                    "oilab-extreme-homophobia": "OILab Extreme Speech Lexicon (homophobic)",
                    "oilab-extreme-islamophobia": "OILab Extreme Speech Lexicon (islamophobic)",
                    "oilab-extreme-misogyny": "OILab Extreme Speech Lexicon (misogynistic)",
                    "oilab-extreme-racism": "OILab Extreme Speech Lexicon (racist)",
                    "oilab-extreme-sexual": "OILab Extreme Speech Lexicon (sexual)",
                    "wildcard": "Match everything (useful as comparison, only has effect when tracking separately)"
                },
                "help": "Vocabularies to detect. For explanation, the references of this module for the OILab extreme speech lexicon"
            },
            "vocabulary-custom": {
                "type": UserInput.OPTION_TEXT,
                "default": "",
                "help": "Custom vocabulary (separate with commas)"
            },
            "match": get_term_match_option()
        }

    @staticmethod
    def validate_query(query, request, config):
        """
        Check that there are words to count

        Either vocabulary or vocabulary-custom must be provided, otherwise the processor will not know what to count.

        :param dict query:  Query parameters, from client-side.
        :param request:  Flask request
        :param ConfigManager|None config:  Configuration reader (context-aware)
        :return dict:  Safe query parameters
        """
        if not query.get("vocabulary") and not query.get("vocabulary-custom", "").strip():
            raise QueryParametersException(
                "Choose at least one vocabulary, or provide your own words to count.")

        return query

    def process(self):
        """
        Reads a CSV file, counts occurrences of chosen values over all posts,
        and aggregates the results per chosen time frame
        """

        # convenience variables
        timeframe = self.parameters.get("timeframe")
        partition = bool(self.parameters.get("partition"))

        # load vocabularies from word lists
        vocabularies = {}
        for vocabulary_id in self.parameters.get("vocabulary", []):
            vocabulary_file = self.config.get('PATH_ROOT').joinpath(f"common/assets/wordlists/{vocabulary_id}.txt")
            if not vocabulary_file.exists():
                continue

            if not partition:
                vocabulary_id = "value"

            if vocabulary_id not in vocabularies:
                vocabularies[vocabulary_id] = set()

            with open(vocabulary_file, encoding="utf-8") as vocabulary_handle:
                vocabularies[vocabulary_id] |= set(vocabulary_handle.read().splitlines())

        # add user-defined words
        custom_vocabulary = set(
            [word.strip() for word in self.parameters.get("vocabulary-custom", "").split(",") if word.strip()])
        if custom_vocabulary:
            custom_id = "user-defined" if partition else "value"
            if custom_id not in vocabularies:
                vocabularies[custom_id] = set()

            vocabularies[custom_id] |= custom_vocabulary

        # compile into regex for quick matching
        vocabulary_matchers = {}
        for vocabulary_id in vocabularies:
            if not vocabularies[vocabulary_id]:
                continue
            vocabulary_matchers[vocabulary_id] = TermMatcher(
                [re.escape(term) for term in vocabularies[vocabulary_id] if term],
                match=self.parameters.get("match", "word"), flags=re.IGNORECASE)

        # if the results are partitioned, then it is useful to have a way to
        # compare the frequencies to the overall activity in the graph. This
        # option adds a 'vocabulary' that matches everything, providing that
        # data.
        if partition and "wildcard" in self.parameters.get("vocabulary", []):
            vocabularies["everything"] = set()
            vocabulary_matchers["everything"] = TermMatcher([".*"], match="anywhere")

        # now for the real deal
        self.dataset.update_status("Reading source file")
        activity = {vocabulary_id: {} for vocabulary_id in vocabularies}
        intervals = set()

        processed = 0
        for post in self.source_dataset.iterate_items(self):
            if not post["body"]:
                post["body"] = ""

            if processed % 2500 == 0:
                self.dataset.update_status(f"Processed {processed:,} items")
                self.dataset.update_progress(processed / self.source_dataset.num_rows)

            # if 'partition' is false, there will just be one combined
            # vocabulary, but else we'll have different ones we can
            # check separately
            for vocabulary_id in vocabularies:
                if vocabulary_id not in vocabulary_matchers:
                    continue

                # check if we match
                if not vocabulary_matchers[vocabulary_id].found_in(post["body"]):
                    continue

                # determine what interval to save the frequency for
                try:
                    interval = get_interval_descriptor(post, timeframe)
                except ValueError as e:
                    self.dataset.finish_with_error("%s, cannot count posts per %s" % (str(e), timeframe))
                    return

                if interval not in activity[vocabulary_id]:
                    activity[vocabulary_id][interval] = 0

                activity[vocabulary_id][interval] += 1
                intervals.add(interval)

            processed += 1

        # turn all that data into a simple three-column frequency table
        rows = []
        for interval in sorted(intervals):
            for vocabulary_id in activity:
                rows.append({
                    "date": interval,
                    "item": vocabulary_id,
                    "value": activity.get(vocabulary_id, {}).get(interval, 0)
                })

        # write as csv
        if rows:
            self.write_csv_items_and_finish(rows)
        else:
            self.dataset.finish_as_empty("No word counts")
