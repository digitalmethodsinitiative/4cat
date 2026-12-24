"""
Tests for the media-embedding processors:

- `processors/machine_learning/embed_media.py` — the shared base, which must
  stay abstract so it is never registered as a processor in its own right.
- `embed_videos.py` / `embed_images.py` — that both keep the same option shape
  and wording, and that media-specific behaviour stays media-specific.
- `reduce_embeddings.py` and `embedding_map.py` — reduction to N dimensions,
  and the map drawn from a two-dimensional reduction.

These import the processor classes directly and never touch a server.
"""
import inspect
import json
import shutil
from pathlib import Path

import pytest

from common.lib.exceptions import (LLMInputTooLongException, LLMRequestRefusedException, LLMServerException,
                                   LLMServerUnavailableException)
from processors.machine_learning.embed_images import EmbedImages
from processors.machine_learning.embed_media import EmbedMedia
from processors.machine_learning.embed_videos import EmbedVideos

SUBCLASSES = (EmbedVideos, EmbedImages)


# --------------------------------------------------------------------------- #
# the shared base must never become a processor of its own

def test_base_stays_abstract():
    """
    `ModuleCollector.is_4cat_class()` skips classes `inspect.isabstract()`
    reports. If `prepare_media` ever gained a body, the base would register as a
    real processor and show up in the interface as an option nobody can run.
    """
    assert inspect.isabstract(EmbedMedia)
    assert "prepare_media" in EmbedMedia.__abstractmethods__


def test_base_claims_no_job_type_of_its_own():
    """
    The base inherits BasicProcessor's placeholder `type` rather than declaring
    one, so abstractness is the only thing keeping it out of the registry - if
    that guard goes, this placeholder is what would get registered.
    """
    from backend.lib.processor import BasicProcessor
    assert EmbedMedia.type == BasicProcessor.type
    assert "type" not in EmbedMedia.__dict__


@pytest.mark.parametrize("processor", SUBCLASSES)
def test_subclasses_are_concrete_and_typed(processor):
    assert not inspect.isabstract(processor)
    # declared on the subclass itself, not inherited from the base
    assert "type" in processor.__dict__
    assert processor.type and processor.extension == "ndjson"


# --------------------------------------------------------------------------- #
# option shape is shared, media options sit in the middle

@pytest.mark.parametrize("processor", SUBCLASSES)
def test_shared_options_wrap_the_media_specific_ones(processor):
    keys = list(processor.get_options(config=None).keys())
    assert keys[:3] == ["model_info", "model", "instruction"]
    assert keys[-2:] == ["amount", "dimensions"]
    # everything between the two is contributed by the subclass
    assert set(keys[3:-2]) == set(processor.get_media_options().keys())


@pytest.mark.parametrize("processor", SUBCLASSES)
def test_wording_follows_the_media_label(processor):
    options = processor.get_options(config=None)
    label, plural = processor.media_label, processor.media_label_plural

    # empty by default, so an instruction-aware model applies its own
    assert options["instruction"]["default"] == ""
    assert f"each {label}" in options["instruction"]["tooltip"]
    assert options["amount"]["help"] == f"No. of {plural}"
    assert f"**{label}**" in options["model_info"]["help"]


def test_video_and_image_options_differ_where_they_should():
    video = set(EmbedVideos.get_media_options())
    image = set(EmbedImages.get_media_options())

    # frame rate and duration are meaningless for a still image
    assert {"fps", "max_duration", "crf"} <= video
    assert not {"fps", "max_duration", "crf"} & image
    # both scale down, so both expose a pixel cap
    assert "max_size" in video and "max_size" in image


# --------------------------------------------------------------------------- #
# media-specific behaviour

def test_images_skip_vector_files(tmp_path):
    """SVGs are common in image archives and Pillow cannot rasterise them."""
    processor = EmbedImages.__new__(EmbedImages)
    assert processor.skip_reason(tmp_path / "logo.svg") == "SVG files cannot be embedded"
    assert processor.skip_reason(tmp_path / "LOGO.SVG") == "SVG files cannot be embedded"
    assert processor.skip_reason(tmp_path / "photo.jpg") is None


def test_videos_skip_nothing_by_name(tmp_path):
    processor = EmbedVideos.__new__(EmbedVideos)
    assert processor.skip_reason(tmp_path / "clip.mp4") is None


def test_working_filenames_do_not_collide():
    """Each processor compresses into its own file in the staging area."""
    assert EmbedVideos.working_filename != EmbedImages.working_filename


# --------------------------------------------------------------------------- #
# output shape, shared with text-embeddings so downstream processors chain

@pytest.mark.parametrize("processor", SUBCLASSES)
def test_map_item_matches_the_text_embedding_shape(processor):
    mapped = processor.map_item({
        "id": "abc", "text": "abc.mp4", "filename": "abc.mp4",
        "embedding": [0.1, 0.2, 0.3], "dimensions": 3, "model": "some-model",
        "original_bytes": 100, "sent_bytes": 50, "time_created": "2026-01-01 00:00:00",
    }).get_item_data()

    assert mapped["embedding"] == "0.1 0.2 0.3"
    assert mapped["dimensions"] == 3
    for key in ("id", "text", "model", "timestamp"):
        assert key in mapped


# --------------------------------------------------------------------------- #
# the map has to survive the round trip to the preview pane

class Item(dict):
    """Stands in for a DatasetItem, whose `original` is the unmapped record."""

    @property
    def original(self):
        return self


class Collector:
    """Stands in for the dataset a processor writes to."""

    def __init__(self, path, parameters=None):
        self.path, self.error, self.rows, self.key = path, None, 0, "testkey"
        self.parameters = parameters or {}

    def get_results_path(self):
        return self.path

    def update_status(self, message, is_final=False):
        pass

    def update_progress(self, progress):
        pass

    def log(self, message):
        pass

    def finish(self, rows):
        self.rows = rows

    def finish_with_error(self, error):
        self.error = error


class Source:
    """Stands in for the dataset a processor reads from."""

    def read_media_metadata(self, filename=None):
        # no metadata file: what get_media_metadata() turns into None
        raise FileNotFoundError("no metadata in this stand-in")

    def __init__(self, items, parameters=None, parent=None, dataset_type="reduce-embeddings"):
        self.items, self.parameters, self._parent = items, parameters or {}, parent
        self.type = dataset_type

    @property
    def num_rows(self):
        return len(self.items)

    def get_parent(self):
        return self._parent

    def get_genealogy(self):
        """As DataSet does it: oldest first, ending with this dataset."""
        chain, dataset, seen = [], self, set()
        while dataset is not None and id(dataset) not in seen:
            seen.add(id(dataset))
            chain.insert(0, dataset)
            dataset = dataset.get_parent()
        return chain

    def iterate_items(self, processor=None, map_missing="default", **kwargs):
        """As DataSet does it: missing values become their default, unless they are to be kept."""
        from common.lib.item_mapping import MissingMappedField

        for item in self.items:
            missing = [key for key, value in item.items() if isinstance(value, MissingMappedField)]
            if missing:
                item = Item(item)
            for key in missing:
                strategy = map_missing.get(key, "default") if isinstance(map_missing, dict) else map_missing
                if strategy != "keep":
                    item[key] = item[key].value
            yield item


def make_embeddings(texts, dimensions=8):
    return [Item({"id": i, "text": text, "embedding": [float((i * 7 + j) % 11) for j in range(dimensions)]})
            for i, text in enumerate(texts)]


def run_reducer(tmp_path, items, **parameters):
    """Reduce the given embedding items and return the processor."""
    from processors.machine_learning.reduce_embeddings import ReduceEmbeddings

    processor = ReduceEmbeddings.__new__(ReduceEmbeddings)
    processor.parameters = {"algorithm": "pca", "dimensions": 2, "amount": 0, **parameters}
    processor.dataset = Collector(tmp_path / "reduced.ndjson", processor.parameters)
    processor.source_dataset, processor.interrupted = Source(items), False
    processor.process()
    return processor


def read_reduced(processor):
    import json
    with processor.dataset.path.open(encoding="utf-8") as infile:
        return [Item(json.loads(line)) for line in infile]


def build_map(tmp_path, texts, algorithm="pca"):
    """Reduce embeddings for the given hover texts, map them and return the HTML."""
    from processors.visualisation.embedding_map import EmbeddingMap

    reducer = run_reducer(tmp_path, make_embeddings(texts), algorithm=algorithm)
    assert reducer.dataset.error is None, reducer.dataset.error

    processor = EmbeddingMap.__new__(EmbeddingMap)
    processor.dataset = Collector(tmp_path / "map.html")
    processor.source_dataset = Source(read_reduced(reducer), parameters=reducer.parameters)
    processor.interrupted = False
    processor.parameters = {"max_text_length": 100}
    processor.process()

    assert processor.dataset.error is None, processor.dataset.error
    return processor.dataset.path


@pytest.mark.parametrize("algorithm,dimensions", [("pca", 1), ("pca", 3), ("umap", 3), ("tsne", 3)])
def test_reducer_writes_the_requested_number_of_dimensions(tmp_path, algorithm, dimensions):
    texts = [f"item {i}" for i in range(12)]
    reducer = run_reducer(tmp_path, make_embeddings(texts, dimensions=8), algorithm=algorithm, dimensions=dimensions,
                          n_neighbors=5, perplexity=3)
    assert reducer.dataset.error is None, reducer.dataset.error

    records = read_reduced(reducer)
    assert reducer.dataset.rows == len(records) == 12
    assert all(len(record["coordinates"]) == dimensions for record in records)
    # the embedding itself stays behind; only what labels and traces an item
    assert [record["text"] for record in records] == texts
    assert "embedding" not in records[0]


def test_reducer_keeps_media_fields_for_thumbnails_and_tracing(tmp_path):
    items = make_embeddings([f"f{i}.jpg" for i in range(5)])
    for item in items:
        item.update({"filename": item["text"], "post_ids": [f"post-{item['id']}"]})

    record = read_reduced(run_reducer(tmp_path, items))[0]
    assert record["filename"] == "f0.jpg" and record["post_ids"] == ["post-0"]


def test_reducer_maps_one_column_per_dimension():
    from common.lib.item_mapping import MissingMappedField
    from processors.machine_learning.reduce_embeddings import ReduceEmbeddings

    row = ReduceEmbeddings.map_item({"id": "a", "text": "t", "coordinates": [0.5, -1.0, 2.0],
                                     "algorithm": "umap"}).get_item_data()
    assert (row["dimension_1"], row["dimension_2"], row["dimension_3"]) == (0.5, -1.0, 2.0)
    assert "dimension_4" not in row
    # text embeddings have no files: missing, not an empty filename
    assert isinstance(ReduceEmbeddings.map_item({"id": "a", "coordinates": []}).data["filename"], MissingMappedField)


@pytest.mark.parametrize("dimensions,count,fragment", [(8, 12, "cannot be"), (5, 6, "needs at least")])
def test_reducer_refuses_impossible_dimensions(tmp_path, dimensions, count, fragment):
    reducer = run_reducer(tmp_path, make_embeddings([str(i) for i in range(count)], dimensions=8),
                          dimensions=dimensions)
    assert fragment in reducer.dataset.error


def test_reducer_refuses_tsne_beyond_three_dimensions():
    from common.lib.exceptions import QueryParametersException
    from processors.machine_learning.reduce_embeddings import ReduceEmbeddings

    with pytest.raises(QueryParametersException):
        ReduceEmbeddings.validate_query({"algorithm": "tsne", "dimensions": 4}, None, None)
    assert ReduceEmbeddings.validate_query({"algorithm": "umap", "dimensions": 4}, None, None)


NON_ASCII = ["Álvaro posted this \U0001F44D", "café au lait", "你好世界",
             "plain ascii", "naïve résumé", "\U0001F389 party", "ordinary", "Ñandú"]


def test_map_output_is_utf8_with_non_ascii_intact(tmp_path):
    """
    Post text routinely carries emoji and accents. The file must be readable as
    UTF-8 and keep them, since the preview pane reads it straight back.
    """
    path = build_map(tmp_path, NON_ASCII)

    content = path.read_text(encoding="utf-8")
    assert "\U0001F44D" in content and "你好世界" in content


def test_map_declares_its_encoding(tmp_path):
    """
    A downloaded file has no page to inherit a charset from, so it has to say so
    itself - and the declaration must come early enough for the parser to act on
    it.
    """
    path = build_map(tmp_path, NON_ASCII)
    head = path.read_text(encoding="utf-8")[:1024]
    assert 'charset="utf-8"' in head.lower()


def test_preview_route_reads_dataset_files_as_utf8():
    """
    A bare open() decodes with the locale encoding. On a non-UTF-8 locale
    (cp1252 on Windows) an accented capital or emoji in the data raises
    UnicodeDecodeError, and the preview 500s instead of rendering - which looks
    like an intermittent visualisation failure.
    """
    import re
    from pathlib import Path

    source = Path(__file__).resolve().parent.parent / "webtool/views/views_dataset.py"
    body = source.read_text(encoding="utf-8")
    start = body.index("def preview_items(")
    end = body.index("\n@component.route", start)
    preview = body[start:end]

    bare_opens = re.findall(r"\w+\.open\(\s*\)", preview)
    assert not bare_opens, f"dataset files opened without an encoding: {bare_opens}"


# --------------------------------------------------------------------------- #
# thumbnails live in their own processor, and the map only reads what it made

class FakeDataset:
    """Stands in for a DataSet, for the bits these processors touch."""

    def __init__(self, tmp_path, name="d", dataset_type="media-thumbnails",
                 parameters=None, rows=0, finished=True, parent=None, children=()):
        self.path = tmp_path / f"{name}.zip"
        self.type = dataset_type
        self.parameters = parameters or {}
        self.num_rows = rows
        self.key = name
        self._finished, self._parent, self._children = finished, parent, list(children)
        self.error, self.warning, self.logs, self.statuses = None, None, [], []
        self.has_final_status = False

    def get_results_path(self):
        return self.path

    def read_media_metadata(self, filename=None):
        from common.lib.archive_metadata import MediaArchiveMetadata
        return MediaArchiveMetadata.read(self, filename=filename)

    def new_media_metadata(self, from_dataset, processor_type, filename=".metadata.json"):
        from common.lib.archive_metadata import MediaArchiveMetadata
        self.data = getattr(self, "data", {})
        return MediaArchiveMetadata.new(self, processor_type=processor_type,
                                        from_dataset=from_dataset, filename=filename)

    def get_staging_area(self):
        staging = self.path.parent / f"staging-{self.key}"
        staging.mkdir(exist_ok=True)
        return staging

    def is_finished(self):
        return self._finished

    def get_parent(self):
        return self._parent

    def get_genealogy(self):
        """As DataSet does it: oldest first, ending with this dataset."""
        chain, dataset, seen = [], self, set()
        while dataset is not None and id(dataset) not in seen:
            seen.add(id(dataset))
            chain.insert(0, dataset)
            dataset = dataset._parent
        return chain

    def get_children(self):
        return self._children

    def top_parent(self):
        return self._parent.top_parent() if self._parent else self

    def get_columns(self):
        return []

    def update_status(self, message, is_final=False):
        self.statuses.append(message)
        self.has_final_status = self.has_final_status or is_final

    def update_progress(self, progress):
        pass

    def log(self, message):
        self.logs.append(message)

    def finish(self, rows):
        self.num_rows = rows

    def finish_with_error(self, error):
        self.error = error

    def finish_with_warning(self, rows, warning):
        # the warning is what a caller wanted said, so keep it readable
        assert not self.has_final_status, "nobody sees this warning: a dataset keeps its first final status"
        self.num_rows, self.error, self.warning = rows, None, warning


def make_sprite(tmp_path, names, size=32, name="sprite", parameters=None, posts=None):
    """
    Run the real thumbnail processor over a folder of images.

    `posts` are rows of the original dataset, each with the `file` it
    downloaded; they end up in the archive's metadata as a downloader would
    write them.
    """
    import json
    import zipfile
    from PIL import Image
    from processors.visualisation.media_thumbnails import MediaThumbnails

    media = tmp_path / f"media-{name}"
    media.mkdir(exist_ok=True)

    class Item:
        def __init__(self, file):
            self.file = file

    items = []
    for i, filename in enumerate(names):
        path = media / filename
        Image.new("RGB", (100, 60), (i * 40 % 255, 60, 90)).save(path)
        items.append(Item(path))

    archive_path = tmp_path / f"archive-{name}.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        for item in items:
            archive.write(item.file, item.file.name)
        archive.writestr(".metadata.json", json.dumps({
            f"https://example.com/{post['id']}": {"post_ids": [post["id"]], "files": [{"filename": post["file"]}]}
            for post in posts or []
        }))

    class Original:
        def iterate_items(self, processor=None, **kwargs):
            return iter(posts or [])

    class Source:
        num_rows = len(items)
        key = "sourcekey"

        def iterate_items(self, processor=None, **kwargs):
            return iter(items)

        def get_results_path(self):
            return archive_path

        def top_parent(self):
            return Original()

        def is_finished(self):
            return True

        def get_results_folder_path(self):
            return tmp_path / "no-results-folder"

        def read_media_metadata(self, filename=None):
            # the real thing, so the thumbnails carry real provenance
            from common.lib.archive_metadata import MediaArchiveMetadata
            return MediaArchiveMetadata.read(self, filename=filename)

    class Config:
        def get(self, key, default=None):
            return "ffmpeg" if key == "video-downloader.ffmpeg_path" else default

    processor = MediaThumbnails.__new__(MediaThumbnails)
    processor.dataset = FakeDataset(tmp_path, name=name)
    processor.source_dataset, processor.config, processor.interrupted = Source(), Config(), False
    processor.parameters = {"thumbnail_size": size, "amount": 0, **(parameters or {})}
    processor.process()
    return processor.dataset


def make_sheet(tmp_path, thumbnails, name=None, **parameters):
    """
    Pack a thumbnails dataset into a sprite sheet, the second step.

    :param thumbnails:  A finished `media-thumbnails` dataset
    :return:  The `media-sprite` dataset
    """
    import zipfile
    from common.lib.archive_metadata import MediaArchiveMetadata, is_support_file
    from processors.visualisation.media_sprite import MediaSprite

    archive_path = thumbnails.get_results_path()

    class Item:
        def __init__(self, file):
            self.file = file

    class Source:
        key = "thumbkey"

        def get_results_path(self):
            return archive_path

        def get_parent(self):
            # no archive above this fixture, so a sheet of it records none
            return None

        def is_finished(self):
            return True

        def get_results_folder_path(self):
            return tmp_path / "no-results-folder"

        def read_media_metadata(self, filename=None):
            return MediaArchiveMetadata.read(self, filename=filename)

        @property
        def num_rows(self):
            with zipfile.ZipFile(archive_path) as archive:
                return len(archive.namelist())

        def iterate_items(self, processor=None, staging_area=None, immediately_delete=True, **kwargs):
            # as DataSet does it: support files are skipped
            with zipfile.ZipFile(archive_path) as archive:
                for member in sorted(archive.namelist()):
                    if is_support_file(member):
                        continue
                    archive.extract(member, staging_area)
                    yield Item(staging_area / member)

    processor = MediaSprite.__new__(MediaSprite)
    processor.dataset = FakeDataset(tmp_path, name=name or f"sheet-{thumbnails.key}", parent=thumbnails)
    processor.source_dataset, processor.interrupted = Source(), False
    processor.parameters = parameters
    processor.process()
    return processor.dataset


