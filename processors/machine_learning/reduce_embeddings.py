"""
Reduce embeddings to a chosen, smaller number of dimensions.
"""
import json

from backend.lib.processor import BasicProcessor
from common.lib.compatibility import Compatibility
from common.lib.embeddings import (EMBEDDING_QUEUE, MAX_TO_ANALYSE, amount_option, items_to_read,
                                   read_embedding_matrix)
from common.lib.exceptions import ProcessorInterruptedException, QueryParametersException
from common.lib.item_mapping import MappedItem, value_or_missing
from common.lib.user_input import UserInput

__author__ = "Sal Hagen"
__credits__ = ["Sal Hagen"]
__maintainer__ = "Sal Hagen"
__email__ = "4cat@oilab.eu"

# t-SNE's default Barnes-Hut method only supports up to three dimensions
TSNE_MAX_DIMENSIONS = 3


class ReduceEmbeddings(BasicProcessor):
    """
    Reduce item embeddings to N dimensions with UMAP, t-SNE or PCA.

    Kept apart from any one visualisation so the reduced coordinates are a
    result in their own right: they can be downloaded and checked, and several
    views (a 2D map, a time axis, clustering) can be built on the same reduction
    without running it again.
    """
    type = "reduce-embeddings"  # job type ID
    category = "Machine learning"  # category
    title = "Reduce dimensions of embeddings"  # title displayed in UI
    description = ("Reduce embeddings to a small number of dimensions with UMAP, t-SNE or PCA, keeping items with "
                   "similar meanings close together. Reduce to two or three dimensions to plot the result as a map.")
    extension = "ndjson"  # extension of result file, used internally and in UI

    compatibility = Compatibility(
        types={"text-embeddings", "video-embeddings", "image-embeddings", "audio-embeddings", "cluster-embeddings"},
        preferred_followups=["embedding-map", "embedding-map-3d"],
    )

    references = [
        "[Basic UMAP Parameters](https://umap-learn.readthedocs.io/en/latest/parameters.html)",
        "[Understanding UMAP](https://pair-code.github.io/understanding-umap/)",
        "[How to Use t-SNE Effectively](https://distill.pub/2016/misread-tsne/)",
        "[McInnes, Leland, John Healy, and James Melville. 2018. 'UMAP: Uniform Manifold Approximation and Projection "
        "for Dimension Reduction.' arXiv:1802.03426.](https://arxiv.org/abs/1802.03426)"
    ]

    @classmethod
    def get_queue_id(cls, remote_id, details, dataset) -> str:
        """
        Shared queue for the processors that hold a full embedding matrix.

        :param str remote_id:  Job item ID
        :param dict details:  Job details
        :param DataSet dataset:  Dataset to run job for
        :return str:  Queue ID
        """
        return EMBEDDING_QUEUE

    @classmethod
    def get_options(cls, parent_dataset=None, config=None) -> dict:
        """
        Get processor options

        :param parent_dataset DataSet:  An object representing the dataset that
            the processor would be or was run on.
        :param config ConfigManager|None config:  Configuration reader (context-aware)
        :return dict:   Options for this processor
        """
        return {
            "algorithm": {
                "type": UserInput.OPTION_CHOICE,
                "help": "Reduction algorithm",
                "options": {
                    "umap": "UMAP",
                    "tsne": "t-SNE",
                    "pca": "PCA",
                },
                "default": "umap",
                "tooltip": "UMAP keeps both local and global structure and is usually the most readable. t-SNE "
                           "separates local clusters sharply but its global layout means little, and reduces to at "
                           f"most {TSNE_MAX_DIMENSIONS} dimensions. PCA is fast and fully deterministic, but flattens "
                           "subtle structure.",
            },
            "dimensions": {
                "type": UserInput.OPTION_TEXT,
                "help": "Dimensions",
                "default": 2,
                "min": 1,
                "max": 100,
                "coerce_type": int,
                "tooltip": "Number of dimensions to reduce to. Use 2 to plot the result as a map. Higher values keep "
                           f"more structure, for example for clustering. t-SNE supports at most {TSNE_MAX_DIMENSIONS}.",
            },
            "n_neighbors": {
                "type": UserInput.OPTION_TEXT,
                "help": "UMAP: neighbours",
                "default": 15,
                "min": 2,
                "max": 200,
                "coerce_type": int,
                "tooltip": "How much of the dataset each point is compared against. Low values emphasise small local "
                           "clusters, high values emphasise overall shape.",
                "requires": "algorithm==umap",
            },
            "min_dist": {
                "type": UserInput.OPTION_TEXT,
                "help": "UMAP: minimum distance",
                "default": 0.1,
                "min": 0.0,
                "max": 0.99,
                "coerce_type": float,
                "tooltip": "How tightly points may be packed together. Lower values give denser clumps.",
                "requires": "algorithm==umap",
            },
            "perplexity": {
                "type": UserInput.OPTION_TEXT,
                "help": "t-SNE: perplexity",
                "default": 30,
                "min": 2,
                "max": 100,
                "coerce_type": int,
                "tooltip": "Roughly how many neighbours each point is balanced against. Lowered automatically if the "
                           "dataset is too small.",
                "requires": "algorithm==tsne",
            },
            "amount": amount_option(config, MAX_TO_ANALYSE, "Reduction slows down sharply on very large datasets."),
        }

    @classmethod
    def validate_query(cls, query, request, config):
        """
        Validate input

        :param dict query:  Query parameters, as submitted by the user via the web interface
        :param request:  Flask request
        :param ConfigManager config:  Configuration reader
        :return dict:  Validated query parameters
        """
        try:
            dimensions = int(query.get("dimensions", 2))
        except (TypeError, ValueError):
            raise QueryParametersException("The number of dimensions must be a whole number.")

        if query.get("algorithm") == "tsne" and dimensions > TSNE_MAX_DIMENSIONS:
            raise QueryParametersException(f"t-SNE can reduce to at most {TSNE_MAX_DIMENSIONS} dimensions. Choose "
                                           f"fewer dimensions, or use UMAP or PCA.")

        return query

    def reduce(self, vectors, dimensions):
        """
        Reduce vectors to the requested number of dimensions.

        Imports are deliberately local: `ModuleCollector` imports every
        processor at startup, and importing UMAP pulls in numba, whose JIT setup
        makes that noticeably slower for a module most installs never run.

        :param vectors:  2D numpy array of embeddings, one row per item
        :param int dimensions:  Number of dimensions to reduce to
        :return:  2D numpy array with one row of `dimensions` coordinates per item
        """
        algorithm = self.parameters.get("algorithm", "umap")
        point_count = len(vectors)

        if algorithm == "pca":
            from sklearn.decomposition import PCA
            return PCA(n_components=dimensions, random_state=42).fit_transform(vectors)

        if algorithm == "tsne":
            from sklearn.manifold import TSNE
            # perplexity must stay below the item count or sklearn refuses to run
            perplexity = min(self.parameters.get("perplexity", 30), max(2.0, (point_count - 1) / 3))
            self.dataset.log(f"Running t-SNE with perplexity {perplexity}")
            return TSNE(n_components=dimensions, perplexity=perplexity, metric="cosine", init="pca",
                        random_state=42).fit_transform(vectors)

        import umap
        # n_neighbors cannot exceed the number of other points available
        n_neighbors = min(self.parameters.get("n_neighbors", 15), point_count - 1)
        min_dist = self.parameters.get("min_dist", 0.1)
        self.dataset.log(f"Running UMAP with n_neighbors={n_neighbors}, min_dist={min_dist}")

        # cosine is the metric embeddings are meant to be compared under, and a
        # fixed random_state keeps the result reproducible - 4CAT results should
        # be retraceable, which a different layout on every run would undermine
        return umap.UMAP(n_components=dimensions, n_neighbors=n_neighbors, min_dist=min_dist, metric="cosine",
                         random_state=42).fit_transform(vectors)

    def process(self):
        """
        Read the embeddings, reduce them, and write one record per item.

        Two passes over the embeddings: the first reads only the vectors,
        into one array; the second reads each record again to write it out
        with its coordinates. Holding the records themselves in between would
        keep every vector in memory a second time, as Python numbers.
        """
        max_processed = items_to_read(self.parameters, self.config, MAX_TO_ANALYSE, self.source_dataset.num_rows)
        algorithm = self.parameters.get("algorithm", "umap")
        dimensions = self.parameters.get("dimensions", 2)

        if algorithm == "tsne" and dimensions > TSNE_MAX_DIMENSIONS:
            # validate_query already refuses this, but a job queued some other
            # way (e.g. via the API) should still fail with a readable message
            self.dataset.finish_with_error(f"t-SNE can reduce to at most {TSNE_MAX_DIMENSIONS} dimensions.")
            return

        self.dataset.update_status("Reading embeddings")
        try:
            matrix, positions, _ = read_embedding_matrix(self.source_dataset, max_processed, self)
        except ValueError:
            self.dataset.finish_with_error("The parent dataset contains embeddings of different sizes, so they "
                                           "cannot be reduced together.")
            return

        point_count = len(positions)
        if point_count < 3:
            self.dataset.finish_with_error(f"Not enough embeddings to reduce (found {point_count}, need at least 3).")
            return

        source_dimensions = matrix.shape[1]
        if dimensions >= source_dimensions:
            self.dataset.finish_with_error(f"The embeddings have {source_dimensions} dimensions, so they cannot be "
                                           f"reduced to {dimensions}.")
            return

        # UMAP's spectral initialisation and PCA both need more items than
        # dimensions; checked here rather than left to an opaque library error
        if dimensions >= point_count - 1:
            self.dataset.finish_with_error(f"Reducing to {dimensions} dimensions needs at least {dimensions + 2} "
                                           f"items; this dataset has {point_count}.")
            return

        self.dataset.update_status(f"Reducing {point_count:,} embeddings of {source_dimensions} dimensions to "
                                   f"{dimensions} with {algorithm.upper()}; this may take a while")
        coordinates = self.reduce(matrix, dimensions)
        del matrix

        self.dataset.update_status("Writing reduced embeddings")
        with self.dataset.get_results_path().open("w", encoding="utf-8") as outfile:
            # the second pass: the same items in the same order, so the
            # positions from the first pass say which row each one is
            row = 0
            for position, item in enumerate(self.source_dataset.iterate_items(self, get_annotations=False)):
                if self.interrupted:
                    raise ProcessorInterruptedException("Interrupted while writing reduced embeddings")
                if row == point_count:
                    break
                if position != positions[row]:
                    continue

                original = item.original
                # carry over what later steps need to label, colour and trace
                # the items back to their posts, but not the embedding itself
                record = {"id": original.get("id"), "text": original.get("text", "")}
                for key in ("filename", "post_ids", "cluster"):
                    if key in original:
                        record[key] = original[key]

                record.update({
                    "coordinates": [round(float(value), 6) for value in coordinates[row]],
                    "dimensions": dimensions,
                    "source_dimensions": source_dimensions,
                    "algorithm": algorithm,
                })
                row += 1
                outfile.write(json.dumps(record, ensure_ascii=False) + "\n")

        self.dataset.update_status(f"Reduced {point_count:,} embeddings to {dimensions} dimensions", is_final=True)
        self.dataset.finish(point_count)

    @staticmethod
    def map_item(item):
        """
        Map a reduced embedding to a flat row, one column per dimension.

        :param item:  Item to map
        :return MappedItem:  Mapped item
        """
        mapped = {
            "id": item.get("id"),
            "text": item.get("text"),
            # only media embeddings have these
            "filename": value_or_missing(item, "filename", ""),
            "post_ids": ", ".join([str(post_id) for post_id in item.get("post_ids", [])])
            if "post_ids" in item else value_or_missing(item, "post_ids", ""),
            "algorithm": item.get("algorithm"),
            # only clustered embeddings have this
            "cluster": value_or_missing(item, "cluster", ""),
        }

        for index, value in enumerate(item.get("coordinates", []), start=1):
            mapped[f"dimension_{index}"] = value

        return MappedItem(mapped)
