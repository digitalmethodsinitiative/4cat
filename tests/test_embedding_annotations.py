"""
Tests for how embeddings are linked to posts, and how the similarity processor
writes annotations back to the top dataset:

- media files are named after a hash, so annotations have to be routed through
  the archive's `.metadata.json` to land on the posts they came from;
- labels are fixed in code rather than taken from the user;
- the scores of a post's files are combined into one, in the way the user chose;
- annotations are saved in batches.
"""
import json
import zipfile

import pytest

from common.lib.exceptions import ProcessorInterruptedException
from processors.machine_learning.embed_images import EmbedImages
from processors.machine_learning.embed_videos import EmbedVideos
from processors.machine_learning.embedding_similarity import EmbeddingSimilarity


class Recorder:
    """Stands in for the dataset, remembering what was logged."""

    def __init__(self):
        self.messages = []

    def log(self, message):
        self.messages.append(message)

    def update_status(self, message, is_final=False):
        self.messages.append(message)


def make_archive(tmp_path, metadata):
    archive = tmp_path / "media.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        if metadata is not None:
            handle.writestr(".metadata.json", json.dumps(metadata))
        handle.writestr("readme.txt", "not metadata")
    return archive


class ArchiveDataset:
    """
    Stands in for the media archive the metadata is read from.

    Metadata is read from a dataset rather than from a path, so this offers the
    part of the DataSet API that the reader uses. An archive that is missing,
    damaged or carries no metadata raises from here, which is what the
    processor turns into "no post IDs" rather than a failure.
    """

    def __init__(self, path, key="archivekey"):
        self.path, self.key = path, key

    def get_results_path(self):
        return self.path

    def is_finished(self):
        return True

    def get_results_folder_path(self):
        return self.path.parent / "no-results-folder"

    def read_media_metadata(self, filename=None):
        from common.lib.archive_metadata import MediaArchiveMetadata
        return MediaArchiveMetadata.read(self, filename=filename)


def make_processor(cls, tmp_path, metadata):
    processor = cls.__new__(cls)
    processor.dataset = Recorder()
    processor.source_dataset = ArchiveDataset(make_archive(tmp_path, metadata))
    processor.source_file = processor.source_dataset.get_results_path()
    return processor


# --------------------------------------------------------------------------- #
# resolving media files to the posts they came from

def test_the_metadata_links_filenames_to_posts(tmp_path):
    """
    A media file's name is a hash, so annotating it would attach the value to
    an item that does not exist. The archive's metadata says which posts it
    came from.
    """
    processor = make_processor(EmbedVideos, tmp_path, {
        "https://example.test/a": {"post_ids": ["p1", "p2"], "files": [{"filename": "abc123.mp4"}]},
        "https://example.test/b": {"post_ids": ["p3"], "files": [{"filename": "def456.mp4"}]},
    })

    metadata = processor.load_media_metadata()
    assert metadata.post_ids_for("abc123.mp4") == ["p1", "p2"]
    assert metadata.post_ids_for("def456.mp4") == ["p3"]
    # a file the metadata does not know about has no posts, and does not raise
    assert metadata.post_ids_for("never-downloaded.mp4") == []


def test_several_files_from_one_post_each_get_an_entry(tmp_path):
    """
    One download can write a video and a thumbnail. Each is its own file, so
    each is asked for separately - by name rather than by stem, which would
    have let the second quietly replace the first.
    """
    processor = make_processor(EmbedVideos, tmp_path, {
        "https://example.test/a": {
            "post_ids": ["p1"],
            "files": [{"filename": "abc.mp4"}, {"filename": "abc.jpg"}],
        },
    })

    metadata = processor.load_media_metadata()
    assert metadata.post_ids_for("abc.mp4") == ["p1"]
    assert metadata.post_ids_for("abc.jpg") == ["p1"]


def test_a_missing_or_broken_metadata_file_only_costs_the_annotations(tmp_path):
    """An archive without metadata must not stop the run."""
    assert not make_processor(EmbedImages, tmp_path, None).load_media_metadata()
    assert not make_processor(EmbedImages, tmp_path, {}).load_media_metadata()