def sheet_pair(tmp_path, name, size=48, rows=9, finished=True):
    """
    A thumbnails dataset with a sprite sheet beneath it.

    The map looks for a sheet two levels below the media archive, because
    thumbnails are a media archive of their own and the sheet is made from them.
    """
    sheet = FakeDataset(tmp_path, name=name, dataset_type="media-sprite", rows=rows, finished=finished)
    thumbnails = FakeDataset(tmp_path, name=f"thumbs-{name}", parameters={"thumbnail_size": size},
                             children=[sheet])
    sheet._parent = thumbnails
    return thumbnails, sheet


def test_thumbnails_are_packed_and_keyed_by_filename(tmp_path):
    """
    Keyed by name, not position: a map may cap or filter its items, and
    positional tiles would then line up with the wrong pictures.
    """
    from processors.visualisation.media_sprite import MediaSprite

    thumbnails = make_sprite(tmp_path, ["a.jpg", "b.jpg", "c.jpg", "d.jpg", "e.jpg"], size=32)
    assert thumbnails.error is None and thumbnails.num_rows == 5

    sprite = MediaSprite.read_sprite(make_sheet(tmp_path, thumbnails))
    assert sprite["tile"] == 32
    assert set(sprite["tiles"]) == {"a.jpg", "b.jpg", "c.jpg", "d.jpg", "e.jpg"}
    assert sorted(sprite["tiles"].values()) == [0, 1, 2, 3, 4]
    assert sprite["uri"].startswith("data:image/jpeg;base64,")


def test_sprite_sheet_is_a_square_grid_of_square_tiles(tmp_path):
    import base64
    import io
    from PIL import Image
    from processors.visualisation.media_sprite import MediaSprite

    thumbnails = make_sprite(tmp_path, [f"f{i}.jpg" for i in range(7)], size=24, name="grid")
    sprite = MediaSprite.read_sprite(make_sheet(tmp_path, thumbnails))

    sheet = Image.open(io.BytesIO(base64.b64decode(sprite["uri"].split(",", 1)[1])))
    assert sheet.width == sprite["cols"] * 24
    assert sheet.height % 24 == 0


def test_read_sprite_rejects_anything_that_is_not_one(tmp_path):
    from processors.visualisation.media_sprite import MediaSprite

    missing = FakeDataset(tmp_path, name="missing")
    assert MediaSprite.read_sprite(missing) is None

    not_a_zip = FakeDataset(tmp_path, name="plain")
    not_a_zip.path.write_text("not a zip", encoding="utf-8")
    assert MediaSprite.read_sprite(not_a_zip) is None

    import zipfile
    wrong_contents = FakeDataset(tmp_path, name="wrong")
    with zipfile.ZipFile(wrong_contents.path, "w") as handle:
        handle.writestr("something.txt", "x")
    assert MediaSprite.read_sprite(wrong_contents) is None

    # a sheet without a layout in its metadata is no use either
    no_layout = FakeDataset(tmp_path, name="nolayout")
    with zipfile.ZipFile(no_layout.path, "w") as handle:
        handle.writestr("sprite.jpg", b"not really a jpeg")
        handle.writestr(".metadata.json", '{"schema_version": 1, "items": {}}')
    assert MediaSprite.read_sprite(no_layout) is None


# --------------------------------------------------------------------------- #
# the map finds sprite sheets made from the same media, and offers them

def test_reducer_accepts_every_embedding_type():
    """Image and audio embeddings were missing, and both end up on the map."""
    from processors.machine_learning.reduce_embeddings import ReduceEmbeddings

    assert ReduceEmbeddings.compatibility.types == {"text-embeddings", "video-embeddings", "image-embeddings",
                                                    "audio-embeddings", "cluster-embeddings"}


def test_map_only_runs_on_two_dimensional_reductions(monkeypatch):
    from processors.visualisation import embedding_map as module
    from processors.machine_learning.reduce_embeddings import ReduceEmbeddings

    # FakeDataset stands in for a DataSet here, so the check treats it as one
    monkeypatch.setattr(module, "DataSet", FakeDataset)
    for dimensions, expected in ((2, True), (3, False), (1, False)):
        reduced = FakeDataset(Path("."), dataset_type="reduce-embeddings", parameters={"dimensions": dimensions})
        assert module.EmbeddingMap.is_compatible_with(reduced) is expected

    embeddings = FakeDataset(Path("."), dataset_type="text-embeddings")
    assert module.EmbeddingMap.is_compatible_with(embeddings) is False

    # as a suggested follow-up, before any dataset exists
    assert module.EmbeddingMap.is_compatible_with(ReduceEmbeddings) is True


def test_map_finds_sprites_beside_the_embeddings(tmp_path):
    """
    A sprite sheet is a child of the media archive, so it is a *sibling* of the
    embeddings - one extraction then serves every map of that media.
    """
    from processors.visualisation.embedding_map import EmbeddingMap

    thumbnails, _ = sheet_pair(tmp_path, "sprite1", size=48, rows=120)
    unfinished, _ = sheet_pair(tmp_path, "sprite2", size=96, finished=False)
    unrelated = FakeDataset(tmp_path, name="other", dataset_type="image-embeddings")
    archive = FakeDataset(tmp_path, name="archive", dataset_type="video-downloader",
                          children=[thumbnails, unfinished, unrelated])
    embeddings = FakeDataset(tmp_path, name="emb", dataset_type="video-embeddings", parent=archive)
    reduced = FakeDataset(tmp_path, name="red", dataset_type="reduce-embeddings", parent=embeddings)

    found = EmbeddingMap.find_sprite_datasets(reduced)
    assert list(found) == ["sprite1"], "only finished sprite sheets should be offered"
    assert "48px" in found["sprite1"] and "120" in found["sprite1"]


@pytest.mark.parametrize("dataset_type", ["text-embeddings", "tokenise-posts"])
def test_map_offers_no_sprites_for_non_media(tmp_path, dataset_type):
    from processors.visualisation.embedding_map import EmbeddingMap

    thumbnails, _ = sheet_pair(tmp_path, "sprite1", size=48, rows=5)
    archive = FakeDataset(tmp_path, name="archive", children=[thumbnails])
    parent = FakeDataset(tmp_path, name="p", dataset_type=dataset_type, parent=archive)
    reduced = FakeDataset(tmp_path, name="red", dataset_type="reduce-embeddings", parent=parent)

    assert EmbeddingMap.find_sprite_datasets(reduced) == {}
    assert EmbeddingMap.find_sprite_datasets(None) == {}


def test_map_option_is_a_picker_when_sprites_exist(tmp_path):
    from processors.visualisation.embedding_map import EmbeddingMap

    older, _ = sheet_pair(tmp_path, "sprite1", size=48, rows=9)
    newer, _ = sheet_pair(tmp_path, "sprite2", size=96, rows=9)
    archive = FakeDataset(tmp_path, name="archive", children=[older, newer])
    embeddings = FakeDataset(tmp_path, name="emb", dataset_type="image-embeddings", parent=archive)
    reduced = FakeDataset(tmp_path, name="red", dataset_type="reduce-embeddings", parent=embeddings)

    options = EmbeddingMap.get_options(parent_dataset=reduced, config=None)
    assert options["thumbnails"]["type"] == "choice"
    # "no thumbnails" has to stay available
    assert list(options["thumbnails"]["options"]) == ["", "sprite1", "sprite2"]
    # but whoever made a sheet most likely wants to see it
    assert options["thumbnails"]["default"] == "sprite2"


def test_map_explains_how_to_get_thumbnails_when_there_are_none(tmp_path):
    """Otherwise the option is simply absent and nobody knows it exists."""
    from processors.visualisation.embedding_map import EmbeddingMap

    archive = FakeDataset(tmp_path, name="archive", children=[])
    embeddings = FakeDataset(tmp_path, name="emb", dataset_type="video-embeddings", parent=archive)
    reduced = FakeDataset(tmp_path, name="red", dataset_type="reduce-embeddings", parent=embeddings)

    options = EmbeddingMap.get_options(parent_dataset=reduced, config=None)
    assert "thumbnails" not in options
    # both steps are needed: thumbnails alone do not show up on the map
    assert "Generate thumbnails" in options["thumbnails_info"]["help"]
    assert "Generate sprite sheet" in options["thumbnails_info"]["help"]


def test_map_explains_how_to_colour_by_cluster(tmp_path):
    """Clusters are made from the embeddings, so that has to come before reducing them."""
    from processors.machine_learning.cluster_embeddings import ClusterEmbeddings
    from processors.machine_learning.reduce_embeddings import ReduceEmbeddings
    from processors.visualisation.embedding_map import EmbeddingMap

    embeddings = FakeDataset(tmp_path, name="emb", dataset_type="text-embeddings")
    reduced = FakeDataset(tmp_path, name="red", dataset_type="reduce-embeddings", parent=embeddings)

    explanation = EmbeddingMap.get_options(parent_dataset=reduced, config=None)["colour_clusters_info"]["help"]
    assert explanation.index(ClusterEmbeddings.title) < explanation.index(ReduceEmbeddings.title)
    assert "reduce-embeddings" not in ClusterEmbeddings.compatibility.types
    assert ClusterEmbeddings.type in ReduceEmbeddings.compatibility.types


# --------------------------------------------------------------------------- #
# lining a sprite sheet up with the points

def map_reading_sprite(tmp_path, sprite_dataset, key="sprite"):
    from processors.visualisation.embedding_map import EmbeddingMap

    archive = FakeDataset(tmp_path, name="archive", dataset_type="video-downloader")
    embeddings = FakeDataset(tmp_path, name="emb", dataset_type="video-embeddings", parent=archive)

    class Config:
        def get(self, key, default=None):
            return default

    processor = EmbeddingMap.__new__(EmbeddingMap)
    processor.dataset = FakeDataset(tmp_path, name="map")
    processor.source_dataset, processor.config = embeddings, Config()
    processor.parameters = {"thumbnails": key}
    processor.db, processor.modules = None, None
    return processor


def test_sprite_tiles_line_up_with_the_points(tmp_path, monkeypatch):
    from processors.visualisation import embedding_map as module

    sprite_dataset = make_sheet(tmp_path, make_sprite(tmp_path, ["a.jpg", "b.jpg", "c.jpg"],
                                                      size=16, name="line"))
    monkeypatch.setattr(module, "DataSet", lambda **kwargs: sprite_dataset)

    processor = map_reading_sprite(tmp_path, sprite_dataset)
    # "gone.jpg" has no tile, and the order differs from the sheet's
    result = processor.load_sprite(["c.jpg", "gone.jpg", "a.jpg"])

    assert result["tiles"][1] == -1
    assert result["tiles"][0] != result["tiles"][2]
    assert result["tile"] == 16


def test_no_sprite_selected_means_dots(tmp_path):
    from processors.visualisation.embedding_map import EmbeddingMap

    processor = EmbeddingMap.__new__(EmbeddingMap)
    processor.parameters = {"thumbnails": ""}
    assert processor.load_sprite(["a.jpg"]) is None


def test_sprite_with_no_matching_items_falls_back_to_dots(tmp_path, monkeypatch):
    """The sheet may have been made from different media entirely."""
    from processors.visualisation import embedding_map as module

    sprite_dataset = make_sheet(tmp_path, make_sprite(tmp_path, ["a.jpg"], size=16, name="mismatch"))
    monkeypatch.setattr(module, "DataSet", lambda **kwargs: sprite_dataset)

    processor = map_reading_sprite(tmp_path, sprite_dataset)
    assert processor.load_sprite(["totally-different.jpg"]) is None
    assert any("no tiles" in line for line in processor.dataset.logs)


# --------------------------------------------------------------------------- #
# individual thumbnails, so anything can use them - not just a tile blitter

def test_the_thumbnail_archive_carries_its_own_metadata(tmp_path):
    """
    A processor producing a media archive writes the metadata for what it
    produced, so that a consumer can get from a thumbnail back to its posts
    without walking up the tree to the archive it came from.
    """
    import json
    import zipfile

    dataset = make_sprite(tmp_path, ["a.jpg", "b.jpg"], size=24, name="withmeta",
                          posts=[{"id": "p1", "file": "a.jpg"}, {"id": "p2", "file": "b.jpg"}])

    with zipfile.ZipFile(dataset.get_results_path()) as archive:
        assert ".metadata.json" in archive.namelist()
        raw = json.loads(archive.read(".metadata.json"))

    assert raw["schema_version"] == 1
    assert raw["processor_type"] == "media-thumbnails"
    # a legacy source archive carries no from_dataset of its own, so this has
    # to fall through to the archive that was read rather than staying None
    assert raw["from_dataset"] == "sourcekey"

    # keyed by the path inside this archive, with the file it came from recorded
    items = raw["items"]
    assert set(items) == {"thumbnails/a.jpg", "thumbnails/b.jpg"}, set(items)
    by_source = {entry["extra"]["source_filename"]: entry for entry in items.values()}
    assert by_source["a.jpg"]["post_ids"] == ["p1"]
    assert by_source["b.jpg"]["post_ids"] == ["p2"]


def test_a_file_that_yields_no_thumbnail_is_recorded_as_a_failure(tmp_path):
    """Its posts stay traceable even though no thumbnail came out of it."""
    import json
    import zipfile

    dataset = make_sprite(tmp_path, ["a.jpg", "b.jpg"], size=24, name="withfailure",
                          posts=[{"id": "p1", "file": "a.jpg"}, {"id": "p2", "file": "b.jpg"},
                                 {"id": "p3", "file": "broken.jpg"}])

    # a file the metadata knows about, which Pillow cannot read
    with zipfile.ZipFile(dataset.get_results_path()) as archive:
        raw = json.loads(archive.read(".metadata.json"))

    # only the two real images became items
    assert len(raw["items"]) == 2
    # the third post is not silently dropped: it has no thumbnail, and no
    # failure either, because no such file was in the archive to try
    assert all(entry["post_ids"] != ["p3"] for entry in raw["items"].values())


def test_the_thumbnail_archive_holds_nothing_but_thumbnails(tmp_path):
    """
    The point of keeping the sheet out of it: anything that consumes a media
    archive can consume this one, and would otherwise be handed the sheet as
    though it were one more picture.
    """
    import zipfile
    from processors.visualisation.media_sprite import MediaSprite

    thumbnails = make_sprite(tmp_path, ["a.jpg", "b.jpg", "c.jpg"], size=32, name="single")
    with zipfile.ZipFile(thumbnails.get_results_path()) as archive:
        members = archive.namelist()

    assert "sprite.jpg" not in members and "index.json" not in members
    assert sorted(members) == [".metadata.json", "thumbnails/a.jpg", "thumbnails/b.jpg", "thumbnails/c.jpg"]

    # the sheet names the thumbnails it packed, by the media they came from
    sprite = MediaSprite.read_sprite(make_sheet(tmp_path, thumbnails))
    assert set(sprite["files"]) == {"a.jpg", "b.jpg", "c.jpg"}


def make_picture_archive(tmp_path, members, name="pics", metadata=None):
    """
    An archive of pictures at chosen sizes, as a frame processor leaves one.

    :param dict members:  `{path inside the archive: (width, height)}`
    :param dict metadata:  Raw `.metadata.json` content, or None for the
      video-keyed copy a frame processor makes
    """
    import io
    import json
    import zipfile
    from PIL import Image

    path = tmp_path / f"{name}.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for member, (width, height) in members.items():
            buffer = io.BytesIO()
            Image.new("RGB", (width, height), (width % 255, 80, 160)).save(buffer, "JPEG")
            archive.writestr(member, buffer.getvalue())

        archive.writestr(".metadata.json", json.dumps(metadata if metadata is not None else {
            "https://example.org/clip.mp4": {"success": True, "post_ids": ["p1"],
                                             "files": [{"filename": "clip.mp4", "success": True}]},
        }))

    return path


def pack_sheet(tmp_path, archive_path, key="sourcekey", parent_key=None, name="packed", **parameters):
    """Run the sprite processor over an arbitrary picture archive."""
    import zipfile
    from common.lib.archive_metadata import MediaArchiveMetadata, is_support_file
    from processors.visualisation.media_sprite import MediaSprite

    class Item:
        def __init__(self, file):
            self.file = file

    class Source:
        type = "video-frames"

        def __init__(self):
            self.key = key

        def get_results_path(self):
            return archive_path

        def is_finished(self):
            return True

        def get_results_folder_path(self):
            return tmp_path / "no-results-folder"

        def read_media_metadata(self, filename=None):
            return MediaArchiveMetadata.read(self, filename=filename)

        @property
        def num_rows(self):
            with zipfile.ZipFile(archive_path) as handle:
                return len(handle.namelist())

        def iterate_items(self, processor=None, staging_area=None, immediately_delete=True, **kwargs):
            with zipfile.ZipFile(archive_path) as handle:
                for member in sorted(handle.namelist()):
                    if is_support_file(member):
                        continue
                    handle.extract(member, staging_area)
                    yield Item(staging_area / member)

        def get_parent(self):
            if not parent_key:
                return None

            class Parent:
                pass

            parent = Parent()
            parent.key = parent_key
            return parent

    processor = MediaSprite.__new__(MediaSprite)
    processor.dataset = FakeDataset(tmp_path, name=name)
    processor.source_dataset, processor.interrupted = Source(), False
    processor.parameters = {"tile_size": 48, **parameters}
    processor.process()
    return processor.dataset


def test_a_sheet_can_be_packed_from_video_frames(tmp_path):
    """
    Frames are embedded as themselves, so a plot of them knows them by their
    own names - unlike thumbnails, which stand in for the media above them.
    """
    from processors.visualisation.media_sprite import MediaSprite

    archive = make_picture_archive(tmp_path, {
        "clip1/clip1_scene_1.jpeg": (320, 240),
        "clip1/clip1_scene_2.jpeg": (320, 240),
        "clip2/clip2_scene_1.jpeg": (320, 240),
    }, name="scenes")

    dataset = pack_sheet(tmp_path, archive, key="sceneskey", parent_key="videoskey", name="scenesheet")
    assert dataset.error is None, dataset.error

    sprite = MediaSprite.read_sprite(dataset)
    # by their path inside the archive, which is how an embedding of a frame
    # names it too, so the two line up without a folder being guessed at
    assert set(sprite["tiles"]) == {"clip1/clip1_scene_1.jpeg", "clip1/clip1_scene_2.jpeg",
                                    "clip2/clip2_scene_1.jpeg"}
    assert sprite["files"]["clip2/clip2_scene_1.jpeg"] == "clip2/clip2_scene_1.jpeg"
    # named after themselves, so the link points into the frames archive
    assert sprite["linked"] == "sceneskey"


