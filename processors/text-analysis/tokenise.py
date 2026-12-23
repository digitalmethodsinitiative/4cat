"""
Tokenize post bodies
"""
import ahocorasick
import unicodedata
import razdel
import string
import jieba
import json
import re
import os

import nltk
from nltk.stem.snowball import SnowballStemmer
from nltk.stem import WordNetLemmatizer
from nltk.tokenize import word_tokenize, TweetTokenizer, sent_tokenize
from kiwipiepy import Kiwi
from kiwipiepy.utils import Stopwords
from razdel.substring import Substring

from common.lib.helpers import UserInput, get_interval_descriptor
from common.lib.exceptions import QueryNeedsExplicitConfirmationException, QueryParametersException
from backend.lib.processor import BasicProcessor
from common.lib.compatibility import Compatibility

__author__ = ["Stijn Peeters", "Sal Hagen"]
__credits__ = ["Stijn Peeters", "Sal Hagen"]
__maintainer__ = ["Stijn Peeters", "Sal Hagen"]
__email__ = "4cat@oilab.eu"

# Kiwi part-of-speech tags (Sejong tag set) per word class that can be kept
# when tokenising Korean text. Tokens with any other tag (particles, endings,
# suffixes, pronouns, symbols, etc.) are only kept with the "other" choice.
KIWI_WORD_CLASSES = {
    "nouns": {"NNG", "NNP"},
    "verbs": {"VV"},
    "adjectives": {"VA"},
    "adverbs": {"MAG"},
    "foreign": {"SL", "SH"},
    "social": {"W_HASHTAG", "W_MENTION", "W_EMOJI"},
}

# The tokeniser for each language if the tokeniser option is left at
# 'Recommended'. Other languages use TweetTokenizer.
RECOMMENDED_TOKENIZERS = {
    "chinese": "jieba-cut",
    "korean": "kiwi",
    "russian": "razdel",
}

# The stopwords-iso list for each language, used for the 'Stop words for
# language chosen above' option
STOPWORDS_ISO_CODES = {
    "arabic": "ar",
    "chinese": "zh",
    "danish": "da",
    "dutch": "nl",
    "english": "en",
    "finnish": "fi",
    "french": "fr",
    "german": "de",
    "hungarian": "hu",
    "italian": "it",
    # with Kiwi, Korean uses Kiwi's own list instead
    "korean": "ko",
    "norwegian": "no",
    # 'porter' is the Porter stemmer, which is for English
    "porter": "en",
    "portuguese": "pt",
    "romanian": "ro",
    "russian": "ru",
    "spanish": "es",
    "swedish": "sv",
}