def test_entries_without_files_are_not_items(tmp_path):
    """A failed download leaves an entry behind with no files written."""
    processor = make_processor(EmbedImages, tmp_path, {
        "https://example.test/ok": {"post_ids": ["p1"], "files": [{"filename": "ok.jpg"}]},
        "https://example.test/failed": {"post_ids": ["p2"], "success": False},
    })

    metadata = processor.load_media_metadata()
    assert list(metadata.filename_to_post_ids()) == ["ok.jpg"]
    assert [failure["post_ids"] for failure in metadata.iter_failures()] == [["p2"]]


def test_no_source_archive_is_not_a_failure(tmp_path):
    """Nothing to read means no post IDs, not an error."""
    processor = EmbedImages.__new__(EmbedImages)
    processor.dataset = Recorder()
    processor.source_dataset = ArchiveDataset(tmp_path / "never-written.zip")
    assert processor.load_media_metadata() is None


# --------------------------------------------------------------------------- #
# similarity annotations

class FakeSimilarity(EmbeddingSimilarity):
    """Captures annotations instead of writing them to the database."""

    def __init__(self, batch_size=10):
        self.dataset = Recorder()
        self.annotation_batch_size = batch_size
        self.batches = []
        self.post_scores = {}
        self.save_annotations_enabled = True
        self.parameters = {}

    def save_annotations(self, annotations, **kwargs):
        self.batches.append(list(annotations))
        return len(annotations)

    def annotate(self, results, query_text):
        """Drive the real write path, with a writer that just collects rows."""
        written = []
        for row in results:
            self.write_row(CollectingWriter(written), row)
        self.save_post_scores(self.similarity_label(query_text))
        return written


class CollectingWriter:
    """Stands in for a csv.DictWriter."""

    def __init__(self, rows):
        self.rows = rows

    def writerow(self, row):
        self.rows.append(row)


def make_results(count, posts_per_item=1):
    return [{
        "id": f"hash{i}",
        "post_ids": [f"p{i}_{n}" for n in range(posts_per_item)],
        "similarity": 0.5,
    } for i in range(count)]


def test_similarity_annotates_posts_not_filenames():
    processor = FakeSimilarity()
    processor.annotate(make_results(3, posts_per_item=2), "cats")

    item_ids = [a["item_id"] for batch in processor.batches for a in batch]
    assert len(item_ids) == 6
    assert not any(i.startswith("hash") for i in item_ids)


@pytest.mark.parametrize("parameters,expected", [
    ({}, 0.9),
    ({"combine_files": "highest"}, 0.9),
    ({"combine_files": "average"}, 0.5),
    ({"combine_files": "lowest"}, 0.1),
])
def test_scores_of_a_posts_files_are_combined(parameters, expected):
    processor = FakeSimilarity()
    processor.parameters = parameters
    results = [{"id": f"hash{i}", "filename": f"{i}.jpg", "post_ids": ["p1"], "similarity": score}
               for i, score in enumerate([0.5, 0.9, 0.1])]
    results.append({"id": "hash9", "filename": "9.jpg", "post_ids": ["p2"], "similarity": 0.3})
    written = processor.annotate(results, "cats")

    several, single = processor.batches[0]
    assert (several["item_id"], several["value"]) == ("p1", expected)
    # what each file scored is kept with the annotation
    assert several["metadata"] == {"files": {"0.jpg": 0.5, "1.jpg": 0.9, "2.jpg": 0.1}}
    # with one file there is nothing to combine or explain
    assert (single["item_id"], single["value"], single["metadata"]) == ("p2", 0.3, {})
    # the result file still has every file with its own score
    assert [row["similarity"] for row in written] == [0.5, 0.9, 0.1, 0.3]


@pytest.mark.parametrize("dataset_type,offered", [("image-embeddings", True), ("text-embeddings", False)])
def test_combining_files_is_only_offered_for_media(dataset_type, offered):
    """A text embedding always belongs to one post."""
    from processors.machine_learning.cluster_embeddings import ClusterEmbeddings

    class Node:
        def __init__(self, dataset_type, parent=None):
            self.type, self.parent = dataset_type, parent

        def get_parent(self):
            return self.parent

    embeddings = Node(dataset_type)
    clustered = Node("cluster-embeddings", parent=embeddings)
    assert ("combine_files" in ClusterEmbeddings.get_options(embeddings)) == offered
    assert ("combine_files" in EmbeddingSimilarity.get_options(embeddings)) == offered
    assert ("combine_files" in EmbeddingSimilarity.get_options(clustered)) == offered