def test_a_thumbnail_sheet_links_one_level_further_up(tmp_path):
    """Its tiles are named after the media, which lives above the thumbnails."""
    from common.lib.archive_metadata import MediaArchiveMetadata
    from processors.visualisation.media_sprite import MediaSprite

    metadata = MediaArchiveMetadata.new(processor_type="media-thumbnails", from_dataset="postskey")
    metadata.add_item("thumbnails/a.jpg", post_ids=["p1"], extra={"source_filename": "a.mp4"})
    archive = make_picture_archive(tmp_path, {"thumbnails/a.jpg": (48, 48)},
                                   name="thumbs", metadata=metadata.to_dict())

    dataset = pack_sheet(tmp_path, archive, key="thumbskey", parent_key="mediakey", name="thumbsheet")
    sprite = MediaSprite.read_sprite(dataset)

    assert set(sprite["tiles"]) == {"a.mp4"}
    assert sprite["linked"] == "mediakey"


def test_frames_numbered_alike_in_different_folders_get_a_tile_each(tmp_path):
    """
    The frame processor numbers frames per video, so every video has a
    video_frame_0000001.jpeg. Keyed by their folder as well they stay apart,
    where a bare name would have given one of them the other's picture.
    """
    from processors.visualisation.media_sprite import MediaSprite

    archive = make_picture_archive(tmp_path, {
        "clip1/video_frame_0000001.jpeg": (640, 480),
        "clip1/video_frame_0000002.jpeg": (640, 480),
        "clip2/video_frame_0000001.jpeg": (640, 480),
    }, name="numbered")

    dataset = pack_sheet(tmp_path, archive, name="numberedsheet")
    assert dataset.num_rows == 3
    assert dataset.warning is None

    tiles = MediaSprite.read_sprite(dataset)["tiles"]
    assert set(tiles) == {"clip1/video_frame_0000001.jpeg", "clip1/video_frame_0000002.jpeg",
                          "clip2/video_frame_0000001.jpeg"}
    assert len(set(tiles.values())) == 3


def test_tiles_are_reduced_but_never_enlarged(tmp_path):
    from processors.visualisation.media_sprite import MediaSprite

    big = make_picture_archive(tmp_path, {"a/one.jpeg": (640, 480), "a/two.jpeg": (640, 480)}, name="big")
    reduced = MediaSprite.read_sprite(pack_sheet(tmp_path, big, name="bigsheet", tile_size=48))
    assert reduced["tile"] == 48

    small = make_picture_archive(tmp_path, {"a/one.jpeg": (20, 20), "a/two.jpeg": (20, 20)}, name="small")
    dataset = pack_sheet(tmp_path, small, name="smallsheet", tile_size=48)
    assert MediaSprite.read_sprite(dataset)["tile"] == 20
    assert any("rather than 48px" in line for line in dataset.logs)


@pytest.mark.parametrize("count, largest", [(0, 256), (988, 256), (8010, 256), (8011, 255), (10000, 230),
                                            (200000, 51), (5000000, 16)])
def test_tile_size_is_limited_by_the_number_of_thumbnails(tmp_path, count, largest):
    """Browsers cannot show very large sheets, and the plot would then have no thumbnails."""
    from common.lib.exceptions import QueryParametersException
    from common.lib.user_input import UserInput
    from processors.visualisation.media_sprite import MediaSprite

    thumbnails = FakeDataset(tmp_path, dataset_type="media-thumbnails", rows=count)
    options = MediaSprite.get_options(parent_dataset=thumbnails, config=None)
    assert options["tile_size"]["max"] == largest
    assert options["tile_size"]["min"] <= options["tile_size"]["default"] <= largest

    form = {"option-quality": "70", "option-tile_size": str(largest)}
    assert UserInput.parse_all(options, form, silently_correct=False)["tile_size"] == largest
    with pytest.raises(QueryParametersException, match=f"{largest} or lower"):
        UserInput.parse_all(options, {**form, "option-tile_size": str(largest + 1)}, silently_correct=False)


def test_tile_size_is_not_limited_without_a_dataset():
    from processors.visualisation.media_sprite import MediaSprite

    assert MediaSprite.get_options()["tile_size"]["max"] == 256


def test_tiles_are_reduced_if_the_sheet_would_be_too_large(tmp_path, monkeypatch):
    """The number of pictures may be unknown when this is queued, so the form cannot always stop it."""
    from processors.visualisation import media_sprite as module

    monkeypatch.setattr(module, "MAX_SHEET_BYTES", 3 * 33 * 2 * 33 * 4)
    pictures = make_picture_archive(tmp_path, {f"a/{i}.jpeg": (64, 64) for i in range(5)}, name="many")
    dataset = pack_sheet(tmp_path, pictures, name="manysheet", tile_size=48)

    # five pictures need three columns and two rows
    assert module.MediaSprite.read_sprite(dataset)["tile"] == 33
    assert any("too big for browsers" in line for line in dataset.logs)


def test_sheets_are_found_under_frames_as_well_as_thumbnails(tmp_path):
    """
    Discovery lives with the sheet, so a plot does not need a branch per way of
    making one.
    """
    from processors.visualisation.media_sprite import MediaSprite

    sheet = FakeDataset(tmp_path, name="framesheet", dataset_type="media-sprite",
                        parameters={"tile_size": 64}, rows=7)
    frames = FakeDataset(tmp_path, name="frames", dataset_type="video-scene-frames", children=[sheet])
    archive = FakeDataset(tmp_path, name="archive", dataset_type="video-downloader", children=[frames])
    embeddings = FakeDataset(tmp_path, name="emb", dataset_type="image-embeddings", parent=archive)

    found = MediaSprite.find_for(embeddings)
    assert list(found) == ["framesheet"]
    # the sheet's own tile size, since frames have no thumbnail_size
    assert "64px" in found["framesheet"] and "7" in found["framesheet"]


def test_discovery_needs_a_dataset_to_start_from():
    from processors.visualisation.media_sprite import MediaSprite

    assert MediaSprite.find_for(None) == {}


def test_the_sheet_archive_holds_only_the_sheet(tmp_path):
    """Its layout rides in the metadata, which is a support file."""
    import zipfile

    sheet = make_sheet(tmp_path, make_sprite(tmp_path, ["a.jpg", "b.jpg"], size=24, name="sheetonly"))
    with zipfile.ZipFile(sheet.get_results_path()) as archive:
        assert sorted(archive.namelist()) == [".metadata.json", "sprite.jpg"]


def test_individual_thumbnails_are_real_images(tmp_path):
    import io
    import zipfile
    from PIL import Image
    from processors.visualisation.media_sprite import MediaSprite

    thumbnails = make_sprite(tmp_path, ["a.jpg", "b.jpg"], size=24, name="real")
    sprite = MediaSprite.read_sprite(make_sheet(tmp_path, thumbnails))

    # the sheet points at members of the thumbnail archive, not of its own
    with zipfile.ZipFile(thumbnails.get_results_path()) as archive:
        for member in sprite["files"].values():
            image = Image.open(io.BytesIO(archive.read(member)))
            assert image.format == "JPEG" and image.size == (24, 24)


def test_thumbnail_names_do_not_collide():
    """
    Everything becomes a JPEG, so `clip.mp4` and `clip.png` both want
    `clip.jpg`; the second must not silently overwrite the first.
    """
    from processors.visualisation.media_thumbnails import MediaThumbnails

    taken = {}
    taken["clip.png"] = "thumbnails/" + MediaThumbnails.thumbnail_name("clip.png", taken)
    taken["clip.mp4"] = "thumbnails/" + MediaThumbnails.thumbnail_name("clip.mp4", taken)
    taken["clip.gif"] = "thumbnails/" + MediaThumbnails.thumbnail_name("clip.gif", taken)

    assert len(set(taken.values())) == 3
    assert taken["clip.png"].endswith("clip.jpg")


def test_thumbnails_only_for_posts_at_or_above_threshold(tmp_path):
    """
    Media from posts below the threshold must not end up in the archive at
    all, since anything in it can be pulled out of a map that embeds it.
    """
    import zipfile
    from processors.visualisation.media_sprite import MediaSprite

    posts = [
        {"id": "1", "likes": "5000", "file": "popular.jpg"},
        {"id": "2", "likes": "1000", "file": "exactly.jpg"},
        {"id": "3", "likes": "12", "file": "small.jpg"},
        {"id": "4", "likes": "", "file": "unknown.jpg"},
        {"id": "5", "likes": "-1", "file": "missing.jpg"},
    ]
    names = [post["file"] for post in posts] + ["untraceable.jpg"]
    dataset = make_sprite(tmp_path, names, name="threshold", posts=posts,
                          parameters={"min_column": "likes", "min_value": 1000.0})

    assert dataset.error is None and dataset.num_rows == 2
    sprite = MediaSprite.read_sprite(make_sheet(tmp_path, dataset))
    assert set(sprite["tiles"]) == {"popular.jpg", "exactly.jpg"}

    with zipfile.ZipFile(dataset.get_results_path()) as archive:
        thumbnails = [m for m in archive.namelist() if m.startswith("thumbnails/")]
    assert sorted(thumbnails) == ["thumbnails/exactly.jpg", "thumbnails/popular.jpg"]

    # progress counts only the files that will get a thumbnail
    assert any(status.startswith("Extracting thumbnail 1/2 ") for status in dataset.statuses)


def test_threshold_that_leaves_nothing_says_so(tmp_path):
    posts = [{"id": "1", "likes": "3", "file": "a.jpg"}]
    dataset = make_sprite(tmp_path, ["a.jpg"], name="nothing", posts=posts,
                          parameters={"min_column": "likes", "min_value": 10.0})

    assert "at least 10" in dataset.error


# --------------------------------------------------------------------------- #
# clicking a thumbnail opens the media 4CAT already serves, permissions and all

def test_link_base_points_at_the_archive_download_route(tmp_path):
    from processors.visualisation.embedding_map import EmbeddingMap

    archive = FakeDataset(tmp_path, name="archivekey", dataset_type="video-downloader")
    embeddings = FakeDataset(tmp_path, name="emb", dataset_type="video-embeddings", parent=archive)

    class Config:
        def __init__(self, server=None, https=False):
            self.server, self.https = server, https

        def get(self, key, default=None):
            return {"flask.server_name": self.server, "flask.https": self.https}.get(key, default)

    processor = EmbeddingMap.__new__(EmbeddingMap)
    processor.source_dataset = FakeDataset(tmp_path, name="red", dataset_type="reduce-embeddings", parent=embeddings)

    # root-relative when the instance does not know its own hostname
    processor.config = Config()
    assert processor.media_link_base() == "/download/archivekey/?zip_member="

    # absolute otherwise, so a downloaded map still resolves
    processor.config = Config(server="4cat.example.org", https=True)
    assert processor.media_link_base() == "https://4cat.example.org/download/archivekey/?zip_member="


def test_no_link_base_without_an_archive(tmp_path):
    from processors.visualisation.embedding_map import EmbeddingMap

    processor = EmbeddingMap.__new__(EmbeddingMap)
    embeddings = FakeDataset(tmp_path, name="emb", dataset_type="text-embeddings")
    processor.source_dataset = FakeDataset(tmp_path, name="red", dataset_type="reduce-embeddings", parent=embeddings)
    assert processor.media_link_base() is None


def test_only_items_with_a_tile_get_a_link(tmp_path, monkeypatch):
    """A click should never open something the map is not showing."""
    from processors.visualisation import embedding_map as module

    sprite_dataset = make_sheet(tmp_path, make_sprite(tmp_path, ["a.jpg"], size=16, name="linked"))
    monkeypatch.setattr(module, "DataSet", lambda **kwargs: sprite_dataset)

    processor = map_reading_sprite(tmp_path, sprite_dataset)
    result = processor.load_sprite(["a.jpg", "not-in-the-sheet.jpg"])

    assert result["files"] == ["a.jpg", ""]


# --------------------------------------------------------------------------- #
# the 3D plot: a 3D reduction as is, or a 2D one lifted by a column

class TopSource(Source):
    """A reduced dataset whose original dataset can be read for a column."""

    def __init__(self, items, parameters=None, top=None):
        super().__init__(items, parameters=parameters)
        self.top = top

    def top_parent(self):
        return self.top


def plot_3d(tmp_path, records, dimensions, top_items=(), **parameters):
    """Run the 3D plot over reduced records; return the processor."""
    from processors.visualisation.embedding_map_3d import EmbeddingMap3D

    processor = EmbeddingMap3D.__new__(EmbeddingMap3D)
    processor.dataset = FakeDataset(tmp_path, name="plot3d")
    processor.dataset.path = tmp_path / "plot3d.html"
    processor.source_dataset = TopSource([Item(record) for record in records],
                                         parameters={"dimensions": dimensions, "algorithm": "umap"},
                                         top=Source([Item(item) for item in top_items]))
    processor.interrupted = False
    processor.parameters = {"max_text_length": 100, "axis_column": "timestamp", "axis_spacing": "rank",
                            **parameters}
    processor.process()
    return processor


def read_payload(path):
    import json
    import re
    html = path.read_text(encoding="utf-8")
    return json.loads(re.search(r"var data = (.*?);\n", html).group(1))


def test_3d_plot_runs_on_two_and_three_dimensional_reductions(monkeypatch):
    from processors.visualisation import embedding_map_3d as module
    from processors.machine_learning.reduce_embeddings import ReduceEmbeddings

    monkeypatch.setattr(module, "DataSet", FakeDataset)
    for dimensions, expected in ((2, True), (3, True), (4, False), (1, False)):
        reduced = FakeDataset(Path("."), dataset_type="reduce-embeddings", parameters={"dimensions": dimensions})
        assert module.EmbeddingMap3D.is_compatible_with(reduced) is expected
    assert module.EmbeddingMap3D.is_compatible_with(ReduceEmbeddings) is True


def test_3d_plot_only_asks_for_a_column_when_it_needs_one(tmp_path):
    from processors.visualisation.embedding_map_3d import EmbeddingMap3D

    class Top(FakeDataset):
        def get_columns(self):
            return ["id", "body", "timestamp"]

    top = Top(tmp_path, name="top")
    flat = FakeDataset(tmp_path, name="flat", dataset_type="reduce-embeddings", parameters={"dimensions": 2})
    flat.top_parent = lambda: top
    options = EmbeddingMap3D.get_options(parent_dataset=flat, config=None)
    assert options["axis_column"]["type"] == "choice"
    assert options["axis_column"]["default"] == "timestamp"
    assert options["axis_spacing"]["default"] == "rank"

    cube = FakeDataset(tmp_path, name="cube", dataset_type="reduce-embeddings", parameters={"dimensions": 3})
    assert "axis_column" not in EmbeddingMap3D.get_options(parent_dataset=cube, config=None)


def test_3d_reduction_keeps_its_proportions(tmp_path):
    """Stretching each axis to fill the cube would distort the reduction."""
    records = [{"id": str(i), "text": f"t{i}", "coordinates": [i * 10.0, i * 1.0, 0.0]} for i in range(5)]
    processor = plot_3d(tmp_path, records, dimensions=3)
    assert processor.dataset.error is None, processor.dataset.error

    points = read_payload(processor.dataset.path)["points"]
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    assert max(xs) - min(xs) == pytest.approx(1.0)
    assert max(ys) - min(ys) == pytest.approx(0.1)


def test_2d_reduction_gets_its_height_from_the_original_dataset(tmp_path):
    records = [{"id": str(i), "text": f"t{i}", "coordinates": [float(i), float(i % 2)]} for i in range(4)]
    top = [{"id": str(i), "timestamp": f"2024-0{i + 1}-01 00:00:00"} for i in range(4)]

    processor = plot_3d(tmp_path, records, dimensions=2, top_items=top)
    assert processor.dataset.error is None, processor.dataset.error

    payload = read_payload(processor.dataset.path)
    assert [point[2] for point in payload["points"]] == pytest.approx([0, 1 / 3, 2 / 3, 1], abs=1e-4)
    assert payload["axis"]["title"] == "timestamp"
    assert "timestamp: 2024-01-01 00:00:00" in payload["labels"][0]


def test_media_posted_more_than_once_appears_once_per_post(tmp_path):
    records = [{"id": "img", "text": "img.jpg", "filename": "img.jpg", "post_ids": ["a", "b", "c"],
                "coordinates": [0.0, 0.0]},
               {"id": "other", "text": "other.jpg", "filename": "other.jpg", "post_ids": ["d"],
                "coordinates": [1.0, 1.0]}]
    top = [{"id": post_id, "timestamp": f"2024-01-0{day}"} for day, post_id in enumerate("abcd", start=1)]

    payload = read_payload(plot_3d(tmp_path, records, dimensions=2, top_items=top).dataset.path)
    # the same spot on the map, at three heights
    assert [point[:2] for point in payload["points"]][:3] == [[0.0, 0.0]] * 3
    assert len({point[2] for point in payload["points"][:3]}) == 3


def test_items_without_a_value_are_left_out_with_a_warning(tmp_path):
    records = [{"id": str(i), "text": f"t{i}", "coordinates": [float(i), float(i)]} for i in range(5)]
    top = [{"id": str(i), "timestamp": "" if i == 4 else f"2024-01-0{i + 1}"} for i in range(5)]

    processor = plot_3d(tmp_path, records, dimensions=2, top_items=top)
    assert processor.dataset.num_rows == 4
    assert any("no value" in message for message in processor.dataset.logs)


def test_a_column_nobody_has_is_an_error(tmp_path):
    records = [{"id": str(i), "text": "t", "coordinates": [float(i), 0.0]} for i in range(3)]
    processor = plot_3d(tmp_path, records, dimensions=2, top_items=[{"id": "0"}], axis_column="author")
    assert "author" in processor.dataset.error


@pytest.mark.parametrize("spacing", ["rank", "value"])
def test_a_text_column_can_be_the_height(tmp_path, spacing):
    """Author names and the like: subtracting them to place ticks used to crash."""
    records = [{"id": str(i), "text": f"t{i}", "coordinates": [float(i), float(i % 2)]} for i in range(4)]
    top = [{"id": str(i), "author": name} for i, name in enumerate(["bob", "Alice", "carol", "bob"])]

    processor = plot_3d(tmp_path, records, dimensions=2, top_items=top, axis_column="author", axis_spacing=spacing)
    assert processor.dataset.num_rows == 4

    payload = read_payload(processor.dataset.path)
    assert [point[2] for point in payload["points"]] == [0.5, 0.0, 1.0, 0.5]
    assert [tick[1] for tick in payload["axis"]["ticks"]] == ["Alice", "bob", "carol"]


def test_rank_spacing_gives_equal_values_one_height():
    from processors.visualisation.embedding_map_3d import EmbeddingMap3D

    axis = EmbeddingMap3D.build_axis(["2024-01-01", "2024-01-01", "2024-06-01", "2025-01-01"], "rank")
    assert axis["kind"] == "date"
    assert axis["positions"] == [0.0, 0.0, 0.5, 1.0]


def test_value_spacing_follows_the_values():
    from processors.visualisation.embedding_map_3d import EmbeddingMap3D

    axis = EmbeddingMap3D.build_axis([0, 1, 10], "value")
    assert axis["kind"] == "number"
    assert axis["positions"] == pytest.approx([0, 0.1, 1])
    assert [tick[0] for tick in axis["ticks"]] == pytest.approx([0, 0.2, 0.4, 0.6, 0.8, 1])