class Tokenise(BasicProcessor):
    """
    Tokenize posts
    """
    type = "tokenise-posts"  # job type ID
    category = "Text analysis"  # category
    title = "Tokenise"  # title displayed in UI
    description = "Splits item texts into separate tokens. This data can then be used for text analysis. " \
                  "The output is a list of lists, each list representing all item tokens or " \
                  "tokens per sentence."  # description displayed in UI
    extension = "zip"  # extension of result file, used internally and in UI

    compatibility = Compatibility(extensions={"csv", "ndjson"}, preferred_followups=["collocations", "vectorise-tokens", "generate-embeddings", "tfidf", "topic-modeller", ])

    references = [
        "[NLTK tokenizer documentation](https://www.nltk.org/api/nltk.tokenize.html)",
        "[Different types of tokenizers in NLTK](https://chendianblog.wordpress.com/2016/11/25/different-types-of-tokenizers-in-nltk/)",
        "[Kiwi Korean morphological analyser](https://github.com/bab2min/kiwipiepy)",
        "[Part-of-speech tags used by Kiwi](https://github.com/bab2min/kiwipiepy#%ED%92%88%EC%82%AC-%ED%83%9C%EA%B7%B8)",
        "[Words in Kiwi's Korean stop word list](https://github.com/bab2min/kiwipiepy/blob/v0.24.1/kiwipiepy/corpus/stopwords.txt)",
        "[Words in stopwords-iso word list](https://github.com/stopwords-iso/stopwords-iso/blob/master/stopwords-iso.json)",
        "[Words in Google Books word list](https://github.com/hackerb9/gwordlist)",
        "[Words in cracklib word list](https://github.com/cracklib/cracklib/tree/master/words)",
        "[Words in OpenTaal word list](https://github.com/OpenTaal/opentaal-wordlist)"
    ]

    @classmethod
    def get_options(cls, parent_dataset=None, config=None):
        """
        Get processor options

        This method by default returns the class's "options" attribute, or an
        empty dictionary. It can be redefined by processors that need more
        fine-grained options, e.g. in cases where the availability of options
        is partially determined by the parent dataset's parameters.

        :param config:
        :param DataSet parent_dataset:  An object representing the dataset that
        the processor would be run on
        :param User user:  Flask user the options will be displayed for, in
        case they are requested for display in the 4CAT web interface. This can
        be used to show some options only to privileges users.
        """
        with config.get("PATH_ROOT").joinpath("common/assets/stopwords-languages.json").open() as infile:
            stopwords = json.load(infile)

        # Kiwi runs for Korean with Kiwi or 'Recommended'. 'requires' cannot
        # mix AND and OR, so this lists the other tokenisers. Kiwi with
        # another language uses the defaults of the options that need this
        kiwi_runs_for_korean = ["language==korean", "tokenizer_type!=twitter", "tokenizer_type!=regular",
                                "tokenizer_type!=razdel", "tokenizer_type!^=jieba"]

        options = {
            "columns": {
                "type": UserInput.OPTION_MULTI,
                "mandatory": True,
                "help": "Column(s) to tokenise",
                "tooltip": "Each enabled column will be treated as a separate item to tokenise. Columns must contain text."
            },
            "docs_per": {
                "type": UserInput.OPTION_CHOICE,
                "default": "all",
                "options": {"all": "Overall", "year": "Year", "month": "Month", "week": "Week", "day": "Day", "thread": "Thread"},
                "help": "Produce token sets per",
                "tooltip": "This determines the periodisation of follow-up analyses; e.g. if you want to produce topic "
                            "models per month as the next step, you need to choose 'Month' here."
            },
            "language": {
                "type": UserInput.OPTION_CHOICE,
                "options": {
                    **{language: language[0].upper() + language[1:] for language in
                       sorted([*SnowballStemmer.languages, "chinese", "korean"])},
                    "other": "Other (stemming, lemmatizing and sentence splitting will most likely not produce "
                             "accurate results)"
                },
                "default": "english",
                "help": "Language",
                "tooltip": "This affects stemming, tokenisation, stopword filtering, and sentence splitting, unless "
                           "overridden via the options below"
            },
            "tokenizer_type": {
                "type": UserInput.OPTION_CHOICE,
                "default": "recommended",
                "options": {
                    "recommended": "Recommended (Kiwi for Korean, jieba for Chinese, razdel for Russian, otherwise "
                                   "TweetTokenizer)",
                    "twitter": "nltk TweetTokenizer (use general language setting, optimised for social media)",
                    "regular": "nltk word_tokenize (use general language setting)",
                    "razdel": "razdel (for Russian text)",
                    "jieba-cut": "jieba (for Chinese text; accurate mode)",
                    "jieba-cut-all": "jieba (for Chinese text; full mode)",
                    "jieba-search": "jieba (for Chinese text; search engine suggestion style)",
                    "kiwi": "Kiwi (for Korean text; splits words into morphemes)",
                },
                "help": "Tokeniser",
                "tooltip": "TweetTokenizer works for social media text in languages that put spaces between words. "
                           "Korean and Chinese need their own tokeniser. Korean writes particles as part of the "
                           "word, and Chinese has no spaces between words."
            },
            "kiwi_word_classes": {
                "type": UserInput.OPTION_MULTI_SELECT,
                "default": ["nouns", "verbs", "adjectives", "foreign", "social"],
                "options": {
                    "nouns": "Nouns (NNG, NNP)",
                    "verbs": "Verbs (VV)",
                    "adjectives": "Adjectives (VA, XR + XSA)",
                    "adverbs": "Adverbs (MAG)",
                    "foreign": "Words in Latin script or Hanja (SL, SH)",
                    "social": "Hashtags, mentions and emoji (W_HASHTAG, W_MENTION, W_EMOJI)",
                    "other": "Everything else (particles, endings, suffixes, pronouns, symbols, etc.)",
                },
                "help": "Korean word classes to keep",
                "tooltip": "Kiwi splits words into parts and tags their word class. Verbs and adjectives carry much "
                           "of the meaning in informal posts. They are kept in their dictionary form: '먹었는데' "
                           "becomes '먹다'. Adverbs are left out by default because the most common ones are words "
                           "like '안' (not) and '너무' (too). Add them for sentiment analysis, where negation matters.",
                "requires": kiwi_runs_for_korean
            },
            "grouping-per": {
                "type": UserInput.OPTION_CHOICE,
                "default": "item",
                "help": "Group tokens per",
                "options": {
                    "item": "Item",
                    "sentence": "Sentence in item"
                },
                "tooltip": "This is relevant for some processors such as Word2Vec and Tf-idf. If you don't know what "
                           "to choose, choose 'item'."
            },
            "stem": {
                "type": UserInput.OPTION_TOGGLE,
                "default": False,
                "help": "Stem tokens (with SnowballStemmer)",
                "tooltip": "Stemming removes suffixes from words: 'running' becomes 'runn', 'bicycles' becomes "
                           "'bicycl', etc.",
                "requires": "language!=other && language!=korean && language!=chinese"
            },
            "lemmatise": {
                "type": UserInput.OPTION_TOGGLE,
                "default": False,
                "help": "Lemmatise tokens (English only)",
                "tooltip": "Lemmatisation replaces variations of a word with its root form: 'running' becomes 'run', "
                           "'bicycles' becomes 'bicycle', 'better' becomes 'good'.",
                "requires": "language==english"
            },
            "filter": {
                "type": UserInput.OPTION_MULTI_SELECT,
                "default": ["copy-language"],
                "options": {
                    "copy-language": "Stop words for language chosen above",
                    **{
                        f"stopwords-iso-{code}": f"{language} stop words (stopwords-iso)"
                        for code, language in stopwords.items()
                    },
                    "wordlist-googlebooks-english": "English word list (Google One Million Books pre-2008 top "
                                                    "unigrams)",
                    "wordlist-cracklib-english": "English word list (cracklib, originally used for password checks. "
                                                 "Warning: computationally heavy)",
                    "wordlist-opentaal-dutch": "Dutch word list (OpenTaal)"
                },
                "help": "Tokens to exclude",
                "tooltip": "See the references for information on the word lists' provenance. It is highly recommended "
                           "to exclude stop words. Choosing more word lists increases processing time.",
                # where Kiwi runs for Korean, 'kiwi_stopwords' is shown
                # instead, so this is the opposite of `kiwi_runs_for_korean`
                "requires": "language!=korean || tokenizer_type==twitter || tokenizer_type==regular || "
                            "tokenizer_type==razdel || tokenizer_type^=jieba"
            },
            "kiwi_stopwords": {
                "type": UserInput.OPTION_TOGGLE,
                "default": True,
                "help": "Remove Korean stop words (Kiwi's list)",
                "tooltip": "Kiwi's own list of 100 entries. It also checks the word class, e.g. it removes '하다' (to "
                           "do) only as a verb. It removes '것' (thing), but also '사람' (person). On Korean news "
                           "comments, it removed 11.5% of the tokens. Other stop word lists are not offered with Kiwi, "
                           "because the word classes above already leave out most of their words. To keep or remove "
                           "a single word, use 'Always allow these tokens' or 'Always delete these tokens'.",
                "requires": kiwi_runs_for_korean
            },
            "accept_words": {
                "type": UserInput.OPTION_TEXT,
                "default": "",
                "help": "Always allow these tokens",
                "tooltip": "These won't be deleted as stop words and will never be stemmed or lemmatised. Separate "
                           "with commas."
            },
            "reject_words": {
                "type": UserInput.OPTION_TEXT,
                "default": "",
                "help": "Always delete these tokens",
                "tooltip": "These will be ignored and excluded from the corpus. Separate with commas."
            },
            "only_unique": {
                "type": UserInput.OPTION_TOGGLE,
                "default": False,
                "help": "Only keep unique tokens per item",
                "tooltip": "If a token occurs multiple times in the same item, only process once. Can be useful to "
                           "filter out spam."
            },
            "save_annotations": {
                "type": UserInput.OPTION_ANNOTATION,
                "tooltip": "Outputs a comma-separated string of tokens",
                "label": "tokens",
                "hide_in_explorer": True,
                "default": False
            }
        }

        if parent_dataset and parent_dataset.get_columns():
            columns = parent_dataset.get_columns()
            options["columns"]["type"] = UserInput.OPTION_MULTI
            options["columns"]["inline"] = True
            options["columns"]["options"] = {v: v for v in columns}
            default_options = [default for default in ["body", "text", "subject"] if default in columns]
            if default_options:
                # a list: this is a multi-select, so its default is a set of
                # selected options, not a single one
                options["columns"]["default"] = default_options[:1]

        return options

    def process(self):
        """
        This takes a 4CAT results file as input, and outputs a number of files
        containing tokenised items, grouped per time unit as specified in the
        parameters.

        Tokens are stored as a JSON dump per 'output unit'; each output unit
        corresponds to e.g. a month or year depending on the processor
        parameters. JSON files are partially encoded 'manually', since we don't
        want to keep all tokens for a given output unit in memory until it's
        done, as for large datasets that may exceed memory capacity. Instead,
        we keep a file handle open while tokenising and write the tokens to
        that file per tokenised item. Since we simply need to store a list of
        strings, we can concatenate these lists manually, only using the json
        export options for the token lists. In other words, files are written
        as such:

        first, the opening bracket for a list of lists:
            [

        then, if not the first token in the list, a comma:
            ,

        then for each item, a list of tokens, with json.dumps:
            ["token1","token2"]

        then after all tokens are done for an output unit, a closing bracket:
            ]

        The result is valid JSON, written in chunks.
        """
        columns = self.parameters.get("columns")
        if not columns:
            self.dataset.update_status("No columns selected, aborting.", is_final=True)
            self.dataset.update_status(0)
            return

        if type(columns) is not list:
            columns = [columns]

        save_annotations = self.parameters.get("save_annotations", False)

        self.dataset.update_status("Building filtering automaton")

        link_regex = re.compile(r"https?://[^\s]+")
        symbol = re.compile(r"[" + re.escape(string.punctuation) + "’‘“”" + "]")
        numbers = re.compile(r"\b[0-9]+\b")

        # load general stopwords dictionary
        with open(self.config.get("PATH_ROOT").joinpath("common/assets/stopwords-iso.json"), encoding="utf-8") as infile:
            stopwords_iso = json.load(infile)

        language = self.parameters.get("language", "english")
        tokenizer_type = self.parameters.get("tokenizer_type")
        if tokenizer_type == "recommended":
            tokenizer_type = RECOMMENDED_TOKENIZERS.get(language, "twitter")
        self.dataset.log(f"Tokenising with tokeniser '{tokenizer_type}' for language '{language}'")

        # words to keep even if they are in a stop word list
        accept_words = set()
        if self.parameters.get("accept_words"):
            accept_words = {str(word).strip() for word in self.parameters["accept_words"].split(",")}

        grouping = "item" if self.parameters.get("grouping-per", "") == "item" else "sentence"

        # Kiwi is used to tokenise Korean text and to split it into sentences.
        # Loading its model takes about a second, so do it once per job.
        kiwi = None
        if tokenizer_type == "kiwi" or (language == "korean" and grouping == "sentence"):
            self.dataset.update_status("Loading Kiwi model")
            kiwi = Kiwi()

        # Twitter tokenizer if indicated
        tokenizer_warning = None  # shown when the dataset finishes
        if tokenizer_type == "kiwi":
            word_classes = self.parameters.get("kiwi_word_classes")
            if not word_classes:
                self.dataset.finish_with_error("Choose at least one Korean word class to keep.")
                return
            kiwi_stopwords = Stopwords() if self.parameters.get("kiwi_stopwords") else None
            tokenizer = self.get_kiwi_tokenizer(kiwi, word_classes, kiwi_stopwords, accept_words)
            tokenizer_args = {}
        elif tokenizer_type == "jieba-cut":
            tokenizer = jieba.cut
            tokenizer_args = {"cut_all": False}
        elif tokenizer_type == "jieba-cut-all":
            tokenizer = jieba.cut
            tokenizer_args = {"cut_all": True}
        elif tokenizer_type == "jieba-search":
            tokenizer = jieba.cut_for_search
            tokenizer_args = {}
        elif tokenizer_type == "razdel":
            tokenizer = razdel.tokenize
            tokenizer_args = {}
        elif tokenizer_type == "twitter":
            tokenizer = TweetTokenizer(preserve_case=False).tokenize
            tokenizer_args = {}
        else:
            tokenizer = word_tokenize
            tokenizer_args = {}
            if language in self.get_punkt_languages():
                tokenizer_args["language"] = language
            elif language != "other":
                # validate_query refuses this, but e.g. presets do not pass
                # through it. Without a language, word_tokenize uses the
                # English model, as for 'other'
                tokenizer_warning = (f"nltk word_tokenize cannot split {language.title()} text into sentences, so "
                                     f"it used the English model. Use the 'Recommended' tokeniser for better "
                                     f"results.")

        # load word filters - words to exclude from tokenisation. Where Kiwi
        # runs for Korean, the word lists are hidden and Kiwi's own list is
        # used instead. A hidden option still gets its default value
        wordlists = self.parameters.get("filter", [])
        if language == "korean" and tokenizer_type == "kiwi":
            wordlists = []

        word_filter = set()
        for wordlist in wordlists:
            if wordlist == "copy-language" and language != "other":
                # use stopwords-iso list for chosen language
                copy_language = STOPWORDS_ISO_CODES.get(language, "en")
                wordlist = f"stopwords-iso-{copy_language}"

            if wordlist.startswith("stopwords-iso"):
                word_filter = set.union(word_filter, stopwords_iso[wordlist.replace("stopwords-iso-", "")])
            else:
                wordlist_path = self.config.get("PATH_ROOT").joinpath(f"common/assets/wordlists/{wordlist}.txt")
                if wordlist_path.exists():
                    with wordlist_path.open(encoding="utf-8") as input:
                        word_filter = set.union(word_filter, input.read().splitlines())

        # Extend or limit the word filter with optionally added words
        # Remove accepted words from filter
        word_filter -= accept_words

        # Add rejected words to filter
        if self.parameters.get("reject_words"):
            reject_words = [str(word).strip().lower() for word in self.parameters["reject_words"].split(",")]
            word_filter.update(reject_words)

        # Use an Aho-Corasick trie to filter tokens - significantly faster
        # than a native Python list or matching by regex
        automaton = ahocorasick.Automaton()
        for word in word_filter:
            if word:
                # the value doesn't matter to us here, we just want to know if
                # the string occurs
                automaton.add_word(word, 1)

        # initialise pre-processors if needed
        stemmer = None
        lemmatizer = None
        if language in SnowballStemmer.languages:
            if self.parameters.get("stem"):
                stemmer = SnowballStemmer(language)

            if self.parameters.get("lemmatise"):
                lemmatizer = WordNetLemmatizer()

        # Only keep unique words?
        only_unique = self.parameters.get("only_unique")

        # prepare staging area
        staging_area = self.dataset.get_staging_area()

        # process items
        self.dataset.update_status("Processing items")
        docs_per = self.parameters.get("docs_per")

        # this is how we'll keep track of the subsets of tokens
        output_files = {}
        current_output_path = None
        output_file_handle = None

        # Get sentence tokenizer
        sentence_method, sentence_error = self.get_sentence_method(language=language, grouping=grouping, dataset=self.dataset, kiwi=kiwi)

        # Collect metadata
        metadata = {'parameters':{'columns':columns, 'grouped_by':grouping, 'language':language, 'tokenizer':tokenizer_type, 'intervals':set()}}
        processed = 0
        annotations = []

        # Only get annotations if the text to tokenise are annotations
        get_annotations = False
        if self.source_dataset.annotation_fields:
            annotation_field_labels = self.source_dataset.get_annotation_field_labels()
            for column in columns:
                # Duplicate annotation labels names get a `_2` appended, so we remove this if present.
                # (This has an edge case where annotations are unnecessarily retrieved when a regular column name is the
                # same as an annotation label, but should speed things up anyway).
                column = re.sub(r"_\d+$", "", column)
                if column in annotation_field_labels:
                    get_annotations = True
                    break

        for item in self.source_dataset.iterate_items(self, get_annotations=get_annotations):
            # determine what output unit this item belongs to
            if docs_per != "thread":
                try:
                    document_descriptor = get_interval_descriptor(item, docs_per)
                except ValueError as e:
                    self.dataset.update_status("%s, cannot count items per %s" % (str(e), docs_per), is_final=True)
                    self.dataset.update_status(0)
                    return
            else:
                # Ensure descriptor is a safe filename (strip disallowed characters)
                document_descriptor = re.sub(r"[^a-zA-Z0-9._+-]", "", str(item.get("thread_id", "") if item.get("thread_id") else "undefined")) or "undefined"

            # Prep metadata
            # document_numbers lists the indexes for documents found in filename relating to this post/item
            # It should only have one index if grouped_by is "item", but may have more if grouped_by is "sentence" or multiple columns are provided
            metadata['parameters']['intervals'].add(document_descriptor)
            item_id = item.get('id')
            if item_id in metadata:
                # Items may be processed multiple times over time, so we need to keep track of all documents
                self.dataset.log(f"Note: duplicate item ID {item_id} found in dataset; items will be processed multiple times")
            else:
                metadata[item_id] = {}
            if document_descriptor not in metadata[item_id]:
                metadata[item_id][document_descriptor] = {
                    'filename': document_descriptor + ".json",
                    'document_numbers': [],
                    'interval': document_descriptor,
                    'multiple_docs': False,
                }

            groupings = []
            for column in columns:
                column_value = item.get(column)
                # Possible to only check ones? Not if column is blank/None for some rows, but not all.
                if column_value is not None and type(column_value) is not str:
                    self.dataset.finish_with_error("Column %s contains non text values and cannot be tokenized")
                    return

                # text can store e.g. Hangul syllables or accented letters
                # either composed or decomposed into parts. Kiwi and the
                # stop word lists only recognise the composed form
                if column_value:
                    column_value = unicodedata.normalize("NFC", column_value)

                value = [Tokenise.normalise_segment(v) for v in sentence_method(column_value, language) if
                         v is not None]
                if value:
                    groupings.extend(value)

            if processed % 500 == 0:
                self.dataset.update_progress(processed / self.source_dataset.num_rows)
                self.dataset.update_status(f"Processing items ({processed:,} of {self.source_dataset.num_rows:,}; in set '{document_descriptor}')")
            processed += 1

            # tokenise...
            for i, document in enumerate(groupings):
                item_tokens = []

                # clean up text and get tokens from it
                body = link_regex.sub("", document)

                # Use differing tokenizers depending on the user input
                tokens = tokenizer(body, **tokenizer_args)

                # stem, lemmatise and save tokens that are not in filter
                for token in tokens:
                    token = Tokenise.normalise_segment(token)

                    token = token.lower()
                    # Kiwi tags hashtags and mentions, and only keeps them if
                    # asked to. Keep their '#' or '@', to tell them apart from
                    # other words. Symbols such as '@@' are not hashtags or
                    # mentions, and neither is '#!', which Kiwi tags as one
                    is_social = tokenizer_type == "kiwi" and re.match(r"[#@]\w", token)
                    if not is_social:
                        # jieba returns the spaces between words as tokens too
                        token = numbers.sub("", symbol.sub("", token)).strip()

                    # skip empty and filtered tokens
                    if not token or token in automaton:
                        continue

                    if self.parameters["stem"] and stemmer:
                        token = stemmer.stem(token)

                    if self.parameters["lemmatise"] and lemmatizer:
                        token = lemmatizer.lemmatize(token)

                    # append tokens to the item's token list
                    item_tokens.append(token)

                # write tokens to file
                # this writes lists of json lists, with the outer list serialised
                # 'manually' and the token lists serialised by the json library
                if item_tokens:

                    # Only keep unique words, if desired
                    if only_unique:
                        item_tokens = list(set(item_tokens))

                    output_file = staging_area.joinpath(document_descriptor + ".json")
                    output_path = str(output_file)

                    if current_output_path != output_path:
                        if output_file_handle:
                            output_file_handle.close()
                        output_file_handle = output_file.open("a")

                        if output_path not in output_files:
                            output_file_handle.write("[")
                            output_files[output_path] = 0

                        current_output_path = output_path

                    if output_files[current_output_path] > 0:
                        output_file_handle.write(",\n")

                    output_file_handle.write(json.dumps(item_tokens))
                    metadata[item_id][document_descriptor]['document_numbers'].append(output_files[output_path])
                    if i > 0:
                        # TODO: potentially store the different docs and map them to the item; the item_topic_matrix processor could make use of this
                        # However, why someone would want to predict topics for different parts of a item seems unclear
                        metadata[item_id][document_descriptor]['multiple_docs'] = True

                    # Possibly save tokens as annotations, in batches of 1000 to prevent memory hog
                    if save_annotations:
                        annotations.append({
                            "label": "tokens",
                            "item_id": item_id,
                            "value": ",".join(item_tokens)
                        })
                        if processed % 1000 == 0:
                            self.save_annotations(annotations, hide_in_explorer=True)
                            annotations = []

                    output_files[output_path] += 1

        # Safe leftover annotations
        if annotations:
            self.save_annotations(annotations, hide_in_explorer=True)

        if output_file_handle:
            output_file_handle.close()

        # close all json lists
        # we do this now because only here do we know all files have been
        # fully written - if items are out of order, the tokeniser may
        # need to repeatedly switch between various token files
        for output_path in output_files:
            with open(output_path, "a") as file_handle:
                file_handle.write("\n]")

        # Save the metadata in our staging area
        metadata['parameters']['intervals'] = list(metadata['parameters']['intervals'])
        with staging_area.joinpath(".token_metadata.json").open("w", encoding="utf-8") as outfile:
            json.dump(metadata, outfile)

        finish_warnings = [tokenizer_warning] if tokenizer_warning else []
        if sentence_error:
            finish_warnings.append(f"Unable to group by sentence ({language} not supported), instead grouped by item.")
        warning = ("Finished tokenizing; " + " ".join(finish_warnings)) if finish_warnings else None

        # create zip of archive and delete temporary files and folder
        self.write_archive_and_finish(staging_area, warning=warning)

    @staticmethod
    def get_sentence_method(language, grouping, dataset=None, kiwi=None):
        """
        Choose the right sentence tokenizer for the language

        :param str language:  Language to choose tokenizer for
        :param str grouping:  Grouping method to choose tokenizer for (sentence or item)
        :param Kiwi kiwi:  Kiwi instance, used to split Korean text
        :return function, error:  Tokenizer function, error bool if language not supported
        """

        # dummy function to pass through data (as an alternative to sent_tokenize later)
        def dummy_function(x, *args, **kwargs):
            return [x]

        # razdel and Kiwi only take the text, not the language
        def razdel_function(text, *args, **kwargs):
            return razdel.sentenize(text) if text else []

        def kiwi_function(text, *args, **kwargs):
            return [sentence.text for sentence in kiwi.split_into_sents(text)] if text else []

        # nltk cannot split None, which items without a value have
        def nltk_function(text, language, *args, **kwargs):
            return sent_tokenize(text, language) if text else []

        # nltk cannot split Chinese, so split after the punctuation that ends
        # a sentence, and keep that punctuation with its sentence
        def chinese_function(text, *args, **kwargs):
            return [sentence for sentence in re.split(r"(?<=[。！？!?])", text) if sentence.strip()] if text else []

        # if told so, first split the item into separate sentences
        if grouping == "sentence":
            if language == "russian":
                # for russian we use a special purpose splitter with better
                # performance
                return razdel_function, False
            elif language == "korean" and kiwi:
                return kiwi_function, False
            elif language == "chinese":
                return chinese_function, False
            elif language not in Tokenise.get_punkt_languages():
                if dataset:
                    dataset.update_status(f"Language {language} not available for sentence tokenizer; grouping by items instead.")
                return dummy_function, True
            else:
                return nltk_function, False
        else:
            return dummy_function, False

    @staticmethod
    def get_punkt_languages():
        """
        Get the languages that NLTK can split into sentences

        :return list:  Language names, e.g. 'english'
        """
        return [lang.split('.')[0] for lang in os.listdir(nltk.data.find('tokenizers/punkt_tab'))]

    @staticmethod
    def get_kiwi_tokenizer(kiwi, word_classes, stopwords=None, accept_words=None):
        """
        Make a function that tokenises Korean text with Kiwi

        Kiwi splits text into morphemes and tags each with its part of
        speech. Only morphemes in the chosen word classes are kept. Verbs and
        adjectives are returned in their dictionary form ('먹' becomes '먹다'),
        also adjectives that Kiwi splits into a root and a suffix ('깨끗' and
        '하' become '깨끗하다').

        :param Kiwi kiwi:  Kiwi instance to tokenise with
        :param list word_classes:  Keys of `KIWI_WORD_CLASSES` to keep, and/or
        "other" to keep morphemes that are in none of those classes
        :param Stopwords stopwords:  Kiwi stop word list. Its words are left
        out, unless they are in `accept_words`.
        :param set accept_words:  Words to keep even if they are in the stop
        word list
        :return function:  Function that takes a string and returns a list of
        tokens
        """
        keep_tags = set().union(*[KIWI_WORD_CLASSES[word_class] for word_class in word_classes if
                                  word_class in KIWI_WORD_CLASSES])
        known_tags = set().union(*KIWI_WORD_CLASSES.values())
        keep_other = "other" in word_classes

        # Kiwi's list has (morpheme, tag) pairs, plus tags of which all
        # morphemes are stop words, e.g. punctuation
        stop_pairs = stopwords.stopwords if stopwords else set()
        stop_tags = stopwords.stoptags if stopwords else set()
        accept_words = accept_words or set()

        def tokenize(text):
            tokens = []
            # normalize_coda splits off a ㅋ or ㅎ that was typed as the last
            # consonant of the syllable before it, as in '먹었엌ㅋㅋ'
            morphemes = kiwi.tokenize(text, normalize_coda=True)
            for i, token in enumerate(morphemes):
                # irregular verbs and adjectives have tags such as 'VV-I'
                tag = token.tag.split("-")[0]
                form = token.form
                lemma = token.lemma

                # many adjectives are a root and a suffix: '깨끗한' is '깨끗'
                # (XR) and '하' (XSA). Keep them as one adjective, '깨끗하다'
                if tag == "XR" and i + 1 < len(morphemes) and morphemes[i + 1].tag.startswith("XSA"):
                    tag = "VA"
                    form += morphemes[i + 1].form
                    lemma = form + "다"
                elif tag == "XSA" and i > 0 and morphemes[i - 1].tag == "XR":
                    continue

                if tag not in keep_tags and not (keep_other and tag not in known_tags):
                    continue

                is_stopword = (form, tag) in stop_pairs or tag in stop_tags
                if is_stopword and lemma not in accept_words and form not in accept_words:
                    continue

                tokens.append(lemma)

            return tokens

        return tokenize

    @staticmethod
    def validate_query(query, request, config):
        """
        Check that the tokeniser fits the language

        nltk word_tokenize cannot work for a language that NLTK cannot split
        into sentences, so that is refused. Kiwi, jieba and razdel are made for
        Korean, Chinese and Russian. The user must confirm using them for
        another language, or using another tokeniser for these languages.

        :param dict query:  Processor options, as parsed from the form
        :param request:  Flask request
        :param config:  Configuration reader
        :return dict:  The same options
        """
        language = query.get("language") or ""
        tokenizer = query.get("tokenizer_type") or ""

        # checked tokenizer compatibilities
        if tokenizer == "regular" and language not in ("", "other") and \
                language not in Tokenise.get_punkt_languages():
            raise QueryParametersException(
                f"nltk word_tokenize does not work for {language.title()}. It first splits the text into "
                f"sentences, and NLTK cannot split {language.title()} text into sentences. Choose 'Recommended' or "
                f"another tokeniser.")

        if query.get("frontend-confirm"):
            return query

        if tokenizer == "recommended":
            return query

        if language == "korean" and tokenizer != "kiwi":
            raise QueryNeedsExplicitConfirmationException(
                "Kiwi is the recommended tokeniser for Korean. Other tokenisers keep particles attached to words, "
                "so e.g. '학교에서' and '학교가' count as different words. Continue anyway?")

        if language == "chinese" and not tokenizer.startswith("jieba"):
            raise QueryNeedsExplicitConfirmationException(
                "jieba is the recommended tokeniser for Chinese. Other tokenisers split text at spaces, and Chinese "
                "has no spaces between words. Continue anyway?")

        if language == "russian" and tokenizer != "razdel":
            raise QueryNeedsExplicitConfirmationException(
                "razdel is the recommended tokeniser for Russian. Other tokenisers are not made for Russian text. "
                "Continue anyway?")

        if tokenizer == "kiwi" and language not in ("korean", "other"):
            raise QueryNeedsExplicitConfirmationException(
                f"Kiwi only works for Korean text, but the language is {language.title()}. Continue anyway?")

        if tokenizer.startswith("jieba") and language not in ("chinese", "other"):
            raise QueryNeedsExplicitConfirmationException(
                f"jieba only works for Chinese text, but the language is {language.title()}. Continue anyway?")

        if tokenizer == "razdel" and language not in ("russian", "other"):
            raise QueryNeedsExplicitConfirmationException(
                f"razdel is made for Russian text, but the language is {language.title()}. Continue anyway?")

        return query

    @staticmethod
    def normalise_segment(segment):
        """
        Cast token or sentence to string

        Various tokenisers and splitters return tokens/segments in different
        ways; this method ensures we always end up with a string.

        :param segment:  Segment to cast to string
        :return str:
        """
        if type(segment) is Substring:
            return segment.text
        else:
            return str(segment)