def test_canceling_stops_saving_scores():
    processor = FakeSimilarity(batch_size=10)
    save = processor.save_annotations

    def cancel_after_saving(annotations):
        processor.interrupted = processor.INTERRUPT_CANCEL
        return save(annotations)

    processor.save_annotations = cancel_after_saving
    with pytest.raises(ProcessorInterruptedException):
        processor.annotate(make_results(25), "cats")
    assert len(processor.batches) == 1


def test_similarity_saves_in_batches():
    """Saved all at once, a large dataset hands the database one enormous list."""
    processor = FakeSimilarity(batch_size=10)
    processor.annotate(make_results(25), "cats")

    assert [len(batch) for batch in processor.batches] == [10, 10, 5]


def test_similarity_label_is_fixed_but_names_the_query():
    processor = FakeSimilarity()
    processor.annotate(make_results(1), "pictures of cats")

    label = processor.batches[0][0]["label"]
    assert label == "cosine similarity to 'pictures of cats'"


def test_similarity_label_truncates_a_long_query():
    """The query can be a whole paragraph; the label still has to be readable."""
    processor = FakeSimilarity()
    processor.annotate(make_results(1), "a " * 200)

    label = processor.batches[0][0]["label"]
    assert len(label) < 60 and label.endswith("…'")


def test_similarity_skips_empty_post_ids():
    processor = FakeSimilarity()
    processor.annotate(
        [{"id": "x", "post_ids": [None, "", "p1"], "similarity": 0.5}], "cats")

    assert [a["item_id"] for a in processor.batches[0]] == ["p1"]


# --------------------------------------------------------------------------- #
# resolving post IDs downstream, where the mapper has already been applied

def test_map_item_carries_post_ids_through():
    """
    `iterate_items()` hands processors the *mapped* item. A field the mapper
    drops is invisible downstream, which silently sent similarity scores to the
    filename hash instead of the posts.
    """
    record = {"id": "hash1", "text": "a.mp4", "filename": "a.mp4", "post_ids": ["p1", "p2"],
              "embedding": [0.1], "dimensions": 1, "model": "m",
              "original_bytes": 1, "sent_bytes": 1, "time_created": "t"}

    for processor in (EmbedVideos, EmbedImages):
        mapped = processor.map_item(record).get_item_data()
        assert mapped["post_ids"] == "p1, p2", processor.type


def test_post_ids_survive_the_round_trip_through_the_mapper():
    record = {"id": "hash1", "text": "a.mp4", "filename": "a.mp4", "post_ids": ["p1", "p2"],
              "embedding": [0.1], "dimensions": 1, "model": "m",
              "original_bytes": 1, "sent_bytes": 1, "time_created": "t"}
    mapped = EmbedVideos.map_item(record).get_item_data()

    assert EmbeddingSimilarity.resolve_post_ids(mapped, {}) == ["p1", "p2"]


@pytest.mark.parametrize("item,mapping,expected", [
    # recorded on the item itself, as a list (raw NDJSON)
    ({"id": "hash1", "post_ids": ["p1", "p2"]}, {}, ["p1", "p2"]),
    # recorded as the comma-separated string the mapper produces
    ({"id": "hash1", "post_ids": "p1, p2"}, {}, ["p1", "p2"]),
    # not recorded: fall back to what the archive metadata says, which keys
    # its files by name
    ({"id": "hash2", "filename": "hash2.mp4"}, {"hash2.mp4": ["p3"]}, ["p3"]),
    # a text embedding has no file, and its own id already is the post
    ({"id": "post42"}, {}, ["post42"]),
    # media the metadata does not know: its own ID is not that of a post
    ({"id": "hash9", "filename": "hash9.mp4"}, {"hash1.mp4": ["p1"]}, []),
    ({"id": "hash9", "filename": "hash9.mp4", "post_ids": ""}, {}, []),
    # clustered text embeddings have an empty filename
    ({"id": "post42", "filename": "", "post_ids": ""}, {}, ["post42"]),
    # blanks must not become annotations on an empty item
    ({"id": "hash1", "post_ids": "p1, , p2"}, {}, ["p1", "p2"]),
    ({"id": None}, {}, []),
])
def test_resolve_post_ids_covers_every_parent_shape(item, mapping, expected):
    assert EmbeddingSimilarity.resolve_post_ids(item, mapping) == expected