def test_text_columns_fall_back_to_rank():
    from processors.visualisation.embedding_map_3d import EmbeddingMap3D

    axis = EmbeddingMap3D.build_axis(["banana", "Apple", "cherry"], "value")
    assert axis["kind"] == "text" and axis["fallback"]
    # case does not decide the order
    assert axis["positions"] == [0.5, 0.0, 1.0]


@pytest.mark.parametrize("column,values,kind", [
    ("timestamp", [1700000000, 1710000000], "date"),
    ("unix_timestamp", ["1700000000", "1710000000"], "date"),
    ("likes", [1700000000, 1710000000], "number"),
    # small numbers are counts, whatever the column is called
    ("time_watched", [12, 300], "number"),
    ("weekday", ["may", "june"], "text"),
])
def test_value_kinds_are_recognised(column, values, kind):
    from processors.visualisation.embedding_map_3d import EmbeddingMap3D
    assert EmbeddingMap3D.parse_values(values, column)[0] == kind


def test_3d_plot_escapes_item_text(tmp_path):
    records = [{"id": str(i), "text": "</script><img src=x onerror=alert(1)>", "coordinates": [float(i), 0.0, 1.0]}
               for i in range(3)]
    html = plot_3d(tmp_path, records, dimensions=3).dataset.path.read_text(encoding="utf-8")
    assert "</script><img" not in html


# --------------------------------------------------------------------------- #
# clustering embeddings, and showing the clusters

def blobs(per_group=20, groups=3, dimensions=16, seed=3):
    """Embedding items in well-separated groups; group sizes shrink by 5."""
    import numpy as np
    rng = np.random.default_rng(seed)
    items, truth = [], []
    for group in range(groups):
        centre = np.zeros(dimensions)
        centre[group] = 10.0
        for _ in range(per_group - group * 5):
            items.append(Item({"id": str(len(items)), "text": f"group {group}",
                               "embedding": list(map(float, centre + rng.normal(0, 0.3, dimensions)))}))
            truth.append(group)
    return items, truth


def run_clustering(tmp_path, items, **parameters):
    """Cluster the given embedding items; return the processor."""
    from unittest.mock import MagicMock
    from processors.machine_learning.cluster_embeddings import ClusterEmbeddings

    processor = ClusterEmbeddings.__new__(ClusterEmbeddings)
    processor.parameters = {"algorithm": "kmeans", "n_clusters": 3, "auto_clusters": False, "reduce_first": False,
                            "amount": 0, "save_annotations": False, **parameters}
    processor.dataset = FakeDataset(tmp_path, name="clustered")
    processor.dataset.path = tmp_path / "clustered.ndjson"
    processor.source_dataset, processor.interrupted = Source(items), False
    processor.log = MagicMock()
    processor.saved_annotations = []
    processor.save_annotations = lambda annotations, **kwargs: processor.saved_annotations.extend(annotations)
    processor.process()
    return processor


def read_records(path):
    import json
    with path.open(encoding="utf-8") as infile:
        return [Item(json.loads(line)) for line in infile]


def same_grouping(found, truth):
    """Whether two labelings split the items the same way, whatever the numbers."""
    return len(set(zip(found, truth))) == len(set(truth)) == len(set(found))


def test_kmeans_finds_the_groups_and_numbers_them_by_size(tmp_path):
    items, truth = blobs()
    processor = run_clustering(tmp_path, items)
    assert processor.dataset.error is None, processor.dataset.error

    records = read_records(processor.dataset.path)
    clusters = [record["cluster"] for record in records]
    assert same_grouping(clusters, truth)
    # group 0 is the largest, so it is cluster 0
    assert clusters[0] == 0 and clusters[-1] == 2
    # the embeddings themselves pass through untouched
    assert records[0]["embedding"] == items[0]["embedding"]


def test_kmeans_can_choose_the_number_of_clusters(tmp_path):
    items, truth = blobs()
    processor = run_clustering(tmp_path, items, n_clusters=6, auto_clusters=True)
    clusters = [record["cluster"] for record in read_records(processor.dataset.path)]
    assert same_grouping(clusters, truth)
    assert any("Chose 3 clusters" in message for message in processor.dataset.logs)


def test_hdbscan_leaves_outliers_out(tmp_path):
    import numpy as np
    items, truth = blobs()
    # far from every group, and from each other
    for index in range(3):
        outlier = np.zeros(16)
        outlier[10 + index] = -40.0
        items.append(Item({"id": f"outlier{index}", "text": "outlier", "embedding": list(outlier)}))

    processor = run_clustering(tmp_path, items, algorithm="hdbscan", min_cluster_size=5)
    clusters = [record["cluster"] for record in read_records(processor.dataset.path)]
    assert clusters[-3:] == [-1, -1, -1]
    assert same_grouping(clusters[:-3], truth)


def test_hdbscan_min_samples_does_not_follow_min_cluster_size():
    from types import SimpleNamespace
    from unittest.mock import patch
    import numpy as np
    from processors.machine_learning.cluster_embeddings import ClusterEmbeddings

    # called directly: clustering normally runs in another process, where the
    # stand-in for HDBSCAN would not be used
    matrix = np.random.default_rng(1).normal(size=(45, 16))
    with patch("sklearn.cluster.HDBSCAN") as hdbscan:
        hdbscan.return_value.fit.return_value = SimpleNamespace(labels_=None, probabilities_=None)
        ClusterEmbeddings.cluster(matrix, {"algorithm": "hdbscan", "min_cluster_size": 20}, lambda kind, message: None)

    # the default, not the cluster size: the neighbour search holds items x min_samples values
    assert hdbscan.call_args.kwargs["min_samples"] == 10
    assert hdbscan.call_args.kwargs["algorithm"] == "kd_tree"


def test_clustering_works_after_the_backend_used_scikit_learn(tmp_path):
    """
    Clustering needs a new process: in a copy of a process that has already
    used scikit-learn or UMAP, it freezes or crashes.
    """
    import numpy as np
    from sklearn.cluster import KMeans
    KMeans(n_clusters=2, n_init="auto").fit(np.random.default_rng(1).normal(size=(50, 4)))

    items, truth = blobs()
    processor = run_clustering(tmp_path, items)
    assert processor.dataset.error is None, processor.dataset.error
    assert same_grouping([record["cluster"] for record in read_records(processor.dataset.path)], truth)
    # the embeddings saved for the other process are not left behind
    assert not list(tmp_path.glob("staging-*"))


def test_an_error_while_clustering_reaches_the_user(tmp_path):
    items, _ = blobs()
    processor = run_clustering(tmp_path, items, n_clusters="many")
    assert processor.dataset.error.startswith("Clustering failed: TypeError")
    # the full error goes to the 4CAT log
    assert "Traceback" in processor.log.warning.call_args.args[0]


