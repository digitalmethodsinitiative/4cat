"""
Shared behaviour for processors that embed media files via a multimodal model.

"""
import abc
import base64
import json
import shutil
import time
import wave

from datetime import datetime

from backend.lib.processor import BasicProcessor
from common.lib.embeddings import MAX_MEDIA_TO_EMBED, MAX_REFUSED, amount_option, items_to_read
from common.lib.exceptions import (LLMInputTooLongException, LLMRequestRefusedException, LLMServerException,
                                   LLMServerUnavailableException, ProcessorInterruptedException,
                                   QueryParametersException)
from common.lib.item_mapping import MappedItem
from common.lib.llm.llm_client import LLMServerClient, get_model_library, resolve_model as resolve_llm_model
from common.lib.user_input import UserInput

__author__ = "Sal Hagen"
__credits__ = ["Sal Hagen"]
__maintainer__ = "Sal Hagen"
__email__ = "4cat@oilab.eu"


class EmbedMedia(BasicProcessor):
    """
    Tranform media files into embeddings via a multimodal embedding model.
    """

    # type of LLM server that hosts the chosen model, known once a run starts
    server_type = None

    media_label = "media file"
    media_label_plural = "media files"
    model_requirement_note = "not only text"
    working_filename = "compressed"

    annotation_label = "media_embedding"
    annotation_batch_size = 100

    # If the server has a problem, try this many times per file 
    max_tries = 3
    # and stop after this many files fail in a row.
    max_unavailable = 3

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
    def is_compatible_with(cls, module=None, config=None):
        """
        Media datasets, but only where an embedding model is available.

        :param module:  Dataset or processor to check against
        :param ConfigManager|None config:  Context-aware configuration reader
        :return bool:
        """
        if config is None or not cls.compatibility.is_compatible_with(module, config=config):
            return False

        return bool(get_model_library(config, task="embed", media_types=cls.compatibility.media_types))

    @classmethod
    def get_media_options(cls, config=None) -> dict:
        """
        Options controlling how a file is made smaller before it is sent.

        Subclasses override this; the surrounding model and amount options are
        the same everywhere and are added by `get_options()`.

        :param ConfigManager|None config:  Configuration reader (context-aware)
        :return dict:  Options for this processor
        """
        return {}

    @classmethod
    def get_options(cls, parent_dataset=None, config=None) -> dict:
        """
        Get processor options

        :param parent_dataset DataSet:  An object representing the dataset that
            the processor would be or was run on.
        :param config ConfigManager|None config:  Configuration reader (context-aware)
        :return dict:   Options for this processor
        """
        models = {}
        if config:
            models = get_model_library(config, task="embed", media_types=cls.compatibility.media_types)

        options = {
            "model_info": {
                "type": UserInput.OPTION_INFO,
                "help": f"The model must accept **{cls.media_label}**, {cls.model_requirement_note}. Models "
                        f"known not to are left out, but 4CAT cannot always tell; one that cannot read "
                        f"{cls.media_label} will return an error.",
            },
            "model": {
                "type": UserInput.OPTION_CHOICE,
                "help": "Embedding model",
                "options": models,
                "default": "",
            },
            "instruction": {
                "type": UserInput.OPTION_TEXT,
                "help": "[optional] Prompt",
                "default": "",
                "tooltip": f"Tells the model what to pay attention to. It is sent with each {cls.media_label} as a "
                           f"small system prompt. Only works well with models trained for this, such as "
                           f"Qwen3-VL-Embedding. Leave empty for the model's own default.",
                # Ollama has no separate place for an instruction
                "requires": "model!^=ollama://",
            },
        }

        options.update(cls.get_media_options(config))

        options["amount"] = {
            **amount_option(config, MAX_MEDIA_TO_EMBED, f"Each {cls.media_label} is a separate request, so this is "
                                                        f"slow for large datasets.", default=100),
            "help": f"No. of {cls.media_label_plural}",
        }
        
        options["dimensions"] = {
            "type": UserInput.OPTION_CHOICE,
            "help": "Embedding size",
            "options": {
                "": "Full (model default)",
                "768": "768",
                "512": "512",
                "256": "256",
                "128": "128",
            },
            "default": "",
            "tooltip": "Increases efficiency but only works well for models trained with Matryoshka representation "
                       "learning, which keep most of their accuracy when truncated.",
        }

        options["save_annotations"] = {
            "type": UserInput.OPTION_ANNOTATION,
            "label": cls.annotation_label,
            "tooltip": "Add embeddings scores as annotations to the parent dataset.",
            "default": False,
            "hide_in_explorer": True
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
        model_library = get_model_library(config, task="embed", media_types=cls.compatibility.media_types)
        allowed_models = {
            model_id
            for server_models in model_library.values()
            for model_id in server_models
        }

        if query.get("model") not in allowed_models:
            raise QueryParametersException(f"The '{query.get('model')}' embedding model is not currently available.")

        return query

    def check_requirements(self) -> str | None:
        """
        Check anything this processor needs beyond a model, before starting.

        Runs once, before any file is read, so a missing dependency is reported
        immediately rather than after the first item fails. Subclasses that need
        an external tool override this and can store what they resolved on
        `self`.

        :return str|None:  An error message, or `None` when everything is present.
        """
        return None

    def skip_reason(self, media_path) -> str | None:
        """
        Decide whether to leave a file out, before any work is done on it.

        :param Path media_path:  File that would be embedded
        :return str|None:  Why the file is skipped, or `None` to embed it.
        """
        return None

    @abc.abstractmethod
    def prepare_media(self, media_path, output_path) -> tuple:
        """
        Make one file smaller and return it as a base64 media descriptor.

        The file travels inside the request body, so the point is to send as few
        bytes as possible without losing what the model looks at.

        :param Path media_path:  File to prepare
        :param Path output_path:  Where to write the smaller version
        :return tuple:  `(media descriptor, original size, sent size)`
        """
        pass

    def embedding_dimensions(self) -> int | None:
        """
        The vector size the user asked for, if they asked for one.

        The option is a dropdown, so the value arrives as a string; an empty
        one means "whatever the model produces".

        :return int|None:  Dimensions to truncate to, or `None` for the full
          vector.
        """
        chosen = self.parameters.get("dimensions")
        return int(chosen) if chosen else None

    def resolve_model(self):
        """
        Resolve the chosen model to a server and a client for it.

        :return tuple|None:  `(model metadata, client)`, or `None` when
          something is missing - in which case the dataset has been finished
          with an error explaining what.
        """
        model_id = self.parameters.get("model")
        #  make sure users can't run models they don't have access to
        model, server, error = resolve_llm_model(self.config, model_id, task="embed",
                                                 media_types=self.compatibility.media_types)
        if error:
            self.dataset.finish_with_error(error)
            return None

        self.server_type = server["type"]
    
        try:
            client = LLMServerClient.get_client(self.config, server, self.log)
        except ValueError as e:
            self.dataset.finish_with_error(str(e))
            return None

        return model, client

    @staticmethod
    def encode(path) -> str:
        """
        Read a file and base64-encode it for transport in a request body.

        :param Path path:  File to encode
        :return str:  Base64-encoded contents
        """
        with path.open("rb") as infile:
            return base64.b64encode(infile.read()).decode("utf-8")

    def get_start_time(self, media_path, percentage: int) -> float:
        """
        Turn a percentage into a point in an audio or video file.

        There is nothing left to read at the very end, so this never goes
        further than one second before it.

        :param Path media_path:  File to find the point in
        :param int percentage:  How far into the file, 0 to 100
        :return float:  Seconds from the start
        """
        duration = self.probe_duration(media_path)
        return min(duration * percentage / 100, max(0.0, duration - 1))

    def probe_duration(self, media_path) -> float:
        """
        Read the length of an audio or video file.

        :param Path media_path:  File to measure
        :return float:  Length in seconds, or 0.0 when it cannot be read
        """
        ffprobe = shutil.which("ffprobe".join(self.ffmpeg.rsplit("ffmpeg", 1))) if self.ffmpeg else None
        if not ffprobe:
            return 0.0

        probe = self.run_interruptable_process([
            ffprobe, "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(media_path),
        ])

        try:
            return float(probe.stdout.decode("utf-8", errors="replace").strip())
        except (ValueError, AttributeError):
            # an unreadable duration is not worth failing over; start at 0
            return 0.0

    @staticmethod
    def has_sound(wav_path) -> bool:
        """
        Check that a WAV file is not empty.

        ffmpeg also writes a file when there was no audio to read. A server may
        answer that with a general error, as if the server itself has a problem.

        :param Path wav_path:  WAV file to check
        :return bool:  Whether there is any audio in the file
        """
        try:
            with wave.open(str(wav_path), "rb") as audio:
                return audio.getnframes() > 0
        except (OSError, EOFError, wave.Error):
            return False

    def load_media_metadata(self):
        """
        The archive's metadata, which says which posts each file came from.

        :return MediaArchiveMetadata|None:  The metadata, or `None` if the
          archive has none that can be used
        """
        metadata = self.get_media_metadata()
        if metadata:
            self.dataset.log(f"Found post IDs for {len(metadata):,} {self.media_label_plural} in the archive "
                             f"metadata")

        return metadata

    def embed_file(self, client, model, payload, instruction: str, name: str) -> list:
        """
        Embed one file, and try again if the server has a temporary problem.

        :param LLMServerClient client:  Client for the server hosting the model
        :param dict model:  Model metadata, as in `llm.available_models`
        :param payload:  Media descriptor(s), from `prepare_media()`
        :param str instruction:  What the model should pay attention to
        :param str name:  File name, for the log
        :return list:  The vector
        :raises LLMServerException:  If the file could not be embedded
        """
        tries = 0
        while True:
            tries += 1
            try:
                return client.embed(model["local_id"], [""], media=[payload], dimensions=self.embedding_dimensions(),
                                    instruction=instruction)[0]
            except LLMServerUnavailableException as e:
                if tries >= self.max_tries:
                    raise

                self.dataset.log(f"Error embedding {name}: {e}. Trying again ({tries + 1}/{self.max_tries})...")

            if self.interrupted:
                raise ProcessorInterruptedException(f"Interrupted while embedding {self.media_label_plural}")
            time.sleep(2)  # wait a bit before trying again

    def process(self):
        """
        Compress each file, embed it, and write one row per file.
        """
        resolved = self.resolve_model()
        if not resolved:
            return

        model, client = resolved

        requirement_error = self.check_requirements()
        if requirement_error:
            self.dataset.finish_with_error(requirement_error)
            return

        instruction = self.parameters.get("instruction", "").strip()

        max_processed = items_to_read(self.parameters, self.config, MAX_MEDIA_TO_EMBED, self.source_dataset.num_rows)

        staging_area = self.dataset.get_staging_area()
        output_path = staging_area.joinpath(self.working_filename)

        save_annotations = self.parameters.get("save_annotations", False)
        # always, not only for annotations: the posts behind each file are what
        # later steps (clustering annotations, plotting by a post's date) need
        media_metadata = self.load_media_metadata()
        annotations = []

        rows = 0  # one per file, also for those that could not be embedded
        embedded = 0
        failed = 0
        refused_in_a_row = 0
        unavailable_in_a_row = 0
        skipped = 0
        processed = 0
        total_sent = 0
        stopped = ""
        last_error = ""

        self.dataset.update_status(f"Embedding {self.media_label_plural} with {model['local_id']}")

        with self.dataset.get_results_path().open("w", encoding="utf-8") as outfile:
            for item in self.source_dataset.iterate_items(self, staging_area=staging_area,
                                                          immediately_delete=False):
                if self.interrupted:
                    raise ProcessorInterruptedException(f"Interrupted while embedding {self.media_label_plural}")

                if processed >= max_processed:
                    break

                media_path = item.file if hasattr(item, "file") else None
                if not media_path or media_path.name == ".metadata.json":
                    # the archive carries its metadata alongside the media files
                    continue

                # get file names either as full path or just file name (parent processors varyingly store media in
                # subfolders)
                try:
                    member = media_path.relative_to(staging_area).as_posix()
                except ValueError:
                    member = media_path.name

                # the filename is a hash, so carry the posts it came from into
                # the result: makes it easier for child processors to reach .metadata.json
                post_ids = media_metadata.post_ids_for(member) if media_metadata else []
                vector, original_size, sent_size = [], 0, 0

                error = self.skip_reason(media_path)
                if error:
                    skipped += 1
                else:
                    processed += 1
                    self.dataset.update_status(f"Embedding {self.media_label} {processed:,}/{max_processed:,} "
                                               f"({media_path.name})")

                    try:
                        payload, original_size, sent_size = self.prepare_media(media_path, output_path)
                        if not payload:
                            error = "compression produced no output"
                    except ProcessorInterruptedException:
                        raise
                    except Exception as e:
                        payload, error = None, f"could not compress ({e})"

                    if payload:
                        try:
                            vector = self.embed_file(client, model, payload, instruction, media_path.name)
                            unavailable_in_a_row = 0
                            refused_in_a_row = 0
                        except LLMInputTooLongException as e:
                            # the next file may be smaller, so this is no reason to stop
                            error = str(e)
                            unavailable_in_a_row = 0
                            refused_in_a_row = 0
                        except LLMRequestRefusedException as e:
                            error = str(e)
                            refused_in_a_row += 1
                            unavailable_in_a_row = 0
                        except LLMServerUnavailableException as e:
                            error = str(e)
                            unavailable_in_a_row += 1
                        except LLMServerException as e:
                            # not about this file, so the others would fail too
                            stopped = str(e)
                            break

                    if error:
                        failed += 1

                if error:
                    self.dataset.log(f"Could not embed {media_path.name}: {error}")
                    last_error = error

                time_created = int(time.time())
                outfile.write(json.dumps({
                    "id": media_path.stem,
                    "text": media_path.name,
                    "filename": member,
                    "post_ids": post_ids,
                    "embedding": vector,
                    "dimensions": len(vector),
                    "embedding_error": error or "",
                    "model": model["local_id"],
                    "original_bytes": original_size,
                    "sent_bytes": sent_size,
                    "time_created": datetime.fromtimestamp(time_created).strftime("%Y-%m-%d %H:%M:%S"),
                    "time_created_utc": time_created,
                }) + "\n")
                rows += 1

                if vector:
                    if save_annotations:
                        # one vector can belong to several posts, and each gets its
                        # own annotation
                        for post_id in post_ids:
                            annotations.append({
                                "item_id": post_id,
                                "label": self.annotation_label,
                                "value": " ".join([str(value) for value in vector]),
                                "type": "text",
                            })

                    embedded += 1
                    total_sent += sent_size

                if embedded % self.annotation_batch_size == 0:
                    outfile.flush()
                    if annotations:
                        self.save_annotations(annotations, hide_in_explorer=True)
                        annotations = []

                if refused_in_a_row >= MAX_REFUSED:
                    stopped = (f"{refused_in_a_row:,} {self.media_label_plural} in a row were refused, so there may "
                               f"be a problem with the model or the server. {error}")
                    break

                if unavailable_in_a_row >= self.max_unavailable:
                    stopped = (f"The server did not work for {unavailable_in_a_row:,} {self.media_label_plural} in a "
                               f"row. {error}")
                    break

                self.dataset.update_progress(processed / max_processed)

        if annotations:
            self.save_annotations(annotations, hide_in_explorer=True)

        if not embedded:
            self.dataset.finish_with_error(
                stopped or f"No {self.media_label_plural} could be embedded. {last_error}".strip())
            return

        if save_annotations and not media_metadata:
            self.dataset.log("No annotations were written: the archive has no .metadata.json linking files to posts.")

        status = f"Embedded {embedded:,} {self.media_label_plural} ({total_sent / 1024 / 1024:.1f} MB sent in total)"
        if skipped:
            status += f", skipped {skipped:,}"

        if failed:
            status += (f". {failed:,} {self.media_label_plural} could not be embedded; see the dataset log or the "
                       f"'embedding_error' column for the reasons")

        if stopped:
            status += f". Stopped before all {self.media_label_plural} were embedded: {stopped}"

        if failed or stopped:
            self.dataset.finish_with_warning(rows, status)
            return

        self.dataset.update_status(status, is_final=True)
        self.dataset.finish(rows)

    @staticmethod
    def map_item(item):
        """
        Map a media embedding to a flat row.

        Deliberately the same shape `text-embeddings` produces, so that the
        processors chaining off embeddings work on these unchanged.

        :param item:  Item to map
        :return MappedItem:  Mapped item
        """
        embedding = item.get("embedding", [])

        return MappedItem({
            "id": item.get("id"),
            "text": item.get("text"),
            "filename": item.get("filename"),
            "post_ids": ", ".join([str(post_id) for post_id in item.get("post_ids", [])]),
            "model": item.get("model"),
            "dimensions": item.get("dimensions"),
            "embedding": " ".join([str(value) for value in embedding]),
            "embedding_error": item.get("embedding_error", ""),
            "original_bytes": item.get("original_bytes"),
            "sent_bytes": item.get("sent_bytes"),
            "timestamp": item.get("time_created"),
        })