def test_similarity_reads_metadata_from_the_media_archive(tmp_path):
    """The archive is the parent of the embeddings, i.e. the grandparent here."""
    archive = make_archive(tmp_path, {
        "https://example.test/1": {"post_ids": ["p1", "p2"], "files": [{"filename": "hash1.mp4"}]},
    })

    class Source:
        def get_parent(self):
            return ArchiveDataset(archive)

    processor = EmbeddingSimilarity.__new__(EmbeddingSimilarity)
    processor.dataset = Recorder()
    processor.source_dataset = Source()

    assert processor.load_post_id_map() == {"hash1.mp4": ["p1", "p2"]}


def test_similarity_on_a_text_parent_needs_no_metadata(tmp_path):
    """A text embedding's parent is a table, not an archive; that is not a failure."""
    table = tmp_path / "texts.csv"
    table.write_text("id,body\n1,hello\n", encoding="utf-8")

    class Source:
        def __init__(self, parent):
            self.parent = parent

        def get_parent(self):
            return self.parent

    processor = EmbeddingSimilarity.__new__(EmbeddingSimilarity)
    processor.dataset = Recorder()

    processor.source_dataset = Source(ArchiveDataset(table))
    assert processor.load_post_id_map() == {}

    processor.source_dataset = Source(None)
    assert processor.load_post_id_map() == {}


# --------------------------------------------------------------------------- #
# similarity on clustered embeddings

def test_similarity_runs_on_clustered_embeddings(tmp_path, monkeypatch):
    """
    Clustering sits between the embeddings and the similarity step. The model
    and the media archive belong to the embeddings above it, and the output
    gains the cluster of each item.
    """
    import csv
    from processors.machine_learning import embedding_similarity as module

    archive_path = make_archive(tmp_path, {
        "https://example.test/1": {"post_ids": ["p1", "p2"], "files": [{"filename": "hash1.mp4"}]},
    })

    class Node:
        def __init__(self, dataset_type, parameters=None, parent=None, path=None):
            self.type, self.parameters, self.parent, self.path = dataset_type, parameters or {}, parent, path

        def get_parent(self):
            return self.parent

        def get_results_path(self):
            return self.path

        def is_finished(self):
            return True

        def get_results_folder_path(self):
            return tmp_path / "no-results-folder"

        def read_media_metadata(self, filename=None):
            from common.lib.archive_metadata import MediaArchiveMetadata
            return MediaArchiveMetadata.read(self, filename=filename)

    archive = Node("video-downloader", path=archive_path)
    embeddings = Node("video-embeddings", parameters={"model": "vllm-test-model"}, parent=archive)

    class Clustered(Node):
        num_rows = 2

        def iterate_items(self, processor=None, **kwargs):
            return iter([
                {"id": "hash1", "text": "hash1.mp4", "filename": "hash1.mp4", "post_ids": "", "cluster": 3,
                 "embedding": [1.0, 0.0]},
                {"id": "hash2", "text": "hash2.mp4", "filename": "hash2.mp4", "post_ids": "", "cluster": -1,
                 "embedding": [0.0, 1.0]},
            ])

    class Output(Recorder):
        def __init__(self):
            super().__init__()
            self.path, self.error, self.rows = tmp_path / "similarity.csv", None, 0

        def get_results_path(self):
            return self.path

        def get_staging_area(self):
            # sorting scores every item to a scratch file first, so that the
            # rows themselves are never all in memory at once
            staging = tmp_path / "staging"
            staging.mkdir(exist_ok=True)
            return staging

        def update_progress(self, progress):
            pass

        def finish(self, rows):
            self.rows = rows

        def finish_with_error(self, error):
            self.error = error

    class Config:
        def get(self, key, default=None):
            return {
                "llm.available_models": {
                    "vllm-test-model": {"local_id": "m", "server": "s", "supported_tasks": ["embed"]}},
                "llm.enabled_models": ["vllm-test-model"],
                "llm.servers": {"s": {"type": "openai-like"}},
                # a local model needs this privilege, as it does to be offered
                "llm.access": True,
            }.get(key, default)

    class Client:
        def embed(self, model_id, inputs, **kwargs):
            return [[1.0, 0.0]]

    monkeypatch.setattr(module.LLMServerClient, "get_client", staticmethod(lambda *args, **kwargs: Client()))

    processor = EmbeddingSimilarity.__new__(EmbeddingSimilarity)
    processor.dataset, processor.config, processor.log, processor.interrupted = Output(), Config(), None, False
    processor.source_dataset = Clustered("cluster-embeddings", parent=embeddings)
    processor.parameters = {"query_text": "a cat", "sort": True, "save_annotations": True}
    annotations = []
    processor.save_annotations = lambda batch, **kwargs: annotations.extend(batch) or len(batch)
    processor.process()

    assert processor.dataset.error is None, processor.dataset.error
    with processor.dataset.path.open(encoding="utf-8") as infile:
        rows = list(csv.DictReader(infile))

    assert [row["id"] for row in rows] == ["hash1", "hash2"]
    assert [row["cluster"] for row in rows] == ["3", "-1"]
    # the posts behind the file come from the archive two steps up
    assert rows[0]["post_ids"] == "p1, p2"
    # the archive does not know the second file, so it belongs to no post
    assert rows[1]["post_ids"] == ""
    assert [annotation["item_id"] for annotation in annotations] == ["p1", "p2"]
    assert any("1 files could not be linked" in message for message in processor.dataset.messages)