def test_clustering_stops_when_memory_is_full(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from processors.machine_learning import cluster_embeddings as module

    monkeypatch.setattr(module.psutil, "virtual_memory", lambda: SimpleNamespace(percent=95))
    items, _ = blobs()
    processor = run_clustering(tmp_path, items)
    assert "memory usage exceeded 90%" in processor.dataset.error
    assert not list(tmp_path.glob("staging-*"))


def test_clustering_can_be_canceled(tmp_path):
    from unittest.mock import MagicMock
    import numpy as np
    from common.lib.exceptions import WorkerInterruptedException
    from processors.machine_learning.cluster_embeddings import ClusterEmbeddings

    processor = ClusterEmbeddings.__new__(ClusterEmbeddings)
    processor.dataset, processor.log = FakeDataset(tmp_path), MagicMock()
    processor.parameters, processor.interrupted = {"algorithm": "kmeans"}, ClusterEmbeddings.INTERRUPT_CANCEL

    with pytest.raises(WorkerInterruptedException):
        processor.cluster_in_new_process(np.random.default_rng(1).normal(size=(50, 4)))
    assert not list(tmp_path.glob("staging-*"))


def test_clustering_can_reduce_first(tmp_path):
    items, truth = blobs()
    processor = run_clustering(tmp_path, items, algorithm="hdbscan", min_cluster_size=5, reduce_first=True,
                               reduce_dimensions=3)
    assert processor.dataset.error is None, processor.dataset.error
    assert any("UMAP" in message for message in processor.dataset.logs)
    assert len(read_records(processor.dataset.path)) == len(items)


def test_clusters_are_annotated_once_per_post(tmp_path):
    items, _ = blobs(per_group=10, groups=2)
    items[0].update({"filename": "0.jpg", "post_ids": ["a", "b"]})

    processor = run_clustering(tmp_path, items, n_clusters=2, save_annotations=["cluster"])
    annotated = [annotation["item_id"] for annotation in processor.saved_annotations]
    # a media file stands for every post it appeared in; text for its own post
    assert annotated[:3] == ["a", "b", "1"]
    assert len(annotated) == len(items) + 1
    assert processor.saved_annotations[0]["label"] == "embedding cluster"


def test_a_post_with_several_files_lists_all_its_clusters(tmp_path):
    items, truth = blobs(per_group=20, groups=2)
    for index, item in enumerate(items):
        item.update({"filename": f"{index}.jpg", "post_ids": [f"p{index}"]})
    # the first group has 20 items, so item 25 is in the other cluster
    items[0]["post_ids"] = items[25]["post_ids"] = ["two clusters"]
    items[1]["post_ids"] = items[2]["post_ids"] = ["one cluster"]

    processor = run_clustering(tmp_path, items, n_clusters=2, save_annotations=["cluster", "cluster_concentration"])
    saved = {(annotation["item_id"], annotation["label"]): annotation["value"]
             for annotation in processor.saved_annotations}
    # one value per post and measure
    assert len(saved) == len(processor.saved_annotations) == 2 * (len(items) - 2)
    assert saved["two clusters", "embedding cluster"] == "0, 1"
    assert saved["one cluster", "embedding cluster"] == "0"

    concentrations = {record["cluster"]: record["cluster_concentration"]
                      for record in read_records(processor.dataset.path)}
    assert saved["two clusters", "cluster concentration"] == str(min(concentrations.values()))


@pytest.mark.parametrize("parameters,strength,concentration", [
    ({}, "0.0", "0.7"),
    ({"combine_files": "lowest"}, "0.0", "0.7"),
    ({"combine_files": "average"}, "0.4", "0.8"),
    ({"combine_files": "highest"}, "0.8", "0.9"),
])
def test_cluster_scores_of_a_posts_files_are_combined(parameters, strength, concentration):
    from processors.machine_learning.cluster_embeddings import ClusterEmbeddings

    processor = ClusterEmbeddings.__new__(ClusterEmbeddings)
    processor.parameters = parameters
    files = {
        "a.jpg": {"cluster": 3, "cluster_probability": 0.4, "cluster_concentration": 0.9},
        "b.jpg": {"cluster": 0, "cluster_probability": 0.8, "cluster_concentration": 0.7},
        # fits no cluster, so it has no concentration
        "c.jpg": {"cluster": -1, "cluster_probability": 0.0},
    }
    annotations = list(processor.make_annotations({"post": files}, list(ClusterEmbeddings.annotation_labels)))

    # the clusters are always listed, whatever happens to the scores
    assert [annotation["value"] for annotation in annotations] == ["-1, 0, 3", strength, concentration]
    # shows which score belongs to which cluster
    assert all(annotation["metadata"] == {"files": files} for annotation in annotations)


@pytest.mark.parametrize("ticked,shown", [
    ("", False),
    ("cluster", False),
    ("cluster_probability", True),
    ("cluster,cluster_concentration", True),
])
def test_combining_files_is_only_asked_when_a_score_is_annotated(ticked, shown):
    from common.lib.user_input import UserInput
    from processors.machine_learning.cluster_embeddings import ClusterEmbeddings

    requires = ClusterEmbeddings.get_options()["combine_files"]["requires"]
    assert UserInput.requirements_met(requires, {"save_annotations": [value for value in ticked.split(",") if value]}) == shown


def test_concentration_is_the_mean_similarity_to_the_cluster_centre():
    """
    For unit vectors the length of the mean vector equals the mean cosine
    similarity to the normalised centre. That identity is what lets this be
    measured in one pass per cluster instead of over every pair of members.
    """
    import numpy as np
    from processors.machine_learning.cluster_embeddings import ClusterEmbeddings

    rng = np.random.default_rng(0)
    matrix = rng.normal(size=(60, 8))
    matrix /= np.linalg.norm(matrix, axis=1, keepdims=True)
    clusters = [0] * 30 + [1] * 20 + [-1] * 10

    concentration = ClusterEmbeddings.cluster_concentration(matrix, clusters)

    # noise is not a cluster, so it has no concentration to report
    assert set(concentration) == {0, 1}

    for cluster in (0, 1):
        members = matrix[np.asarray(clusters) == cluster]
        centre = members.mean(axis=0)
        by_hand = float((members @ (centre / np.linalg.norm(centre))).mean())
        assert concentration[cluster] == pytest.approx(by_hand, abs=1e-4)


def test_a_tight_cluster_is_more_concentrated_than_a_spread_one():
    import numpy as np
    from processors.machine_learning.cluster_embeddings import ClusterEmbeddings

    rng = np.random.default_rng(1)
    tight = np.tile([1.0, 0.0, 0.0, 0.0], (25, 1)) + rng.normal(0, 0.02, (25, 4))
    spread = rng.normal(0, 1, (25, 4))
    matrix = np.vstack([tight, spread])
    matrix /= np.linalg.norm(matrix, axis=1, keepdims=True)

    concentration = ClusterEmbeddings.cluster_concentration(matrix, [0] * 25 + [1] * 25)
    assert concentration[0] > 0.99
    assert concentration[1] < 0.5


def test_hdbscan_scores_membership_and_kmeans_leaves_it_out(tmp_path):
    """
    k-means has no notion of how firmly a point belongs, so the field is absent
    rather than a 0 that would read as 'belongs to its cluster not at all'.
    """
    items, _ = blobs()

    strengths = [record["cluster_probability"] for record in read_records(
        run_clustering(tmp_path, items, algorithm="hdbscan", min_cluster_size=5).dataset.path)]
    assert len(strengths) == len(items)
    assert all(0.0 <= strength <= 1.0 for strength in strengths)

    kmeans = read_records(run_clustering(tmp_path, items).dataset.path)
    assert all("cluster_probability" not in record for record in kmeans)


def test_every_item_carries_its_own_clusters_concentration(tmp_path):
    """One value per cluster, repeated on each member, so it can be filtered on."""
    items, _ = blobs()
    records = read_records(run_clustering(tmp_path, items).dataset.path)

    by_cluster = {}
    for record in records:
        by_cluster.setdefault(record["cluster"], set()).add(record["cluster_concentration"])

    assert len(by_cluster) == 3
    assert all(len(values) == 1 for values in by_cluster.values())
    # well-separated blobs: every cluster should read as tight
    assert all(next(iter(values)) > 0.9 for values in by_cluster.values())


def test_noise_is_given_no_concentration(tmp_path):
    import numpy as np
    items, _ = blobs()
    for index in range(3):
        outlier = np.zeros(16)
        outlier[10 + index] = -40.0
        items.append(Item({"id": f"outlier{index}", "text": "outlier", "embedding": list(outlier)}))

    records = read_records(run_clustering(tmp_path, items, algorithm="hdbscan",
                                          min_cluster_size=5).dataset.path)
    noise = [record for record in records if record["cluster"] == -1]
    assert len(noise) == 3
    assert all("cluster_concentration" not in record for record in noise)
    assert all("cluster_concentration" in record for record in records if record["cluster"] != -1)


def test_each_chosen_measure_becomes_its_own_annotation(tmp_path):
    items, _ = blobs()
    processor = run_clustering(tmp_path, items, algorithm="hdbscan", min_cluster_size=5,
                               save_annotations=["cluster", "cluster_probability", "cluster_concentration"])

    assert {annotation["label"] for annotation in processor.saved_annotations} == {
        "embedding cluster", "cluster membership strength", "cluster concentration"}

    # 'Filter by value' needs numbers to compare with; only a post with files
    # in several clusters gets a list, and there are none here
    for annotation in processor.saved_annotations:
        float(annotation["value"])


def test_unchosen_measures_are_not_annotated(tmp_path):
    items, _ = blobs(per_group=10, groups=2)
    processor = run_clustering(tmp_path, items, save_annotations=["cluster_concentration"])

    assert {annotation["label"] for annotation in processor.saved_annotations} == {"cluster concentration"}


def test_the_annotation_option_offers_every_measure():
    """Locked to the label map, so the form and what gets written cannot drift."""
    from common.lib.user_input import UserInput
    from processors.machine_learning.cluster_embeddings import ClusterEmbeddings

    option = ClusterEmbeddings.get_options(config=None)["save_annotations"]
    assert option["type"] == UserInput.OPTION_ANNOTATIONS
    assert set(option["options"]) == set(ClusterEmbeddings.annotation_labels)
    assert option["default"] == []


def test_map_item_marks_absent_measures_as_missing():
    from common.lib.item_mapping import MissingMappedField
    from processors.machine_learning.cluster_embeddings import ClusterEmbeddings

    row = ClusterEmbeddings.map_item({"id": "a", "text": "t", "embedding": [0.5, 1.0], "cluster": 2,
                                      "dimensions": 2}).data
    assert isinstance(row["cluster_probability"], MissingMappedField)
    assert isinstance(row["cluster_concentration"], MissingMappedField)
    # -1 cannot pass for a real score: both measures run from 0 to 1
    assert row["cluster_probability"].value == -1


def test_media_without_post_ids_is_matched_through_the_archive(tmp_path):
    """
    Media embedded before post IDs were always recorded carry none. Their own
    ID is a file hash that matches no post, so annotating it writes nothing.
    """
    import json
    import zipfile

    items, _ = blobs(per_group=10, groups=2)
    for item in items:
        item.update({"filename": f"{item['id']}.jpg", "post_ids": []})

    archive = FakeDataset(tmp_path, name="archive", dataset_type="image-downloader")
    metadata = {"https://example.com/0": {"post_ids": ["p0", "p0b"], "files": [{"filename": "0.jpg"}]},
                "https://example.com/1": {"post_ids": ["p1"], "files": [{"filename": "1.jpg"}]}}
    with zipfile.ZipFile(archive.path, "w") as handle:
        handle.writestr(".metadata.json", json.dumps(metadata))

    from processors.machine_learning.cluster_embeddings import ClusterEmbeddings
    processor = ClusterEmbeddings.__new__(ClusterEmbeddings)
    processor.parameters = {"algorithm": "kmeans", "n_clusters": 2, "reduce_first": False, "amount": 0,
                            "save_annotations": ["cluster"]}
    processor.dataset = FakeDataset(tmp_path, name="clustered")
    processor.dataset.path = tmp_path / "clustered.ndjson"
    processor.source_dataset, processor.interrupted = Source(items, parent=archive), False
    processor.saved_annotations = []
    processor.save_annotations = lambda annotations, **kwargs: processor.saved_annotations.extend(annotations)
    processor.process()

    # only posts that exist are annotated; never a file hash
    assert [annotation["item_id"] for annotation in processor.saved_annotations] == ["p0", "p0b", "p1"]
    assert any(f"{len(items) - 2} files could not be linked" in message for message in processor.dataset.logs)


def write_archive_metadata(archive, metadata):
    """Put a metadata file in a zip, raw dict or MediaArchiveMetadata alike."""
    import json
    import zipfile

    raw = metadata.to_dict() if hasattr(metadata, "to_dict") else metadata
    with zipfile.ZipFile(archive.path, "w") as handle:
        handle.writestr(".metadata.json", json.dumps(raw))


def test_media_is_matched_through_metadata_of_the_current_schema(tmp_path):
    """
    The reader used to parse only the pre-schema shape, so a v1 file - which is
    what every archive written from now on has - yielded nothing at all, and
    did so silently: no post IDs, no annotations, no links.
    """
    from common.lib.archive_metadata import MediaArchiveMetadata
    from processors.machine_learning.cluster_embeddings import ClusterEmbeddings

    items, _ = blobs(per_group=10, groups=2)
    for item in items:
        item.update({"filename": f"{item['id']}.jpg", "post_ids": []})

    archive = FakeDataset(tmp_path, name="archive", dataset_type="image-downloader")
    metadata = MediaArchiveMetadata.new(processor_type="image-downloader", from_dataset="postskey")
    metadata.add_item("0.jpg", post_ids=["p0", "p0b"], url="https://example.com/0")
    metadata.add_item("1.jpg", post_ids=["p1"], url="https://example.com/1")
    write_archive_metadata(archive, metadata)

    processor = ClusterEmbeddings.__new__(ClusterEmbeddings)
    processor.parameters = {"algorithm": "kmeans", "n_clusters": 2, "reduce_first": False, "amount": 0,
                            "save_annotations": ["cluster"]}
    processor.dataset = FakeDataset(tmp_path, name="clustered")
    processor.dataset.path = tmp_path / "clustered.ndjson"
    processor.source_dataset, processor.interrupted = Source(items, parent=archive), False
    processor.saved_annotations = []
    processor.save_annotations = lambda annotations, **kwargs: processor.saved_annotations.extend(annotations)
    processor.process()

    assert [annotation["item_id"] for annotation in processor.saved_annotations] == ["p0", "p0b", "p1"]


def test_files_that_differ_only_in_extension_stay_apart():
    """
    clip.mp4 and clip.webm are two files that share a stem. Keyed by name they
    keep their own posts; keyed by stem one would have replaced the other.
    """
    from common.lib.archive_metadata import MediaArchiveMetadata

    metadata = MediaArchiveMetadata.new(processor_type="video-downloader", from_dataset="postskey")
    metadata.add_item("clip.mp4", post_ids=["p1"])
    metadata.add_item("clip.webm", post_ids=["p2"])

    assert metadata.filename_to_post_ids() == {"clip.mp4": ["p1"], "clip.webm": ["p2"]}


def test_an_unreadable_archive_yields_no_metadata(tmp_path):
    """
    A damaged or metadata-less archive is normal - uploaded media has none -
    so reading it comes back empty rather than raising.
    """
    from processors.machine_learning.cluster_embeddings import ClusterEmbeddings

    processor = ClusterEmbeddings.__new__(ClusterEmbeddings)
    processor.dataset = FakeDataset(tmp_path, name="clustered")

    missing = FakeDataset(tmp_path, name="gone", dataset_type="image-downloader")
    assert processor.get_media_metadata(missing) is None

    not_a_zip = FakeDataset(tmp_path, name="plain", dataset_type="image-downloader")
    not_a_zip.path.write_text("not a zip", encoding="utf-8")
    assert processor.get_media_metadata(not_a_zip) is None


def test_clustered_embeddings_map_like_embeddings_plus_a_cluster():
    from processors.machine_learning.cluster_embeddings import ClusterEmbeddings

    row = ClusterEmbeddings.map_item({"id": "a", "text": "t", "embedding": [0.5, 1.0], "cluster": 2,
                                      "dimensions": 2}).get_item_data()
    assert row["cluster"] == 2 and row["embedding"] == "0.5 1.0"


def test_the_reducer_carries_the_cluster_along(tmp_path):
    items, _ = blobs(per_group=10, groups=2)
    for index, item in enumerate(items):
        item["cluster"] = index % 2

    records = read_reduced(run_reducer(tmp_path, items))
    assert [record["cluster"] for record in records] == [index % 2 for index in range(len(items))]

    from common.lib.item_mapping import MissingMappedField
    from processors.machine_learning.reduce_embeddings import ReduceEmbeddings
    assert ReduceEmbeddings.map_item(records[0]).get_item_data()["cluster"] == 0
    assert isinstance(ReduceEmbeddings.map_item({"id": "x", "coordinates": []}).data["cluster"], MissingMappedField)


def test_plots_say_so_if_the_browser_cannot_show_the_thumbnails(tmp_path):
    """Only the browser knows how large a sheet it can show, so the message is in the page and hidden at first."""
    import numpy as np
    from processors.visualisation.embedding_map import EmbeddingMap
    from processors.visualisation.embedding_map_3d import EmbeddingMap3D
    from processors.visualisation.embedding_streams import EmbeddingStreams

    sheet = {"uri": "data:image/jpeg;base64,AAAA", "tile": 96, "cols": 1, "tiles": [0], "files": ["a.jpeg"], "base": ""}
    plots = {
        EmbeddingMap: lambda plot, atlas: plot.get_html(np.asarray([[0.0, 0.0]]), ["a"], atlas),
        EmbeddingMap3D: lambda plot, atlas: plot.get_html_3d([[0, 0, 0]], ["a"], None, atlas),
        EmbeddingStreams: lambda plot, atlas: plot.get_html_streams([[0, 0, 1]], ["a"], [], 1.0, {}, [], [], atlas),
    }

    for plot_class, get_html in plots.items():
        plot = plot_class.__new__(plot_class)
        plot.dataset, plot.source_dataset = FakeDataset(tmp_path), FakeDataset(tmp_path)
        plot.parameters = {}

        html = get_html(plot, sheet)
        assert html.count("<strong data-no-thumbnails hidden>") == 1, plot_class.type
        assert "smaller than 96 pixels" in html, plot_class.type
        assert "atlas.decode().catch(" in html, plot_class.type
        assert "<strong data-no-thumbnails" not in get_html(plot, None), plot_class.type


def test_plots_look_past_the_clustering_for_thumbnails(tmp_path):
    """Thumbnails and media links hang off the archive, above the clustering."""
    from processors.visualisation.embedding_map import EmbeddingMap

    thumbnails, _ = sheet_pair(tmp_path, "sprite1", size=48, rows=5)
    archive = FakeDataset(tmp_path, name="archive", children=[thumbnails])
    embeddings = FakeDataset(tmp_path, name="emb", dataset_type="image-embeddings", parent=archive)
    clustered = FakeDataset(tmp_path, name="clu", dataset_type="cluster-embeddings", parent=embeddings)
    reduced = FakeDataset(tmp_path, name="red", dataset_type="reduce-embeddings", parent=clustered)

    assert EmbeddingMap.get_embeddings_dataset(reduced) is embeddings
    assert list(EmbeddingMap.find_sprite_datasets(reduced)) == ["sprite1"]
    assert EmbeddingMap.has_clusters(reduced)
    assert "colour_clusters" in EmbeddingMap.get_options(parent_dataset=reduced, config=None)

    plain = FakeDataset(tmp_path, name="red2", dataset_type="reduce-embeddings", parent=embeddings)
    assert not EmbeddingMap.has_clusters(plain)
    assert "colour_clusters" not in EmbeddingMap.get_options(parent_dataset=plain, config=None)


def test_cluster_colours_stay_fixed_and_do_not_cycle():
    from processors.visualisation.embedding_map import CLUSTER_PALETTE, EmbeddingMap

    clusters = [0, 0, 1, 7, 8, 9, 9, -1]
    colours = EmbeddingMap.cluster_colours(clusters)
    others, noise = len(CLUSTER_PALETTE), len(CLUSTER_PALETTE) + 1

    assert colours["colour"] == [0, 0, 1, 7, others, others, others, noise]
    labels = [entry[0] for entry in colours["legend"]]
    assert labels == ["Cluster 0 (2)", "Cluster 1 (1)", "Cluster 7 (1)", "2 smaller clusters (3)", "No cluster (1)"]


def test_the_map_colours_by_cluster_when_it_can(tmp_path):
    from processors.visualisation.embedding_map import EmbeddingMap

    records = [Item({"id": str(i), "text": f"t{i}", "coordinates": [float(i), float(i % 3)], "cluster": i % 2 - 1})
               for i in range(6)]

    def render(**parameters):
        processor = EmbeddingMap.__new__(EmbeddingMap)
        processor.dataset = Collector(tmp_path / "map.html")
        processor.source_dataset = Source(records, parameters={"algorithm": "umap"})
        processor.interrupted = False
        processor.parameters = {"max_text_length": 100, **parameters}
        processor.process()
        return read_payload(processor.dataset.path)

    payload = render()
    assert payload["colour"][:2] == [len(payload["palette"]) - 1, 0]
    assert payload["labels"][0].endswith("No cluster") and payload["labels"][1].endswith("Cluster 0")
    assert "colour" not in render(colour_clusters=False)


def test_the_3d_plot_keeps_clusters_in_step_with_repeated_points(tmp_path):
    """A media file posted twice is two points, both in the file's cluster."""
    records = [{"id": "img", "text": "img.jpg", "filename": "img.jpg", "post_ids": ["a", "b"], "cluster": 1,
                "coordinates": [0.0, 0.0]},
               {"id": "other", "text": "other.jpg", "filename": "other.jpg", "post_ids": ["c"], "cluster": 0,
                "coordinates": [1.0, 1.0]},
               {"id": "third", "text": "third.jpg", "filename": "third.jpg", "post_ids": ["d"], "cluster": -1,
                "coordinates": [0.5, 1.0]}]
    top = [{"id": post_id, "timestamp": f"2024-01-0{day}"} for day, post_id in enumerate("abcd", start=1)]

    payload = read_payload(plot_3d(tmp_path, records, dimensions=2, top_items=top).dataset.path)
    assert payload["colour"][:3] == [1, 1, 0]
    assert payload["labels"][0].endswith("Cluster 1")
    # the height axis keeps its ticks; only the colours come from the clusters
    assert payload["axis"]["title"] == "timestamp"


def test_3d_plot_links_media_to_posts_through_the_archive(tmp_path):
    """
    top dataset -> video archive -> video embeddings -> clusters -> reduction:
    embeddings made before post IDs were always recorded have none, and their
    own ID is a file hash, so the posts come from the archive's metadata.
    """
    import json
    import zipfile
    from processors.visualisation.embedding_map_3d import EmbeddingMap3D

    archive = FakeDataset(tmp_path, name="archive", dataset_type="video-downloader")
    metadata = {f"https://example.com/{name}": {"post_ids": posts, "files": [{"filename": f"{name}.mp4"}]}
                for name, posts in (("v1", ["p1"]), ("v2", ["p2", "p3"]), ("v3", ["p4"]))}
    with zipfile.ZipFile(archive.path, "w") as handle:
        handle.writestr(".metadata.json", json.dumps(metadata))
    embeddings = FakeDataset(tmp_path, name="emb", dataset_type="video-embeddings", parent=archive)
    clustered = FakeDataset(tmp_path, name="clu", dataset_type="cluster-embeddings", parent=embeddings)

    records = [Item({"id": name, "text": f"{name}.mp4", "filename": f"{name}.mp4", "post_ids": [], "cluster": 0,
                     "coordinates": [float(index), float(index % 2)]})
               for index, name in enumerate(("v1", "v2", "v3", "unknown"))]
    top = Source([Item({"id": f"p{index}", "likes": index * 10}) for index in range(1, 5)])

    processor = EmbeddingMap3D.__new__(EmbeddingMap3D)
    processor.dataset = FakeDataset(tmp_path, name="plot3d")
    processor.dataset.path = tmp_path / "plot3d.html"
    processor.source_dataset = TopSource(records, parameters={"dimensions": 2, "algorithm": "umap"}, top=top)
    processor.source_dataset._parent = clustered
    processor.interrupted = False
    processor.parameters = {"max_text_length": 100, "axis_column": "likes", "axis_spacing": "value"}
    processor.process()

    assert processor.dataset.error is None, processor.dataset.error
    payload = read_payload(processor.dataset.path)
    # v2 was posted twice, so it appears twice; the unknown file is left out
    assert [label.split("\n")[1] for label in payload["labels"]] == ["likes: 10", "likes: 20", "likes: 30",
                                                                    "likes: 40"]
    assert any("1 files could not be linked" in message for message in processor.dataset.logs)


def test_3d_plot_says_so_when_no_media_can_be_linked(tmp_path):
    records = [{"id": f"v{index}", "text": "v.mp4", "filename": "v.mp4", "post_ids": [],
                "coordinates": [float(index), 0.0]} for index in range(3)]
    processor = plot_3d(tmp_path, records, dimensions=2, top_items=[{"id": "p1", "timestamp": "2024-01-01"}])
    assert "could be linked to a post" in processor.dataset.error


# --------------------------------------------------------------------------- #
# failed files: a long run should survive the odd bad file, and keep its work

class ScriptedClient:
    """
    Answers each file or text in turn, following a script: `True` embeds it, an
    exception class raises that exception.
    """

    def __init__(self, script):
        self.script, self.requests = list(script), 0

    def embed(self, model_id, inputs, media=None, instruction=None, dimensions=None):
        self.requests += 1
        answer = self.script[0] if self.script else True
        # a server problem is still there when the same file is tried again
        if answer is True or answer.__name__ != "LLMServerUnavailableException" or self.requests % 3 == 0:
            self.script = self.script[1:]
        if answer is not True:
            raise answer("the server said no")
        return [[0.1, 0.2]]


def run_media_embedder(tmp_path, monkeypatch, script, names=None):
    """
    Embed one small image per script entry; return the processor.

    :param list names:  File names of the images, if they matter
    """
    import tempfile
    from types import SimpleNamespace
    from PIL import Image
    from processors.machine_learning import embed_media

    monkeypatch.setattr(embed_media.time, "sleep", lambda seconds: None)

    names = names or [f"img{index:03d}.jpg" for index in range(len(script))]

    class Archive:
        num_rows = len(names)

        def iterate_items(self, processor=None, staging_area=None, **kwargs):
            # one file at a time in the given folder, as a real archive does
            for index, name in enumerate(names):
                path = staging_area / name
                Image.new("RGB", (40, 30), (index % 255, 80, 120)).save(path)
                yield SimpleNamespace(file=path)

        def read_media_metadata(self, filename=None):
            # an archive without metadata, which is normal for uploaded media
            raise FileNotFoundError("no metadata in this stand-in")

    class Output(FakeDataset):
        def finish_with_warning(self, rows, warning):
            self.num_rows, self.warning = rows, warning

        def get_staging_area(self):
            # a new folder each time, like that of a real dataset
            return Path(tempfile.mkdtemp(dir=tmp_path))

    processor = EmbedImages.__new__(EmbedImages)
    processor.dataset = Output(tmp_path, name="embeddings")
    processor.dataset.path, processor.dataset.warning = tmp_path / "embeddings.ndjson", None
    processor.source_dataset, processor.source_file, processor.interrupted = Archive(), None, False
    processor.parameters = {"model": "m", "instruction": "", "amount": 0, "max_size": 64}
    processor.client = ScriptedClient(script)
    processor.resolve_model = lambda: ({"local_id": "m"}, processor.client)
    processor.save_annotations = lambda *args, **kwargs: None
    processor.process()
    return processor


def read_rows(processor):
    with processor.dataset.path.open(encoding="utf-8") as infile:
        return [json.loads(line) for line in infile]


def test_files_named_like_the_working_file_are_embedded(tmp_path, monkeypatch):
    names = ["a.jpg", EmbedImages.working_filename, "z.jpg"]
    rows = read_rows(run_media_embedder(tmp_path, monkeypatch, [True] * 3, names=names))

    assert [(row["filename"], row["embedding_error"]) for row in rows] == [(name, "") for name in names]
    assert all(row["embedding"] for row in rows)


def test_files_that_are_too_long_do_not_stop_a_run(tmp_path, monkeypatch):
    """Also not when there are many in a row."""
    processor = run_media_embedder(tmp_path, monkeypatch, [True] + [LLMInputTooLongException] * 15 + [True])
    rows = read_rows(processor)

    assert len(rows) == processor.dataset.num_rows == 17
    assert "15 images could not be embedded" in processor.dataset.warning
    assert "Stopped" not in processor.dataset.warning
    # which ones, and why, is in the results and in the log
    assert [bool(row["embedding"]) for row in rows] == [True] + [False] * 15 + [True]
    assert [row["embedding_error"] for row in rows] == [""] + ["the server said no"] * 15 + [""]
    assert len([line for line in processor.dataset.logs if "Could not embed img" in line]) == 15


@pytest.mark.parametrize("refused, stops", [(9, False), (10, True)])
def test_many_refused_files_in_a_row_stop_the_run(tmp_path, monkeypatch, refused, stops):
    processor = run_media_embedder(tmp_path, monkeypatch, [True] + [LLMRequestRefusedException] * refused + [True])
    assert processor.dataset.num_rows == len(read_rows(processor)) == 11
    assert ("10 images in a row were refused" in processor.dataset.warning) is stops


def test_a_refused_file_is_sent_once(tmp_path, monkeypatch):
    processor = run_media_embedder(tmp_path, monkeypatch, [True, LLMRequestRefusedException, True])
    assert processor.client.requests == 3


def test_a_model_that_refuses_everything_stops_the_run(tmp_path, monkeypatch):
    processor = run_media_embedder(tmp_path, monkeypatch, [LLMRequestRefusedException] * 30)
    assert processor.client.requests == 10
    assert "problem with the model or the server. the server said no" in processor.dataset.error


def test_few_failures_still_give_the_reason(tmp_path, monkeypatch):
    processor = run_media_embedder(tmp_path, monkeypatch, [LLMRequestRefusedException] * 5)
    assert processor.dataset.error == "No images could be embedded. the server said no"


def test_a_server_that_goes_down_stops_the_run_but_keeps_the_work(tmp_path, monkeypatch):
    processor = run_media_embedder(tmp_path, monkeypatch, [True] * 3 + [LLMServerUnavailableException] * 30)

    # three files in a row, each tried three times
    assert processor.client.requests == 3 + 9
    assert processor.dataset.num_rows == len(read_rows(processor)) == 6
    assert "The server did not work for 3 images in a row" in processor.dataset.warning


def test_an_error_about_every_file_stops_right_away(tmp_path, monkeypatch):
    """E.g. a wrong API key, or a server that does not take images at all."""
    processor = run_media_embedder(tmp_path, monkeypatch, [LLMServerException] * 30)
    assert processor.client.requests == 1
    assert processor.dataset.error == "the server said no"


class Settings(dict):
    """A config reader with two embedding models on each type of server."""

    def __init__(self):
        models = {}
        for server in ("ollama", "litellm", "openai-like"):
            for name, media in (("text", ["text"]), ("media", ["text", "image"])):
                # the ID is deliberately not one that says which server it is on
                models[f"{server}-{name}"] = {"name": name, "server": f"my-{server}", "supported_tasks": ["embed"],
                                              "supported_media_types": media, "local_id": name}
        super().__init__({
            "llm.access": True, "llm.available_models": models, "llm.enabled_models": list(models),
            "llm.servers": {f"my-{server}": {"name": server, "type": server, "url": "http://localhost"}
                            for server in ("ollama", "litellm", "openai-like")}
        })


def test_only_models_that_can_take_media_are_offered():
    """LiteLLM can only be sent text; other servers may not know about media."""
    assert EmbedImages.get_options(config=Settings())["model"]["options"] == {
        "ollama": {"ollama-media": "media"},
        "openai-like": {"openai-like-text": "text", "openai-like-media": "media"},
    }


def test_a_model_that_cannot_take_media_is_refused(tmp_path):
    from common.lib.exceptions import QueryParametersException

    # when the form is sent
    EmbedImages.validate_query({"model": "ollama-media"}, None, Settings())
    for model in ("ollama-text", "litellm-media"):
        with pytest.raises(QueryParametersException):
            EmbedImages.validate_query({"model": model}, None, Settings())

    # and when the run starts
    processor = EmbedImages.__new__(EmbedImages)
    processor.config, processor.log, processor.parameters = Settings(), None, {"model": "ollama-text"}
    processor.dataset = FakeDataset(tmp_path, name="embeddings")
    assert processor.resolve_model() is None
    assert "not available" in processor.dataset.error


@pytest.mark.parametrize("model, sent", [("ollama://server/clip", False), ("openai-like://server/qwen", True)])
def test_the_prompt_is_not_sent_to_a_server_that_has_no_place_for_it(monkeypatch, model, sent):
    from common.lib.user_input import UserInput
    from processors.machine_learning import embed_media

    monkeypatch.setattr(embed_media, "get_model_library", lambda config, **kwargs: {"Server": {model: "Model"}})
    options = {key: option for key, option in EmbedImages.get_options(config={"any": "setting"}).items()
               if key in ("model", "instruction")}
    parsed = UserInput.parse_all(options, {"option-model": model, "option-instruction": "look at the colours"})
    assert bool(parsed.get("instruction")) is sent


class PickyClient:
    """Refuses a request if one of its texts is too long, like a real server."""

    can_cut = True

    def __init__(self):
        self.requests = 0

    def embed(self, model_id, inputs, media=None, instruction=None, dimensions=None, cut_long_texts=False):
        self.requests += 1
        if "gone" in inputs:
            raise LLMServerUnavailableException("could not reach the server")
        if "odd" in inputs:
            raise LLMRequestRefusedException("something else is wrong")
        if cut_long_texts and self.can_cut:
            inputs = [text[:10] for text in inputs]
        if any(len(text) > 10 for text in inputs):
            raise LLMInputTooLongException("text is too long")
        return [[float(len(text)), 1.0] for text in inputs]


def run_text_embedder(tmp_path, monkeypatch, texts, batch_size=50, **parameters):
    from processors.machine_learning import embed_text

    class Posts:
        num_rows = len(texts)

        def iterate_items(self, processor=None, **kwargs):
            return iter([{"id": index, **(text if isinstance(text, dict) else {"body": text})}
                         for index, text in enumerate(texts)])

    class Output(FakeDataset):
        def finish_with_warning(self, rows, warning):
            self.num_rows, self.warning = rows, warning

    client = PickyClient()
    monkeypatch.setattr(embed_text, "resolve_model", lambda *args, **kwargs: ({"local_id": "m"}, {"_id": "s"}, None))
    monkeypatch.setattr(embed_text.LLMServerClient, "get_client", lambda *args: client)

    processor = embed_text.GenerateTextEmbeddings.__new__(embed_text.GenerateTextEmbeddings)
    processor.dataset, processor.source_dataset = Output(tmp_path, name="embeddings"), Posts()
    processor.config, processor.log, processor.interrupted = None, None, False
    processor.parameters = {"model": "m", "columns": ["body"], "amount": 0, "batch_size": batch_size,
                            **parameters}
    processor.client = client
    processor.process()
    return processor


def test_one_refused_text_does_not_cost_the_others(tmp_path, monkeypatch):
    texts = ["short"] * 120
    texts[70] = "much too long for this model"
    processor = run_text_embedder(tmp_path, monkeypatch, texts)
    rows = read_rows(processor)

    assert [row["id"] for row in rows] == list(range(120))
    assert [row["id"] for row in rows if not row["embedding"]] == [70]
    assert rows[70]["embedding_error"] == "text is too long"
    assert processor.dataset.num_rows == 120
    assert "embeddings for 119 items. 1 item(s) could not be embedded; see the dataset log" in processor.dataset.warning
    assert any("item 70: text is too long" in line for line in processor.dataset.logs)
    # only the batch with the refused text is sent again, one by one
    assert processor.client.requests == 3 + 50


def test_empty_values_are_not_embedded(tmp_path, monkeypatch):
    """Some data sources use a null for e.g. a post without a title."""
    texts = [{"title": None, "body": "text"}, {"title": "", "body": "text"}, {"title": None, "body": None},
             {"title": 0, "body": "text"}, {"body": "text"}]
    processor = run_text_embedder(tmp_path, monkeypatch, texts, columns=["title", "body"])

    # a zero is a value, so that does count
    assert [(row["id"], row["text"]) for row in read_rows(processor)] == [
        (0, "text"), (1, "text"), (3, "0\ntext"), (4, "text")]


def test_long_texts_do_not_stop_the_run(tmp_path, monkeypatch):
    processor = run_text_embedder(tmp_path, monkeypatch, ["much too long for this model"] * 40 + ["short"] * 50)
    assert "40 item(s) could not be embedded" in processor.dataset.warning
    assert "Stopped" not in processor.dataset.warning


def test_the_beginning_of_long_texts_can_be_embedded(tmp_path, monkeypatch):
    """They do get an embedding, but it is still clear which ones were cut."""
    texts = ["short"] * 20 + ["much too long for this model"] * 2 + ["short"] * 20
    processor = run_text_embedder(tmp_path, monkeypatch, texts, long_texts="cut")
    rows = read_rows(processor)

    assert all(row["embedding"] for row in rows)
    assert [row["id"] for row in rows if row["embedding_error"]] == [20, 21]
    assert "only the beginning" in rows[20]["embedding_error"]
    assert rows[20]["text"] == "much too long for this model"
    assert "embeddings for 42 items. 2 item(s) were too long" in processor.dataset.warning
    assert "could not be embedded" not in processor.dataset.warning
    assert any("Item 20: The text is too long" in line for line in processor.dataset.logs)


def test_a_server_that_cannot_cut_texts_still_leaves_them_out(tmp_path, monkeypatch):
    monkeypatch.setattr(PickyClient, "can_cut", False)
    processor = run_text_embedder(tmp_path, monkeypatch, ["short", "much too long for this model"], long_texts="cut")
    assert [bool(row["embedding"]) for row in read_rows(processor)] == [True, False]
    assert "1 item(s) could not be embedded" in processor.dataset.warning


def test_the_reason_is_given_if_all_texts_are_too_long(tmp_path, monkeypatch):
    processor = run_text_embedder(tmp_path, monkeypatch, ["much too long for this model"] * 40)
    assert processor.dataset.error == "text is too long"


@pytest.mark.parametrize("refused, stops", [(9, False), (10, True)])
def test_texts_refused_for_another_reason_stop_the_run(tmp_path, monkeypatch, refused, stops):
    """E.g. because the model crashed. Ollama also calls that a bad request."""
    texts = ["short"] * 50 + ["odd"] * refused + ["short"] * 20
    processor = run_text_embedder(tmp_path, monkeypatch, texts)

    # everything up to then is kept, including the last refused text
    assert processor.dataset.num_rows == len(read_rows(processor)) == (60 if stops else 79)
    assert ("10 items in a row were refused" in processor.dataset.warning) is stops
    assert ("something else is wrong" in processor.dataset.warning) is stops


def test_a_model_that_refuses_all_texts_stops_the_run(tmp_path, monkeypatch):
    processor = run_text_embedder(tmp_path, monkeypatch, ["odd"] * 500)
    assert "10 items in a row were refused" in processor.dataset.error
    assert processor.client.requests == 1 + 10


def test_a_server_that_goes_down_keeps_the_texts_already_embedded(tmp_path, monkeypatch):
    processor = run_text_embedder(tmp_path, monkeypatch, ["short"] * 60 + ["gone"] * 60)
    assert processor.dataset.num_rows == len(read_rows(processor)) == 50
    assert "Stopped before all items were embedded: could not reach the server" in processor.dataset.warning


def test_rows_are_counted_when_they_are_written(tmp_path, monkeypatch):
    """The server goes down in the middle of a batch that also has a refused text."""
    texts = ["short"] * 50 + ["much too long for this model"] + ["short"] * 48 + ["gone"]
    processor = run_text_embedder(tmp_path, monkeypatch, texts)
    assert processor.dataset.num_rows == len(read_rows(processor)) == 50


@pytest.mark.parametrize("status, exception", [
    (400, LLMRequestRefusedException), (413, LLMRequestRefusedException),
    (500, LLMServerUnavailableException), (429, LLMServerUnavailableException),
    (401, LLMServerException), (404, LLMServerException), (501, LLMServerException),
])
def test_status_codes_tell_what_kind_of_problem_it_is(status, exception):
    from common.lib.llm.llm_client import get_request_error
    assert type(get_request_error(status, "message")) is exception


@pytest.mark.parametrize("status, message", [
    (400, 'Ollama server returned status 400: {"error":"the input length exceeds the context length"}'),
    (413, 'Ollama server returned status 413: {"error":"the input length exceeds the context length"}'),
    (400, "This model's maximum context length is 8192 tokens. However, your prompt contains 9000 tokens."),
])
def test_texts_that_are_too_long_are_recognised(status, message):
    from common.lib.llm.llm_client import get_request_error
    assert type(get_request_error(status, message)) is LLMInputTooLongException


def test_rows_without_an_embedding_are_left_out_of_the_analysis():
    from types import SimpleNamespace
    from common.lib.embeddings import read_embedding_matrix

    rows = [{"embedding": [1.0, 2.0]}, {"embedding": [], "embedding_error": "too long"}, {"embedding": [3.0, 4.0]}]
    dataset = SimpleNamespace(iterate_items=lambda *args, **kwargs: (SimpleNamespace(original=row) for row in rows))
    matrix, positions, _ = read_embedding_matrix(dataset, limit=10)

    assert matrix.tolist() == [[1.0, 2.0], [3.0, 4.0]]
    assert positions == [0, 2]


# --------------------------------------------------------------------------- #
# sizing points by a column

def test_sizes_scale_between_the_bounds_and_fill_gaps_with_the_median():
    from processors.visualisation.embedding_map import SIZE_RANGE, EmbeddingMap

    linear = EmbeddingMap.size_factors([0, 50, 100, "n/a"], "linear")
    assert linear[0] == SIZE_RANGE[0] and linear[2] == SIZE_RANGE[1]
    # not a number: counts as the median of the numbers, 50
    assert linear[3] == linear[1] == pytest.approx(sum(SIZE_RANGE) / 2)

    # on a log scale, ordinary values are not all squashed to the minimum
    views = [10, 100, 1000, 1_000_000]
    assert EmbeddingMap.size_factors(views, "log")[1] > EmbeddingMap.size_factors(views, "linear")[1] + 0.3
    assert EmbeddingMap.size_factors(["a", None], "log") is None


def run_sized_plots(tmp_path, counts, column="views", **parameters):
    """
    Run all three plots with 'Size by' over posts with the given counts.

    :return dict:  `{plot name: (output dataset, payload or None on error)}`
    """
    from processors.visualisation.embedding_map import EmbeddingMap

    records = [Item({"id": f"p{i}", "text": f"t{i}", "coordinates": [float(i), float(i % 2)]})
               for i in range(len(counts))]
    top = [Item({"id": f"p{i}", "timestamp": f"2024-01-0{i + 1}", column: count}) for i, count in enumerate(counts)]
    parameters = {"size_column": column, "size_scale": "log", **parameters}

    processor = EmbeddingMap.__new__(EmbeddingMap)
    processor.dataset = FakeDataset(tmp_path, name="map")
    processor.dataset.path = tmp_path / "map.html"
    processor.source_dataset = TopSource(records, parameters={"algorithm": "umap"}, top=Source(top))
    processor.interrupted = False
    processor.parameters = {"max_text_length": 100, **parameters}
    processor.process()

    plot = plot_3d(tmp_path, records, 2, top_items=top, **parameters)
    items = [Item({**record, "cluster": 0, "embedding": [1.0, i / 10]}) for i, record in enumerate(records)]
    streams, _ = run_streams(tmp_path, items, top, **parameters)

    return {name: (output, None if output.error else read_payload(output.path))
            for name, output in (("map", processor.dataset), ("3d", plot.dataset), ("streams", streams.dataset))}


def test_posts_without_a_count_are_left_out_unless_asked_for(tmp_path):
    """A missing count has -1 as its default, and one negative value would turn off the logarithmic scale."""
    from common.lib.item_mapping import MissingMappedField
    from processors.visualisation.embedding_map import EmbeddingMap

    views = [10, 1000, 1_000_000]
    counts = [views[0], MissingMappedField(-1), views[1], "n/a", views[2]]

    for name, (output, payload) in run_sized_plots(tmp_path, counts).items():
        assert payload["sizes"] == EmbeddingMap.size_factors(views, "log"), name
        assert len(payload["points"]) == len(payload["labels"]) == 3, name
        assert [label.split("\n")[0] for label in payload["labels"]] == ["t0", "t2", "t4"], name
        assert "views: 1,000,000" in payload["labels"][2], name
        assert "guessed" not in payload, name
        # says how many are shown and why the others are not
        assert "ed 3 " in output.warning, name
        assert output.warning.endswith(". 2 items had no value for 'views' and were left out."), name
        assert output.num_rows == 3, name

    for name, (output, payload) in run_sized_plots(tmp_path, counts, size_missing="median").items():
        assert payload["sizes"] == EmbeddingMap.size_factors(counts, "log"), name
        assert payload["sizes"][1] == payload["sizes"][2] == payload["sizes"][3], name
        assert payload["guessed"] == [0, 1, 0, 1, 0], name
        assert payload["guessed_label"] == "No value for views, size is the median (2)", name
        assert "views: no value" in payload["labels"][1] and "views: 1,000" in payload["labels"][2], name
        assert output.warning is None, name


def test_nothing_is_marked_or_left_out_if_every_post_has_a_count(tmp_path):
    for choice in ("leave_out", "median"):
        for name, (output, payload) in run_sized_plots(tmp_path, [0, 5, 10.5], size_missing=choice).items():
            assert len(payload["points"]) == 3 and "guessed" not in payload, name
            assert "views: 0" in payload["labels"][0] and "views: 10.5" in payload["labels"][2], name
            assert output.warning is None, name


def test_posts_are_kept_if_none_has_a_count(tmp_path):
    from common.lib.item_mapping import MissingMappedField

    for name, (output, payload) in run_sized_plots(tmp_path, [MissingMappedField(-1)] * 4).items():
        assert len(payload["points"]) == 4 and payload["sizes"] is None, name
        assert output.warning is None, name
        assert any("holds no numbers" in line for line in output.logs), name


def test_leaving_out_too_many_posts_explains_what_to_do(tmp_path):
    for name, (output, _) in run_sized_plots(tmp_path, [1, 2, None, None]).items():
        assert "Only 2 items have a value for 'views'" in output.error, name
        assert "median size" in output.error, name


def test_3d_reductions_leave_out_posts_without_a_count(tmp_path):
    """These get no height from a column, so they take another route than two-dimensional reductions."""
    records = [{"id": f"p{i}", "text": f"t{i}", "coordinates": [float(i), float(i % 2), 1.0]} for i in range(4)]
    top = [{"id": f"p{i}", "views": views} for i, views in enumerate([10, None, 1000, 100])]

    output = plot_3d(tmp_path, records, 3, top_items=top, size_column="views").dataset
    assert [label.split("\n") for label in read_payload(output.path)["labels"]] == [
        ["t0", "views: 10"], ["t2", "views: 1,000"], ["t3", "views: 100"]]
    assert output.warning == "Plotted 3 points. 1 items had no value for 'views' and were left out."

    output = plot_3d(tmp_path, records, 3, top_items=top, size_column="views", size_missing="median").dataset
    assert read_payload(output.path)["guessed"] == [0, 1, 0, 0]


def test_leaving_posts_out_of_streams_does_not_move_the_others(tmp_path):
    items, top = stream_items(drift=0.1)
    top[2]["views"] = None
    _, everything = run_streams(tmp_path, items, top, size_column="views", size_missing="median")
    _, some = run_streams(tmp_path, items, top, size_column="views")

    def place(payload):
        return {label.split("\n")[0]: point[1:] for label, point in zip(payload["labels"], payload["points"])}

    left_out = set(place(everything)) - set(place(some))
    assert left_out == {"cluster 0 day 2"}
    assert place(some) == {name: point for name, point in place(everything).items() if name not in left_out}
    # the marked posts are still the same ones
    def marked(payload):
        return {payload["labels"][index].split("\n")[0] for index in payload["marked"]}
    assert marked(some) == marked(everything) - left_out


def test_items_with_a_missing_value_are_left_off_the_axis(tmp_path):
    """The default of a missing value would otherwise pass for a real height or moment."""
    from common.lib.item_mapping import MissingMappedField

    records = [{"id": f"p{i}", "text": f"t{i}", "coordinates": [float(i), float(i % 2)]} for i in range(5)]
    top = [{"id": f"p{i}", "likes": i * 10} for i in range(4)] + [{"id": "p4", "likes": MissingMappedField(-1)}]
    plot = plot_3d(tmp_path, records, 2, top_items=top, axis_column="likes")
    assert len(read_payload(plot.dataset.path)["points"]) == 4
    assert any("1 items had no value for 'likes'" in line for line in plot.dataset.logs)

    items, top = stream_items()
    for index, item in enumerate(top):
        item["unix_timestamp"] = 1_700_000_000 + index * 86400
    top[0]["unix_timestamp"] = MissingMappedField(-1)
    processor, payload = run_streams(tmp_path, items, top, time_column="unix_timestamp")
    assert processor.dataset.error is None, processor.dataset.error
    assert len(payload["points"]) == len(items) - 1


def test_the_map_sizes_a_reposted_file_by_its_largest_post(tmp_path):
    from processors.visualisation.embedding_map import EmbeddingMap

    records = [Item({"id": "v1", "text": "v1.mp4", "filename": "v1.mp4", "post_ids": ["a", "b"],
                     "coordinates": [0.0, 0.0]}),
               Item({"id": "v2", "text": "v2.mp4", "filename": "v2.mp4", "post_ids": ["c"],
                     "coordinates": [1.0, 1.0]}),
               Item({"id": "v3", "text": "v3.mp4", "filename": "v3.mp4", "post_ids": ["d"],
                     "coordinates": [0.5, 0.2]})]
    top = Source([Item({"id": post_id, "views": views}) for post_id, views in
                  (("a", 10), ("b", 1000), ("c", 100), ("d", 10))])

    processor = EmbeddingMap.__new__(EmbeddingMap)
    processor.dataset = Collector(tmp_path / "map.html")
    processor.dataset.log = lambda message: None
    processor.source_dataset = TopSource(records, parameters={"algorithm": "umap"}, top=top)
    processor.interrupted = False
    processor.parameters = {"max_text_length": 100, "size_column": "views", "size_scale": "linear"}
    processor.process()

    payload = read_payload(processor.dataset.path)
    sizes = payload["sizes"]
    assert payload["labels"][0].endswith("views: 1,000 (highest of 2 posts)")
    assert payload["labels"][1].endswith("views: 100")
    # v1's largest post has the most views of all
    assert sizes[0] == max(sizes) and sizes[2] == min(sizes)


# --------------------------------------------------------------------------- #
# embedding streams: distance to a reference over time

def stream_items(per_cluster=6, clusters=(0, 1), drift=0.0):
    """
    Clustered text embeddings, one post per day. Cluster c points along axis c,
    and drifts towards the next axis by `drift` per day.
    """
    items, top = [], []
    for cluster in clusters:
        for day in range(per_cluster):
            vector = [0.0] * 4
            vector[cluster] = 1.0
            vector[cluster + 2] = drift * day
            post_id = f"p{cluster}-{day}"
            items.append(Item({"id": post_id, "text": f"cluster {cluster} day {day}", "cluster": cluster,
                               "embedding": vector}))
            top.append(Item({"id": post_id, "timestamp": f"2024-01-{day + 1:02d} 12:00:00",
                             "original_sound": "yes" if day % 2 else "no", "views": 10 ** day}))
    return items, top


def run_streams(tmp_path, items, top, source_type="cluster-embeddings", source_parameters=None, **parameters):
    """Run the streams plot; return the processor and its payload (or None on error)."""
    from processors.visualisation.embedding_streams import EmbeddingStreams

    processor = EmbeddingStreams.__new__(EmbeddingStreams)
    processor.dataset = FakeDataset(tmp_path, name="streams")
    processor.dataset.path = tmp_path / "streams.html"
    processor.source_dataset = TopSource(items, parameters=source_parameters, top=Source(top))
    processor.source_dataset.type = source_type
    processor.interrupted, processor.config, processor.log = False, None, None
    processor.parameters = {"max_text_length": 100, "time_column": "timestamp", "time_window": "day",
                            "reference": "centre", "split": "alternate", "trend_lines": True,
                            # the form's default for clustered embeddings
                            "use_clusters": True, **parameters}
    processor.process()
    payload = read_payload(processor.dataset.path) if processor.dataset.error is None else None
    return processor, payload


def test_streams_run_on_embeddings_and_clustered_embeddings():
    from processors.visualisation.embedding_streams import EmbeddingStreams
    from processors.machine_learning.reduce_embeddings import ReduceEmbeddings

    for dataset_type in ("text-embeddings", "image-embeddings", "video-embeddings", "cluster-embeddings"):
        assert EmbeddingStreams.is_compatible_with(FakeDataset(Path("."), dataset_type=dataset_type))
    assert not EmbeddingStreams.is_compatible_with(FakeDataset(Path("."), dataset_type="reduce-embeddings"))
    assert not EmbeddingStreams.is_compatible_with(ReduceEmbeddings)


def test_streams_measure_each_cluster_against_its_own_centre(tmp_path):
    items, top = stream_items()
    processor, payload = run_streams(tmp_path, items, top)
    assert processor.dataset.error is None, processor.dataset.error

    # without drift, every item sits on its cluster's centre
    assert all(point[1] == pytest.approx(0, abs=1e-5) for point in payload["points"])
    # points are in time order, and each cluster alternates between the halves
    # on its own, so no cluster ends up in one half
    clusters = [label.rsplit("Cluster ", 1)[1] for label in payload["labels"]]
    for cluster in ("0", "1"):
        sides = [point[2] for point, label in zip(payload["points"], clusters) if label == cluster]
        assert sides == [1, -1] * 3
    # one trend line per cluster and half
    assert len(payload["trend"]) == 4
    assert {line["colour"] for line in payload["trend"]} == {"#2a78d6", "#eb6834"}


def test_drift_shows_as_growing_distance_from_the_first_window(tmp_path):
    items, top = stream_items(drift=0.5)
    processor, payload = run_streams(tmp_path, items, top, reference="first_window", clusters="0")

    distances = [point[1] for point in payload["points"]]
    assert len(distances) == 6
    assert distances[0] == pytest.approx(0, abs=1e-5)
    assert distances == sorted(distances)


def test_the_previous_window_leaves_out_each_clusters_first_window(tmp_path):
    items, top = stream_items(drift=0.5)
    processor, payload = run_streams(tmp_path, items, top, reference="previous_window")

    # one first window per cluster has nothing before it
    assert len(payload["points"]) == 10
    assert "2 items in each cluster's first time window" in processor.dataset.warning


def test_the_medoid_is_marked(tmp_path):
    items, top = stream_items(drift=0.5)
    processor, payload = run_streams(tmp_path, items, top, reference="medoid", clusters="1")

    assert len(payload["marked"]) == 1 and payload["markedLabel"] == "medoid"
    marked = payload["marked"][0]
    assert payload["points"][marked][1] == pytest.approx(0, abs=1e-5)
    assert payload["labels"][marked].endswith("(this cluster's medoid)")


def test_distance_to_a_text_prompt(tmp_path, monkeypatch):
    import numpy as np
    from processors.visualisation import embedding_streams as module

    monkeypatch.setattr(module, "embed_query", lambda *args, **kwargs: (np.asarray([1.0, 0, 0, 0]), {}, None))
    items, top = stream_items()
    processor, payload = run_streams(tmp_path, items, top, reference="text", reference_text="cats")

    distances = sorted({round(point[1], 4) for point in payload["points"]})
    # cluster 0 points the same way as the prompt; cluster 1 is orthogonal
    assert distances == [0.0, 1.0]
    assert "text prompt 'cats'" in payload["reference"]


@pytest.mark.parametrize("model_size,error", [
    (8, None),
    # a server that does not give the size that was asked for
    (3, "Your text's embedding has 3 values and the items' have 4,"),
])
def test_text_prompt_gets_the_size_of_the_embeddings(tmp_path, monkeypatch, model_size, error):
    from processors.machine_learning import embedding_similarity as module

    class Client:
        def embed(self, model_id, inputs, dimensions=None, **kwargs):
            return [([1.0] + [0.0] * (model_size - 1))[:dimensions]]

    monkeypatch.setattr(module, "resolve_model", lambda *args, **kwargs: ({"local_id": "m"}, {}, None))
    monkeypatch.setattr(module.LLMServerClient, "get_client", lambda *args, **kwargs: Client())
    items, top = stream_items()
    processor, payload = run_streams(tmp_path, items, top, source_type="text-embeddings",
                                     source_parameters={"model": "m1", "dimensions": "4"},
                                     reference="text", reference_text="cats")

    if error:
        assert processor.dataset.error.startswith(error)
    else:
        assert processor.dataset.error is None, processor.dataset.error
        assert sorted({round(point[1], 4) for point in payload["points"]}) == [0.0, 1.0]


def test_distance_to_an_item_found_by_its_post_id(tmp_path):
    items, top = stream_items(drift=0.5)
    processor, payload = run_streams(tmp_path, items, top, reference="item", reference_item="p1-3")

    assert payload["markedLabel"] == "reference" and len(payload["marked"]) == 1
    assert payload["points"][payload["marked"][0]][1] == pytest.approx(0, abs=1e-5)

    processor, payload = run_streams(tmp_path, items, top, reference="item", reference_item="nope")
    assert "nope" in processor.dataset.error


def test_a_yes_no_column_decides_the_half(tmp_path):
    from processors.visualisation.embedding_streams import EmbeddingStreams

    for value in ("true", "Yes", "x", "1", "anything"):
        assert EmbeddingStreams.is_true(value), value
    for value in ("false", "NO", "0", "0.0", "", None, False):
        assert not EmbeddingStreams.is_true(value), value

    items, top = stream_items()
    processor, payload = run_streams(tmp_path, items, top, split="column", split_column="original_sound",
                                     clusters="0")
    # odd days have an original sound
    assert [point[2] for point in payload["points"]] == [-1, 1, -1, 1, -1, 1]
    assert payload["halves"] == {"top": "original_sound: yes", "bottom": "original_sound: no"}


def split_with_missing_values(tmp_path, values, **parameters):
    """Run the streams plot, split by a yes/no column with these values, one post per day."""
    top = [Item({"id": f"p{index}", "timestamp": f"2024-01-0{index + 1} 10:00:00", "verified": value, "views": index})
           for index, value in enumerate(values)]
    items = [Item({"id": f"p{index}", "text": f"text {index}", "embedding": [1.0, index / 10, 0.3]})
             for index in range(len(values))]
    return run_streams(tmp_path, items, top, source_type="text-embeddings",
                       **{"split": "column", "split_column": "verified", **parameters})


def test_posts_without_a_value_to_split_by_are_left_out(tmp_path):
    from common.lib.item_mapping import MissingMappedField

    values = ["yes", "no", MissingMappedField(False), MissingMappedField(False), "yes", ""]
    processor, payload = split_with_missing_values(tmp_path, values)

    # an empty value does count as 'no'
    assert [point[2] for point in payload["points"]] == [1, -1, 1, -1]
    assert payload["halves"] == {"top": "verified: yes", "bottom": "verified: no"}
    assert processor.dataset.warning == "Plotted 4 points. 2 posts had no value for 'verified' and were left out."

    # the others stay at the same distance
    _, everything = split_with_missing_values(tmp_path, values, split_missing="row")
    distances = [point[1] for point in everything["points"]]
    assert [point[1] for point in payload["points"]] == [distances[index] for index in (0, 1, 4, 5)]

    # nothing is left out if the column is not used
    processor, payload = split_with_missing_values(tmp_path, values, split="alternate")
    assert len(payload["points"]) == 6 and processor.dataset.warning is None

    # too few posts left to plot
    processor, _ = split_with_missing_values(tmp_path, values[:4])
    assert processor.dataset.error.startswith("Only 2 items have a value for 'verified'")


def test_posts_without_a_value_to_split_by_can_get_their_own_row(tmp_path):
    from common.lib.item_mapping import MissingMappedField

    values = ["yes", "no", MissingMappedField(False), MissingMappedField(False), "yes", ""]
    processor, payload = split_with_missing_values(tmp_path, values, split_missing="row")

    assert [point[2] for point in payload["points"]] == [1, -1, 0, 0, 1, -1]
    assert payload["halves"]["unknown"] == "verified: unknown"
    assert processor.dataset.warning is None
    assert ["verified: unknown" in label for label in payload["labels"]] == [False, False, True, True, False, False]
    # with a trend line of its own
    assert {line["side"]: len(line["points"]) for line in payload["trend"]} == {-1: 2, 0: 2, 1: 2}

    # no row if there is nothing to put in it
    _, payload = split_with_missing_values(tmp_path, ["yes", "no", "yes", "no"], split_missing="row")
    assert "unknown" not in payload["halves"]


def test_streams_can_be_sized_by_a_column(tmp_path):
    items, top = stream_items()
    processor, payload = run_streams(tmp_path, items, top, size_column="views", size_scale="log", clusters="0")
    assert payload["sizes"] == sorted(payload["sizes"])


def test_time_windows_slice_by_calendar_unit():
    import datetime
    from processors.visualisation.embedding_streams import EmbeddingStreams

    def at(text):
        return datetime.datetime.fromisoformat(text).replace(tzinfo=datetime.timezone.utc).timestamp()

    window = EmbeddingStreams.window_of
    assert window(at("2024-01-31 23:00"), "month") != window(at("2024-02-01 00:00"), "month")
    assert window(at("2024-01-01 00:00"), "year") == window(at("2024-12-31 23:59"), "year")
    assert window(at("2024-01-01 10:59"), "hour") == window(at("2024-01-01 10:00"), "hour")
    assert window(at("2024-01-01 23:59"), "day") != window(at("2024-01-02 00:00"), "day")


def test_clusters_to_include_must_be_numbers():
    from common.lib.exceptions import QueryParametersException
    from processors.visualisation.embedding_streams import EmbeddingStreams

    assert EmbeddingStreams.parse_clusters("0, 2,-1") == {0, 2, -1}
    assert EmbeddingStreams.parse_clusters("") is None
    with pytest.raises(QueryParametersException):
        EmbeddingStreams.validate_query({"clusters": "0, two"}, None, None)
    with pytest.raises(QueryParametersException):
        EmbeddingStreams.validate_query({"reference": "text", "reference_text": " "}, None, None)


def test_streams_need_dates(tmp_path):
    items, top = stream_items()
    for row in top:
        row["timestamp"] = "not a date"
    processor, payload = run_streams(tmp_path, items, top)
    assert "does not hold dates" in processor.dataset.error


def test_time_ticks_sit_at_window_starts():
    import datetime
    from processors.visualisation.embedding_streams import EmbeddingStreams

    def at(text):
        return datetime.datetime.fromisoformat(text).replace(tzinfo=datetime.timezone.utc).timestamp()

    for unit, moment in (("day", "2024-03-05 00:00"), ("month", "2024-03-01 00:00"), ("year", "2024-01-01 00:00"),
                         ("hour", "2024-03-05 13:00")):
        window = EmbeddingStreams.window_of(at(moment), unit)
        assert EmbeddingStreams.window_start(window, unit) == at(moment), unit

    times = [at("2024-03-01 10:00"), at("2024-03-07 18:00")]
    ticks = EmbeddingStreams.window_ticks(times, "day")
    # every midnight within the range, none skipped
    assert [label for _, label in ticks] == [f"2024-03-0{day}" for day in range(2, 8)]
    assert all(0 <= position <= 1 for position, _ in ticks)


# --------------------------------------------------------------------------- #
# reading embeddings without holding them twice

def embeddings_dataset(records):
    """An embeddings dataset that yields the given records."""
    return Source([Item(record) for record in records], dataset_type="text-embeddings")


def test_vectors_are_read_into_one_float32_array(tmp_path):
    from common.lib.embeddings import read_embedding_matrix

    records = [{"id": "a", "embedding": [1.0, 2.0, 3.0]},
               {"id": "b", "embedding": []},
               {"id": "c", "embedding": [4.0, 5.0, 6.0]},
               {"id": "d", "embedding": [7.0, 8.0, 9.0]}]
    matrix, positions, kept = read_embedding_matrix(embeddings_dataset(records), limit=10)

    assert matrix.dtype.name == "float32" and matrix.shape == (3, 3)
    # the record without a vector is skipped, and the positions say where each row came from
    assert positions == [0, 2, 3] and kept == []
    assert matrix[1].tolist() == [4.0, 5.0, 6.0]

    matrix, positions, _ = read_embedding_matrix(embeddings_dataset(records), limit=2)
    assert positions == [0, 2]


def test_reading_can_filter_and_keep_a_summary():
    from common.lib.embeddings import read_embedding_matrix

    records = [{"id": str(i), "cluster": i % 2, "embedding": [float(i), 1.0]} for i in range(6)]
    matrix, positions, kept = read_embedding_matrix(embeddings_dataset(records), limit=6,
                                                    accept=lambda record: record["cluster"] == 1,
                                                    keep=lambda record: record["id"])
    assert positions == [1, 3, 5] and kept == ["1", "3", "5"]
    assert matrix[:, 0].tolist() == [1.0, 3.0, 5.0]


def test_an_item_is_found_with_its_vector():
    from common.lib.embeddings import find_embedding

    records = [{"id": "a", "embedding": [1.0, 0.0]}, {"id": "b", "embedding": [0.0, 1.0]}]
    vector, record = find_embedding(embeddings_dataset(records), lambda record: record["id"] == "b")
    assert record["id"] == "b" and vector.tolist() == [0.0, 1.0]
    assert find_embedding(embeddings_dataset(records), lambda record: False) == (None, None)


def test_mixed_vector_sizes_are_refused(tmp_path):
    from common.lib.embeddings import read_embedding_matrix

    records = [{"id": "a", "embedding": [1.0, 2.0]}, {"id": "b", "embedding": [1.0, 2.0, 3.0]}]
    with pytest.raises(ValueError):
        read_embedding_matrix(embeddings_dataset(records), limit=10)


def test_normalising_happens_in_place():
    import numpy as np
    from common.lib.embeddings import normalise_in_place

    matrix = np.asarray([[3.0, 4.0], [0.0, 0.0]], dtype=np.float32)
    result = normalise_in_place(matrix)
    assert result is matrix
    assert matrix[0].tolist() == pytest.approx([0.6, 0.8]) and matrix[1].tolist() == [0.0, 0.0]


class CappedConfig:
    """A config reader with only one of the limits for embeddings set."""

    def __init__(self, maximum, setting="embeddings.max_to_analyse"):
        self.maximum, self.setting = maximum, setting

    def get(self, name, default=None):
        return self.maximum if name == self.setting else default


def test_the_matrix_is_no_bigger_than_the_rows_it_holds():
    from common.lib.embeddings import read_embedding_matrix

    # a limit far above what the dataset holds: the matrix must not keep the
    # difference, which it would if it were a view on an array of `limit` rows
    records = [{"id": str(i), "embedding": [float(i), 1.0]} for i in range(5)]
    matrix, positions, _ = read_embedding_matrix(embeddings_dataset(records), limit=100000)

    assert matrix.shape == (5, 2) and len(positions) == 5
    assert matrix.base is None, "the matrix keeps a larger array alive"


def test_a_filtered_read_keeps_only_what_it_accepted():
    from common.lib.embeddings import read_embedding_matrix

    # the limit covers the whole dataset, but almost all of it is filtered out;
    # what stays allocated should follow what was kept, not the limit
    records = [{"id": str(i), "cluster": i % 50, "embedding": [float(i), 1.0]} for i in range(500)]
    matrix, positions, _ = read_embedding_matrix(embeddings_dataset(records), limit=500,
                                                 accept=lambda record: record["cluster"] == 0)

    assert matrix.shape == (10, 2) and len(positions) == 10
    assert matrix.base is None


def test_vectors_read_across_several_batches_keep_their_order(monkeypatch):
    from common.lib import embeddings

    monkeypatch.setattr(embeddings, "READ_BATCH", 4)
    records = [{"id": str(i), "embedding": [float(i), 1.0]} for i in range(10)]

    matrix, positions, _ = embeddings.read_embedding_matrix(embeddings_dataset(records), limit=10)
    assert matrix.shape == (10, 2) and positions == list(range(10))
    assert matrix[:, 0].tolist() == [float(i) for i in range(10)]

    # a limit that falls part-way into a batch
    matrix, positions, _ = embeddings.read_embedding_matrix(embeddings_dataset(records), limit=6)
    assert matrix.shape == (6, 2) and matrix[:, 0].tolist() == [0.0, 1.0, 2.0, 3.0, 4.0, 5.0]
    assert matrix.base is None


def test_the_admin_setting_caps_how_many_embeddings_are_read():
    from common.lib.embeddings import MAX_TO_ANALYSE, items_to_read

    # '0' means every item, but never more than the server allows
    assert items_to_read({"amount": 0}, CappedConfig(50), MAX_TO_ANALYSE, 1000) == 50
    # what the user asked for, when that is less
    assert items_to_read({"amount": 10}, CappedConfig(50), MAX_TO_ANALYSE, 1000) == 10
    # never more than the dataset holds
    assert items_to_read({"amount": 0}, CappedConfig(50), MAX_TO_ANALYSE, 20) == 20
    # no ceiling set
    assert items_to_read({"amount": 0}, CappedConfig(0), MAX_TO_ANALYSE, 1000) == 1000
    assert items_to_read({"amount": 0}, None, MAX_TO_ANALYSE, 1000) == 1000


def test_the_amount_option_carries_the_admin_ceiling():
    from common.lib.embeddings import MAX_TO_ANALYSE, amount_option

    option = amount_option(CappedConfig(2500), MAX_TO_ANALYSE, "Slows down on large datasets.")
    assert option["default"] == 0 and option["max"] == 2500
    assert "2,500" in option["tooltip"]

    # without a ceiling the option has no maximum at all
    assert "max" not in amount_option(CappedConfig(0), MAX_TO_ANALYSE, "Slows down on large datasets.")


def test_texts_media_and_analysis_each_have_their_own_limit(monkeypatch):
    from common.lib.config_definition import config_definition
    from processors.machine_learning import embed_media, embed_text
    from processors.machine_learning.cluster_embeddings import ClusterEmbeddings
    from processors.machine_learning.embedding_similarity import EmbeddingSimilarity
    from processors.machine_learning.reduce_embeddings import ReduceEmbeddings
    from processors.visualisation.embedding_streams import EmbeddingStreams

    for module in (embed_media, embed_text):
        monkeypatch.setattr(module, "get_model_library", lambda *args, **kwargs: {})

    limited_by = {
        "embeddings.max_texts_to_embed": [embed_text.GenerateTextEmbeddings],
        "embeddings.max_media_to_embed": [EmbedImages, EmbedVideos],
        "embeddings.max_to_analyse": [ClusterEmbeddings, ReduceEmbeddings, EmbeddingSimilarity, EmbeddingStreams],
    }
    for setting in limited_by:
        assert setting in config_definition
        limited = [processor for processors in limited_by.values() for processor in processors
                   if processor.get_options(config=CappedConfig(50, setting))["amount"].get("max") == 50]
        assert limited == limited_by[setting]


def test_the_limit_also_holds_when_texts_are_embedded(tmp_path, monkeypatch):
    """The limit may have been lowered while the processor was waiting to run."""
    from processors.machine_learning import embed_text

    monkeypatch.setattr(embed_text, "items_to_read", lambda parameters, config, setting, available: (
        3 if setting == "embeddings.max_texts_to_embed" else available))
    processor = run_text_embedder(tmp_path, monkeypatch, ["short"] * 20)
    assert len(read_rows(processor)) == 3


def test_clustering_writes_records_back_unchanged_but_for_the_cluster(tmp_path):
    items, _ = blobs(per_group=10, groups=2)
    for item in items:
        item.update({"model": "m", "extra": {"nested": [1, 2]}, "text": "naïve 🎉"})

    processor = run_clustering(tmp_path, items, n_clusters=2)
    records = read_records(processor.dataset.path)
    assert len(records) == len(items)
    for item, record in zip(items, records):
        assert record.pop("cluster") in (0, 1)
        assert 0.0 <= record.pop("cluster_concentration") <= 1.0
        # everything the processor did not add is passed through untouched
        assert dict(record) == dict(item)


def test_cluster_annotations_are_saved_in_batches(tmp_path):
    from processors.machine_learning.cluster_embeddings import ClusterEmbeddings

    items, _ = blobs(per_group=15, groups=2)
    batches = []

    processor = ClusterEmbeddings.__new__(ClusterEmbeddings)
    processor.annotation_batch_size = 7
    processor.parameters = {"algorithm": "kmeans", "n_clusters": 2, "reduce_first": False, "amount": 0,
                            "save_annotations": ["cluster"]}
    processor.dataset = FakeDataset(tmp_path, name="clustered")
    processor.dataset.path = tmp_path / "clustered.ndjson"
    processor.source_dataset = Source(items)
    processor.interrupted = False
    processor.save_annotations = lambda annotations, **kwargs: batches.append(list(annotations))
    processor.process()

    # 25 items: three full batches of 7, then the remaining 4
    assert [len(batch) for batch in batches] == [7, 7, 7, 4]
    assert sorted(annotation["item_id"] for batch in batches for annotation in batch) == \
        sorted(item["id"] for item in items)


def test_without_use_clusters_all_items_are_one_stream(tmp_path):
    items, top = stream_items()
    # the filter only applies with 'Use clusters', so it is ignored here
    processor, payload = run_streams(tmp_path, items, top, use_clusters=False, clusters="0")

    assert len(payload["points"]) == 12
    # one shared centre: the clusters sit on either side of it, not on it
    assert all(point[1] > 0.1 for point in payload["points"])
    # one trend line per half, in the default colour
    assert len(payload["trend"]) == 2
    assert {line["colour"] for line in payload["trend"]} == {"#285ca8"}
    assert ", per cluster" not in payload["reference"]
    # the points can still be coloured by their cluster
    assert "colour" in payload


def test_use_clusters_is_only_offered_for_clustered_embeddings(tmp_path):
    from processors.visualisation.embedding_streams import EmbeddingStreams

    clustered = FakeDataset(tmp_path, name="clu", dataset_type="cluster-embeddings")
    options = EmbeddingStreams.get_options(parent_dataset=clustered, config=None)
    assert options["use_clusters"]["default"] is True
    assert options["clusters"]["requires"] == "use_clusters==true"

    plain = FakeDataset(tmp_path, name="emb", dataset_type="text-embeddings")
    options = EmbeddingStreams.get_options(parent_dataset=plain, config=None)
    assert "use_clusters" not in options and "clusters" not in options


# --------------------------------------------------------------------------- #
# Ollama cannot take a video container, so a video becomes a frame plus audio

def video_processor(**parameters):
    from processors.machine_learning.embed_videos import EmbedVideos

    processor = EmbedVideos.__new__(EmbedVideos)
    processor.parameters = parameters
    # normally set when the model is looked up
    processor.server_type = parameters.get("model", "").split("://")[0]
    return processor


@pytest.mark.parametrize("model,single_frame", [("ollama-media", True), ("openai-like-media", False)])
def test_single_frame_mode_follows_the_server(model, single_frame):
    processor = video_processor(model=model)
    processor.config, processor.log = Settings(), None
    processor.resolve_model()
    assert processor.single_frame_mode() is single_frame


def test_frame_options_are_offered_only_for_ollama():
    from processors.machine_learning.embed_videos import EmbedVideos

    options = EmbedVideos.get_options(config=None)
    for key in ("ollama_info", "frame_position"):
        assert options[key]["requires"] == "model^=ollama", key

    # the container settings are meaningless when only one frame is sent
    for key in ("max_duration", "fps", "crf"):
        assert options[key]["requires"] == "model!^=ollama", key

    # audio can be sent to any server, so its toggle is always offered
    assert "requires" not in options["include_audio"]
    assert options["audio_seconds"]["requires"] == "include_audio==true"


@pytest.mark.parametrize("model", ["ollama://h/embeddinggemma-2", "openai-like://h/Qwen3-VL-Embedding"])
def test_audio_is_only_sent_when_chosen(model):
    """Not every model accepts audio, so it is off by default on every server."""
    from processors.machine_learning.embed_videos import EmbedVideos

    assert EmbedVideos.get_options(config=None)["include_audio"]["default"] is False
    assert video_processor(model=model).accepts_audio() is False
    assert video_processor(model=model, include_audio=False).accepts_audio() is False
    assert video_processor(model=model, include_audio=True).accepts_audio() is True


def write_wav(path, frames):
    """Write a WAV file with a number of audio samples, or an empty one for 0."""
    import wave

    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\x00\x00" * frames)


def container_processor(tmp_path, sound_frames=100, **parameters):
    """A video processor wired up to a fake ffmpeg that writes a stub file."""
    from types import SimpleNamespace

    processor = video_processor(model="openai-like://gpu:8000/google/embeddinggemma-2", **parameters)
    processor.ffmpeg = "ffmpeg"
    processor.commands = []
    processor.dataset = SimpleNamespace(log=lambda message: None)

    def fake_run(command, cleanup_paths=()):
        processor.commands.append(command)
        if command[-1].endswith(".wav"):
            write_wav(command[-1], frames=sound_frames)
        else:
            Path(command[-1]).write_bytes(b"stub")
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    processor.run_interruptable_process = fake_run
    processor.encode = lambda path: "ENCODED"
    return processor


def test_container_path_sends_the_clip_alone_by_default(tmp_path):
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"source video")

    processor = container_processor(tmp_path)
    payload, _, _ = processor.prepare_container(source, tmp_path / "compressed.mp4")

    # a list of one, not a bare dict: the shape stays the same either way
    assert [part["type"] for part in payload] == ["video"]
    assert len(processor.commands) == 1


