"""
Assign each embedding to a cluster of similar items.
"""
import json
import shutil
import sys
from collections import Counter
from pathlib import Path
from typing import Iterator

import numpy as np
import psutil

from backend.lib.processor import BasicProcessor
from common.lib.compatibility import Compatibility
from common.lib.embeddings import (COMBINE_SCORES, EMBEDDING_QUEUE, MAX_TO_ANALYSE, amount_option, file_details, is_text,
                                   items_to_read, normalise_in_place, read_embedding_matrix, save_in_batches)
from common.lib.exceptions import ProcessorException, ProcessorInterruptedException
from common.lib.item_mapping import MappedItem, value_or_missing
from common.lib.user_input import UserInput

__author__ = "Sal Hagen"
__credits__ = ["Sal Hagen"]
__maintainer__ = "Sal Hagen"
__email__ = "4cat@oilab.eu"

# Silhouette scores compare every point with every other, so they are
# computed on a sample of at most this many points
SILHOUETTE_SAMPLE = 5000


# The main 4CAT folder, where a new Python process can find 4CAT's code
FOURCAT_FOLDER = Path(__file__).resolve().parents[2]


def cluster_saved_embeddings(folder: Path):
    """
    Reduce and cluster embeddings that were saved in a folder.

    This runs in its own Python process, started by the processor below. It
    reads `embeddings.npy` and `parameters.json`, and writes `labels.npy` and,
    for HDBSCAN, `strengths.npy`. Progress goes to `messages.ndjson`, one
    `[kind, message]` per line, with kind `log`, `status` or `error`.

    :param Path folder:  Folder with the saved embeddings
    """
    with folder.joinpath("messages.ndjson").open("a", encoding="utf-8") as outfile:
        def report(kind, message):
            outfile.write(json.dumps([kind, message]) + "\n")
            outfile.flush()

        try:
            parameters = json.loads(folder.joinpath("parameters.json").read_text(encoding="utf-8"))
            # read from the file when needed, rather than all at once; "c"
            # means that changes to the array are not written to the file
            matrix = np.load(folder.joinpath("embeddings.npy"), mmap_mode="c")
            labels, strengths = ClusterEmbeddings.reduce_and_cluster(matrix, parameters, report)

            np.save(folder.joinpath("labels.npy"), labels)
            if strengths is not None:
                np.save(folder.joinpath("strengths.npy"), strengths)
        except Exception as e:
            report("error", f"{type(e).__name__}: {e}")
            raise