# --------------------------------------------------------------------------- #
# similarity results are sorted without holding every row

def run_similarity(tmp_path, texts, size=None, error=None, **parameters):
    """
    Score the given texts against a query; return the rows written.

    :param size:  The embedding size chosen when the embeddings were made
    :param error:  The error the processor should finish with
    """
    import csv as csv_module

    class Embeddings:
        type = "text-embeddings"
        parameters = {"model": "m1", "dimensions": size}
        num_rows = len(texts)

        def get_parent(self):
            return None

        def iterate_items(self, processor=None, **kwargs):
            # the first component is the similarity to the query [1, 0]
            return iter([{"id": str(i), "text": text, "embedding": [score, 1.0 - score]}
                         for i, (text, score) in enumerate(texts)])

    class Output(Recorder):
        def __init__(self):
            super().__init__()
            self.path, self.error, self.rows = tmp_path / "sorted.csv", None, 0

        def get_results_path(self):
            return self.path

        def get_staging_area(self):
            staging = tmp_path / "staging"
            staging.mkdir(exist_ok=True)
            return staging

        def update_progress(self, progress):
            pass

        def finish(self, rows):
            self.rows = rows

        def finish_with_error(self, error):
            self.error = error

    class Config:
        def get(self, key, default=None):
            return {
                "llm.available_models": {"m1": {"local_id": "m", "server": "s", "supported_tasks": ["embed"]}},
                "llm.enabled_models": ["m1"],
                "llm.servers": {"s": {"type": "openai-like"}},
                "llm.access": True,
            }.get(key, default)

    processor = EmbeddingSimilarity.__new__(EmbeddingSimilarity)
    processor.dataset, processor.config, processor.log, processor.interrupted = Output(), Config(), None, False
    processor.source_dataset = Embeddings()
    processor.parameters = {"query_text": "q", "save_annotations": False, **parameters}
    processor.embed_query_result = None
    processor.process()

    assert processor.dataset.error == error
    if error:
        return [], processor

    with processor.dataset.path.open(encoding="utf-8") as infile:
        return list(csv_module.DictReader(infile)), processor


def test_similarity_sorts_most_similar_first(tmp_path, monkeypatch):
    """
    Sorting cannot be streamed, but the rows need not be held to do it: the
    scores are sorted and the rows themselves come back off a scratch file.
    """
    from processors.machine_learning import embedding_similarity as module

    monkeypatch.setattr(module, "embed_query",
                        lambda *args, **kwargs: (module.np.asarray([1.0, 0.0]), {"local_id": "m"}, None))

    rows, processor = run_similarity(tmp_path, [("low", 0.1), ("high", 0.9), ("middle", 0.5)], sort=True)

    assert [row["text"] for row in rows] == ["high", "middle", "low"]
    assert processor.dataset.rows == 3