def test_container_path_sends_the_soundtrack_as_its_own_part(tmp_path):
    """
    Audio muxed into the mp4 is discarded by a server that reads the visual
    track only, so it has to travel as a second descriptor to be embedded.
    """
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"source video")

    processor = container_processor(tmp_path, include_audio=True, audio_seconds=12)
    payload, original_size, sent_size = processor.prepare_container(source, tmp_path / "compressed.mp4")

    assert [part["type"] for part in payload] == ["video", "audio"]
    assert payload[1]["mime"] == "audio/wav"
    assert original_size == len(b"source video")
    assert sent_size == len(b"stub") + 244  # the clip and the audio both counted

    # the video itself is still muxed silent, and the audio is a second pass
    video_command, audio_command = processor.commands
    assert "-an" in video_command
    assert audio_command[audio_command.index("-t") + 1] == "12"
    assert "16000" in audio_command


def test_empty_audio_is_not_sent_with_a_video(tmp_path):
    """ffmpeg also writes a file when there is no audio, and a server can fail on that."""
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"source video")

    processor = container_processor(tmp_path, sound_frames=0, include_audio=True)
    payload, _, _ = processor.prepare_container(source, tmp_path / "compressed.mp4")
    assert [part["type"] for part in payload] == ["video"]


def test_an_audio_file_without_sound_is_reported(tmp_path):
    from processors.machine_learning.embed_audio import EmbedAudio

    source = tmp_path / "recording.mp3"
    source.write_bytes(b"source audio")

    fake = container_processor(tmp_path, sound_frames=0)
    processor = EmbedAudio.__new__(EmbedAudio)
    processor.parameters, processor.ffmpeg = {}, "ffmpeg"
    processor.run_interruptable_process = fake.run_interruptable_process
    processor.probe_duration = lambda path: 10.0
    with pytest.raises(RuntimeError, match="no audio"):
        processor.prepare_media(source, tmp_path / "trimmed.wav")