class ClusterEmbeddings(BasicProcessor):
    """
    Group embeddings into clusters with k-means or HDBSCAN.

    Writes the embeddings unchanged plus a `cluster` field, so that anything
    that runs on embeddings can also run on the result here. Clusters are
    numbered by size, the largest first; HDBSCAN's outliers are cluster -1.
    """
    type = "cluster-embeddings"  # job type ID
    category = "Machine learning"  # category
    title = "Cluster embeddings"  # title displayed in UI
    description = ("Assign clusters to embeddings using HDBSCAN or k-means.")
    extension = "ndjson"  # extension of result file, used internally and in UI

    compatibility = Compatibility(
        types={"text-embeddings", "video-embeddings", "image-embeddings", "audio-embeddings"},
        preferred_followups=["reduce-embeddings"],
    )

    # Label the clusters are written under when saved as annotations
    annotation_label = "embedding cluster"

    annotation_labels = {
        "cluster": annotation_label,
        "cluster_probability": "cluster membership strength",
        "cluster_concentration": "cluster concentration",
    }

    # Annotations are saved in batches of this many while writing
    annotation_batch_size = 1000

    references = [
        "[Campello, Ricardo J. G. B., Davoud Moulavi, and Jörg Sander. 2013. 'Density-Based Clustering Based on "
        "Hierarchical Density Estimates.' PAKDD 2013.](https://doi.org/10.1007/978-3-642-37456-2_14)",
        "[How HDBSCAN works](https://hdbscan.readthedocs.io/en/latest/how_hdbscan_works.html)",
        "[Basic UMAP parameters](https://umap-learn.readthedocs.io/en/latest/parameters.html)",
        "[scikit-learn: k-means](https://scikit-learn.org/stable/modules/clustering.html#k-means)",
        "[scikit-learn: silhouette score](https://scikit-learn.org/stable/modules/clustering.html#silhouette-coefficient)",
    ]

    @classmethod
    def get_queue_id(cls, remote_id, details, dataset) -> str:
        """
        Shared queue for the processors that hold a full embedding matrix.

        Each of these reads every vector of its dataset into memory at once, so
        running several at the same time multiplies the largest thing 4CAT
        allocates. One at a time instead.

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
        options = {
            "algorithm": {
                "type": UserInput.OPTION_CHOICE,
                "help": "Clustering algorithm",
                "options": {
                    "hdbscan": "HDBSCAN (finds the number of clusters)",
                    "kmeans": "K-means (a set number of clusters)",
                },
                "default": "hdbscan",
                "tooltip": "HDBSCAN finds clusters of any shape, decides how many there are, and assigns items that "
                           "fit nowhere a 'noise' cluster -1. K-means puts every item in one of a set "
                           "number of clusters, and assumes they are round and of similar size.",
            },
            "min_cluster_size": {
                "type": UserInput.OPTION_TEXT,
                "help": "Minimum cluster size",
                "default": 10,
                "min": 2,
                "max": 10000,
                "coerce_type": int,
                "tooltip": "The smallest group HDBSCAN will call a cluster. Higher values give fewer but larger "
                           "clusters as well as more noise.",
                "requires": "algorithm==hdbscan",
            },
            "min_samples": {
                "type": UserInput.OPTION_TEXT,
                "help": "Minimum samples",
                "default": 10,
                "min": 1,
                "max": 500,
                "coerce_type": int,
                "tooltip": "How many close neighbours an item needs to count as part of a dense area. Higher values "
                           "make clustering more conservative: more items become noise and clusters are denser. "
                           "Memory use grows with this number times the number of items.",
                "requires": "algorithm==hdbscan",
            },
            "n_clusters": {
                "type": UserInput.OPTION_TEXT,
                "help": "K-means: number of clusters",
                "default": 8,
                "min": 2,
                "max": 100,
                "coerce_type": int,
                "tooltip": "How many clusters to make. With automatic choice on, use this number as the max clusters to try.",
                "requires": "algorithm==kmeans",
            },
            "auto_clusters": {
                "type": UserInput.OPTION_TOGGLE,
                "help": "Find optimal number of clusters (silhouette)",
                "default": False,
                "tooltip": "Try every number of clusters from 2 up to the number above, and keep the one with the "
                           "best silhouette score (how much closer items are to their own cluster than to the next). "
                           "All scores are written to the log.",
                "requires": "algorithm==kmeans",
            },
            "reduce_first": {
                "type": UserInput.OPTION_TOGGLE,
                "help": "Reduce with UMAP first (recommended for HDBSCAN)",
                "default": True,
                "tooltip": "Cluster on a UMAP reduction of the embeddings instead of the full vectors. HDBSCAN finds "
                           "little in vectors with hundreds or thousands of dimensions, so for HDBSCAN this is "
                           "strongly recommended and k-means usually benefits too.",
            },
            "reduce_dimensions": {
                "type": UserInput.OPTION_TEXT,
                "help": "Dimensions to reduce to",
                "default": 25,
                "min": 2,
                "max": 100,
                "coerce_type": int,
                "tooltip": "Check what is recommended for k-means/HBDSCAN and test with your data.",
                "requires": "reduce_first==true",
            },
            "amount": amount_option(config, MAX_TO_ANALYSE, "Clustering on a reduction slows down on very large "
                                                            "datasets."),
            "save_annotations": {
                "type": UserInput.OPTION_ANNOTATIONS,
                "options": {
                    "cluster": "Cluster number",
                    "cluster_probability": "Cluster membership strength (HDBSCAN only)",
                    "cluster_concentration": "Cluster concentration",
                },
                "default": [],
            },
        }

        if not is_text(parent_dataset):
            options["save_annotations"]["tooltip"] = ("If a post has several files in different clusters, all their "
                                                      "clusters are listed, such as '0, 3'.")
            options["combine_files"] = {
                "type": UserInput.OPTION_CHOICE,
                "help": "For posts with several files, save the",
                "options": {
                    "lowest": "Lowest strength and concentration",
                    "average": "Average strength and concentration",
                    "highest": "Highest strength and concentration",
                },
                "default": "lowest",
                "requires": "save_annotations~=cluster_probability || save_annotations~=cluster_concentration",
                "tooltip": "An annotation has one value per post. If the lowest strength of a post is high, all of its "
                           "files fit their cluster well; if the highest is, at least one does. The values of each "
                           "file are kept too: run 'Export annotations' on the top dataset to see them.",
            }

        return options

    def process(self):
        """
        Read the embeddings, cluster them, and write them back with a cluster.

        Two passes over the embeddings: the first reads only the vectors,
        into one array; the second reads each record again to write it out
        with its cluster. Holding the records themselves in between would keep
        every vector in memory a second time, as Python numbers.
        """
        max_processed = items_to_read(self.parameters, self.config, MAX_TO_ANALYSE, self.source_dataset.num_rows)

        self.dataset.update_status("Reading embeddings")
        try:
            matrix, positions, _ = read_embedding_matrix(self.source_dataset, max_processed, self)
        except ValueError:
            self.dataset.finish_with_error("The parent dataset contains embeddings of different sizes, so they "
                                           "cannot be clustered together.")
            return

        point_count = len(positions)
        if point_count < 3:
            self.dataset.finish_with_error(f"Not enough embeddings to cluster (found {point_count}, need at least "
                                           f"3).")
            return

        normalise_in_place(matrix)

        if not self.parameters.get("reduce_first", True) and self.parameters.get("algorithm") == "hdbscan":
            self.dataset.log("Clustering the full vectors with HDBSCAN. This often finds few clusters and much noise; "
                             "reducing with UMAP first usually works better.")

        clustered = self.cluster_in_new_process(matrix)
        if clustered is None:
            del matrix
            return

        labels, probabilities = clustered
        clusters = self.renumber_by_size(labels)
        concentration = self.cluster_concentration(matrix, clusters)
        del matrix

        sizes = Counter(clusters)
        noise = sizes.pop(-1, 0)
        summary = f"Found {len(sizes):,} clusters"
        if noise:
            summary += f" and {noise:,} items that fit no cluster"
        self.dataset.log(summary + ". Cluster sizes: " +
                         ", ".join(f"{cluster}: {size:,}" for cluster, size in sorted(sizes.items())))

        save_annotations = self.parameters.get("save_annotations", [])
        post_files = {}
        post_id_map = None
        unmatched = 0

        self.dataset.update_status("Writing clustered embeddings")
        with self.dataset.get_results_path().open("w", encoding="utf-8") as outfile:
            # the second pass: the same items in the same order, so the
            # positions from the first pass say which row each one is
            row = 0
            for position, item in enumerate(self.source_dataset.iterate_items(self, get_annotations=False)):
                if self.interrupted:
                    raise ProcessorInterruptedException("Interrupted while writing clustered embeddings")
                if row == point_count:
                    break
                if position != positions[row]:
                    continue

                # a copy, so adding the cluster leaves the item itself alone
                record = dict(item.original)
                record["cluster"] = int(clusters[row])

                if probabilities is not None:
                    record["cluster_probability"] = round(float(probabilities[row]), 4)
                if record["cluster"] in concentration:
                    record["cluster_concentration"] = concentration[record["cluster"]]

                row += 1
                outfile.write(json.dumps(record, ensure_ascii=False) + "\n")

                if not save_annotations:
                    continue

                # media files are named after a hash that matches no post; the
                # posts they appeared in come from the record or the archive
                post_ids = self.get_post_ids(record)
                if post_ids is None:
                    if post_id_map is None:
                        archive = self.source_dataset.get_parent()
                        metadata = self.get_media_metadata(archive) if archive else None
                        post_id_map = metadata.filename_to_post_ids() if metadata else {}
                    post_ids = post_id_map.get(record.get("filename"), [])
                if not post_ids:
                    unmatched += 1

                # a file can belong to several posts, and a post can have several files
                values = {field: record[field] for field in self.annotation_labels if field in record}
                for post_id in post_ids:
                    post_files.setdefault(str(post_id), {})[record.get("filename") or record.get("id")] = values

        save_in_batches(self.make_annotations(post_files, save_annotations), self)
        if unmatched:
            self.dataset.log(f"{unmatched:,} files could not be linked to a post in the original dataset, so their "
                             f"clusters were not added as annotations.")

        self.dataset.update_status(summary, is_final=True)
        self.dataset.finish(point_count)

    @staticmethod
    def get_post_ids(record: dict) -> list | None:
        """
        Get the posts in the original dataset an embedding stands for.

        :param dict record:  Embedding record
        :return list|None:  Post IDs, or `None` for a media file whose posts
          were not recorded and have to be looked up in the archive
        """
        if "filename" not in record:
            return [record.get("id")]
        return record.get("post_ids") or None

    def make_annotations(self, post_files: dict, fields: list) -> Iterator[dict]:
        """
        Make one annotation per post and field.

        A post can have several files, but an annotation holds one value. All
        clusters of the files are listed, and their strength and concentration
        are combined in the way the user chose. The values of each file are
        added as metadata.

        :param dict post_files:  Per post ID, the values of each of its files
        :param list fields:  Fields to annotate
        :return Iterator[dict]:  Annotations
        """
        combine = COMBINE_SCORES[self.parameters.get("combine_files", "lowest")]
        for post_id, files in post_files.items():
            for field in fields:
                values = [file[field] for file in files.values() if field in file]
                if not values:
                    # k-means gives no strength, and items that fit no cluster
                    # have no concentration
                    continue

                if field == "cluster":
                    value = ", ".join([str(cluster) for cluster in sorted(set(values))])
                else:
                    value = str(round(combine(values), 4))

                yield {
                    "item_id": post_id,
                    "label": self.annotation_labels[field],
                    "value": value,
                    "type": "text",
                    "metadata": file_details(files),
                }

    def cluster_in_new_process(self, matrix) -> tuple | None:
        """
        Reduce and cluster the embeddings in a new Python process.

        In a separate process, clustering can be stopped when the user cancels
        it or when memory runs out. It has to be a new process, not a copy of
        the backend (which is what `multiprocessing` makes on Linux): UMAP and
        scikit-learn crash or freeze in a copy if the backend has already used
        them.

        :param matrix:  2D numpy array, one normalised embedding per row
        :return tuple|None:  `(cluster labels, membership strengths or None)`,
          or `None` if the dataset was finished with an error
        """
        folder = self.dataset.get_staging_area().resolve()
        messages_path = folder.joinpath("messages.ndjson")
        messages_path.touch()
        errors = []

        def pass_on_messages():
            while True:
                position = messages.tell()
                line = messages.readline()
                if not line.endswith("\n"):
                    # nothing new, or a line that is still being written
                    messages.seek(position)
                    return

                kind, message = json.loads(line)
                if kind == "error":
                    errors.append(f"Clustering failed: {message}")
                elif kind == "log":
                    self.dataset.log(message)
                else:
                    self.dataset.update_status(message)

        def while_clustering():
            pass_on_messages()
            if psutil.virtual_memory().percent >= 90:
                self.log.warning(f"Memory usage above 90% while clustering; terminating clustering for dataset "
                                 f"{self.dataset.key}")
                raise ProcessorException("Clustering was stopped because memory usage exceeded 90%. Try fewer items.")

        try:
            np.save(folder.joinpath("embeddings.npy"), matrix)
            folder.joinpath("parameters.json").write_text(json.dumps(self.parameters), encoding="utf-8")

            with messages_path.open(encoding="utf-8") as messages:
                process = self.run_interruptable_process(
                    [sys.executable, "-m", "processors.machine_learning.cluster_embeddings", str(folder)],
                    exception_message="Interrupted while clustering embeddings",
                    while_waiting=while_clustering,
                    cwd=FOURCAT_FOLDER,
                )
                # the last messages, sent just before the process ended
                pass_on_messages()

            if process.returncode != 0:
                self.log.warning(f"Clustering for dataset {self.dataset.key} ended with exit code "
                                 f"{process.returncode}: {process.stderr.decode('utf-8', errors='replace')[-2000:]}")
                raise ProcessorException(errors[0] if errors else f"Clustering stopped unexpectedly (exit code "
                                                                  f"{process.returncode}).")

            strengths_path = folder.joinpath("strengths.npy")
            return (np.load(folder.joinpath("labels.npy")),
                    np.load(strengths_path) if strengths_path.exists() else None)
        except ProcessorException as e:
            self.dataset.finish_with_error(str(e))
            return None
        finally:
            # the saved embeddings can be several GB, so do not keep them until
            # the results are written
            shutil.rmtree(folder, ignore_errors=True)

    @staticmethod
    def reduce_and_cluster(matrix, parameters: dict, report) -> np.ndarray:
        """
        Reduce the embeddings if asked to, and cluster them.

        :param matrix:  2D numpy array, one normalised embedding per row
        :param dict parameters:  Processor parameters
        :param report:  `function(kind, message)`, with kind `log` or `status`
        :return tuple:  `(cluster label per row, membership strength per row or
          None)`
        """
        if parameters.get("reduce_first", True):
            matrix = ClusterEmbeddings.reduce(matrix, parameters, report)

        report("status", f"Clustering {len(matrix):,} embeddings")
        return ClusterEmbeddings.cluster(matrix, parameters, report)

    @staticmethod
    def reduce(matrix, parameters: dict, report):
        """
        Reduce the embeddings with UMAP, only to find clusters in.

        Settings follow BERTopic's: `min_dist` 0 packs similar items tightly,
        which is what a clustering algorithm needs, rather than what a readable
        map needs.

        :param matrix:  2D numpy array, one normalised embedding per row
        :param dict parameters:  Processor parameters
        :param report:  `function(kind, message)`, with kind `log` or `status`
        :return:  2D numpy array with the reduced vectors
        """
        import umap

        point_count, dimensions = matrix.shape
        target = min(parameters.get("reduce_dimensions", 5), dimensions - 1, point_count - 2)
        report("status", f"Reducing {point_count:,} embeddings to {target} dimensions with UMAP before clustering; "
                         f"this may take a while")
        report("log", f"Reducing to {target} dimensions with UMAP (cosine, n_neighbors=15, min_dist=0.0) before "
                      f"clustering")

        # fixed random_state: the same input should give the same clusters
        return umap.UMAP(n_components=target, n_neighbors=min(15, point_count - 1), min_dist=0.0, metric="cosine",
                         random_state=42).fit_transform(matrix)

    @staticmethod
    def cluster(matrix, parameters: dict, report) -> np.ndarray:
        """
        Run the chosen clustering algorithm.

        :param matrix:  2D numpy array, one (normalised or reduced) vector per row
        :param dict parameters:  Processor parameters
        :param report:  `function(kind, message)`, with kind `log` or `status`
        :return tuple:  `(cluster label per row, membership strength per row or
          None)`. Labels are -1 for HDBSCAN's noise. Only HDBSCAN gives cluster strength.
        """
        point_count = len(matrix)

        if parameters.get("algorithm", "hdbscan") == "kmeans":
            from sklearn.cluster import KMeans

            most = min(parameters.get("n_clusters", 8), point_count - 1)
            if not parameters.get("auto_clusters"):
                report("log", f"Running k-means with {most} clusters")
                return KMeans(n_clusters=most, n_init="auto", random_state=42).fit_predict(matrix), None

            from sklearn.metrics import silhouette_score

            best_score, best_labels = None, None
            for count in range(2, most + 1):
                report("status", f"Trying {count} of up to {most} clusters")
                labels = KMeans(n_clusters=count, n_init="auto", random_state=42).fit_predict(matrix)
                score = silhouette_score(matrix, labels, sample_size=min(point_count, SILHOUETTE_SAMPLE),
                                         random_state=42)
                report("log", f"{count} clusters: silhouette score {score:.3f}")
                if best_score is None or score > best_score:
                    best_score, best_labels = score, labels

            report("log", f"Chose {len(set(best_labels))} clusters (silhouette score {best_score:.3f})")
            return best_labels, None

        from sklearn.cluster import HDBSCAN

        min_cluster_size = min(parameters.get("min_cluster_size", 10), point_count)
        # left unset, min_samples follows min_cluster_size, and finding each
        # item's neighbours then holds items x min_samples distances and
        # indices: over 10 GB for 130,000 items and a cluster size of 5,000
        min_samples = min(parameters.get("min_samples", 10), point_count)
        report("log", f"Running HDBSCAN with a minimum cluster size of {min_cluster_size} and {min_samples} "
                      f"minimum samples")
        # kd_tree: never fall back to brute force, which holds all distances
        # between all items at once
        clusterer = HDBSCAN(min_cluster_size=min_cluster_size, min_samples=min_samples,
                            algorithm="kd_tree", copy=False).fit(matrix)

        return clusterer.labels_, clusterer.probabilities_

    @staticmethod
    def cluster_concentration(matrix, clusters: list) -> dict:
        """
        How tightly each cluster sits together, from 0 to 1.

        The mean cosine similarity between a cluster's members and its centre.
        Calculated via full embeddings since UMAP does not preserve density.

        :param matrix:  2D numpy array, one normalised embedding per row
        :param list clusters:  Cluster number per row
        :return dict:  Concentration per cluster number
        """
        numbers = np.asarray(clusters)

        return {cluster: round(float(np.linalg.norm(matrix[numbers == cluster].mean(axis=0))), 4)
                for cluster in sorted({int(number) for number in numbers if number != -1})}

    @staticmethod
    def renumber_by_size(labels) -> list:
        """
        Number clusters by size, the largest 0, keeping noise at -1.

        The algorithms number clusters arbitrarily. By size, the numbers mean
        something, and plots can give the largest clusters the clearest colours.

        :param labels:  Cluster label per item
        :return list:  New cluster number per item
        """
        sizes = Counter(int(label) for label in labels if label != -1)
        order = {label: rank for rank, (label, _) in enumerate(sorted(sizes.items(), key=lambda kv: (-kv[1], kv[0])))}
        return [order.get(int(label), -1) for label in labels]

    @staticmethod
    def map_item(item):
        """
        Map a clustered embedding to a flat row.

        The same shape the embedding datasets map to, plus the cluster.

        :param item:  Item to map
        :return MappedItem:  Mapped item
        """
        embedding = item.get("embedding", [])

        return MappedItem({
            "id": item.get("id"),
            "text": item.get("text"),
            "cluster": item.get("cluster"),
            "cluster_probability": value_or_missing(item, "cluster_probability", -1),
            "cluster_concentration": value_or_missing(item, "cluster_concentration", -1),
            # only media embeddings have these
            "filename": value_or_missing(item, "filename", ""),
            "post_ids": ", ".join([str(post_id) for post_id in item.get("post_ids", [])])
            if "post_ids" in item else value_or_missing(item, "post_ids", ""),
            "model": item.get("model"),
            "dimensions": item.get("dimensions"),
            "embedding": " ".join([str(value) for value in embedding]),
            "timestamp": item.get("time_created"),
        })


if __name__ == "__main__":
    # not used by 4CAT when it loads this file; this is what runs in the new
    # process that `cluster_in_new_process()` starts
    cluster_saved_embeddings(Path(sys.argv[1]))