def test_similarity_keeps_the_original_order_when_not_sorting(tmp_path, monkeypatch):
    """Unsorted, every row can be written as it is scored."""
    from processors.machine_learning import embedding_similarity as module

    monkeypatch.setattr(module, "embed_query",
                        lambda *args, **kwargs: (module.np.asarray([1.0, 0.0]), {"local_id": "m"}, None))

    rows, _ = run_similarity(tmp_path, [("low", 0.1), ("high", 0.9), ("middle", 0.5)], sort=False)

    assert [row["text"] for row in rows] == ["low", "high", "middle"]
    # nothing was staged, because nothing had to be held back
    assert not (tmp_path / "staging").exists()


def test_similarity_ties_keep_the_order_they_were_read(tmp_path, monkeypatch):
    """A stable sort, so the same input gives the same file twice."""
    from processors.machine_learning import embedding_similarity as module

    monkeypatch.setattr(module, "embed_query",
                        lambda *args, **kwargs: (module.np.asarray([1.0, 0.0]), {"local_id": "m"}, None))

    rows, _ = run_similarity(tmp_path, [("first", 0.5), ("second", 0.5), ("third", 0.5)], sort=True)

    assert [row["text"] for row in rows] == ["first", "second", "third"]


def test_similarity_stops_at_the_admin_ceiling(tmp_path, monkeypatch):
    from processors.machine_learning import embedding_similarity as module

    monkeypatch.setattr(module, "embed_query",
                        lambda *args, **kwargs: (module.np.asarray([1.0, 0.0]), {"local_id": "m"}, None))
    monkeypatch.setattr(module, "items_to_read", lambda parameters, config, setting, available: 2)

    rows, _ = run_similarity(tmp_path, [("a", 0.9), ("b", 0.8), ("c", 0.7)], sort=True)

    assert len(rows) == 2


# --------------------------------------------------------------------------- #
# a text is embedded in the same way as the embeddings it is compared to

class ResizableModel:
    """Makes embeddings of three values, or fewer if asked, as real servers do."""

    def __init__(self):
        self.sizes = []

    def embed(self, model_id, inputs, dimensions=None, **kwargs):
        self.sizes.append(dimensions)
        return [[1.0, 0.0, 0.0][:dimensions] for _ in inputs]


@pytest.fixture
def resizable_model(monkeypatch):
    from processors.machine_learning import embedding_similarity as module

    model = ResizableModel()
    monkeypatch.setattr(module.LLMServerClient, "get_client", lambda *args, **kwargs: model)
    return model


def test_text_gets_the_size_of_the_embeddings(tmp_path, resizable_model):
    # the form's value is text, and the items have two values each
    rows, _ = run_similarity(tmp_path, [("low", 0.1), ("high", 0.9)], size="2")

    assert [row["text"] for row in rows] == ["high", "low"]
    assert resizable_model.sizes == [2]


def test_no_size_is_sent_for_full_size_embeddings(monkeypatch, resizable_model):
    """Some models refuse any request with a size, even their own full size."""
    from types import SimpleNamespace
    from processors.machine_learning import embedding_similarity as module

    monkeypatch.setattr(module, "resolve_model", lambda *args, **kwargs: ({"local_id": "m"}, {}, None))
    for parameters in ({"model": "m1", "dimensions": ""}, {"model": "m1"}):
        vector, _, error = module.embed_query(None, SimpleNamespace(parameters=parameters), "cats")
        assert error is None and len(vector) == 3

    assert resizable_model.sizes == [None, None]


def test_embeddings_of_another_size_are_explained(tmp_path, resizable_model):
    """For example if a model was replaced on the server under the same name."""
    from processors.machine_learning.embedding_similarity import get_size_error

    message = get_size_error(3, 2)
    assert "has 3 values" in message and "have 2," in message
    run_similarity(tmp_path, [("a", 0.1), ("b", 0.9)], size="", error=message)