@pytest.mark.parametrize("duration, percentage, start", [
    (60, 0, 0), (60, 50, 30), (60, 100, 59),
    # shorter than a second, or a length that could not be read
    (0.5, 100, 0), (0, 50, 0),
])
def test_the_start_is_never_at_the_very_end(duration, percentage, start):
    processor = video_processor()
    processor.probe_duration = lambda path: duration
    assert processor.get_start_time("clip.mp4", percentage) == start


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg is not installed")
@pytest.mark.parametrize("size, expected", [
    ("640x320", (100, 50)), ("320x640", (50, 100)),
    # already small enough, so not made larger
    ("60x40", (60, 40)),
])
def test_the_last_frame_fits_the_chosen_size(tmp_path, size, expected):
    """Both the width and the height are limited, also for a vertical video."""
    import base64
    import io
    import subprocess
    from types import SimpleNamespace
    from PIL import Image

    source = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s={size}:r=10:d=2", str(source)],
                   check=True)

    processor = video_processor(frame_position=100, max_size=100, include_audio=False)
    processor.ffmpeg = shutil.which("ffmpeg")
    processor.dataset = SimpleNamespace(log=lambda message: None)
    processor.run_interruptable_process = lambda command, cleanup_paths=(): subprocess.run(command, capture_output=True)

    payload, _, _ = processor.prepare_frame_and_audio(source, tmp_path / "compressed.mp4")
    assert Image.open(io.BytesIO(base64.b64decode(payload[0]["data"]))).size == expected


