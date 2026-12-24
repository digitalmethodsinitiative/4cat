"""
Merge a dataset of thumbnails into one sprite sheet.
"""
import base64
import io
import json
import math
import zipfile

from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from backend.lib.processor import BasicProcessor
from common.lib.compatibility import Compatibility
from common.lib.exceptions import DataSetException, ProcessorInterruptedException
from common.lib.user_input import UserInput

__author__ = "Sal Hagen"
__credits__ = ["Sal Hagen"]
__maintainer__ = "Sal Hagen"
__email__ = "4cat@oilab.eu"

SPRITE_NAME = "sprite.jpg"

# Largest sheet that browsers can show. They unpack an image to 4 bytes per pixel
# and limit the size of the result. This is the limit of Firefox:
# 'image.mem.surfacecache.max_size_kb' (2,024 MB) in
# https://github.com/mozilla-firefox/firefox/blob/main/modules/libpref/init/StaticPrefList.yaml
# Chrome's limit is slightly higher (2,048 MB), see 'SizeCalculationMayOverflow' in
# https://github.com/chromium/chromium/blob/main/third_party/blink/renderer/platform/image-decoders/image_decoder.h
MAX_SHEET_BYTES = 2024 * 1024 * 1024
BYTES_PER_PIXEL = 4

# Smallest and largest tile size that can be chosen, in pixels
TILE_SIZE_RANGE = (16, 256)

