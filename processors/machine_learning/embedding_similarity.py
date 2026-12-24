"""
Rank dataset items by how close their embedding is to a given text (embedding).
"""
import csv
import json

from array import array

import numpy as np

from backend.lib.processor import BasicProcessor
from common.lib.compatibility import Compatibility
from common.lib.embeddings import (COMBINE_SCORES, MAX_TO_ANALYSE, amount_option, file_details, is_text, items_to_read,
                                   save_in_batches)
from common.lib.exceptions import LLMServerException, ProcessorInterruptedException, QueryParametersException
from common.lib.llm.llm_client import LLMServerClient, resolve_model
from common.lib.user_input import UserInput

__author__ = "Sal Hagen"
__credits__ = ["Sal Hagen"]
__maintainer__ = "Sal Hagen"
__email__ = "4cat@oilab.eu"

# Embeddings with a cluster per item; the model and media archive belong to
# the embeddings dataset above them
CLUSTERED_EMBEDDINGS = "cluster-embeddings"


def embed_query(config, embeddings, text: str, log=None) -> tuple:
    """
    Embed a text in the same way as a set of embeddings.

    The text has to be embedded by the same model that produced the vectors
    it is compared with: vectors from different models live in different
    spaces, so comparing them yields a number that means nothing. It also
    needs the embedding size that was chosen for them, since vectors of
    different lengths cannot be compared at all.

    :param config:  4CAT config reader
    :param DataSet|None embeddings:  Dataset the embeddings were made in
    :param str text:  Text to embed
    :param log:  Logger, passed on to the LLM client
    :return tuple:  `(vector, model entry, None)` on success, or
      `(None, None, error message)`
    """
    parameters = embeddings.parameters if embeddings else {}
    model_id = parameters.get("model")
    # empty if the embeddings have the model's own, full size
    size = parameters.get("dimensions")

    model, server, error = resolve_model(config, model_id, task="embed")
    if error:
        return None, None, (f"The embedding model used for the parent dataset ('{model_id}') is not available to you, "
                            f"so your text cannot be embedded in the same way. {error}")

    try:
        client = LLMServerClient.get_client(config, server, log)
        vectors = client.embed(model["local_id"], [text], dimensions=int(size) if size else None)
        vector = np.asarray(vectors[0], dtype=np.float64)
    except (LLMServerException, ValueError, IndexError) as e:
        return None, None, f"Could not embed your text: {e}"

    if not np.linalg.norm(vector):
        return None, None, "Your text produced an empty embedding; try a longer or different text."

    return vector, model, None


def get_size_error(text_size: int, item_size: int) -> str:
    """
    Explain that a text cannot be compared to embeddings of another size.

    :param int text_size:  Length of the text's embedding
    :param int item_size:  Length of the items' embeddings
    :return str:  Error message
    """
    return (f"Your text's embedding has {text_size:,} values and the items' have {item_size:,}, so they cannot be "
            f"compared. The model may have changed since the embeddings were made; if so, make them again.")


