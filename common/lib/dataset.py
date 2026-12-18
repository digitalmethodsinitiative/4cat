import collections
import itertools
import datetime
import zipfile
import fnmatch
import random
import shutil
import json
import time
import csv
import re
import os
import errno
from enum import Enum
from pathlib import Path
from natsort import natsorted

from common.lib.annotation import Annotation
from common.lib.archive_metadata import is_support_file
from common.lib.job import Job, JobNotFoundException

from common.lib.helpers import get_software_commit, NullAwareTextIOWrapper, convert_to_int, get_software_version, call_api, hash_to_md5, convert_to_float
from common.lib.item_mapping import MappedItem, DatasetItem
from common.lib.fourcat_module import FourcatModule
from common.lib.archive_metadata import MediaArchiveMetadata, PostIdMap, normalize_post_id
from common.lib.exceptions import (ProcessorInterruptedException, DataSetException, DataSetNotFoundException,
                                   MapItemException, MappedItemIncompleteException, AnnotationException,
                                   MetadataException)


class StatusType(Enum):
    QUEUED = "queued"
    PROCESSING = "processing"
    SUCCESS = "finished"
    EMPTY = "empty"
    WARNING = "warning"
    ERROR = "error"

class DataSet(FourcatModule):
    """
    Provide interface to safely register and run operations on a dataset

    A dataset is a collection of:
    - A unique identifier
    - A set of parameters that demarcate the data contained within
    - The data

    The data is usually stored in a file on the disk; the parameters are stored
    in a database. The handling of the data, et cetera, is done by other
    workers; this class defines method to create and manipulate the dataset's
    properties.
    """

    # Attributes must be created here to ensure getattr and setattr work properly
    data = None
    key = ""

    _children = None
    available_processors = None
    _available_processors_config = None # last known config for available_processors, so we can check if it needs to be refreshed
    _genealogy = None
    preset_parent = None
    parameters = None
    modules = None
    annotation_fields = None

    owners = None
    tagged_owners = None

    db = None
    folder = None
    is_new = True

    no_status_updates = False
    disposable_files = None
    _queue_position = None

    def __init__(
            self,
            parameters=None,
            key=None,
            job=None,
            data=None,
            db=None,
            parent="",
            extension=None,
            type=None,
            is_private=True,
            owner="anonymous",
            modules=None,
            check_owners=True
    ):
        """
        Create new dataset object

        If the dataset is not in the database yet, it is added.

        :param dict parameters:  Only when creating a new dataset. Dataset
        parameters, free-form dictionary.
        :param str key: Dataset key. If given, dataset with this key is loaded.
        :param int job: Job ID. If given, dataset corresponding to job is
        loaded.
        :param dict data: Dataset data, corresponding to a row in the datasets
        database table. If not given, retrieved from database depending on key.
        :param db:  Database connection
        :param str parent:  Only when creating a new dataset. Parent dataset
        key to which the one being created is a child.
        :param str extension: Only when creating a new dataset. Extension of
        dataset result file.
        :param str type: Only when creating a new dataset. Type of the dataset,
        corresponding to the type property of a processor class.
        :param bool is_private: Only when creating a new dataset. Whether the
        dataset is private or public.
        :param str owner: Only when creating a new dataset. The user name of
        the dataset's creator.
        :param modules: Module cache. If not given, will be loaded when needed
        (expensive). Used to figure out what processors are compatible with
        this dataset.
        :param bool check_owners:  Update owner cache on instantiation. This
        requires database querying, so may be useful to disable when
        instantiating datasets in bulk. Ignored if `key` is set.
        """
        self.db = db

        # Ensure mutable attributes are set in __init__ as they are unique to each DataSet
        self.data = {}
        self.parameters = {}
        self.available_processors = None
        self._genealogy = None
        self.disposable_files = []
        self.modules = modules

        if key is not None:
            self.key = key
            current = self.db.fetchone(
                "SELECT * FROM datasets WHERE key = %s", (self.key,)
            )
            if not current:
                raise DataSetNotFoundException(
                    "DataSet() requires a valid dataset key for its 'key' argument, \"%s\" given"
                    % key
                )

        elif job is not None:
            current = self.db.fetchone("SELECT * FROM datasets WHERE (parameters::json->>'job')::text = %s", (str(job),))
            if not current:
                raise DataSetNotFoundException("DataSet() requires a valid job ID for its 'job' argument")

            self.key = current["key"]
        elif data is not None:
            current = data
            if (
                    "query" not in data
                    or "key" not in data
                    or "parameters" not in data
                    or "key_parent" not in data
            ):
                raise DataSetException(
                    "DataSet() requires a complete dataset record for its 'data' argument"
                )

            self.key = current["key"]
        else:
            if parameters is None:
                raise DataSetException(
                    "DataSet() requires either 'key', or 'parameters' to be given"
                )

            if not type:
                raise DataSetException("Datasets must have their type set explicitly")

            query = self.get_label(parameters, default=type)
            self.key = self.get_key(query, parameters, parent)
            current = self.db.fetchone(
                "SELECT * FROM datasets WHERE key = %s AND query = %s",
                (self.key, query),
            )

        if current:
            self.data = current
            self.parameters = json.loads(self.data["parameters"])
            self.annotation_fields = json.loads(self.data["annotation_fields"]) \
                if self.data.get("annotation_fields") else {}
            self.is_new = False
        else:
            self.data = {"type": type}  # get_own_processor needs this
            own_processor = self.get_own_processor()
            version = get_software_commit(own_processor)
            self.data = {
                "key": self.key,
                "query": self.get_label(parameters, default=type),
                "parameters": json.dumps(parameters),
                "result_file": "",
                "creator": owner,
                "status_type": StatusType.QUEUED.value,
                "status": "",
                "type": type,
                "timestamp": int(time.time()),
                "is_finished": False,
                "is_private": is_private,
                "software_version": version[0],
                "software_source": version[1],
                "software_file": "",
                "num_rows": 0,
                "progress": 0.0,
                "key_parent": parent,
                "annotation_fields": "{}"
            }
            self.parameters = parameters
            self.annotation_fields = {}

            self.db.insert("datasets", data=self.data)
            self.refresh_owners()
            self.add_owner(owner)

            # Find desired extension from processor if not explicitly set
            if extension is None:
                if own_processor:
                    extension = own_processor.get_extension(
                        parent_dataset=DataSet(key=parent, db=db, modules=self.modules)
                        if parent
                        else None
                    )
                # Still no extension, default to 'csv'
                if not extension:
                    extension = "csv"

            # Reserve filename and update data['result_file']
            self.reserve_result_file(parameters, extension)

        if check_owners:
            self.refresh_owners()

    def check_dataset_finished(self):
        """
        Checks if dataset is finished. Returns path to results file is not empty,
        or 'empty_file' when there were not matches.

        Only returns a path if the dataset is complete. In other words, if this
        method returns a path, a file with the complete results for this dataset
        will exist at that location.

        :return: A path to the results file, 'empty_file', or `None`
        """
        if self.data["is_finished"] and self.data["num_rows"] > 0:
            return self.get_results_path()
        elif self.data["is_finished"] and self.data["num_rows"] == 0:
            return 'empty'
        else:
            return None

    def get_results_path(self):
        """
        Get path to results file

        Always returns a path, that will at some point contain the dataset
        data, but may not do so yet. Use this to get the location to write
        generated results to.

        :return Path:  A path to the results file
        """
        # alas we need to instantiate a config reader here - no way around it
        if not self.folder:
            self.folder = self.modules.config.get('PATH_DATA')
        return self.folder.joinpath(self.data["result_file"])

    def get_results_folder_path(self):
        """
        Get path to folder containing accompanying results

        Returns a path that may not yet be created

        :return Path:  A path to the results file
        """
        return self.get_results_path().parent.joinpath("folder_" + self.key)

    def get_log_path(self):
        """
        Get path to dataset log file

        Each dataset has a single log file that documents its creation. This
        method returns the path to that file. It is identical to the path of
        the dataset result file, with 'log' as its extension instead.

        :return Path:  A path to the log file
        """
        return self.get_results_path().with_suffix(".log")

    def clear_log(self):
        """
        Clears the dataset log file

        If the log file does not exist, it is created empty. The log file will
        have the same file name as the dataset result file, with the 'log'
        extension.
        """
        log_path = self.get_log_path()
        with log_path.open("w"):
            pass

    def log(self, log):
        """
        Write log message to file

        Writes the log message to the log file on a new line, including a
        timestamp at the start of the line. Note that this assumes the log file
        already exists - it should have been created/cleared with clear_log()
        prior to calling this.

        :param str log:  Log message to write
        """
        log_path = self.get_log_path()
        with log_path.open("a", encoding="utf-8") as outfile:
            outfile.write("%s: %s\n" % (datetime.datetime.now().strftime("%c"), log))

    def _iterate_items(self, processor=None, offset=0, *args, **kwargs):
        """
        A generator that iterates through a CSV or NDJSON file

        This is an internal method and should not be called directly. Rather,
        call iterate_items() and use the generated dictionary and its properties.

        If a reference to a processor is provided, with every iteration,
        the processor's 'interrupted' flag is checked, and if set a
        ProcessorInterruptedException is raised, which by default is caught
        in the worker and subsequently stops execution gracefully.

        There are two file types that can be iterated (currently): CSV files
        and NDJSON (newline-delimited JSON) files. In the future, one could
        envision adding a pathway to retrieve items from e.g. a MongoDB
        collection directly instead of from a static file

        :param BasicProcessor processor:  A reference to the processor
        iterating the dataset.
        :param offset int:  How many items to skip.
        :return generator:  A generator that yields each item as a dictionary
        """
        path = self.get_results_path()

        # Yield through items one by one
        if path.suffix.lower() == ".csv":
            with path.open("rb") as infile:
                wrapped_infile = NullAwareTextIOWrapper(infile, encoding="utf-8")
                reader = csv.DictReader(wrapped_infile)

                if not self.get_own_processor():
                    # Processor was deprecated or removed; CSV file is likely readable but some legacy types are not
                    first_item = next(reader)
                    if first_item is None or any(
                            [True for key in first_item if type(key) is not str]
                    ):
                        raise NotImplementedError(
                            f"Cannot iterate through CSV file (deprecated processor {self.type})"
                        )
                    yield first_item

                for i, item in enumerate(reader):
                    if hasattr(processor, "interrupted") and processor.interrupted:
                        raise ProcessorInterruptedException(
                            "Processor interrupted while iterating through CSV file"
                        )

                    if i < offset:
                        continue

                    # csv.DictReader does not fail on a row with more values
                    # than the file has columns, but puts the extra values
                    # under the key None. Nothing that reads items expects
                    # that key, so stop here and say where the file is broken
                    if None in item:
                        raise DataSetException(
                            f"Cannot read dataset {self.key}: line {reader.line_num} of its CSV file has "
                            f"{len(item[None])} more value(s) than the file has columns"
                        )

                    yield item

        elif path.suffix.lower() == ".ndjson":
            # In NDJSON format each line in the file is a self-contained JSON
            with path.open(encoding="utf-8") as infile:
                for i, line in enumerate(infile):
                    if hasattr(processor, "interrupted") and processor.interrupted:
                        raise ProcessorInterruptedException(
                            "Processor interrupted while iterating through NDJSON file"
                        )

                    if i < offset:
                        continue

                    yield json.loads(line)

        else:
            raise NotImplementedError(f"Cannot iterate through {path.suffix} file")

    def _iterate_archive_contents(
            self,
            staging_area=None,
            immediately_delete=True,
            filename_filter=None,
            include_support_files=False,
            processor=None,
            offset=0,
            *args, **kwargs
        ):
        """
        A generator that iterates through files in an archive

        With every iteration, the processor's 'interrupted' flag is checked,
        and if set a ProcessorInterruptedException is raised, which by default
        is caught and subsequently stops execution gracefully.

        Files are temporarily unzipped and deleted after use.

        Support files (metadata, logs, and the like; see `is_support_file()`)
        are not items of the dataset and are skipped, unless
        `include_support_files` is set or they are named in `filename_filter`.

        :param Path staging_area:  Where to store the files while they're
          being worked with. If omitted, a temporary folder is created and
          marked for deletion after all files have been yielded
        :param bool immediately_delete:  Temporary files are removed after
          yielding; False keeps files until the staging_area is removed
        :param list filename_filter:  Whitelist of filenames to iterate. If
          empty, do not filter
        :param bool include_support_files:  Also yield support files
        :param BasicProcessor processor:  A reference to the processor
          iterating the dataset.
        :param int offset:  Skip this many files before yielding
        :return:  An iterator with a dictionary for each file, containing an
          `id`, a `path`, and all attributes of the `ZipInfo` object as keys
        """
        path = self.get_results_path()
        if not path.exists():
            return

        if not staging_area:
            staging_area = self.get_staging_area()

        if not staging_area.exists() or not staging_area.is_dir():
            raise RuntimeError(f"Staging area {staging_area} is not a valid folder")

        iterations = 0

        def metadata_priority_sort(file):
            """
            Sorting key that always prioritises dotfiles

            natsort (see below) will sort very well, but puts filenames
            starting with a number (e.g. `15file.png`) before dotfiles. This
            key function avoids that by prepending non-dotfiles with the string
            "file_" so they are still sorted equally, but always behind
            dotfiles.

            :param ZipInfo file:  Archive file object
            :return str:  Filename to use for sorting
            """
            if not file.filename.startswith("."):
                return "file_" + file.filename
            return file.filename

        with zipfile.ZipFile(path, "r") as archive_file:
            # sorting is important because it ensures .metadata.json is read
            # first, and returns numbered items in the correct order
            # for the latter purpose, we use natural sorting rather than
            # python's built-in sorting
            archive_contents = natsorted(archive_file.infolist(), key=metadata_priority_sort)
            for archived_file in archive_contents:

                if filename_filter and archived_file.filename not in filename_filter:
                    continue

                # a support file named in filename_filter is still yielded
                if not include_support_files and not filename_filter and is_support_file(archived_file.filename):
                    continue

                if archived_file.is_dir():
                    # do not yield folders - we'll get to the files in them
                    continue

                if iterations < offset:
                    iterations += 1
                    continue

                if hasattr(processor, "interrupted") and processor.interrupted:
                    raise ProcessorInterruptedException(
                        "Processor interrupted while iterating through Zip archive"
                    )

                iterations += 1
                temp_file = staging_area.joinpath(archived_file.filename)
                archive_file.extract(archived_file.filename, staging_area)

                # iterated items are expected as a dictionary
                # we thus make a dictionary from the ZipInfo object
                # and use the path (inside the archive) as a unique ID
                yield {
                    "id": archived_file.filename,
                    "path": temp_file,
                    **{
                        attribute: getattr(archived_file, attribute) for attribute in dir(archived_file) if not attribute.startswith("_")
                    }
                }

                if immediately_delete:
                    # this, effectively, triggers when the *next* item is
                    # asked for, or if it is the last file
                    temp_file.unlink()

    def iterate_items(
            self, processor=None, warn_unmappable=True, map_missing="default", get_annotations=True, max_unmappable=None,
            offset=0, *args, **kwargs
    ):
        """
        Generate mapped dataset items

        Wrapper for _iterate_items that returns a DatasetItem, which can be
        accessed as a dict returning the original item or (if a mapper is
        available) the mapped item. Mapped or original versions of the item can
        also be accessed via the `original` and `mapped_object` properties of
        the DatasetItem.

        Processors can define a method called `map_item` that can be used to map
        an item from the dataset file before it is processed any further. This is
        slower than storing the data file in the right format to begin with but
        not all data sources allow for easy 'flat' mapping of items, e.g. tweets
        are nested objects when retrieved from the twitter API that are easier
        to store as a JSON file than as a flat CSV file, and it would be a shame
        to throw away that data.

        Note the two parameters warn_unmappable and map_missing. Items can be
        unmappable in that their structure is too different to coerce into a
        neat dictionary of the structure the data source expects. This makes it
        'unmappable' and warn_unmappable determines what happens in this case.
        It can also be of the right structure, but with some fields missing or
        incomplete. map_missing determines what happens in that case. The
        latter is for example possible when importing data via Zeeschuimer,
        which produces unstably-structured data captured from social media
        sites.

        :param BasicProcessor processor:  A reference to the processor
        iterating the dataset.
        :param bool warn_unmappable:  If an item is not mappable, skip the item
        and log a warning
        :param max_unmappable:  Skip at most this many unmappable items; if
        more are encountered, stop iterating. `None` to never stop.
        :param map_missing: Indicates what to do with mapped items for which
        some fields could not be mapped. Defaults to 'default'. Must be one of:
        - 'default': fill missing fields with the default passed by map_item
        - 'keep': leave the MissingMappedField sentinel in place so the caller
          can tell which fields were missing (useful for JSON serialisation
          via MissingMappedFieldEncoder)
        - 'abort': raise a MappedItemIncompleteException if a field is missing
        - a callback: replace missing field with the return value of the
          callback. The MappedItem object is passed to the callback as the
          first argument and the name of the missing field as the second.
        - a dictionary with a key for each possible missing field: replace missing
          field with a strategy for that field ('default', 'keep', 'abort', or
          a callback)
        :param get_annotations: Whether to also fetch annotations from the database.
          This can be disabled to help speed up iteration.
        :param offset: After how many rows we should yield items.
        :param bool immediately_delete:  Only used when iterating a file
          archive. Defaults to `True`, if set to `False`, files are not deleted
          from the staging area after the iteration, so they can be re-used.
        :param staging_area:  Only used when iterating a file archive. Where to
          store the files while they're being worked with. If omitted, a
          temporary folder is created and marked for deletion after all files
          have been yielded.
        :param list filename_filter:  Only used when iterating a file archive.
          Whitelist of filenames to iterate, others are skipped. If empty, do
          not filter.
        :param bool include_support_files:  Only used when iterating a file
          archive. Defaults to `False`, which skips files that are not items
          of the dataset, such as metadata and log files. Read metadata with
          e.g. `read_media_metadata()` instead.
        :return generator:  A generator that yields DatasetItems
        """
        unmapped_items = 0

        # Collect item_mapper for use with filter
        item_mapper = False
        own_processor = self.get_own_processor()
        if own_processor and own_processor.map_item_method_available(dataset=self):
            item_mapper = True

        # Annotations are dynamically added, and we're handling them as 'extra' map_item fields.
        # If we're getting annotations, we're caching items so we don't need to retrieve annotations one-by-one.
        get_annotations = True if self.annotation_fields and get_annotations else False
        if get_annotations:
            annotation_fields = self.annotation_fields.copy()
            item_batch_size = 500
            dataset_item_cache = []
            annotations_before = int(time.time())

            # Append a number to annotation labels if there's duplicate ones
            annotation_labels = {}
            for (annotation_field_id, annotation_field_items,) in annotation_fields.items():
                unique_label = annotation_field_items["label"]
                counter = 1
                while unique_label in annotation_labels.values():
                    counter += 1
                    unique_label = f"{annotation_field_items['label']}_{counter}"
                annotation_labels[annotation_field_id] = unique_label

            def add_annotations(dataset_items):
                """
                Get the annotations for a batch of items in one go and add
                them to each item, under the annotation's label
                """
                item_ids = [dataset_item.get("id") for dataset_item in dataset_items]

                # Dict with item ids for fast lookup
                annotations_dict = collections.defaultdict(dict)
                annotations = self.get_annotations_for_item(item_ids, before=annotations_before)
                for item_annotation in annotations:
                    item_id = item_annotation.item_id
                    if item_annotation:
                        annotations_dict[item_id][item_annotation.field_id] = item_annotation.value

                # Process each dataset item
                for dataset_item in dataset_items:
                    item_id = dataset_item.get("id")
                    item_annotations = annotations_dict.get(item_id, {})

                    for annotation_field_id, annotation_field_items in annotation_fields.items():
                        # Get annotation value
                        value = item_annotations.get(annotation_field_id, "")

                        # Convert list to string if needed
                        if isinstance(value, list):
                            value = ",".join(value)
                        elif value != "":
                            value = str(value)  # Ensure string type
                        else:
                            value = ""

                        dataset_item[annotation_labels[annotation_field_id]] = value

                return dataset_items

        # missing field strategy can be for all fields at once, or per field
        # if it is per field, it is a dictionary with field names and their strategy
        # if it is for all fields, it may be a callback, 'abort', or 'default'
        default_strategy = "default"
        if type(map_missing) is not dict:
            default_strategy = map_missing
            map_missing = {}

        extension = self.get_extension()
        if extension is False:
            raise FileNotFoundError(f"Results file for dataset {self.key} does not exist: {self.get_results_path()}")

        iterator = self._iterate_items if extension != "zip" else self._iterate_archive_contents

        # Loop through items
        for i, item in enumerate(iterator(processor=processor, offset=offset, *args, **kwargs)):
            # Save original to yield
            original_item = item.copy()

            # Map item
            if item_mapper:
                try:
                    mapped_item = own_processor.get_mapped_item(item)
                except MapItemException as e:
                    if warn_unmappable:
                        # Update dataset log for unmappable items.
                        self.warn_unmappable_item(i, processor, e)

                    unmapped_items += 1
                    if max_unmappable and unmapped_items > max_unmappable:
                        break
                    else:
                        continue

                # check if fields have been marked as 'missing' in the
                # underlying data, and treat according to the chosen strategy
                if mapped_item.get_missing_fields():
                    for missing_field in mapped_item.get_missing_fields():
                        strategy = map_missing.get(missing_field, default_strategy)

                        if callable(strategy):
                            # delegate handling to a callback
                            mapped_item.data[missing_field] = strategy(
                                mapped_item.data, missing_field
                            )
                        elif strategy == "keep":
                            # leave the MissingMappedField in place so the
                            # caller can distinguish missing from present
                            continue
                        elif strategy == "abort":
                            # raise an exception to be handled at the processor level
                            raise MappedItemIncompleteException(
                                f"Cannot process item, field {missing_field} missing in source data."
                            )
                        elif strategy == "default":
                            # use whatever was passed to the object constructor
                            mapped_item.data[missing_field] = mapped_item.data[
                                missing_field
                            ].value
                        else:
                            raise ValueError(
                                "map_missing must be 'abort', 'default', 'keep', or a callback."
                            )
            else:
                mapped_item = original_item

            # yield a DatasetItem, which is a dict with some special properties
            dataset_item = DatasetItem(
                mapper=item_mapper,
                original=original_item,
                mapped_object=mapped_item,
                data_file=original_item["path"] if "path" in original_item and issubclass(type(original_item["path"]), os.PathLike) else None,
                **(
                    mapped_item.get_item_data()
                    if type(mapped_item) is MappedItem
                    else mapped_item
                ),
            )

            # If we're getting annotations, yield in items batches so we don't need to get annotations per item.
            if get_annotations:
                dataset_item_cache.append(dataset_item)

                # When we reach the batch limit, get the annotations for cached
                # items and yield the entire thing.
                if len(dataset_item_cache) >= item_batch_size:
                    yield from add_annotations(dataset_item_cache)
                    dataset_item_cache = []

            else:
                yield dataset_item

        # Yield the last batch, which is usually not full. This happens after
        # the loop, so it also works when the last items could not be mapped,
        # when we stopped early because of too many unmappable items, or when
        # the dataset has fewer items than its row count says.
        if get_annotations and dataset_item_cache:
            yield from add_annotations(dataset_item_cache)


    def sort_and_iterate_items(
            self, sort="", reverse=False, chunk_size=50000, **kwargs
    ) -> dict:
        """
        Loop through items in a dataset, sorted by a given key.

        This is a wrapper function for `iterate_items()` with the
        added functionality of sorting a dataset.

        :param sort:				The item key that determines the sort order.
        :param reverse:				Whether to sort by largest values first.
        :param chunk_size:          How many items to write

        :returns dict:				Yields iterated post
        """

        def sort_items(items_to_sort, sort_key, reverse, convert_sort_to_float=False):
            """
            Sort items based on the given key and order.

            :param items_to_sort:  The items to sort
            :param sort_key:  The key to sort by
            :param reverse:  Whether to sort in reverse order
            :return:  Sorted items
            """
            if reverse is False and (sort_key == "dataset-order" or sort_key == ""):
                # Sort by dataset order
                yield from items_to_sort
            elif sort_key == "dataset-order" and reverse:
                # Sort by dataset order in reverse
                yield from reversed(list(items_to_sort))
            else:
                # Sort on the basis of a column value
                if not convert_sort_to_float:
                    yield from sorted(
                        items_to_sort,
                        key=lambda x: x.get(sort_key, ""),
                        reverse=reverse,
                    )
                else:
                    # Dataset fields can contain integers and empty strings.
                    # Since these cannot be compared, we will convert every
                    # empty string to 0.
                    yield from sorted(
                        items_to_sort,
                        key=lambda x: convert_to_float(x.get(sort_key, ""), force=True),
                        reverse=reverse,
                    )

        if self.num_rows < chunk_size:
            try:
                # First try to force-sort float values. If this doesn't work, it'll be alphabetical.
                yield from sort_items(self.iterate_items(**kwargs), sort, reverse, convert_sort_to_float=True)
            except (TypeError, ValueError):
                yield from sort_items(
                    self.iterate_items(**kwargs),
                    sort,
                    reverse,
                    convert_sort_to_float=False
                )

        else:
            # For large datasets, we will use chunk sorting
            staging_area = self.get_staging_area()
            buffer = []
            chunk_files = []
            convert_sort_to_float = True
            fieldnames = self.get_columns()

            def write_chunk(buffer, chunk_index):
                """
                Write a chunk of data to a temporary file

                :param buffer:  The buffer containing the chunk of data
                :param chunk_index:  The index of the chunk
                :return:  The path to the temporary file
                """
                temp_file = staging_area.joinpath(f"chunk_{chunk_index}.csv")
                with temp_file.open("w", encoding="utf-8") as chunk_file:
                    writer = csv.DictWriter(chunk_file, fieldnames=fieldnames)
                    writer.writeheader()
                    writer.writerows(buffer)
                return temp_file

            # Divide the dataset into sorted chunks
            for item in self.iterate_items(**kwargs):
                buffer.append(item)
                if len(buffer) >= chunk_size:
                    try:
                        buffer = list(
                            sort_items(buffer, sort, reverse, convert_sort_to_float=convert_sort_to_float)
                        )
                    except (TypeError, ValueError):
                        convert_sort_to_float = False
                        buffer = list(
                            sort_items(buffer, sort, reverse, convert_sort_to_float=convert_sort_to_float)
                        )

                    chunk_files.append(write_chunk(buffer, len(chunk_files)))
                    buffer.clear()

            # Sort and write any remaining items in the buffer
            if buffer:
                buffer = list(sort_items(buffer, sort, reverse, convert_sort_to_float))
                chunk_files.append(write_chunk(buffer, len(chunk_files)))
                buffer.clear()

            # Merge sorted chunks into the final sorted file
            sorted_file = staging_area.joinpath("sorted_" + self.key + ".csv")
            with sorted_file.open("w", encoding="utf-8") as outfile:
                writer = csv.DictWriter(outfile, fieldnames=self.get_columns())
                writer.writeheader()

                # Open all chunk files for reading
                chunk_readers = [
                    csv.DictReader(chunk.open("r", encoding="utf-8"))
                    for chunk in chunk_files
                ]
                heap = []

                # Initialize the heap with the first row from each chunk
                for i, reader in enumerate(chunk_readers):
                    try:
                        row = next(reader)
                        if sort == "dataset-order" and reverse:
                            # Use a reverse index for "dataset-order" and reverse=True
                            sort_key = -i
                        elif convert_sort_to_float:
                            # Negate numeric keys for reverse sorting
                            sort_key = (
                                -convert_to_float(row.get(sort, ""))
                                if reverse
                                else convert_to_float(row.get(sort, ""))
                            )
                        else:
                            if reverse:
                                # For reverse string sorting, invert string comparison by creating a tuple
                                # with an inverted string - this makes Python's tuple comparison work in reverse
                                sort_key = (
                                    tuple(-ord(c) for c in row.get(sort, "")),
                                    -i,
                                )
                            else:
                                sort_key = (row.get(sort, ""), i)
                        heap.append((sort_key, i, row))
                    except StopIteration:
                        pass

                # Use a heap to merge sorted chunks
                import heapq

                heapq.heapify(heap)
                while heap:
                    _, chunk_index, smallest_row = heapq.heappop(heap)
                    writer.writerow(smallest_row)
                    try:
                        next_row = next(chunk_readers[chunk_index])
                        if sort == "dataset-order" and reverse:
                            # Use a reverse index for "dataset-order" and reverse=True
                            sort_key = -chunk_index
                        elif convert_sort_to_float:
                            sort_key = (
                                -convert_to_float(next_row.get(sort, ""))
                                if reverse
                                else convert_to_float(next_row.get(sort, ""))
                            )
                        else:
                            # Use the same inverted comparison for string values
                            if reverse:
                                sort_key = (
                                    tuple(-ord(c) for c in next_row.get(sort, "")),
                                    -chunk_index,
                                )
                            else:
                                sort_key = (next_row.get(sort, ""), chunk_index)
                        heapq.heappush(heap, (sort_key, chunk_index, next_row))
                    except StopIteration:
                        pass

            # Read the sorted file and yield each item
            with sorted_file.open("r", encoding="utf-8") as infile:
                reader = csv.DictReader(infile)
                for item in reader:
                    yield item

            # Remove the temporary files
            if staging_area.is_dir():
                shutil.rmtree(staging_area)

    def get_staging_area(self):
        """
        Get path to a temporary folder in which files can be stored before
        finishing

        This folder must be created before use, but is guaranteed to not exist
        yet. The folder may be used as a staging area for the dataset data
        while it is being processed.

        :return Path:  Path to folder
        """
        results_file = self.get_results_path()

        results_dir_base = results_file.parent
        results_dir = results_file.name.replace(".", "") + "-staging"

        index = 1
        # Try creating the staging directory; if a concurrent process created
        # it between the exists() check and mkdir(), handle the EEXIST error
        # by incrementing the index and retrying to avoid race conditions.
        while True:
            suffix = "" if index == 1 else f"-{index}"
            results_path = results_dir_base.joinpath(results_dir + suffix)
            try:
                results_path.mkdir()
                break
            except OSError as e:
                if getattr(e, 'errno', None) == errno.EEXIST:
                    index += 1
                    continue
                raise

        # Storing the staging area with the dataset so that it can be removed later
        self.disposable_files.append(results_path)

        return results_path

    def extract_file_from_archive(self, member, staging_area=None, archive_path=None):
        """
        Extract a single member from this dataset's results archive (or an
        explicitly provided archive path) into a staging area and return the
        Path to the extracted file. If the member does not exist, return
        ``None``.

        :param str member: The path of the member inside the archive
        :param Path staging_area: Optional staging area to extract into
        :param archive_path: Optional path to the archive file to extract from
        :return Path|None: Path to extracted file or None if not found
        """
        if not member:
            return None

        # Reject absolute paths and traversal in the member path
        if Path(member).is_absolute() or ".." in Path(member).parts:
            raise ValueError("Invalid member path.")

        # Determine archive path (use provided archive_path if given)
        path = Path(archive_path) if archive_path is not None else self.get_results_path()
        if not path.exists():
            return None

        if not staging_area:
            staging_area = self.get_staging_area()

        if not staging_area.exists() or not staging_area.is_dir():
            raise RuntimeError(f"Staging area {staging_area} is not a valid folder")

        with zipfile.ZipFile(str(path), "r") as archive_file:
            # Zip member names are stored with forward slashes
            namelist = archive_file.namelist()
            if member not in namelist:
                return None

            # Ensure parent directories exist in staging area
            extract_path = staging_area.joinpath(member)
            extract_path.parent.mkdir(parents=True, exist_ok=True)
            archive_file.extract(member, staging_area)

            return extract_path

    def remove_disposable_files(self):
        """
        Remove any disposable files and folders, such as staging areas

        Called from BasicProcessor after processing a dataset finishes.
        """
        # Remove DataSet staging areas
        if self.disposable_files:
            for disposable_file in self.disposable_files:
                if disposable_file.exists():
                    shutil.rmtree(disposable_file)

    def finish(self, num_rows=0, status_type=None):
        """
        Declare the dataset finished

        :param int num_rows:  Number of rows in the dataset
        :param StatusType status_type:  Status type to set the dataset to.
          If omitted, set to SUCCESS if num_rows > 0, else EMPTY
        """
        # Without this guard, a second finish() silently overwrites status_type (e.g. WARNING → SUCCESS).
        if self.data["is_finished"]:
            raise RuntimeError("Cannot finish a finished dataset again")
        
        if status_type is None:
            status_type = StatusType.SUCCESS if num_rows > 0 else StatusType.EMPTY
        elif not isinstance(status_type, StatusType):
            raise ValueError("status_type must be a StatusType enum value")

        self.db.update(
            "datasets",
            where={"key": self.data["key"]},
            data={
                "is_finished": True,
                "num_rows": num_rows,
                "progress": 1.0,
                "status_type": status_type.value,
                "timestamp_finished": int(time.time()),
            },
        )
        self.data["is_finished"] = True
        self.data["num_rows"] = num_rows
        self.data["status_type"] = status_type.value

    def copy(self, shallow=True):
        """
        Copies the dataset, making a new version with a unique key


        :param bool shallow:  Shallow copy: does not copy the result file, but
        instead refers to the same file as the original dataset did
        :return Dataset:  Copied dataset
        """
        parameters = self.parameters.copy()

        # a key is partially based on the parameters. so by setting these extra
        # attributes, we also ensure a unique key will be generated for the
        # copy
        # possibly todo: don't use time for uniqueness (but one shouldn't be
        # copying a dataset multiple times per microsecond, that's not what
        # this is for)
        parameters["copied_from"] = self.key
        parameters["copied_at"] = time.time()

        copy = DataSet(
            parameters=parameters,
            db=self.db,
            extension=self.result_file.split(".")[-1],
            type=self.type,
            modules=self.modules
        )

        for field in self.data:
            if field in ("id", "key", "timestamp", "job", "parameters", "result_file"):
                continue
            copy.__setattr__(field, self.data[field])

        if shallow:
            # use the same result file
            copy.result_file = self.result_file
        else:
            # copy to new file with new key
            shutil.copy(self.get_results_path(), copy.get_results_path())

        if self.is_finished():
            copy.finish(self.num_rows)

        # make sure ownership is also copied
        copy.copy_ownership_from(self)

        return copy

    def delete(self, commit=True, delete_log=False):
        """
        Delete the dataset, and all its children

        Deletes both database records and result files. Note that manipulating
        a dataset object after it has been deleted is undefined behaviour.

        :param bool commit:  Commit SQL DELETE query?
        :param bool delete_log:  Whether to also delete the log file. Defaults to False, 
        because logs can be useful for debugging even after a dataset is deleted. Hanging logs
        are automatically deleted by TempFileCleaner after a certain amount of time.
        """
        # first, stop any job for this dataset.
        # a running processor can still create a follow-up dataset until it is told to stop, 
        # and a child created after the lookup below would not be deleted
        try:
            job = Job.get_by_remote_ID(self.key, self.db, self.type)
            if job.is_claimed:
                # tell API to stop any jobs running for this dataset
                # level 2 = cancel job
                # we must wait for the API to process the request before deleting
                # the job record from the database; if we fire-and-forget the job
                # row is gone by the time the API looks it up, causing
                # JobNotFoundException and leaving the worker running uninterrupted
                call_api(
                    "cancel-job",
                    {"remote_id": self.key, "jobtype": self.type, "level": 2},
                )

            # this deletes the job from the database
            job.finish(True)

        except JobNotFoundException:
            pass

        # then, recursively delete children
        children = self.db.fetchall(
            "SELECT * FROM datasets WHERE key_parent = %s", (self.key,)
        )
        for child in children:
            try:
                child = DataSet(key=child["key"], db=self.db, modules=self.modules)
                child.delete(commit=commit, delete_log=delete_log)
            except DataSetException:
                # dataset already deleted - race condition?
                pass

        # delete this dataset's own annotations
        self.db.delete("annotations", where={"dataset": self.key}, commit=commit)
        # delete annotations that have been generated as part of this dataset
        self.db.delete("annotations", where={"from_dataset": self.key}, commit=commit)
        # delete annotation fields on parent dataset(s) stemming from this dataset
        for related_dataset in self.get_genealogy(update_cache=True):
            field_deleted = False
            annotation_fields = related_dataset.annotation_fields
            if annotation_fields:
                for field_id in list(annotation_fields.keys()):
                    if annotation_fields[field_id].get("from_dataset", "") == self.key:
                        del annotation_fields[field_id]
                        field_deleted = True
            if field_deleted:
                related_dataset.save_annotation_fields(annotation_fields)

        # delete dataset from database
        self.db.delete("datasets", where={"key": self.key}, commit=commit)
        self.db.delete("datasets_owners", where={"key": self.key}, commit=commit)
        self.db.delete("users_favourites", where={"key": self.key}, commit=commit)

        # delete from drive
        files_to_delete = [self.get_results_path()] + ([self.get_results_path().with_suffix(".log")] if delete_log else [])
        for path in files_to_delete:
            try:
                if path.exists():
                    path.unlink()
            except FileNotFoundError:
                # already deleted, apparently
                pass
            except PermissionError as e:
                self.db.log.error(
                    f"Could not delete dataset {self.key} file {path}; it may need to be deleted manually: {e}"
                )

        # delete results folder if it exists
        try:
            if self.get_results_folder_path().exists():
                shutil.rmtree(self.get_results_folder_path())
        except FileNotFoundError:
            # already deleted, apparently
            pass
        except PermissionError as e:
            self.db.log.error(
                f"Could not delete dataset {self.key} results folder; it may need to be deleted manually: {e}"
            )

    def update_children(self, **kwargs):
        """
        Update an attribute for all child datasets

        Can be used to e.g. change the owner, version, finished status for all
        datasets in a tree

        :param kwargs:  Parameters corresponding to known dataset attributes
        """
        for child in self.get_children(update=True):
            for attr, value in kwargs.items():
                child.__setattr__(attr, value)

            child.update_children(**kwargs)

    def is_finished(self):
        """
        Check if dataset is finished
        :return bool:
        """
        return bool(self.data["is_finished"])

    def is_rankable(self, multiple_items=True):
        """
        Determine if a dataset is rankable

        Rankable means that it is a CSV file with 'date' and 'value' columns
        as well as one or more item label columns

        :param bool multiple_items:  Consider datasets with multiple items per
        item (e.g. word_1, word_2, etc)?

        :return bool:  Whether the dataset is rankable or not
        """
        if (
                self.get_results_path().suffix != ".csv"
                or not self.get_results_path().exists()
        ):
            return False

        column_options = {"date", "value", "item"}
        if multiple_items:
            column_options.add("word_1")

        with self.get_results_path().open(encoding="utf-8") as infile:
            reader = csv.DictReader(infile)
            try:
                return len(set(reader.fieldnames) & column_options) >= 3
            except (TypeError, ValueError):
                return False

    def is_accessible_by(self, username, role="owner"):
        """
        Check if dataset has given user as owner

        :param str|User username: Username to check for
        :return bool:
        """
        if type(username) is not str:
            if hasattr(username, "get_id"):
                username = username.get_id()
            else:
                raise TypeError("User must be a str or User object")

        # 'normal' owners
        if username in [
            owner
            for owner, meta in self.owners.items()
            if (role is None or meta["role"] == role)
        ]:
            return True

        # owners that are owner by being part of a tag
        if username in itertools.chain(
                *[
                    tagged_owners
                    for tag, tagged_owners in self.tagged_owners.items()
                    if (role is None or self.owners[f"tag:{tag}"]["role"] == role)
                ]
        ):
            return True

        return False

    def get_owners_users(self, role="owner"):
        """
        Get list of dataset owners

        This returns a list of *users* that are considered owners. Tags are
        transparently replaced with the users with that tag.

        :param str|None role:  Role to check for. If `None`, all owners are
        returned regardless of role.

        :return set:  De-duplicated owner list
        """
        # 'normal' owners
        owners = [
            owner
            for owner, meta in self.owners.items()
            if (role is None or meta["role"] == role) and not owner.startswith("tag:")
        ]

        # owners that are owner by being part of a tag
        owners.extend(
            itertools.chain(
                *[
                    tagged_owners
                    for tag, tagged_owners in self.tagged_owners.items()
                    if role is None or self.owners[f"tag:{tag}"]["role"] == role
                ]
            )
        )

        # de-duplicate before returning
        return set(owners)

    def get_owners(self, role="owner"):
        """
        Get list of dataset owners

        This returns a list of all owners, and does not transparently resolve
        tags (like `get_owners_users` does).

        :param str|None role:  Role to check for. If `None`, all owners are
        returned regardless of role.

        :return set:  De-duplicated owner list
        """
        return [
            owner
            for owner, meta in self.owners.items()
            if (role is None or meta["role"] == role)
        ]

    def add_owner(self, username, role="owner"):
        """
        Set dataset owner

        If the user is already an owner, but with a different role, the role is
        updated. If the user is already an owner with the same role, nothing happens.

        :param str|User username:  Username to set as owner
        :param str|None role:  Role to add user with.
        """
        if type(username) is not str:
            if hasattr(username, "get_id"):
                username = username.get_id()
            else:
                raise TypeError("User must be a str or User object")

        if username not in self.owners:
            self.owners[username] = {"name": username, "key": self.key, "role": role}
            self.db.insert("datasets_owners", data=self.owners[username], safe=True)

        elif username in self.owners and self.owners[username]["role"] != role:
            self.db.update(
                "datasets_owners",
                data={"role": role},
                where={"name": username, "key": self.key},
            )
            self.owners[username]["role"] = role

        if username.startswith("tag:"):
            # this is a bit more complicated than just adding to the list of
            # owners, so do a full refresh
            self.refresh_owners()

        # make sure children's owners remain in sync
        for child in self.get_children(update=True):
            child.add_owner(username, role)
            # not recursive, since we're calling it from recursive code!
            child.copy_ownership_from(self, recursive=False)

    def remove_owner(self, username):
        """
        Remove dataset owner

        If no owner is set, the dataset is assigned to the anonymous user.
        If the user is not an owner, nothing happens.

        :param str|User username:  Username to set as owner
        """
        if type(username) is not str:
            if hasattr(username, "get_id"):
                username = username.get_id()
            else:
                raise TypeError("User must be a str or User object")

        if username in self.owners:
            del self.owners[username]
            self.db.delete("datasets_owners", where={"name": username, "key": self.key})

            if not self.owners:
                self.add_owner("anonymous")

        if username in self.tagged_owners:
            del self.tagged_owners[username]

        # make sure children's owners remain in sync
        for child in self.get_children(update=True):
            child.remove_owner(username)
            # not recursive, since we're calling it from recursive code!
            child.copy_ownership_from(self, recursive=False)

    def refresh_owners(self):
        """
        Update internal owner cache

        This makes sure that the list of *users* and *tags* which can access the
        dataset is up to date.
        """
        self.owners = {
            owner["name"]: owner
            for owner in self.db.fetchall(
                "SELECT * FROM datasets_owners WHERE key = %s", (self.key,)
            )
        }

        # determine which users (if any) are owners of the dataset by having a
        # tag that is listed as an owner
        owner_tags = [name[4:] for name in self.owners if name.startswith("tag:")]
        if owner_tags:
            tagged_owners = self.db.fetchall(
                "SELECT name, tags FROM users WHERE tags ?| %s ", (owner_tags,)
            )
            self.tagged_owners = {
                owner_tag: [
                    user["name"] for user in tagged_owners if owner_tag in user["tags"]
                ]
                for owner_tag in owner_tags
            }
        else:
            self.tagged_owners = {}

    def copy_ownership_from(self, dataset, recursive=True):
        """
        Copy ownership

        This is useful to e.g. make sure a dataset's ownership stays in sync
        with its parent

        :param Dataset dataset:  Parent to copy from
        :return:
        """
        self.db.delete("datasets_owners", where={"key": self.key}, commit=False)

        for role in ("owner", "viewer"):
            owners = dataset.get_owners(role=role)
            for owner in owners:
                self.db.insert(
                    "datasets_owners",
                    data={"key": self.key, "name": owner, "role": role},
                    commit=False,
                    safe=True,
                )

        self.db.commit()
        if recursive:
            for child in self.get_children(update=True):
                child.copy_ownership_from(self, recursive=recursive)

    def get_parameters(self):
        """
        Get dataset parameters

        The dataset parameters are stored as JSON in the database - parse them
        and return the resulting object

        :return:  Dataset parameters as originally stored
        """
        try:
            return json.loads(self.data["parameters"])
        except json.JSONDecodeError:
            return {}

    def get_columns(self, annotation_columns=True):
        """
        Returns the dataset columns.

        Useful for processor input forms. Can deal with both CSV and NDJSON
        files, the latter only if a `map_item` function is available in the
        processor that generated it. While in other cases one could use the
        keys of the JSON object, this is not always possible in follow-up code
        that uses the 'column' names, so for consistency this function acts as
        if no column can be parsed if no `map_item` function exists.

        :return list:  List of dataset columns; empty list if unable to parse
        """
        if not self.get_results_path().exists():
            # no file to get columns from
            return []

        if (self.get_results_path().suffix.lower() == ".csv") or (
                self.get_results_path().suffix.lower() == ".ndjson"
                and self.get_own_processor() is not None
                and self.get_own_processor().map_item_method_available(dataset=self)
        ):
            items = self.iterate_items(warn_unmappable=False, get_annotations=False, max_unmappable=100)
            try:
                keys = list(next(items).keys())
                if self.annotation_fields and annotation_columns:
                    for annotation_field in self.annotation_fields.values():
                        annotation_column = annotation_field["label"]
                        label_count = 1
                        while annotation_column in keys:
                            label_count += 1
                            annotation_column = (
                                f"{annotation_field['label']}_{label_count}"
                            )
                        keys.append(annotation_column)
                columns = keys
            except (StopIteration, NotImplementedError):
                # No items or otherwise unable to iterate
                columns = []
            finally:
                del items
        else:
            # Filetype not CSV or an NDJSON with `map_item`
            columns = []

        return columns

    def update_label(self, label):
        """
        Update label for this dataset

        :param str label:  	New label
        :return str: 		The new label, as returned by get_label
        """
        self.parameters["label"] = label

        self.db.update(
            "datasets",
            data={"parameters": json.dumps(self.parameters)},
            where={"key": self.key},
        )
        return self.get_label()

    def get_label(self, parameters=None, default="Query"):
        """
        Generate a readable label for the dataset

        :param dict parameters:  Parameters of the dataset
        :param str default:  Label to use if it cannot be inferred from the
        parameters

        :return str:  Label
        """
        if not parameters:
            parameters = self.parameters

        if parameters.get("label"):
            return parameters["label"]
        elif parameters.get("body_query") and parameters["body_query"] != "empty":
            return parameters["body_query"]
        elif parameters.get("body_match") and parameters["body_match"] != "empty":
            return parameters["body_match"]
        elif parameters.get("subject_query") and parameters["subject_query"] != "empty":
            return parameters["subject_query"]
        elif parameters.get("subject_match") and parameters["subject_match"] != "empty":
            return parameters["subject_match"]
        elif parameters.get("query"):
            label = parameters["query"]
            # Some legacy datasets have lists as query data
            if isinstance(label, list):
                label = ", ".join(label)

            label = label if len(label) < 30 else label[:25] + "..."
            label = label.strip().replace("\n", ", ")
            return label
        elif parameters.get("country_flag") and parameters["country_flag"] != "all":
            return "Flag: %s" % parameters["country_flag"]
        elif parameters.get("country_name") and parameters["country_name"] != "all":
            return "Country: %s" % parameters["country_name"]
        elif parameters.get("filename"):
            return parameters["filename"]
        elif parameters.get("board") and "datasource" in parameters:
            return parameters["datasource"] + "/" + parameters["board"]
        elif (
                "datasource" in parameters
                and parameters["datasource"] in self.modules.datasources
        ):
            return (
                    self.modules.datasources[parameters["datasource"]]["name"] + " Dataset"
            )
        else:
            return default

    def change_datasource(self, datasource):
        """
        Change the datasource type for this dataset

        :param str label:  New datasource type
        :return str:  The new datasource type
        """

        self.parameters["datasource"] = datasource

        self.db.update(
            "datasets",
            data={"parameters": json.dumps(self.parameters)},
            where={"key": self.key},
        )
        # keep data["parameters"] consistent, since get_parameters() reads it
        self.data["parameters"] = json.dumps(self.parameters)
        return datasource

    def reserve_result_file(self, parameters=None, extension="csv"):
        """
        Generate a unique path to the results file for this dataset

        This generates a file name for the data file of this dataset, and makes sure
        no file exists or will exist at that location other than the file we
        expect (i.e. the data for this particular dataset).

        :param str extension: File extension, "csv" by default
        :param parameters:  Dataset parameters
        :return bool:  Whether the file path was successfully reserved
        """
        if self.data["is_finished"]:
            raise RuntimeError("Cannot reserve results file for a finished dataset")

        # Use 'random' for random post queries
        if "random_amount" in parameters and int(parameters["random_amount"]) > 0:
            file = "random-" + str(parameters["random_amount"]) + "-" + self.data["key"]
        # Use country code for country flag queries
        elif "country_flag" in parameters and parameters["country_flag"] != "all":
            file = (
                    "countryflag-"
                    + str(parameters["country_flag"])
                    + "-"
                    + self.data["key"]
            )
        # Use the query string for all other queries
        else:
            query_bit = self.data["query"].replace(" ", "-").lower()
            query_bit = re.sub(r"[^a-z0-9\-]", "", query_bit)
            query_bit = query_bit[:100]  # Crop to avoid OSError
            query_bit = query_bit.strip("-")  # Remove leading/trailing dashes that might have been introduced by the previous steps
            file = query_bit + "-" + self.data["key"]
            file = re.sub(r"[-]+", "-", file)

        self.data["result_file"] = file + "." + extension.lower()
        index = 1
        while self.get_results_path().is_file():
            self.data["result_file"] = file + "-" + str(index) + "." + extension.lower()
            index += 1

        updated = self.db.update("datasets", where={"query": self.data["query"], "key": self.data["key"]},
                                 data={"result_file": self.data["result_file"]})
        return updated > 0

    def get_key(self, query, parameters, parent="", time_offset=0):
        """
        Generate a unique key for this dataset that can be used to identify it

        The key is a hash of a combination of the query string and parameters.
        You never need to call this, really: it's used internally.

        :param str query:  Query string
        :param parameters:  Dataset parameters
        :param parent: Parent dataset's key (if applicable)
        :param time_offset:  Offset to add to the time component of the dataset
        key. This can be used to ensure a unique key even if the parameters and
        timing is otherwise identical to an existing dataset's

        :return str:  Dataset key
        """
        # Return a hash based on parameters
        # we're going to use the hash of the parameters to uniquely identify
        # the dataset, so make sure it's always in the same order, or we might
        # end up creating multiple keys for the same dataset if python
        # decides to return the dict in a different order
        param_key = collections.OrderedDict()
        for key in sorted(parameters):
            param_key[key] = parameters[key]

        # we additionally use the current time as a salt - this should usually
        # ensure a unique key for the dataset. if for some reason there is a
        # hash collision
        param_key["_salt"] = int(time.time()) + time_offset

        parent_key = str(parent) if parent else ""
        plain_key = repr(param_key) + str(query) + parent_key
        hashed_key = hash_to_md5(plain_key)

        if self.db.fetchone("SELECT key FROM datasets WHERE key = %s", (hashed_key,)):
            # key exists, generate a new one
            return self.get_key(
                query, parameters, parent, time_offset=random.randint(1, 10)
            )
        else:
            return hashed_key

    def set_key(self, key):
        """
        Change dataset key

        In principe, keys should never be changed. But there are rare cases
        where it is useful to do so, in particular when importing a dataset
        from another 4CAT instance; in that case it makes sense to try and
        ensure that the key is the same as it was before. This function sets
        the dataset key and updates any dataset references to it.

        :param str key:  Key to set
        :return str:  Key that was set. If the desired key already exists, the
        original key is kept.
        """
        key_exists = self.db.fetchone("SELECT * FROM datasets WHERE key = %s", (key,))
        if key_exists or not key:
            return self.key

        old_key = self.key
        self.db.update("datasets", data={"key": key}, where={"key": old_key})

        # update references
        self.db.update(
            "datasets", data={"key_parent": key}, where={"key_parent": old_key}
        )
        self.db.update("datasets_owners", data={"key": key}, where={"key": old_key})
        self.db.update("jobs", data={"remote_id": key}, where={"remote_id": old_key})
        self.db.update("users_favourites", data={"key": key}, where={"key": old_key})

        # for good measure
        self.db.commit()
        self.key = key

        return self.key

    def get_status(self):
        """
        Get Dataset status

        :return string: Dataset status
        """
        return self.data["status"]

    def update_status(self, status, is_final=False, status_type=None):
        """
        Update dataset status

        The status is a string that may be displayed to a user to keep them
        updated and informed about the progress of a dataset. No memory is kept
        of earlier dataset statuses; the current status is overwritten when
        updated.

        Statuses are also written to the dataset log file.

        :param string status:  Dataset status
        :param bool is_final:  If this is `True`, subsequent calls to this
        method while the object is instantiated will not update the dataset
        status.
        :param StatusType|None status_type:  Type of status. If provided, this updates
        the `status_type` field of the dataset as well.
        :return bool:  Status update successful?
        """
        if self.no_status_updates:
            return
        
        if status_type is not None and not isinstance(status_type, StatusType):
            raise ValueError("status_type must be a StatusType enum value")

        # for presets, copy the updated status to the preset(s) this is part of
        if self.preset_parent is None:
            self.preset_parent = [
                                     parent
                                     for parent in self.get_genealogy()
                                     if parent.is_preset() and parent.key != self.key
                                 ][:1]

        if self.preset_parent:
            for preset_parent in self.preset_parent:
                if not preset_parent.is_finished():
                    preset_parent.update_status(status, status_type=status_type)

        # Update own status
        status_data = {"status": status}
        if status_type is not None:
            self.data["status_type"] = status_type.value
            status_data["status_type"] = status_type.value
        self.data["status"] = status
        updated = self.db.update(
            "datasets", where={"key": self.data["key"]}, data=status_data
        )

        if is_final:
            self.no_status_updates = True

        self.log(status)

        return updated > 0

    def update_progress(self, progress):
        """
        Update dataset progress

        The progress can be used to indicate to a user how close the dataset
        is to completion.

        :param float progress:  Between 0 and 1.
        :return:
        """
        progress = min(1, max(0, progress))  # clamp
        if type(progress) is int:
            progress = float(progress)

        self.data["progress"] = progress
        updated = self.db.update(
            "datasets", where={"key": self.data["key"]}, data={"progress": progress}
        )
        return updated > 0

    def get_progress(self):
        """
        Get dataset progress

        :return float:  Progress, between 0 and 1
        """
        return self.data["progress"]

    def finish_with_error(self, error: str) -> None:
        """
        Set error as final status, and finish with 0 results

        This is a convenience function to avoid having to repeat
        "update_status" and "finish" a lot.

        :param str error:  Error message for final dataset status.
        :return:
        """
        self.update_status(error, is_final=True)
        self.finish(0, status_type=StatusType.ERROR)

        return None

    def finish_with_warning(self, num_rows: int, warning: str) -> None:
        """
        Indicate this dataset has finished with a warning. This needs
        the number of completed rows. If `num_rows` is zero, status_type
        will be set to "error" as the dataset did not write anything and
        is considered failed.

        :param str num_rows:  How many rows succeeded.
        :param str warning:  Warning message for final dataset status.
        :return:
        """

        if not isinstance(num_rows, int):
            raise ValueError("num_rows must be a positive integer")
        if num_rows <= 0:
            self.finish_with_error(warning)
            return

        self.update_status(warning, is_final=True)
        self.finish(num_rows, status_type=StatusType.WARNING)

        return None

    def finish_as_empty(self, status_message):
        """
        Indicate this dataset has finished with no results and a message

        :param str status_message: The message to show.
        :return:
        """
        self.update_status(status_message, is_final=True)
        self.finish(0, status_type=StatusType.EMPTY)

        return None

    def update_version(self, version):
        """
        Update software version used for this dataset

        This can be used to verify the code that was used to process this dataset.

        :param string version:  Version identifier
        :return bool:  Update successul?
        """
        try:
            # this fails if the processor type is unknown
            # edge case, but let's not crash...
            processor_path = self.modules.processors.get(self.data["type"]).filepath
        except AttributeError:
            processor_path = ""

        version_data = {
            "software_version": version[0],
            "software_source": version[1],
            "software_file": processor_path,
        }
        updated = self.db.update(
            "datasets",
            where={"key": self.data["key"]},
            data=version_data,
        )
        # keep this object in step with the database, so code that runs later
        # in the same processor (e.g. writing archive metadata) sees the version
        self.data.update(version_data)

        return updated > 0

    def delete_parameter(self, parameter, instant=True):
        """
        Delete a parameter from the dataset metadata

        :param string parameter:  Parameter to delete
        :param bool instant:  Also delete parameters in this instance object?
        :return bool:  Update successul?
        """
        parameters = self.parameters.copy()
        if parameter in parameters:
            del parameters[parameter]
        else:
            return False

        updated = self.db.update(
            "datasets",
            where={"key": self.data["key"]},
            data={"parameters": json.dumps(parameters)},
        )

        if instant:
            # keep both in-memory stores consistent with the database:
            # get_parameters() reads data["parameters"], so updating only
            # self.parameters would leave it returning the deleted value
            self.parameters = parameters
            self.data["parameters"] = json.dumps(parameters)

        return updated > 0

    def remove_sensitive_parameters(self, config):
        """
        Delete stored values of options marked as sensitive

        Workers can mark an option as "sensitive" in their option definitions.
        This is used for values such as API keys, which should spend as little
        time in the database as possible. This method deletes those values
        from the stored parameters. It is called as soon as a dataset starts
        running (the worker keeps the values in memory for the run), and
        periodically for datasets that were created but never picked up by a
        worker.

        :param config:  Configuration reader, used to determine the worker's
          options. Which options exist (and which are sensitive) can depend on
          the configuration.
        """
        # check the options of both the processor that created this dataset
        # and the processor matching its current type. These can differ after
        # adopt_type() has rewritten the type. get_own_processor is purely
        # defensive: the record is scrubbed before a type is ever adopted, and
        # the periodic cleanup only sees datasets that never ran - but this
        # keeps the check correct for future callers.
        for worker in {self.get_producer_processor(), self.get_own_processor()}:
            if not worker:
                continue

            for option, settings in worker.get_options(self.get_parent(), config=config).items():
                if settings.get("sensitive"):
                    self.delete_parameter(option)

    def remove_sensitive_parameters_from_next(self, config):
        """
        Remove sensitive option values from queued follow-up parameters

        A dataset's parameters can contain a `next` chain: parameters for
        follow-up processors that run once this dataset finishes. Those
        parameters may hold sensitive values (e.g. an API key a follow-up
        processor needs). Once the follow-up datasets have been created they
        hold their own copy and remove it themselves when they run, so those
        values are no longer needed here and can be removed from this dataset's
        stored `next` chain, where they would otherwise remain indefinitely.

        Call this *after* the follow-up datasets have been created (at the end
        of after_process), not before, or the follow-ups will not receive the
        values.

        :param config:  Configuration reader, used to determine each follow-up
          processor's options (which options are sensitive can depend on it).
        """
        if not isinstance(self.parameters.get("next"), list):
            return

        if self._remove_sensitive_from_next_steps(self.parameters["next"], config):
            self.db.update("datasets", where={"key": self.key},
                           data={"parameters": json.dumps(self.parameters)})
            self.data["parameters"] = json.dumps(self.parameters)

    def _remove_sensitive_from_next_steps(self, steps, config):
        """
        Recursively remove sensitive option values from a list of `next` steps.

        :param list steps:  A list of `next` steps, each a dict with a `type`
          and `parameters`.
        :param config:  Configuration reader.
        :return bool:  Whether anything was removed.
        """
        removed = False
        for step in steps:
            parameters = step.get("parameters")
            if not isinstance(parameters, dict):
                continue

            processor = self.modules.processors.get(step.get("type")) if self.modules else None
            if processor:
                try:
                    # the immediate follow-ups run on this dataset, so this 
                    # dataset is their parent context; pass self so options 
                    # depedant on the parent resolve.
                    options = processor.get_options(self, config=config)
                except Exception:
                    # never let a follow-up's get_options failure block cleanup
                    options = {}
                for option, settings in options.items():
                    if settings.get("sensitive") and option in parameters:
                        del parameters[option]
                        removed = True

            # a step can itself queue further steps
            if isinstance(parameters.get("next"), list):
                if self._remove_sensitive_from_next_steps(parameters["next"], config):
                    removed = True

        return removed

    def get_version_url(self, file):
        """
        Get a versioned github URL for the version this dataset was processed with

        :param file:  File to link within the repository
        :return:  URL, or an empty string
        """
        if not self.data["software_source"]:
            return ""

        filepath = self.data.get("software_file", "")
        if filepath.startswith("/config/extensions/"):
            # go to root of extension
            filepath = "/" + "/".join(filepath.split("/")[3:])

        return (
                self.data["software_source"]
                + "/blob/"
                + self.data["software_version"]
                + filepath
        )

    def top_parent(self):
        """
        Get root dataset

        Traverses the tree of datasets this one is part of until it finds one
        with no source_dataset dataset, then returns that dataset.

        :return Dataset: Parent dataset
        """
        genealogy = self.get_genealogy()
        return genealogy[0]

    def get_genealogy(self, update_cache=False):
        """
        Get genealogy of this dataset

        Creates a list of DataSet objects, with the first one being the
        'top' dataset, and each subsequent one being a child of the previous
        one, ending with the current dataset.

        :param bool update_cache:  Update the cached genealogy if True, else return cached value
        :return list:  Dataset genealogy, oldest dataset first
        """
        if not self._genealogy or update_cache:
            key_parent = self.key_parent
            genealogy = []

            while key_parent:
                try:
                    parent = DataSet(key=key_parent, db=self.db, modules=self.modules)
                except DataSetException:
                    break

                genealogy.append(parent)
                if parent.key_parent:
                    key_parent = parent.key_parent
                else:
                    break

            genealogy.reverse()

            # add self to the end
            genealogy.append(self)
            # cache the result
            self._genealogy = genealogy

        # return a copy to prevent external modification
        return list(self._genealogy)

    def get_children(self, update=False):
        """
        Get children of this dataset

        :param bool update:  Update the list of children from database if True, else return cached value
        :return list:  List of child datasets
        """
        if self._children is not None and not update:
            return self._children

        analyses = self.db.fetchall(
            "SELECT * FROM datasets WHERE key_parent = %s ORDER BY timestamp ASC",
            (self.key,),
        )
        self._children = [
            DataSet(data=analysis, db=self.db, modules=self.modules)
            for analysis in analyses
        ]
        return self._children

    def get_all_children(self, recursive=True, update=True):
        """
        Get all children of this dataset

        Results are returned as a non-hierarchical list, i.e. the result does
        not reflect the actual dataset hierarchy (but all datasets in the
        result will have the original dataset as an ancestor somewhere)

        :return list:  List of DataSets
        """
        children = self.get_children(update=update)
        results = children.copy()
        if recursive:
            for child in children:
                results += child.get_all_children(recursive=recursive, update=update)

        return results

    def nearest(self, type_filter):
        """
        Return nearest dataset that matches the given type

        Starting with this dataset, traverse the hierarchy upwards and return
        whichever dataset matches the given type.

        :param str type_filter:  Type filter. Can contain wildcards and is matched
        using `fnmatch.fnmatch`.
        :return:  Earliest matching dataset, or `None` if none match.
        """
        genealogy = self.get_genealogy()
        for dataset in reversed(genealogy):
            if fnmatch.fnmatch(dataset.type, type_filter):
                return dataset

        return None

    def get_breadcrumbs(self):
        """
        Get breadcrumbs navlink for use in permalinks

        Returns a string representing this dataset's genealogy that may be used
        to uniquely identify it.

        :return str: Nav link
        """
        if not self.key_parent:
            return self.key

        genealogy = self.get_genealogy()
        return ",".join([d.key for d in genealogy])

    def get_compatible_processors(self, config=None):
        """
        Get list of processors compatible with this dataset

        Checks whether this dataset type is one that is listed as being accepted
        by the processor, for each known type: if the processor does not
        specify accepted types (via the `is_compatible_with` method), it is
        assumed it accepts any top-level datasets

        :param ConfigManager|None config:  Configuration reader to determine
        compatibility through. This may not be the same reader the dataset was
        instantiated with, e.g. when checking whether some other user should
        be able to run processors on this dataset.
        :return dict:  Compatible processors, `name => class` mapping
        """
        processors = self.modules.processors

        available = {}
        for processor_type, processor in processors.items():
            if processor.is_from_collector():
                continue

            own_processor = self.get_own_processor()
            if own_processor and own_processor.exclude_followup_processors(
                    processor_type
            ):
                continue

            # evaluates processor's declarative `compatibility`
            # undeclared processors default to top-level-only
            if processor.is_compatible_with(self, config=config):
                available[processor_type] = processor

        return available

    def get_place_in_queue(self, update=False):
        """
        Determine dataset's position in queue

        If the dataset is already finished, the position is -1. Else, the
        position is the number of datasets to be completed before this one will
        be processed. A position of 0 would mean that the dataset is currently
        being executed, or that the backend is not running.

        :param bool update:  Update the queue position from database if True, else return cached value
        :return int:  Queue position
        """
        if self.is_finished() or not self.data.get("job"):
            self._queue_position = -1
            return self._queue_position
        elif not update and self._queue_position is not None:
            # Use cached value
            return self._queue_position
        else:
            # Collect queue position from database via the job
            try:
                job = Job.get_by_ID(self.data["job"], self.db)
                self._queue_position = job.get_place_in_queue()
            except JobNotFoundException:
                self._queue_position = -1

            return self._queue_position

    def get_own_processor(self):
        """
        Get the processor class corresponding to this dataset's data shape.

        Normally this is the processor that produced the dataset, but for
        datasets whose `type` was adopted from another datasource (e.g. by a
        filter that copies its parent's NDJSON content verbatim), this is the
        processor whose `map_item` / extension match the result file's
        contents -- not necessarily the producing processor. See
        `get_producer_processor` for the latter.

        :return:  Processor class, or `None` if not available.
        """
        processor_type = self.parameters.get("type", self.data.get("type"))

        return self.modules.processors.get(processor_type)

    def get_media_request_headers(self):
        """
        Get extra headers to send when downloading images or videos linked in
        this dataset

        These come from the data source the data was collected with, which is
        found via the top dataset, since this dataset may itself be made from
        that data (e.g. by a processor).

        :return dict:  Headers; empty if the data source needs none
        """
        data_source = self.top_parent().get_own_processor()
        return dict(getattr(data_source, "media_request_headers", {}))

    def get_producer_processor(self):
        """
        Get the processor class that actually produced this dataset.

        Falls back to `get_own_processor()` for datasets whose `type` was not
        rewritten via `adopt_type`. UI code that renders the parameter panel
        should use this so labels/tooltips come from the producing processor's
        options schema, not from a possibly-divergent data-shape processor.

        :return:  Processor class, or `None` if not available.
        """
        producer_type = self.parameters.get("producer_type", self.data.get("type"))
        return self.modules.processors.get(producer_type)

    def adopt_type(self, new_type):
        """
        Rewrite this dataset's `type` to reflect a change in the result file's
        data shape (e.g. after a filter has copied its parent's NDJSON content
        verbatim into its result). The original producing processor's type is
        preserved under `parameters["producer_type"]` on the first call, so
        the UI can still look up the right options schema.

        This is the only sanctioned path for rewriting `type` post-creation;
        direct attribute assignment is blocked by `__setattr__`. `datasource`
        is orthogonal -- adjust it separately via `change_datasource` if the
        platform grouping also needs to change.

        :param str new_type:  The type to adopt.
        """
        current_type = self.data.get("type")
        if new_type == current_type:
            return

        if "producer_type" not in self.parameters:
            # preserve only the original producer; chained adopt_type calls
            # must not overwrite the first one
            self.parameters = {**self.parameters, "producer_type": current_type}

        # bypass the __setattr__ guard via the underlying DB update path
        self.db.update("datasets", where={"key": self.key}, data={"type": new_type})
        self.data["type"] = new_type

    def get_available_processors(self, config=None, exclude_hidden=False):
        """
        Get list of processors that may be run for this dataset

        Returns all compatible processors except for those that are already
        queued or finished and have no options. Processors that have been
        run but have options are included so they may be run again with a
        different configuration

        :param ConfigManager|None config:  Configuration reader to determine
        compatibility through. This may not be the same reader the dataset was
        instantiated with, e.g. when checking whether some other user should
        be able to run processors on this dataset. The result is saved and
        reused for later calls with the same reader.
        :param bool exclude_hidden:  Exclude processors that should not be
        displayed in the UI? If `False`, all processors are returned.

        :return dict:  Available processors, `name => properties` mapping
        """
        # The cache always holds the full list, hidden processors included, so
        # that every call can apply its own exclude_hidden to it. It is None
        # until the list has been worked out; an empty list is a valid result.
        # Also cache the config used since the available processors may depend on it.
        # TODO: could children also have been created? Possible bug, but I have not seen anything effected by this
        if self.available_processors is None or config is not self._available_processors_config:
            processors = self.get_compatible_processors(config=config)

            for analysis in self.get_children(update=True):
                if analysis.type not in processors:
                    continue

                if not processors[analysis.type].get_options(parent_dataset=self, config=config):
                    # No variable options; this processor has been run so remove
                    del processors[analysis.type]

            self.available_processors = processors
            self._available_processors_config = config

        return {
            processor_type: processor
            for processor_type, processor in self.available_processors.items()
            if not exclude_hidden or not processor.is_hidden
        }

    def link_job(self, job):
        """
        Link this dataset to a job ID

        Updates the dataset data to include a reference to the job that will be
        executing (or has already executed) this job.

        Note that if no job can be found for this dataset, this method silently
        fails.

        :param Job job:  The job that will run this dataset

        :todo: If the job column ever gets used, make sure it always contains
               a valid value, rather than silently failing this method.
        """
        if type(job) is not Job:
            raise TypeError("link_job requires a Job object as its argument")

        if "id" not in job.data:
            try:
                job = Job.get_by_remote_ID(self.key, self.db, jobtype=self.data["type"])
            except JobNotFoundException:
                return

        self.db.update(
            "datasets", where={"key": self.key}, data={"job": job.data["id"]}
        )

    def link_parent(self, key_parent):
        """
        Set source_dataset key for this dataset

        :param key_parent:  Parent key. Not checked for validity
        """
        self.db.update(
            "datasets", where={"key": self.key}, data={"key_parent": key_parent}
        )
        # reset caches
        self.data["key_parent"] = key_parent
        self._genealogy = None  

    def get_parent(self):
        """
        Get parent dataset

        :return DataSet:  Parent dataset, or `None` if not applicable
        """
        return (
            DataSet(key=self.key_parent, db=self.db, modules=self.modules)
            if self.key_parent
            else None
        )

    def detach(self):
        """
        Makes the datasets standalone, i.e. not having any source_dataset dataset
        """
        self.link_parent("")

    def is_dataset(self):
        """
        Easy way to confirm this is a dataset.
        Used for checking processor and dataset compatibility,
        which needs to handle both processors and datasets.
        """
        return True

    def is_top_dataset(self):
        """
        Easy way to confirm this is a top dataset.
        Used for checking processor and dataset compatibility,
        which needs to handle both processors and datasets.
        """
        if self.key_parent:
            return False
        return True

    def is_expiring(self, config):
        """
        Determine if dataset is set to expire

        Similar to `is_expired`, but checks if the dataset will be deleted in
        the future, not if it should be deleted right now.

        :param ConfigManager config:  Configuration reader (context-aware)
        :return bool|int:  `False`, or the expiration date as a Unix timestamp.
        """
        # has someone opted out of deleting this?
        if self.parameters.get("keep"):
            return False

        # is this dataset explicitly marked as expiring after a certain time?
        if self.parameters.get("expires-after"):
            return self.parameters.get("expires-after")

        # is the data source configured to have its datasets expire?
        expiration = config.get("datasources.expiration", {})
        if not expiration.get(self.parameters.get("datasource")):
            return False

        # is there a timeout for this data source?
        if expiration.get(self.parameters.get("datasource")).get("timeout"):
            return self.timestamp + expiration.get(
                self.parameters.get("datasource")
            ).get("timeout")

        return False

    def is_expired(self, config):
        """
        Determine if dataset should be deleted

        Datasets can be set to expire, but when they should be deleted depends
        on a number of factor. This checks them all.

        :param ConfigManager config:  Configuration reader (context-aware)
        :return bool:
        """
        # has someone opted out of deleting this?
        if not self.is_expiring(config):
            return False

        # is this dataset explicitly marked as expiring after a certain time?
        future = (
                time.time() + 3600
        )  # ensure we don't delete datasets with invalid expiration times
        if (
                self.parameters.get("expires-after")
                and convert_to_int(self.parameters["expires-after"], future) < time.time()
        ):
            return True

        # is the data source configured to have its datasets expire?
        expiration = config.get("datasources.expiration", {})
        if not expiration.get(self.parameters.get("datasource")):
            return False

        # is the dataset older than the set timeout?
        if expiration.get(self.parameters.get("datasource")).get("timeout"):
            return (
                    self.timestamp
                    + expiration[self.parameters.get("datasource")]["timeout"]
                    < time.time()
            )

        return False

    def is_from_collector(self):
        """
        Check if this dataset was made by a processor that collects data, i.e.
        a search or import worker.

        :return bool:
        """
        return self.type.endswith("-search") or self.type.endswith("-import")

    def get_extension(self):
        """
        Gets the file extension this dataset produces.
        Also checks whether the results file exists.
        Used for checking processor and dataset compatibility.

        :return str extension:  Extension, e.g. `csv`
        """
        if self.get_results_path().exists():
            return self.get_results_path().suffix[1:]

        return False
    
    def is_filter(self):
        """
        Check whether a dataset is a filter dataset.

        :return bool:  True if the dataset is a filter dataset, False otherwise. None if deprecated (i.e., filter status unknown).
        """
        own_processor = self.get_own_processor()
        if own_processor is None:
            # Deprecated datasets do not have a processor
            return None
        return own_processor.is_filter()

    def get_media_type(self):
        """
        Gets the media type of the dataset file.

        :return str: media type, e.g., "text"
        """
        own_processor = self.get_own_processor()
        if hasattr(self, "media_type"):
            # media type can be defined explicitly in the dataset; this is the priority
            return self.media_type
        elif own_processor is not None:
            # or media type can be defined in the processor
            # some processors can set different media types for different datasets (e.g., import_media)
            if hasattr(own_processor, "media_type"):
                return own_processor.media_type

        # Default to text
        return self.parameters.get("media_type", "text")

    def get_media_from_children(self, item_ids=None) -> dict:
        """ Returns a list of media filenames that have been downloaded
            via video or image download child processors

        :param list item_ids:   A list of item IDs to limit the filename retrieval to.
        returns dict: item_id as key and a list of tuples (child dataset key -> filename) as items
        """
        children = self.get_children()
        if not children:
            return {}

        if item_ids is None:
            item_ids = []

        media_datasets = [
            p for p in children
            if ("video-downloader" in p.type or "image-downloader" in p.type) and p.data.get("num_rows", 0) > 0 and p.is_finished()
        ]

        # keyed by post ID, so that the caller can look an item up by its own
        # `id` whichever way its datasource mapped it
        media_map = PostIdMap()
        seen_files = set()
        # the IDs to filter on come from the caller, not from the metadata
        item_ids = {normalize_post_id(i_id) for i_id in item_ids}

        for media_dataset in media_datasets:
            try:
                metadata = media_dataset.read_media_metadata()
            except (FileNotFoundError, MetadataException):
                continue

            for filename, entry in metadata.iter_entries():
                # the metadata class stores these as text already
                post_ids = entry.get("post_ids", [])
                if not post_ids:
                    continue
                if item_ids and not any(p_id in item_ids for p_id in post_ids):
                    continue

                media_info = (media_dataset.key, filename)
                for post_id in post_ids:
                    media_ref = (post_id, filename)
                    if media_ref in seen_files:
                        continue
                    seen_files.add(media_ref)
                    media_map.setdefault(post_id, []).append(media_info)

        return media_map

    def get_metadata(self):
        """
        Get dataset metadata

        This consists of all the data stored in the database for this dataset, plus the current 4CAT version (appended
        as 'current_4CAT_version'). This is useful for exporting datasets, as it can be used by another 4CAT instance to
        update its database (and ensure compatibility with the exporting version of 4CAT).
        """
        metadata = self.db.fetchone(
            "SELECT * FROM datasets WHERE key = %s", (self.key,)
        )

        # get 4CAT version (presumably to ensure export is compatible with import)
        metadata["current_4CAT_version"] = get_software_version()
        return metadata

    def read_media_metadata(self, filename=".metadata.json"):
        """
        Load this dataset's media-archive `.metadata.json`.

        Returns a `MediaArchiveMetadata` instance. Legacy formats are
        normalized on load so callers always see the current schema.

        Raises `FileNotFoundError` if no metadata file is present and
        `MetadataException` if the dataset is unfinished or the file is
        malformed.
        """
        return MediaArchiveMetadata.read(self, filename=filename)

    def new_media_metadata(self, from_dataset, processor_type, filename=".metadata.json"):
        """
        Empty `MediaArchiveMetadata` container for a processor producing a
        media archive for this dataset.

        :param str from_dataset:  key of the dataset the posts are in, which is
            where the media was found rather than the dataset this archive
            belongs to. A processor making media out of media passes on what
            its own source archive recorded, so this stays the dataset at the
            top of the chain however long the chain grows. Not to be confused
            with a processor's `source_dataset`, which is the dataset one step
            above it.
        :param str processor_type:  type of the processor, used for metadata.
        """
        return MediaArchiveMetadata.new(self, processor_type=processor_type,
                                        from_dataset=from_dataset, filename=filename)

    def get_result_url(self):
        """
        Gets the 4CAT frontend URL of a dataset file.

        Uses the FlaskConfig attributes (i.e., SERVER_NAME and
        SERVER_HTTPS) plus hardcoded '/result/'.
        TODO: create more dynamic method of obtaining url.
        """
        from flask import has_app_context, url_for

        query_file = self.get_results_path().name
        
        # Use Flask's url_for if possible, to ensure we get the correct server name and protocol (e.g., if behind a reverse proxy)
        if has_app_context():
            return url_for(
                "dataset.get_result",
                dataset_key=self.key,
                query_file=query_file,
                _external=True
            )

        # Fallback for non-Flask contexts (e.g., backend and workers)
        scheme = "https" if self.modules.config.get("flask.https") else "http"
        server = self.modules.config.get("flask.server_name")
        return f"{scheme}://{server}/download/{self.key}/"

    def get_log_url(self):
        """
        Gets the 4CAT frontend URL of the dataset's log

        Like `get_result_url()`, this uses the configured server name when
        called outside the web app (e.g. in the backend).

        :return str:  URL of the dataset log
        """
        from flask import has_app_context, url_for

        if has_app_context():
            return url_for("dataset.view_log", key=self.key, _external=True)

        scheme = "https" if self.modules.config.get("flask.https") else "http"
        server = self.modules.config.get("flask.server_name")
        return f"{scheme}://{server}/results/{self.key}/log/"

    def warn_unmappable_item(self, item_count, processor=None, error_message=None):
        """
        Log a per-item map_item failure to the dataset's own log.

        :param int item_count:			Item index
        :param Processor processor:		Processor calling function
        :param error_message:			Optional exception or message
        """
        dataset_error_message = f"MapItemException (item {item_count}): {'is unable to be mapped! Check raw datafile.' if error_message is None else error_message}"

        # Use processing dataset if available, otherwise use original dataset (which likely already has this error message)
        closest_dataset = (
            processor.dataset
            if processor is not None and processor.dataset is not None
            else self
        )
        # Log error to dataset log
        closest_dataset.log(dataset_error_message)

    def warn_unmappable_signatures(self, processor=None, signatures=None):
        """
        Emit a single rolled-up admin/dev alert summarising all unmappable-item
        signatures encountered during an import.

        Complements `warn_unmappable_item`, which writes one entry per item to
        the user-facing dataset log; this method writes one rolled-up message
        to the dev-facing log channel (Slack), so admins get file:line and
        counts in a single alert rather than a stack trace per dataset.

        :param processor:  Processor calling this method
        :param dict signatures:  Mapping of (filename, lineno) -> {count, error, samples}
        """
        if not signatures:
            return

        total = sum(s["count"] for s in signatures.values())
        proc_label = processor.type if processor is not None else "?"
        lines = [
            f"Processor {proc_label} could not map {total} item(s) for dataset "
            f"{self.key} ({len(signatures)} signature(s)):"
        ]
        for (filename, lineno), info in sorted(signatures.items(), key=lambda kv: kv[1]["count"], reverse=True):
            loc = f"{filename}:{lineno}" if lineno else (filename or "?")
            sample_preview = ", ".join(str(s) for s in info.get("samples", []))
            tail = f" (e.g. items {sample_preview})" if sample_preview else ""
            lines.append(f"  {loc} — {info['count']} item(s): {info.get('error', '')}{tail}")

        message = "\n".join(lines)
        if processor is not None and hasattr(processor, "log"):
            processor.log.warning(message)
        elif hasattr(self.db, "log"):
            self.db.log.warning(message)

    # Annotation functions (most of it is handled in Annotations)
    def has_annotations(self) -> bool:
        """
        Whether this dataset has annotations
        """

        annotation = self.db.fetchone("SELECT * FROM annotations WHERE dataset = %s LIMIT 1", (self.key,))

        return True if annotation else False

    def num_annotations(self) -> int:
        """
        Get the amount of annotations
        """
        return self.db.fetchone(
            "SELECT COUNT(*) FROM annotations WHERE dataset = %s", (self.key,)
        )["count"]

    def get_annotation(self, data: dict):
        """
        Retrieves a specific annotation if it exists.

        :param data:		A dictionary with which to get the annotations from.
                                                To get specific annotations, include either an `id` field or
                                                `field_id` and `item_id` fields.

        return Annotation:	Annotation object.
        """

        if "id" not in data or ("field_id" not in data and "item_id" not in data):
            return None

        if "dataset" not in data:
            data["dataset"] = self.key

        return Annotation(data=data, db=self.db)

    def get_annotations(self) -> list:
        """
        Retrieves all annotations for this dataset.

        return list: 	List of Annotation objects.
        """

        return Annotation.get_annotations_for_dataset(self.db, self.key)

    def get_annotations_for_item(self, item_id: str | list, before=0) -> list:
        """
        Retrieves all annotations from this dataset for a specific item (e.g. social media post).
        :param str item_id:  The ID of the annotation item
        :param int before:   The upper timestamp range for annotations.
        """
        return Annotation.get_annotations_for_dataset(
            self.db, self.key, item_id=item_id, before=before
        )

    def has_annotation_fields(self) -> bool:
        """
        Returns True if there's annotation fields saved tot the dataset table
        Annotation fields are metadata that describe a type of annotation (with info on `id`, `type`, etc.).
        """

        return True if self.annotation_fields else False

    def get_annotation_field_labels(self) -> list:
        """
        Retrieves the saved annotation field labels for this dataset.
        These are stored in the annotations table.

        :return list: List of annotation field labels.
        """

        annotation_fields = self.annotation_fields

        if not annotation_fields:
            return []

        labels = [v["label"] for v in annotation_fields.values()]

        return labels

    def save_annotations(self, annotations: list) -> int:
        """
        Takes a list of annotations and saves them to the annotations table.
        If a field is not yet present in the `annotation_fields` column in
        the datasets table, it also adds it there.

        :param list annotations:		List of dictionaries with annotation items. Must have `item_id`, `field_id`,
                                                                        and `label`.
                                                                        `item_id` is for the specific item being annotated (e.g. a social media post)
                                                                        `field_id` refers to the annotation field.
                                                                        `label` is a human-readable description of this annotation.
                                                                        E.g.: [{"item_id": "12345", "label": "Valid", "field_id": "123asd",
                                                                         "value": "Yes"}]

        :returns int:					How many annotations were saved.

        """

        if not annotations:
            return 0

        count = 0
        annotation_fields = self.annotation_fields

        # Add some dataset data to annotations, if not present
        for annotation_data in annotations:
            # Check if the required fields are present
            if not annotation_data.get("item_id"):
                raise AnnotationException(
                    "Can't save annotations; annotation must have an `item_id` referencing "
                    "the item it annotated, got %s" % annotation_data
                )
            if not annotation_data.get("field_id"):
                raise AnnotationException(
                    "Can't save annotations; annotation must have a `field_id` field, "
                    "got %s" % annotation_data
                )
            if not annotation_data.get("label") or not isinstance(
                    annotation_data["label"], str
            ):
                raise AnnotationException(
                    "Can't save annotations; annotation must have a `label` field, "
                    "got %s" % annotation_data
                )

            # Set dataset key
            if not annotation_data.get("dataset"):
                annotation_data["dataset"] = self.key

            # Set default author to this dataset owner
            # If this annotation is made by a processor, it will have the processor name
            if not annotation_data.get("author"):
                annotation_data["author"] = self.get_owners()[0]

            # Create Annotation object, which also saves it to the database
            # If this dataset/item_id/field_id combination already exists, this retrieves the
            # existing data and updates it with new values.
            Annotation(data=annotation_data, db=self.db)
            count += 1

        # Save annotation fields if things changed
        if annotation_fields != self.annotation_fields:
            self.save_annotation_fields(annotation_fields)

        return count

    def save_annotation_fields(self, new_fields: dict, add=False) -> int:
        """
        Save annotation field data to the datasets table (in the `annotation_fields` column).
        If changes to the annotation fields affect existing annotations,
        this function will also call `update_annotations_via_fields()` to change them.

        :param dict new_fields:  		New annotation fields, with a field ID as key.

        :param bool add:				Whether we're merely adding new fields
                                                                        or replacing the whole batch. If add is False,
                                                                        `new_fields` should contain all fields.

        :return int:					The number of annotation fields saved.

        """

        # Get existing annotation fields to see if stuff changed.
        old_fields = self.annotation_fields
        changes = False

        # Annotation field must be valid JSON.
        try:
            json.dumps(new_fields)
        except ValueError:
            raise AnnotationException(
                "Can't save annotation fields: not valid JSON (%s)" % new_fields
            )

        # No duplicate IDs
        if len(new_fields) != len(set(new_fields)):
            raise AnnotationException(
                "Can't save annotation fields: field IDs must be unique"
            )

        # Annotation fields must at minimum have `type` and `label` keys.
        for field_id, annotation_field in new_fields.items():
            if not isinstance(field_id, str):
                raise AnnotationException(
                    "Can't save annotation fields: field ID %s is not a valid string"
                    % field_id
                )
            if "label" not in annotation_field:
                raise AnnotationException(
                    "Can't save annotation fields: field %s must have a label"
                    % field_id
                )
            if "type" not in annotation_field:
                raise AnnotationException(
                    "Can't save annotation fields: field %s must have a type"
                    % field_id
                )

        # Check if fields are removed
        if not add and old_fields:
            for field_id in old_fields.keys():
                if field_id not in new_fields:
                    changes = True

        # Make sure to do nothing to processor-generated annotations; these must remain 'traceable' to their origin
        # dataset
        for field_id in new_fields.keys():
            if field_id in old_fields and old_fields[field_id].get("from_dataset"):
                old_fields[field_id]["label"] = new_fields[field_id][
                    "label"
                ]  # Only labels could've been changed
                new_fields[field_id] = old_fields[field_id]

        # If we're just adding fields, add them to the old fields.
        # If the field already exists, overwrite the old field.
        if add and old_fields:
            all_fields = old_fields
            for field_id, annotation_field in new_fields.items():
                all_fields[field_id] = annotation_field
            new_fields = all_fields

        # We're saving the new annotation fields as-is.
        # Ordering of fields is preserved this way.
        self.db.update("datasets", where={"key": self.key}, data={"annotation_fields": json.dumps(new_fields)})
        self.annotation_fields = new_fields

        # If anything changed with the annotation fields, possibly update
        # existing annotations (e.g. to delete them or change their labels).
        if changes:
            Annotation.update_annotations_via_fields(
                self.key, old_fields, new_fields, self.db
            )

        return len(new_fields)

    def get_annotation_metadata(self) -> dict:
        """
        Retrieves all the data for this dataset from the annotations table.
        """

        annotation_data = self.db.fetchall(
            "SELECT * FROM annotations WHERE dataset = '%s';" % self.key
        )
        return annotation_data

    def is_preset(self):
        """
        Is this dataset a preset dataset?

         Preset datasets are datasets that are generated by presets.

         :return:  False
        """
        return self.get_own_processor() is not None and self.get_own_processor().is_preset()

    def __getattr__(self, attr):
        """
        Getter so we don't have to use .data all the time

        :param attr:  Data key to get
        :return:  Value
        """
        if attr in dir(self):
            # an explicitly defined attribute should always be called in favour
            # of this passthrough
            attribute = getattr(self, attr)
            return attribute
        elif attr in self.data:
            return self.data[attr]
        else:
           raise AttributeError("DataSet instance has no attribute %s" % attr)

    def __setattr__(self, attr, value):
        """
        Setter so we can flexibly update the database

        Also updates internal data stores (.data etc). If the attribute is
        unknown, it is stored within the 'parameters' attribute.

        :param str attr:  Attribute to update
        :param value:  New value
        """

        # don't override behaviour for *actual* class attributes
        if attr in dir(self):
            super().__setattr__(attr, value)
            return

        # `type` describes the data shape of the result file. It may diverge
        # from the producing processor's type (e.g. a filter that copies its
        # parent's NDJSON content verbatim). Direct rewrites would lose the
        # producer identity needed by UI code; force callers through
        # adopt_type() which preserves the original under parameters[
        # "producer_type"].
        if attr == "type" and self.data and self.data.get("type") and value != self.data["type"]:
            raise AttributeError(
                "Refusing to rewrite DataSet.type from %r to %r via direct attribute "
                "assignment. Use DataSet.adopt_type() so the original producing "
                "processor is preserved under parameters['producer_type']."
                % (self.data["type"], value)
            )

        if attr not in self.data:
            self.parameters[attr] = value
            attr = "parameters"
            value = self.parameters

        if attr == "parameters":
            value = json.dumps(value)

        self.db.update("datasets", where={"key": self.key}, data={attr: value})

        self.data[attr] = value

        if attr == "parameters":
            self.parameters = json.loads(value)