class MediaSprite(BasicProcessor):
    """
    Merge a dataset of thumbnails into a single sprite sheet.
    """
    type = "media-sprite"  # job type ID
    category = "Visual"  # category
    title = "Generate sprite sheet"  # title displayed in UI
    description = ("Merge thumbnails into a single image (sprite sheet), so that plots like 'Plot embeddings' can show "
                   "them. This is a helper file that is not meant for viewing; use 'Image wall' to see images side by "
                   "side.")
    extension = "zip"  # extension of result file, used internally and in UI
    # no media_type since the sheet is not really something to use in post-processors

    compatibility = Compatibility(
        types=["media-thumbnails"],
    )

    @classmethod
    def get_options(cls, parent_dataset=None, config=None) -> dict:
        """
        Get processor options

        :param parent_dataset DataSet:  An object representing the dataset that
            the processor would be or was run on.
        :param config ConfigManager|None config:  Configuration reader (context-aware)
        :return dict:   Options for this processor
        """
        smallest_tile, largest_tile = TILE_SIZE_RANGE
        tooltip = "Tiles are square and cropped from the middle."

        # the number of thumbnails is not known yet if they are still being made
        count = parent_dataset.num_rows if parent_dataset else 0
        if count and cls.largest_tile_size(count) < largest_tile:
            largest_tile = max(smallest_tile, cls.largest_tile_size(count))
            tooltip += (f" With {count:,} thumbnails, tiles can be at most {largest_tile} pixels; browsers cannot show "
                        f"a larger sheet.")

        return {
            "tile_size": {
                "type": UserInput.OPTION_TEXT,
                "help": "Tile size in pixels",
                "default": min(48, largest_tile),
                "min": smallest_tile,
                "max": largest_tile,
                "coerce_type": int,
                "tooltip": tooltip,
            },
            "quality": {
                "type": UserInput.OPTION_TEXT,
                "help": "Image quality",
                "default": 70,
                "min": 10,
                "max": 95,
                "coerce_type": int,
                "tooltip": "JPEG quality of the sheet.",
            },
        }

    @staticmethod
    def largest_tile_size(count: int) -> int:
        """
        The largest tiles that still fit on a sheet that browsers can show

        :param int count:  Number of thumbnails on the sheet
        :return int:  Tile size in pixels
        """
        columns = math.ceil(math.sqrt(count))
        rows = math.ceil(count / columns)
        return max(1, math.isqrt(MAX_SHEET_BYTES // (columns * rows * BYTES_PER_PIXEL)))

    def process(self):
        """
        Lay every thumbnail out in a square grid and write the sheet.
        """
        source_metadata = self.get_media_metadata()
        sources = self.source_filenames(source_metadata)

        self.dataset.update_status("Reading thumbnails")

        # determine the size of the smallest image first!
        # tile size is not known until every picture's size has been seen,
        # let's not store the whole image archive in memory at once
        tiles = []
        smallest = None
        unreadable = 0
        staging_area = self.dataset.get_staging_area()

        for item in self.source_dataset.iterate_items(self, staging_area=staging_area, immediately_delete=False):
            if self.interrupted:
                raise ProcessorInterruptedException("Interrupted while reading thumbnails")

            path = item.file if hasattr(item, "file") else None
            if not path:
                continue

            member = self.member_name(path, staging_area)
            try:
                # opening a picture reads its header, not its pixels, so this
                # pass costs one file handle rather than one bitmap
                with Image.open(path) as image:
                    shortest = min(image.size)
            except (UnidentifiedImageError, OSError) as e:
                self.dataset.log(f"Skipping {path.name}: {e}")
                unreadable += 1
                continue

            smallest = shortest if smallest is None else min(smallest, shortest)
            tiles.append((sources.get(member, member), member, path))

        if not tiles:
            self.dataset.finish_with_error("None of the pictures could be read, so there is no sheet to make.")
            return

        # the smallest image determines the file overall thumbnail size
        requested = self.parameters.get("tile_size", 48)
        size = min(requested, smallest)
        if size != requested:
            self.dataset.log(f"Using {size}px tiles rather than {requested}px: the smallest picture is {smallest}px")

        # the form already limits the tile size, but not if the number of
        # thumbnails was unknown when this was queued
        largest = self.largest_tile_size(len(tiles))
        if size > largest:
            self.dataset.log(f"Using {largest}px tiles rather than {size}px: with {len(tiles):,} pictures, a sheet "
                             f"with larger tiles would be too big for browsers to show")
            size = largest

        # square-ish
        columns = math.ceil(math.sqrt(len(tiles)))
        rows = math.ceil(len(tiles) / columns)

        self.dataset.update_status(f"Merging {len(tiles):,} pictures into a {columns}x{rows} sheet")
        sheet = Image.new("RGB", (columns * size, rows * size), (255, 255, 255))
        index, files = {}, {}
        collisions, position = 0, 0
        for source_name, member, path in tiles:
            if self.interrupted:
                raise ProcessorInterruptedException("Interrupted while merging thumbnails")

            if source_name in index:
                collisions += 1
                continue

            try:
                with Image.open(path) as image:
                    thumbnail = image.convert("RGB")
                    if thumbnail.size != (size, size):
                        thumbnail = ImageOps.fit(thumbnail, (size, size), method=Image.LANCZOS)
            except (UnidentifiedImageError, OSError) as e:
                # a header can read cleanly while the pixels behind it are
                # truncated, so this can still fail after the pass above
                self.dataset.log(f"Skipping {path.name}: {e}")
                unreadable += 1
                continue

            sheet.paste(thumbnail, ((position % columns) * size, (position // columns) * size))
            index[source_name] = position
            files[source_name] = member
            position += 1

            if position % 500 == 0:
                self.dataset.update_progress(position / len(tiles))

        buffer = io.BytesIO()
        sheet.save(buffer, "JPEG", quality=self.parameters.get("quality", 70), optimize=True)

        # put layout info in .metadata.json
        metadata = self.dataset.new_media_metadata(
            processor_type=self.type,
            from_dataset=((source_metadata.from_dataset if source_metadata else None)
                          or self.source_dataset.key),
        )

        metadata.add_item(SPRITE_NAME, post_ids=[], extra={
            "tile_size": size,
            "columns": columns,
            "rows": rows,
            "count": len(index),
            "tiles": index,
            "files": files,
            # which dataset's filenames the tiles are keyed by, so a plot can
            # link a tile to the file it shows without knowing how the sheet
            # was made
            "tiles_in_dataset": self.keyed_dataset_key(bool(sources)),
        })

        with zipfile.ZipFile(self.dataset.get_results_path(), "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(SPRITE_NAME, buffer.getvalue())
            metadata_file = metadata.write(staging_area)
            archive.write(metadata_file, metadata_file.name)

        status = f"Merged {len(index):,} pictures of {size}px into a {columns}x{rows} sprite sheet"
        if unreadable:
            status += f", skipped {unreadable:,} unreadable files"
        if collisions:
            self.dataset.update_status(status, is_final=True)
            self.dataset.finish_with_warning(
                len(index), f"{status}. {collisions:,} pictures had duplicate names and were left out.")
            return

        self.dataset.update_status(status, is_final=True)
        self.dataset.finish(len(index))

    def keyed_dataset_key(self, renamed: bool) -> str | None:
        """
        The dataset whose filenames the tiles are keyed by.

        A thumbnail archive records which media file each thumbnail came from,
        so a sheet of thumbnails is keyed by names from the archive *above* it.
        Frames carry no such record and are keyed by their own names, so those
        name files in the dataset packed here.

        :param bool renamed:  Whether the source recorded original filenames
        :return str|None:  Dataset key, or `None` if the chain is broken
        """
        try:
            if not renamed:
                return self.source_dataset.key

            parent = self.source_dataset.get_parent()
            return parent.key if parent else None
        except DataSetException:
            return None

    @classmethod
    def find_for(cls, dataset) -> dict:
        """
        Return sprite datasets for a given dataset.

        Lives here rather than in the plots that draw sheets, so that there is
        one place that knows where a sheet sits, however it was made.

        :param dataset:  The dataset a plot would run on
        :return dict:  `{sheet key: label}`, empty when there are none
        """
        try:
            # the core walk, rather than one of our own: nearest first, and
            # without this dataset itself
            ancestors = list(reversed(dataset.get_genealogy()))[1:] if dataset else []
        except DataSetException:
            return {}

        for ancestor in ancestors:
            sheets = {}
            for source in ancestor.get_children():

                for sheet in source.get_children():
                    if sheet.type != cls.type or not sheet.is_finished():
                        continue

                    size = sheet.parameters.get("tile_size") or source.parameters.get("thumbnail_size", "?")
                    sheets[sheet.key] = f"{size}px, {sheet.num_rows:,} tiles"

            if sheets:
                return sheets

        return {}

    @staticmethod
    def source_filenames(source_metadata) -> dict:
        """
        Map each thumbnail to the media file it was made from.

        :param source_metadata:  Metadata of the source archive, or `None`
        :return dict:  `{member path in the archive: source filename}`
        """
        if not source_metadata:
            return {}

        return {member: entry["extra"]["source_filename"]
                for member, entry in source_metadata.iter_entries()
                if (entry.get("extra") or {}).get("source_filename")}

    @staticmethod
    def member_name(path: Path, staging_area: Path) -> str:
        """
        The path a staged file has inside the archive it came from.

        :param Path path:  Where the file was extracted to
        :param Path staging_area:  Root it was extracted into
        :return str:  Path inside the archive, with forward slashes
        """
        try:
            return path.relative_to(staging_area).as_posix()
        except ValueError:
            return path.name

    @staticmethod
    def read_sprite(dataset) -> dict | None:
        """
        Read a sprite sheet written by this processor.

        Lives here rather than in the processors that draw the sheet, so that
        the layout is written and read in one place.

        :param DataSet dataset:  A finished `media-sprite` dataset
        :return dict|None:  `{uri, tile, cols, tiles, files}` where `tiles` maps
          a source filename to its tile index and `files` to the individual
          thumbnail inside the *thumbnail* archive, or `None` if the archive is
          unusable.
        """
        path = dataset.get_results_path()
        if not path.exists() or not zipfile.is_zipfile(path):
            return None

        try:
            with zipfile.ZipFile(path) as archive:
                names = archive.namelist()
                if SPRITE_NAME not in names or ".metadata.json" not in names:
                    return None

                layout = json.loads(archive.read(".metadata.json"))
                sprite = archive.read(SPRITE_NAME)
        except (zipfile.BadZipFile, json.JSONDecodeError, KeyError, OSError):
            return None

        # read straight out of the file rather than through the metadata class:
        # this is called from a processor that only wants the layout, and an
        # unreadable sheet should come back as None rather than raise
        entry = (layout.get("items") or {}).get(SPRITE_NAME) or {}
        extra = entry.get("extra") or {}
        if not extra.get("tiles"):
            return None

        return {
            "uri": "data:image/jpeg;base64," + base64.b64encode(sprite).decode("utf-8"),
            "tile": extra.get("tile_size"),
            "cols": extra.get("columns"),
            "tiles": extra.get("tiles") or {},
            "files": extra.get("files") or {},
            # the dataset the tile names belong to, for linking a tile to the
            # file it shows; absent in sheets made before this was recorded
            "linked": extra.get("tiles_in_dataset"),
        }