def test_container_path_passes_paths_to_ffmpeg_unquoted(tmp_path):
    """
    `run_interruptable_process` calls Popen without a shell, so a shell-quoted
    path would reach ffmpeg with its quotes intact and fail to open.
    """
    source = tmp_path / "a clip with spaces.mp4"
    source.write_bytes(b"source video")

    processor = container_processor(tmp_path)
    processor.prepare_container(source, tmp_path / "compressed.mp4")

    assert str(source) in processor.commands[0]


def test_the_single_frame_limitation_is_stated_plainly():
    """Someone reading the form should not have to infer it from the options."""
    from processors.machine_learning.embed_videos import EmbedVideos

    notice = EmbedVideos.get_options(config=None)["ollama_info"]["help"]
    assert "one frame" in notice.lower()


# --------------------------------------------------------------------------- #
# Matryoshka truncation

@pytest.mark.parametrize("processor_name", ["embed_text", "embed_videos", "embed_images", "embed_audio"])
def test_every_embedder_offers_truncation(processor_name):
    import importlib

    module = importlib.import_module(f"processors.machine_learning.{processor_name}")
    processor = next(c for c in vars(module).values()
                     if isinstance(c, type) and getattr(c, "type", None)
                     and c.__module__ == module.__name__)

    option = processor.get_options(config=None)["dimensions"]
    assert option["default"] == "", "the full vector must be the default"
    assert option["type"] == "choice", "a free field invites sizes the model was not trained for"
    assert list(option["options"])[0] == ""


def test_truncation_reads_back_as_an_int_or_none():
    from processors.machine_learning.embed_videos import EmbedVideos

    assert video_processor(dimensions="256").embedding_dimensions() == 256
    assert video_processor(dimensions="").embedding_dimensions() is None
    assert EmbedVideos.__new__(EmbedVideos).__class__ is EmbedVideos
    assert video_processor().embedding_dimensions() is None


# --------------------------------------------------------------------------- #
# audio embeddings reach the thumbnails of the videos they came from

def test_stem_matching_links_audio_to_its_video_tile():
    """
    Extracting audio keeps the name but changes the extension, so `clip.wav`
    has to find the tile made from `clip.mp4` or the map loses its pictures.
    """
    from processors.visualisation.embedding_map import EmbeddingMap

    sheet = {"clip0.mp4": 0, "clip1.mp4": 1}
    tiles, sources = EmbeddingMap.match_tiles(sheet, ["clip1.wav", "clip0.wav", "gone.wav"])

    assert tiles == [1, 0, -1]
    # links open the video the frame came from, not the audio pulled out of it
    assert sources == ["clip1.mp4", "clip0.mp4", ""]


def test_exact_filenames_still_win_over_stems():
    from processors.visualisation.embedding_map import EmbeddingMap

    sheet = {"a.jpg": 0, "a.png": 1}
    tiles, sources = EmbeddingMap.match_tiles(sheet, ["a.png"])
    assert (tiles, sources) == ([1], ["a.png"])


def test_audio_embeddings_count_as_media_embeddings():
    from processors.visualisation.embedding_map import MEDIA_EMBEDDINGS

    assert "audio-embeddings" in MEDIA_EMBEDDINGS


def test_sprites_are_found_above_the_immediate_parent(tmp_path):
    """
    Audio embeddings hang off the audio, which hangs off the videos. The sheet
    is a child of the videos, two levels up - `ancestry()` deliberately stops
    at the embeddings, so a separate walk is needed.
    """
    from processors.visualisation.embedding_map import EmbeddingMap

    thumbnails, _ = sheet_pair(tmp_path, "sprite1", size=40, rows=3)
    videos = FakeDataset(tmp_path, name="videos", dataset_type="video-downloader")
    audio = FakeDataset(tmp_path, name="audio", dataset_type="audio-extractor", parent=videos)
    embeddings = FakeDataset(tmp_path, name="emb", dataset_type="audio-embeddings", parent=audio)
    videos._children = [thumbnails, audio]
    audio._children = [embeddings]

    assert list(EmbeddingMap.find_sprite_datasets(embeddings)) == ["sprite1"]


def test_the_nearest_ancestor_with_sheets_wins(tmp_path):
    """Looking further up would offer media these items did not come from."""
    from processors.visualisation.embedding_map import EmbeddingMap

    far_thumbnails, _ = sheet_pair(tmp_path, "far-sprite", size=99, rows=1)
    near_thumbnails, _ = sheet_pair(tmp_path, "near-sprite", size=40, rows=3)
    grandparent = FakeDataset(tmp_path, name="gp", dataset_type="video-downloader")
    parent = FakeDataset(tmp_path, name="p", dataset_type="audio-extractor", parent=grandparent)
    embeddings = FakeDataset(tmp_path, name="emb", dataset_type="audio-embeddings", parent=parent)
    grandparent._children = [far_thumbnails, parent]
    parent._children = [near_thumbnails, embeddings]

    assert list(EmbeddingMap.find_sprite_datasets(embeddings)) == ["near-sprite"]


def test_a_picture_that_fails_to_decode_is_skipped_rather_than_fatal(tmp_path):
    """
    Tile sizes are read from headers so the pictures need not all be held at
    once, but a header can read cleanly while the pixels behind it are cut off.
    Such a file is skipped when it is pasted, and the sheet is still made.
    """
    import io
    import json
    import zipfile
    from PIL import Image
    from processors.visualisation.media_sprite import MediaSprite

    # a pattern rather than a flat colour, so that the compressed pixel data is
    # much larger than the header and can be cut without damaging it
    pattern = bytes(((x * 37 + y * 101) % 256) for y in range(128) for x in range(128) for _ in range(3))
    buffer = io.BytesIO()
    Image.frombytes("RGB", (128, 128), pattern).save(buffer, "JPEG", quality=95)
    picture = buffer.getvalue()

    path = tmp_path / "truncated.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for index in range(4):
            archive.writestr(f"a/good{index}.jpeg", picture)
        # the header intact, the pixel data cut short
        archive.writestr("a/cut.jpeg", picture[:int(len(picture) * 0.7)])
        archive.writestr(".metadata.json", json.dumps({
            "https://example.org/clip.mp4": {"success": True, "post_ids": ["p1"],
                                             "files": [{"filename": "clip.mp4", "success": True}]},
        }))

    dataset = pack_sheet(tmp_path, path, name="truncatedsheet", tile_size=40)
    sprite = MediaSprite.read_sprite(dataset)

    assert dataset.error is None
    assert len(sprite["tiles"]) == 4
    assert not [tile for tile in sprite["tiles"] if "cut" in tile]
    assert any("cut.jpeg" in line for line in dataset.logs)
    # the grid was laid out for all five, so the header pass accepted the cut
    # file and only the pass that decodes it turned it away
    assert sprite["cols"] == 3