class EmbeddingSimilarity(BasicProcessor):
    """
    Embed a user-supplied text with the same model the parent dataset used, then
    score every item by the cosine similarity between the two vectors.
    """
    type = "embedding-similarity"  # job type ID
    category = "Text analysis"  # category
    title = "Calculate cosine similarity with text embedding"  # title displayed in UI
    description = ("Calculate the similarity between each embedding of the parent dataset and a self-inserted text. "
                   "Similarity is measured as cosine similarity, from -1 (opposite) to 1 (identical).")
    extension = "csv"  # extension of result file, used internally and in UI

    compatibility = Compatibility(types={"text-embeddings", "video-embeddings", "image-embeddings",
                                         "cluster-embeddings"})

    annotation_batch_size = 100

    references = [
        "[Cosine similarity](https://en.wikipedia.org/wiki/Cosine_similarity)",
    ]

    @classmethod
    def get_queue_id(cls, remote_id, details, dataset) -> str:
        """
        Shared queue for locally hosted models

        :param str remote_id:  Job item ID
        :param dict details:  Job details
        :param DataSet dataset:  Dataset to run job for
        :return str:  Queue ID
        """
        # Unique queue for locally hosted models; used by other local model processors as well
        return "local_models"

    @classmethod
    def get_options(cls, parent_dataset=None, config=None) -> dict:
        """
        Get processor options

        :param parent_dataset DataSet:  An object representing the dataset that
            the processor would be or was run on.
        :param config ConfigManager|None config:  Configuration reader (context-aware)
        :return dict:   Options for this processor
        """
        options = {
            "query_info": {
                "type": UserInput.OPTION_INFO,
                "help": "Your text is embedded with the same model the parent dataset used, since vectors from "
                        "different models cannot be compared. When the parent contains video embeddings and the "
                        "model is multimodal, this searches the videos by description.",
            },
            "query_text": {
                "type": UserInput.OPTION_TEXT_LARGE,
                "help": "Text to compare against",
                "default": "",
                "tooltip": "A word, sentence, or paragraph. Longer texts describing a theme usually work better "
                           "than single words.",
            },
            "sort": {
                "type": UserInput.OPTION_TOGGLE,
                "help": "Sort by similarity",
                "default": True,
                "tooltip": "Put the most similar items first. Disable to keep the original order of the dataset.",
            },
            "amount": amount_option(config, MAX_TO_ANALYSE, "Every item is scored and written out, and with "
                                                            "annotations on, each one also becomes a row in the "
                                                            "database."),
            "save_annotations": {
                "type": UserInput.OPTION_ANNOTATION,
                # the written label folds in the query text, which is not known
                # until the run; this is the readable stem of it
                "label": "cosine similarity",
                "default": False,
                "tooltip": "Add cosine similarities as annotations to the top dataset.",
            }
        }

        if not is_text(parent_dataset):
            options["combine_files"] = {
                "type": UserInput.OPTION_CHOICE,
                "help": "For posts with several files, save the",
                "options": {
                    "highest": "Highest similarity",
                    "average": "Average similarity",
                    "lowest": "Lowest similarity",
                },
                "default": "highest",
                "requires": "save_annotations==true",
                "tooltip": "An annotation has one value per post. Choose the highest similarity to find posts in which "
                           "any file matches your text, or the average for posts that match as a whole. The similarity "
                           "of each file is kept too: run 'Export annotations' on the top dataset to see it.",
            }

        return options

    @classmethod
    def validate_query(cls, query, request, config):
        """
        Validate input

        :param dict query:  Query parameters, as submitted by the user via the web interface
        :param request:  Flask request
        :param ConfigManager config:  Configuration reader
        :return dict:  Validated query parameters
        """
        if not query.get("query_text", "").strip():
            raise QueryParametersException("You need to provide a text to compare against.")

        return query

    def process(self):
        """
        Score each item by cosine similarity to the embedded query text.
        """
        query_text = self.parameters.get("query_text", "").strip()

        embeddings = self.get_embeddings_dataset()
        model_id = embeddings.parameters.get("model") if embeddings else None

        self.dataset.update_status(f"Embedding your text with {model_id}")
        query_vector, model, error = embed_query(self.config, embeddings, query_text, log=self.log)
        if error:
            self.dataset.finish_with_error(error)
            return

        query_norm = np.linalg.norm(query_vector)

        post_id_map = self.load_post_id_map()
        max_items = items_to_read(self.parameters, self.config, MAX_TO_ANALYSE, self.source_dataset.num_rows)

        fieldnames = ["id", "post_ids", "text", "similarity", "compared_to", "model"]
        if self.source_dataset.type == CLUSTERED_EMBEDDINGS:
            fieldnames.append("cluster")

        # the similarity of each of a post's files, to save as annotations
        self.post_scores = {}
        # files that belong to no post, so their score cannot be annotated
        self.unmatched = 0
        self.save_annotations_enabled = self.parameters.get("save_annotations", False)
        # size of items that could not be compared because it differs from the text's
        self.different_size = None

        scored = self.score_items(query_vector, query_norm, query_text, model, post_id_map, max_items, fieldnames)
        if not scored:
            error = "No comparable embeddings were found in the parent dataset."
            if self.different_size:
                error = get_size_error(len(query_vector), self.different_size)
            self.dataset.finish_with_error(error)
            return

        written, skipped = scored
        self.save_post_scores(self.similarity_label(query_text))
        if self.unmatched:
            self.dataset.log(f"{self.unmatched:,} files could not be linked to a post in the original dataset, so "
                             f"their similarity was not added as an annotation.")

        status = f"Compared {written:,} items to your text"
        if skipped:
            status += f" (skipped {skipped:,} items without a usable embedding)"
        self.dataset.update_status(status, is_final=True)
        self.dataset.finish(written)

    def score_items(self, query_vector, query_norm, query_text, model, post_id_map, max_items, fieldnames):
        """
        Score every item and write the rows, sorted if the user asked for that.

        Sorting needs every score before the first row can be written, but not
        every row: the rows go to a scratch file as they are scored, and only
        each one's score and its offset in that file are held in memory. That
        is 16 bytes an item, rather than its whole text.

        :param query_vector:  The embedded query
        :param float query_norm:  Its length
        :param str query_text:  The text that was embedded, written per row
        :param dict model:  Model metadata, for the fallback model name
        :param dict post_id_map:  Filenames to post IDs
        :param int max_items:  Most items to score
        :param list fieldnames:  Columns of the result file
        :return tuple|None:  `(rows written, items skipped)`, or `None` if
          nothing could be scored
        """
        rows = self.iterate_scores(query_vector, query_norm, query_text, model, post_id_map, max_items)

        if not self.parameters.get("sort", True):
            # the original order, so each row can be written as it is scored
            written, skipped = 0, 0
            with self.dataset.get_results_path().open("w", encoding="utf-8", newline="") as outfile:
                writer = csv.DictWriter(outfile, fieldnames=fieldnames, extrasaction="ignore")
                writer.writeheader()
                for row, skipped in rows:
                    if row is None:
                        continue
                    self.write_row(writer, row)
                    written += 1

            return (written, skipped) if written else None

        offsets, scores = array("q"), array("d")
        skipped = 0
        staging = self.dataset.get_staging_area()
        scratch_path = staging.joinpath("scored.ndjson")

        with scratch_path.open("w", encoding="utf-8") as scratch:
            for row, skipped in rows:
                if row is None:
                    continue
                offsets.append(scratch.tell())
                scores.append(row["similarity"])
                scratch.write(json.dumps(row, ensure_ascii=False) + "\n")

        if not offsets:
            return None

        self.dataset.update_status(f"Sorting {len(offsets):,} items by similarity")
        # stable, so that items scoring the same always come out in the order
        # they were read and the same input gives the same file twice
        order = np.argsort(-np.frombuffer(scores, dtype=np.float64), kind="stable")

        self.dataset.update_status("Writing results")
        with (self.dataset.get_results_path().open("w", encoding="utf-8", newline="") as outfile,
              scratch_path.open("r", encoding="utf-8") as scratch):
            writer = csv.DictWriter(outfile, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            for position, index in enumerate(order):
                if self.interrupted:
                    raise ProcessorInterruptedException("Interrupted while writing results")

                scratch.seek(offsets[index])
                self.write_row(writer, json.loads(scratch.readline()))

                if position % 1000 == 0:
                    self.dataset.update_progress(position / len(order))

        return len(order), skipped

    def iterate_scores(self, query_vector, query_norm, query_text, model, post_id_map, max_items):
        """
        Score each item in turn, yielding one row at a time.

        :param query_vector:  The embedded query
        :param float query_norm:  Its length
        :param str query_text:  The text that was embedded
        :param dict model:  Model metadata, for the fallback model name
        :param dict post_id_map:  Filenames to post IDs
        :param int max_items:  Most items to score
        :return:  Generator of `(row or None, items skipped so far)`
        """
        self.dataset.update_status("Comparing items to your text")
        skipped = 0
        scored = 0

        for i, item in enumerate(self.source_dataset.iterate_items(self)):
            if self.interrupted:
                raise ProcessorInterruptedException("Interrupted while calculating similarities")

            if scored >= max_items:
                break

            vector = item.get("embedding")
            # map_item flattens the vector to a space-separated string; the raw
            # NDJSON keeps it as a list. Accept either.
            if isinstance(vector, str):
                vector = [float(value) for value in vector.split() if value]

            if not vector or len(vector) != len(query_vector):
                # a vector of a different width cannot be compared; scoring it
                # anyway would silently produce a meaningless number
                if vector:
                    self.different_size = len(vector)
                skipped += 1
                continue

            vector = np.asarray(vector, dtype=np.float64)
            norm = np.linalg.norm(vector)
            if not norm:
                skipped += 1
                continue

            scored += 1
            yield {
                "id": item.get("id"),
                "post_ids": self.resolve_post_ids(item, post_id_map),
                "text": item.get("text"),
                # not a column, but used for the annotations
                "filename": item.get("filename"),
                "similarity": float(np.dot(query_vector, vector) / (query_norm * norm)),
                "compared_to": query_text,
                "model": item.get("model", model["local_id"]),
                # only clustered embeddings have one
                "cluster": item.get("cluster", ""),
            }, skipped

            if i % 250 == 0 and self.source_dataset.num_rows:
                self.dataset.update_progress(i / self.source_dataset.num_rows)

        # a last word on how many were left out, even if nothing was scored
        yield None, skipped

    def write_row(self, writer, row: dict) -> None:
        """
        Write one row, and remember its score if annotations were asked for.

        :param writer:  Open `csv.DictWriter`
        :param dict row:  Row to write
        """
        writer.writerow({**row, "post_ids": ", ".join([str(post_id) for post_id in row["post_ids"]])})

        if self.save_annotations_enabled:
            if not row["post_ids"]:
                self.unmatched += 1

            # a file can belong to several posts, and a post can have several files
            for post_id in row["post_ids"]:
                if post_id:
                    files = self.post_scores.setdefault(post_id, {})
                    files[row.get("filename") or row["id"]] = round(row["similarity"], 4)

    def get_embeddings_dataset(self):
        """
        Get the dataset the embeddings were made in, past any clustering step.

        Clustered embeddings carry the same vectors, but the model and the
        media archive belong to the embeddings they were made from.

        :return DataSet|None:  The embeddings dataset
        """
        dataset = self.source_dataset
        while dataset is not None and getattr(dataset, "type", None) == CLUSTERED_EMBEDDINGS:
            dataset = dataset.get_parent()
        return dataset

    def load_post_id_map(self) -> dict:
        """
        Look up post IDs for media embeddings, via the archive they came from.

        Only media embeddings need this. A text embedding is already one post.

        :return dict:  `{filename without extension: [post ID, ...]}`
        """
        embeddings = self.get_embeddings_dataset()
        parent = embeddings.get_parent() if embeddings else None
        if not parent:
            return {}

        metadata = self.get_media_metadata(parent)
        post_ids = metadata.filename_to_post_ids() if metadata else {}
        if post_ids:
            self.dataset.log(f"Found post IDs for {len(post_ids):,} media files in the archive metadata")

        return post_ids

    @staticmethod
    def resolve_post_ids(item, post_id_map: dict) -> list:
        """
        Decide which posts an embedding belongs to.

        :param item:  Embedding record from the parent dataset
        :param dict post_id_map:  Filenames to post IDs, from `.metadata.json`
        :return list:  Post IDs to attach values to; empty for a media file
          that is not known to belong to a post
        """
        recorded = item.get("post_ids")
        if recorded:
            # map_item flattens the list to a comma-separated string; the raw
            # NDJSON keeps it a list. Accept either.
            if isinstance(recorded, str):
                return [post_id.strip() for post_id in recorded.split(",") if post_id.strip()]
            return [post_id for post_id in recorded if post_id]

        # the ID of a media file is its name and not that of a post, so only the
        # archive can say which posts it came from, if any
        filename = item.get("filename")
        if filename:
            return [post_id for post_id in post_id_map.get(filename, []) if post_id]

        # a text embedding's own ID is already a post's
        item_id = item.get("id")

        return [item_id] if item_id else []

    @staticmethod
    def similarity_label(query_text: str) -> str:
        """
        The label the scores are written back under.

        :param str query_text:  The text everything was compared against
        :return str:  Annotation label
        """
        # keep the label readable when the query is a long paragraph
        shortened = query_text if len(query_text) <= 20 else query_text[:20].rstrip() + "…"
        return f"cosine similarity to '{shortened}'"

    def save_post_scores(self, label: str) -> None:
        """
        Save one score per post as an annotation, with the score of each of its
        files as metadata.

        :param str label:  Annotation label
        """
        combine = COMBINE_SCORES[self.parameters.get("combine_files", "highest")]
        save_in_batches(({
            "item_id": post_id,
            "label": label,
            "value": round(combine(files.values()), 4),
            "type": "text",
            "metadata": file_details(files),
        } for post_id, files in self.post_scores.items()), self)
