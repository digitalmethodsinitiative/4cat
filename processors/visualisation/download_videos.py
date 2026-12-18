"""
Download videos from URLs

First attempt to download via request, but if that fails use yt-dlp.
"""
import copy
import re
import zipfile
from pathlib import Path
from urllib.parse import urlparse

import requests
import yt_dlp
from yt_dlp import DownloadError
from yt_dlp.utils import ExistingVideoReached, MaxDownloadsReached

from backend.lib.processor import BasicProcessor
from backend.lib.proxied_requests import (DelegatedRequestHandler, FailedProxiedRequest, NoProxiesAvailableError,
                                          remove_proxy_credentials)
from common.lib.compatibility import Compatibility
from common.lib.exceptions import ProcessorInterruptedException, ProcessorException
from common.lib.helpers import UserInput, UniqueFilenames, sets_to_lists, split_urls, urls_in_text
from common.lib.media_archive_library import MediaArchiveLibrary

__author__ = "Dale Wahl"
__credits__ = ["Dale Wahl"]
__maintainer__ = "Dale Wahl"
__email__ = "4cat@oilab.eu"


# Custom Exception Classes
class FailedDownload(ProcessorException):
    """
    Raise if Download failed and will not be tried again
    """
    pass


class VideoStreamUnavailable(ProcessorException):
    """
    Raise request stream does not contain video, BUT URL may be able to be processed by YT-DLP
    """
    pass


class DownloadDenied(VideoStreamUnavailable):
    """
    Raise if the website refused to hand over the URL (HTTP 403); YT-DLP may still be able to get the video
    """
    pass


class NotAVideo(ProcessorException):
    """
    Raise if we know URL does not contain video OR URL that YT-DLP can handle
    """
    pass


class FilesizeException(ProcessorException):
    """
    Raise if video size does not meet criteria
    """
    pass


class LiveVideoException(ProcessorException):
    """
    Raise if live videos are not allowed
    """
    pass


class FailedToCopy(ProcessorException):
    """
    Raise if unable to copy video from previous dataset
    """
    pass


class VideoDownloaderPlus(BasicProcessor):
    """
    Downloads videos and saves as zip archive

    Attempts to download videos directly, but if that fails, uses YT_DLP. (https://github.com/yt-dlp/yt-dlp/#readme)
    which attempts to keep up with a plethora of sites: https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md
    """
    type = "video-downloader"  # job type ID
    category = "Visual"  # category
    title = "Download videos"  # title displayed in UI
    description = "Download videos from URLs and store in a zip file. May take a while to complete as videos are " \
                  "retrieved externally."  # description displayed in UI
    extension = "zip"  # extension of result file, used internally and in UI
    media_type = "video"  # media type of the processor

    # `also_indirect` is offered as an option only when the admin allows
    # indirect downloads, but it is always read, and the Weibo downloader
    # preset deliberately passes it, so declare that it is accepted
    accepted_parameters = ("also_indirect",)

    # Shared list -- other download_* processors reuse this as VideoDownloaderPlus.followups
    # (and preferred_followups below reuses it), so it stays a named attribute.
    followups = ["audio-extractor", "metadata-viewer", "video-scene-detector", "preset-scene-timelines", "video-stack", "preset-video-hashes", "video-hasher-1", "video-frames"]

    # any collector's csv/ndjson output (except sources with their own downloaders)
    compatibility = Compatibility(is_collector=True, excluded_types={"tiktok-search", "tiktok-urls-search", "telegram-search", "weibo-search"}, extensions={"csv", "ndjson"}, preferred_followups=followups)

    # Whether the person running this processor chooses if yt-dlp is used, with the "non-direct videos" option.
    # Downloaders for one platform (e.g. TikTok) decide that themselves.
    user_chooses_yt_dlp = True

    references = [
        "[YT-DLP python package](https://github.com/yt-dlp/yt-dlp/#readme)",
        "[Supported sites](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md)",
    ]

    known_channels = ['youtube.com/c/', 'youtube.com/channel/']

    # Some datasets have known mixed media types; do not stop due to many "Not a video" errors
    mixed_media_dataset_types = ["instagram-search"]
    DIRECT_DOWNLOAD_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:107.0) Gecko/20100101 Firefox/107.0"

    config = {
        "video-downloader.ffmpeg_path": {
            "type": UserInput.OPTION_TEXT,
            "default": "ffmpeg",
            "help": "Path to ffmpeg",
            "tooltip": "Where to find the ffmpeg executable. ffmpeg is required by many of the video-related "
                       "processors which will be unavailable if no executable is available in this path."
        },
        "video-downloader.max": {
            "type": UserInput.OPTION_TEXT,
            "coerce_type": int,
            "default": 1000,
            "help": "Max number of videos to download",
            "tooltip": "Only allow downloading up to this many videos per batch. Increasing this can lead to "
                       "long-running processors and large datasets. Set to 0 for no limit."
        },
        "video-downloader.max-size": {
            "type": UserInput.OPTION_TEXT,
            "coerce_type": int,
            "default": 100,
            "help": "Max allowed MB size per video",
            "tooltip": "Size in MB/Megabytes; default 100. 0 will allow any size."
        },
        "video-downloader.allow-unknown-size": {
            "type": UserInput.OPTION_TOGGLE,
            "default": True,
            "help": "Allow video download of unknown size",
            "tooltip": "Video size is not always available before downloading. If True, users may choose to download "
                       "videos with unknown sizes."
        },
        "video-downloader.allow-indirect": {
            "type": UserInput.OPTION_CHOICE,
            "default": "none",
            "options": {"none": "No indirect links", "yt_only": "YouTube only", "all": "All links"},
            "help": "Allow indirect downloads",
            "tooltip": "Allow users to choose to download videos linked indirectly (e.g. embedded in a linked tweet, link to a YouTube video). "
                       "Enabling all can be confusing for users and download more than intended. Video downloaders for "
                       "specific data sources still use yt-dlp on that platform's post pages: always for TikTok, and for "
                       "Weibo to replace video links that no longer work."
        },
        "video-downloader.allow-multiple": {
            "type": UserInput.OPTION_TOGGLE,
            "default": False,
            "help": "Allow multiple videos per item",
            "tooltip": "Allow users to choose to download videos from links that refer to multiple videos. For "
                       "example, for a given link to a YouTube channel all videos for that channel are downloaded."
        },
        # Allow overriding "Not a video" limit
        "video-downloader.ignore-errors": {
            "type": UserInput.OPTION_TOGGLE,
            "default": False,
            "help": "Allow option to ignore \"Not a video\" limit",
            "tooltip": "If links are not videos, continue attempts. Useful for mixed datasets (e.g. Instagram \"media_urls\" where many are images)."
        },
    }

    def __init__(self, logger, job, queue=None, manager=None, modules=None):
        super().__init__(logger, job, queue, manager, modules)
        self.max_videos_per_url = 1
        self.videos_downloaded_from_url = None
        self.downloaded_videos = 0
        self.total_possible_videos = 5
        self.url_files = None
        self.last_dl_status = None
        self.last_post_process_status = None
        self.warning_message = None
        self.yt_dlp_archive_map = None
        # proxy of the current yt-dlp download, without its username and password
        self.ytdlp_proxy = None

    @classmethod
    def get_options(cls, parent_dataset=None, config=None):
        """
        Updating columns with actual columns and setting max_number_videos per
        the max number of images allowed.
        :param config:
        """
        options = {
            "amount": {
                "type": UserInput.OPTION_TEXT,
                "help": "No. of videos (max 1000)",
                "default": 100,
                "min": 0,
            },
            "columns": {
                "type": UserInput.OPTION_TEXT,
                "help": "Column to get video links from",
                "inline": True,
                "tooltip": "If the column contains a single URL, use that URL; else, try to find image URLs in the "
                        "column's content"
            },
            "max_video_size": {
                "type": UserInput.OPTION_TEXT,
                "help": "Max videos size (in MB/Megabytes)",
                "default": 100,
                "min": 1,
                "tooltip": "Max of 100 MB set by 4CAT administrators",
            },
        }

        # Update the amount max and help from config
        max_number_videos = int(config.get('video-downloader.max', 100))
        if max_number_videos == 0:
            options['amount']['help'] = "No. of videos"
            options["amount"]["tooltip"] = "Use 0 to download all videos"
        else:
            options['amount']['max'] = max_number_videos
            options['amount']['help'] = f"No. of videos (max {max_number_videos:,})"

        # And update the max size and help from config
        max_video_size = int(config.get('video-downloader.max-size', 100))
        if max_video_size == 0:
            # Allow video of any size
            options["max_video_size"]["tooltip"] = "Set to 0 if all sizes are to be downloaded."
            options['max_video_size']['min'] = 0
        else:
            # Limit video size
            options["max_video_size"]["max"] = max_video_size
            options['max_video_size']['default'] = options['max_video_size']['default'] if options['max_video_size'][
                                                                                       'default'] <= max_video_size else max_video_size
            options["max_video_size"]["tooltip"] = f"Cannot be more than {max_video_size}MB."
            options['max_video_size']['min'] = 1

        # Get the columns for the select columns option
        if parent_dataset and parent_dataset.get_columns():
            columns = parent_dataset.get_columns()
            options["columns"]["type"] = UserInput.OPTION_MULTI
            options["columns"]["options"] = {v: v for v in columns}

            # Figure out default column
            priority = ["video_url", "video_link", "video", "media_url", "media_link", "media", "final_url", "url", "link", "body"]
            columns.sort(key=lambda col: next((i for i, p in enumerate(priority) if p in col.lower()), len(priority)))
            options["columns"]["default"] = [columns.pop(0)]

        # Allow overriding error limit
        if parent_dataset and parent_dataset.type in cls.mixed_media_dataset_types: 
            # Override is automatic
            pass
        elif config.get("video-downloader.ignore-errors", False):
            # Allow user to choose to ignore "Not a video" errors
            options["ignore_not_video"] = {
                "type": UserInput.OPTION_TOGGLE,
                "help": "Ignore \"Not a video\" limit",
                "default": False,
                "tooltip": "If blocked or links are not videos, continue attempts. Useful for mixed datasets (e.g. Instagram \"media_urls\" where many are images)."
            }

        # these two options are likely to be unwanted on instances with many
        # users, so they are behind an admin config options
        indirect_setting = config.get("video-downloader.allow-indirect", "none")
        if indirect_setting and indirect_setting != "none":
            possible_options = {"none": "No indirect links", "yt_only": "YouTube links"}
            if indirect_setting == "all":
                possible_options["all"] = "Attempt all links"
            options["also_indirect"] = {
                "type": UserInput.OPTION_CHOICE,
                "default": "none",
                "help": "Also attempt to download non-direct videos link?",
                "options": possible_options,
                "tooltip": "4CAT will always download directly linked videos (works with fields like Twitter's \"video\", TikTok's \"video_url\" or Instagram's \"media_url\"), but 4CAT can use YT-DLP to download from YouTube and a number of other video hosting sites (see references)."
            }
            
            options["max_video_res"] = {
                "type": UserInput.OPTION_TEXT,
                "help": "Max video resolution height (use 0 for any)",
                "coerce_type": int,
                "default": 0,
                "min": 0,
                "tooltip": "If 0, any resolution is allowed. Otherwise, only videos with a resolution less than or equal to this height will be downloaded (e.g. videos less than 480p).",
                "requires": "also_indirect!=none"
            }

        if config.get("video-downloader.allow-multiple"):
            options["channel_videos"] = {
                                            "type": UserInput.OPTION_TEXT,
                                            "help": "Download multiple videos per link?",
                                            "default": 0,
                                            "min": 0,
                                            "max": 5,
                                            "requires": "also_indirect!=none",
                                            "tooltip": "If more than 0, links leading to multiple videos will be downloaded (e.g. a YouTube user's channel)"
                                        }
        if config.get('video-downloader.allow-unknown-size', False):
            options["allow_unknown_size"] = {
                "type": UserInput.OPTION_TOGGLE,
                "help": "Allow unknown video sizes",
                "default": False,
                "tooltip": "If True, videos with unknown sizes will be downloaded (size filters still applies if known). Recommend on using if you are not able to download videos otherwise."
            }

        return options

    def process(self):
        """
        This takes a 4CAT results file as input, and downloads video files
        referenced therein according to the processor parameters.
        """
        # Check processor able to run
        if self.source_dataset.num_rows == 0:
            self.dataset.finish_with_error("No data from which to extract video URLs.")
            return

        # Collect URLs
        try:
            urls, _preexisting_fallback_queue = self.collect_video_urls()
        except ProcessorException as e:
            self.dataset.finish_with_error(str(e))
            return

        if _preexisting_fallback_queue:
            num_fallback = len(_preexisting_fallback_queue)
            post_urls = f"{num_fallback} post {'URL' if num_fallback == 1 else 'URLs'}"
            if urls:
                self.dataset.update_status(f"Collected {len(urls)} urls, plus {post_urls} to try with yt-dlp only.")
            else:
                self.dataset.update_status(f"Collected {post_urls} to download with yt-dlp.")
        else:
            self.dataset.update_status('Collected %i urls.' % len(urls))

        vid_lib = MediaArchiveLibrary.collect(self.dataset, self.modules, ["video-downloader"])

        # Prepare staging area for videos and video tracking
        results_path = self.dataset.get_staging_area()
        # Three things write into this folder - videos copied from an earlier
        # archive, direct downloads, and yt-dlp - each naming files its own
        # way. They share one register of names so they cannot overwrite each
        # other's videos.
        self.staging_filenames = UniqueFilenames(results_path)

        # Collect parameters
        also_indirect = self.parameters.get("also_indirect", "none")
        amount = self.parameters.get("amount", 100)
        if amount == 0:  # unlimited
            amount = self.config.get('video-downloader.max', 100)
        
        max_video_size = self.parameters.get("max_video_size", 100)
        max_video_res = self.parameters.get("max_video_res", 0)
        allow_unknown_sizes = self.parameters.get('allow_unknown_size', False)
        ignore_not_video = self.source_dataset.type in self.mixed_media_dataset_types or self.parameters.get("ignore_not_video", False)
        
        # Set up YT-DLP options (for fallback downloads)
        ydl_opts = self._setup_ytdlp_options(results_path, max_video_size, max_video_res, allow_unknown_sizes)

        # Set up download channels
        self.max_videos_per_url = self.parameters.get("channel_videos", 0)
        download_channels = self.max_videos_per_url > 0
        if self.max_videos_per_url == 0:
            self.max_videos_per_url = 1  # Ensure unknown channels only end up with one video downloaded
        # yt-dlp stops after this many videos per URL (one YoutubeDL is used per
        # URL), between videos, so no video is left half-downloaded
        ydl_opts["max_downloads"] = self.max_videos_per_url

        # Initialize counters
        self.downloaded_videos = 0
        self.failed_downloads = 0
        self.copied_videos = 0
        # filename -> key of the earlier dataset it was copied from, so a video
        # that several URLs lead to is copied (and counted) only once
        self.files_copied_from_library = {}
        consecutive_errors = 0
        # not_a_video tracked within direct_results
        self.total_not_a_video = 0
        self.skipped_urls = 0
        self.processed_urls = 0
        last_domains = []
        # count the URLs that are only tried with yt-dlp too; they are added to `urls` further down
        total_urls = len(set(urls) | set(_preexisting_fallback_queue))
        self.total_possible_videos = min(total_urls, amount) if amount != 0 else total_urls
        self.yt_dlp_archive_map = {}

        # Process URLs in three tiers:
        # Tier 1: Check library and copy if available
        # Tier 2: Queue direct downloads
        # Tier 3: Fallback to yt-dlp if needed
        
        # Tier 1: Library check and queue preparation
        direct_download_queue = []
        self.dataset.update_status("Copying existing videos")
        self.add_to_queue(
            url_list=list(urls.keys()), 
            queue=direct_download_queue, 
            url_dict=urls,
            skip_channels=not download_channels,
            copy_if_existing=True,
            existing_video_library=vid_lib, 
            copy_output_path=results_path
            )

        # Seed ytdlp_fallback_queue and update urls dict
        ytdlp_fallback_queue = []
        # Add _preexisting_fallback_queue to main urls dict for tracking (after direct_download_queue created)
        if _preexisting_fallback_queue:
            # Here fallback URLs only exist if provided columns contained no URLs (and a fallback column was provided)
            # Fallback URLs were designed for specific datasources to take advantage of YT-DLPs platform specific extractors (e.g. TikTok)
            urls.update(_preexisting_fallback_queue)
            self.add_to_queue(
                url_list=list(_preexisting_fallback_queue.keys()),
                queue=ytdlp_fallback_queue,
                url_dict=urls,
                skip_channels=not download_channels,
                copy_if_existing=True,
                existing_video_library=vid_lib, 
                copy_output_path=results_path
                )

        # Tier 2: Process direct downloads with proxies
        stop_processing = False
        stop_reason = None
        
        try:
            if direct_download_queue:
                self.dataset.update_status("Downloading videos directly")
                direct_results = self._process_direct_downloads(
                    direct_download_queue, urls, results_path, max_video_size,
                    also_indirect, amount, last_domains, ignore_not_video
                )
                
                self.processed_urls += direct_results["processed"]
                self.failed_downloads += direct_results["failed"]
                # Track not_a_video for logging purposes
                _ = direct_results["not_a_video_consecutive"]  # noqa: F841
                self.total_not_a_video += direct_results["not_a_video_total"]
                consecutive_errors = direct_results["consecutive_errors"]
                ytdlp_fallback_queue.extend(direct_results["ytdlp_queue"])
                stop_processing = direct_results["stop_processing"]
                stop_reason = direct_results["stop_reason"]
                # Note: self.downloaded_videos already updated in real-time during processing

            # Handle stop conditions
            if stop_processing and stop_reason == "limit":
                for url in ytdlp_fallback_queue:
                    urls[url]["error"] = "Max video download limit already reached."
                ytdlp_fallback_queue = []
            elif stop_processing and stop_reason in {"errors", "no-videos"}:
                ytdlp_fallback_queue = []

            # Tier 3: YT-DLP fallback for indirect/complex URLs
            if ytdlp_fallback_queue and not stop_processing:
                self.dataset.update_status("Downloading videos with YT-DLP")
                ytdlp_results = self._process_ytdlp_downloads(
                    ytdlp_fallback_queue, urls, ydl_opts, results_path,
                    amount, also_indirect, consecutive_errors
                )
                
                self.failed_downloads += ytdlp_results["failed"]
                self.processed_urls += ytdlp_results["processed"]
        except ProcessorInterruptedException as e:
            # Interrupted; ensure we save metadata and finish with warning
            self.warning_message = str(e)
        except Exception as e:
            # This ensures dataset is finished_with_warning below in finally block
            # Note: this means that a real error in the code will lead to a finished dataset with a warning, which is not ideal, but ensures that we capture the error message 
            # and any videos downloaded up to that point rather than losing everything. Future improvement could be to distinguish between types of exceptions and only 
            # finish_with_warning for expected exceptions (e.g. max videos downloaded) and finish_with_error for unexpected exceptions (e.g. coding errors).
            self.warning_message = str(e)
            # Re-raise for logging and notification
            raise e
        finally:
            # Save metadata and finish
            self._save_metadata(urls, results_path)
            self._log_statistics(total_urls)
            self._finish_processing(results_path, total_urls)

    def _setup_ytdlp_options(self, results_path, max_video_size, max_video_res, allow_unknown_sizes):
        """
        Set up YT-DLP options for fallback downloads
        
        :param Path results_path: Path to staging area
        :param int max_video_size: Maximum video size in MB
        :param int max_video_res: Maximum video resolution height
        :param bool allow_unknown_sizes: Whether to allow unknown file sizes
        :return dict: YT-DLP options dictionary
        """
        # YT-DLP advanced filter
        def dmi_match_filter(vid_info, *, incomplete):
            """
            Another method for ignoring specific videos.
            https://github.com/yt-dlp/yt-dlp#filter-videos
            """
            if vid_info.get('is_live'):
                raise LiveVideoException("4CAT settings do not allow downloading live videos with this processor")

        ydl_opts = {
            # "logger": self.log,  # This will dump any errors to our logger if desired
            "socket_timeout": 20,
            "download_archive": str(results_path.joinpath("video_archive")),
            "break_on_existing": True,
            "postprocessor_hooks": [self.yt_dlp_post_monitor],
            "progress_hooks": [self.yt_dlp_monitor],
            'match_filter': dmi_match_filter,
        }

        # Configure format filters based on size and resolution limits
        if max_video_size > 0 or max_video_res > 0:
            max_size = str(max_video_size) + "M"
            filesize_filter = f"[filesize<={max_size}]" if max_video_size > 0 else ""
            filesize_approx_filter = f"[filesize_approx<={max_size}]" if max_video_size > 0 else ""
            res_filter = f"[height<={max_video_res}]" if max_video_res > 0 else ""

            # Formats may be combined audio/video or separate streams
            if filesize_filter:
                ydl_opts["format"] = f"{res_filter}{filesize_filter}/bestvideo{res_filter}{filesize_filter}+bestaudio{filesize_filter}/{res_filter}{filesize_approx_filter}/bestvideo{res_filter}{filesize_approx_filter}+bestaudio{filesize_approx_filter}"
            else:
                ydl_opts["format"] = f"{res_filter}/bestvideo{res_filter}+bestaudio"

            if allow_unknown_sizes:
                ydl_opts["format"] += "/best/bestvideo+bestaudio"

            self.dataset.log(f"YT-DLP format filter: {ydl_opts['format']}")

        return ydl_opts

    def add_to_queue(self, url_list, queue, url_dict, skip_channels=False, copy_if_existing=False, existing_video_library=None, copy_output_path=None):
        """
        Add a list of URLs to a provided queue and initizliaze the result in provided URL dictionary.

        If `skip_channels` is `True`, channels in `self.known_channels` will not be added (useful to avoid YT-DLP downloading many/all videos from a channel).
        If `copy_if_existing` is `True`, URL is checked in the `existing_video_library` and, if present/previously downloaded, it is copied instead.

        :param list url_list: List of URLs to add to the queue
        :param list queue: Queue to add URLs to
        :param dict url_dict: Dictionary to update with URL metadata
        :param bool skip_channels: Whether to skip known channels
        :param bool copy_if_existing: Whether to attempt to copy video from previous dataset if URL exists in library
        :param MediaArchiveLibrary existing_video_library: Video library to check for existing videos if `copy_if_existing` is `True`
        :param Path copy_output_path: Path to copy videos to if copied from library
        :return: None
        """
        for url in list(url_list):
            if self.interrupted:
                raise ProcessorInterruptedException("Interrupted while collecting videos.")

            # Try to copy from library
            if copy_if_existing and existing_video_library and copy_output_path:
                copy_result = self._try_copy_from_library(url, url_dict, existing_video_library, copy_output_path)
                if copy_result["copied"]:
                    self.copied_videos += copy_result["count"]
                    self.processed_urls += 1
                    continue
                elif copy_result["skip"]:
                    self.skipped_urls += 1
                    self.total_not_a_video += 1
                    continue

            # Initialize URL metadata
            url_dict[url]["success"] = False

            # Skip known channels if not downloading channels
            if skip_channels and any([sub_url in url for sub_url in self.known_channels]):
                message = 'Skipping known channel: %s' % url
                url_dict[url]['error'] = message
                self.failed_downloads += 1
                self.skipped_urls += 1
                self.dataset.log(message)
                continue

            # Add to provided queue
            queue.append(url)

    def _try_copy_from_library(self, url, urls_dict, vid_lib, results_path):
        """
        Try to copy a video already fetched by a previous downloader run.

        :param str url: URL to check
        :param dict urls_dict: URLs dictionary to update
        :param MediaArchiveLibrary vid_lib: Video library instance
        :param Path results_path: Path to staging area
        :return dict: Result with 'copied', 'count', and 'skip' keys
        """
        result = {"copied": False, "count": 0, "skip": False}

        hit = vid_lib.find(url)
        if hit is None:
            return result

        if hit.is_success and self._channel_has_more_videos(hit) \
                and self._should_use_yt_dlp(url, self.parameters.get("also_indirect", "none")):
            # a previous run stopped at its limit of videos for this URL, and
            # this run allows more; download the URL again instead
            self.dataset.log(f"Previously downloaded {len(hit.entries):,} video(s) of a channel or playlist with more; "
                             f"this run allows {self.max_videos_per_url:,} per link, so downloading again: {url}")
        elif hit.is_success:
            # copy the previously downloaded file(s) instead of re-fetching, but
            # no more than this run allows per URL
            self._limit_to_videos_per_url(hit, url)
            try:
                self.dataset.log(f"Copying previously downloaded video for url: {url}")
                num_copied = self.copy_previous_video(hit, results_path)
                # keep this run's post_ids; fill in the download outcome
                urls_dict[url].update(self._copied_url_fields(hit))
                self.dataset.update_status("Copied previously downloaded video to current dataset.")
                result["copied"] = True
                result["count"] = num_copied
            except FailedToCopy as e:
                self.dataset.log(f"{str(e)}; attempting to download again")
        elif "not_a_video" in hit.reasons:
            # a previous run established this URL is not a video, so normally
            # don't retry. But that conclusion only holds for the kinds of URL
            # that run was allowed to hand to yt-dlp: if this run is allowed
            # more, the URL deserves another try.
            if self._widens_indirect_downloads(hit):
                self.dataset.log(f"Previously identified as not a video, but this run allows yt-dlp more "
                                 f"URLs than the run that decided that; trying again: {url}")
            else:
                urls_dict[url]["success"] = False
                urls_dict[url]["reason"] = "not_a_video"
                self.dataset.log(f"Skipping; previously identified url as not a video: {url}")
                result["skip"] = True

        return result

    # How much of the web yt-dlp is allowed to be pointed at, least to most.
    # A run can only reach URLs a lower setting would have skipped.
    INDIRECT_DOWNLOAD_LEVELS = {"none": 0, "yt_only": 1, "all": 2}

    def _widens_indirect_downloads(self, hit):
        """
        Does this run allow yt-dlp more URLs than every run that decided this URL
        was not a video?

        The datasets those runs produced store the parameters they ran with, so
        their settings are read back from there rather than from the archive's
        metadata. A dataset created before this setting existed reads as the
        lowest level, so it is retried rather than wrongly skipped.

        :param MediaLibraryHit hit:  failure hit for the URL
        :return bool:  True if this run is more permissive than all of them
        """
        levels = self.INDIRECT_DOWNLOAD_LEVELS
        current = levels.get(self.parameters.get("also_indirect", "none"), 0)
        previous = max(
            (levels.get(dataset.parameters.get("also_indirect", "none"), 0)
             for dataset in hit.datasets_for_reason("not_a_video")),
            default=0
        )
        return current > previous

    @staticmethod
    def _playlist_position(item):
        """
        Where a video was in the channel or playlist it was downloaded from

        yt-dlp records this as `playlist_index`; videos without it (e.g. not
        from a playlist) sort last, in the order they were recorded.

        :param dict item:  Metadata entry of the video
        :return int|float:
        """
        try:
            return int((item.get("extra") or {}).get("playlist_index"))
        except (TypeError, ValueError):
            return float("inf")

    @staticmethod
    def _playlist_size(extra):
        """
        How many videos yt-dlp said the channel or playlist holds

        It records this as `playlist_count` and, for some extractors, as
        `n_entries`, and writes a null for either when it does not know. A
        count of zero is a count, so the two cannot be chosen between with
        `or`.

        :param dict extra:  Per-file data of a metadata entry
        :return int|None:  Number of videos, or None if yt-dlp did not know
        """
        for field in ("playlist_count", "n_entries"):
            size = extra.get(field)
            if size is None:
                continue
            try:
                return int(size)
            except (TypeError, ValueError):
                # not a number; the other field may still be usable
                continue
        return None

    def _channel_has_more_videos(self, hit):
        """
        Could this run get more videos from a URL than a previous run did?

        A previous run may have stopped at its limit of videos per URL, e.g.
        one video of a channel. yt-dlp records which channel or playlist a
        video came from and how many videos it holds; if it holds more than
        were downloaded, and this run allows more, the URL is worth
        downloading again. Where yt-dlp did not know how many videos the
        playlist holds, the previous run counts as stopped if it got as many
        videos as its own limit allowed.

        :param MediaLibraryHit hit:  Successful library hit for the URL
        :return bool:
        """
        downloaded = len(hit.entries)
        if self.max_videos_per_url <= downloaded:
            return False

        # a file can be recorded for more than one URL, so these entries do not
        # all have to come from the same playlist. Take the largest size any of
        # them reports: that is the most videos this URL is known to lead to,
        # and guessing high only costs a download that could have been a copy.
        from_a_playlist = False
        available = None
        for _, item in hit.entries:
            extra = item.get("extra") or {}
            if not any(field in extra for field in ("playlist_count", "n_entries", "playlist_index")):
                # not from a channel or playlist
                continue
            from_a_playlist = True
            size = self._playlist_size(extra)
            if size is not None:
                available = size if available is None else max(available, size)

        if not from_a_playlist:
            return False
        if available is not None:
            return available > downloaded

        # playlist of unknown size: did the previous run reach its limit?
        previous_dataset = hit.metadata.dataset if hit.metadata else None
        if previous_dataset is None:
            return False
        try:
            previous_limit = max(1, int(previous_dataset.parameters.get("channel_videos") or 0))
        except (TypeError, ValueError):
            return False
        return downloaded >= previous_limit

    def _limit_to_videos_per_url(self, hit, url):
        """
        Copy no more videos of a URL than this run allows

        A previous run may have been allowed more videos per URL. Keep the
        first ones, in the order of the channel or playlist they came from.

        :param MediaLibraryHit hit:  Successful library hit; its entries are
          shortened in place
        :param str url:  The URL, for the log
        """
        if len(hit.entries) <= self.max_videos_per_url:
            return

        self.dataset.log(f"Copying {self.max_videos_per_url:,} of {len(hit.entries):,} previously downloaded videos, "
                         f"as this run allows {self.max_videos_per_url:,} per link: {url}")
        hit.entries = sorted(hit.entries, key=lambda entry: self._playlist_position(entry[1]))[:self.max_videos_per_url]

    @staticmethod
    def _copied_url_fields(hit):
        """
        Build the `urls_dict` fields for a URL whose file(s) were copied from
        a previous archive, from a successful `MediaLibraryHit`.
        """
        files = []
        downloader = None
        for filename, item in hit.entries:
            extra = dict(item.get("extra") or {})
            # `downloader` lived at URL level in the working dict, not per file
            downloader = downloader or extra.pop("downloader", None)
            # the earlier archive's other URLs came from the posts of its own
            # dataset; this archive records the URLs of this dataset's posts
            extra.pop("other_urls", None)
            files.append({"filename": filename, "success": True, "metadata": extra})
        fields = {"success": True, "files": files}
        if downloader:
            fields["downloader"] = downloader
        return fields

    def _process_direct_downloads(self, url_list, urls_dict, results_path, max_video_size,
                                   also_indirect, amount, last_domains, ignore_not_video):
        """
        Process direct downloads using proxied requests
        
        :param list url_list: List of URLs to download directly
        :param dict urls_dict: URLs dictionary to update
        :param Path results_path: Path to staging area
        :param int max_video_size: Maximum video size in MB
        :param str also_indirect: Whether to use yt-dlp for indirect links
        :param int amount: Maximum number of videos to download
        :param list last_domains: List of last domains processed
        :param bool ignore_not_video: Whether to ignore "not a video" errors
        :return dict: Results dictionary with counters and queues
        """
        results = {
            "processed": 0,
            "failed": 0,
            "not_a_video_consecutive": 0,
            "not_a_video_total": 0,
            "consecutive_errors": 0,
            "ytdlp_queue": [],
            "stop_processing": False,
            "stop_reason": None
        }
        
        direct_requests = [{"original_url": url, "request_url": self._normalize_direct_url(url)} for url in url_list]
        request_urls = [entry["request_url"] for entry in direct_requests]
        task_iter = iter(direct_requests)
        processed_count = 0
        
        try:
            for _, response in self.iterate_proxied_requests(
                request_urls,
                preserve_order=True,
                headers={"User-Agent": self.DIRECT_DOWNLOAD_UA, **self.source_dataset.get_media_request_headers()},
                stream=True,
                timeout=20,
            ):
                task = next(task_iter)
                processed_count += 1
                url = task["original_url"]
                
                if self.interrupted:
                    self.flush_proxied_requests()
                    raise ProcessorInterruptedException("Interrupted while downloading videos.")

                domain = urlparse(url).netloc
                last_domains = last_domains[-4:] + [domain]

                # Process the response
                download_result = self._handle_direct_download_response(
                    url, response, urls_dict, results_path, max_video_size, also_indirect
                )
                
                # Update counters based on result
                stop_action = None
                stop_reason = None
                if download_result["success"]:
                    results["processed"] += 1
                    results["not_a_video_consecutive"] = 0
                    results["consecutive_errors"] = 0
                    # Update downloaded count immediately for accurate limit checking
                    num_files = len(urls_dict[url].get("files", []))
                    self.downloaded_videos += num_files
                    self._update_download_status()
                elif download_result["fallback_to_ytdlp"]:
                    # Check for fallback, used when normal URL fails
                    _ytdlp_fallback_url = urls_dict[url].get("_ytdlp_fallback_url")
                    if _ytdlp_fallback_url:
                        # Add fallout URL to urls_dict and append to queue
                        urls_dict[_ytdlp_fallback_url] = copy.deepcopy(urls_dict[url])
                        results["ytdlp_queue"].append(_ytdlp_fallback_url)
                    else:
                        results["ytdlp_queue"].append(url)
                elif download_result["not_a_video"]:
                    results["processed"] += 1
                    results["not_a_video_consecutive"] += 1
                    results["not_a_video_total"] += 1
                    stop_action = self._handle_non_video_stop(
                        results["not_a_video_consecutive"], domain, last_domains, ignore_not_video
                    )
                    stop_reason = "no-videos"
                elif download_result["error"]:
                    results["processed"] += 1
                    results["failed"] += 1
                    # timeouts and refusals suggest the website is not letting us download (anymore)
                    if download_result["timeout"] or download_result["denied"]:
                        results["consecutive_errors"] += 1
                        # the non-direct videos setting plays no part in direct downloads, so the message should
                        # not suggest changing it
                        stop_action = self._handle_consecutive_error_stop(results["consecutive_errors"])
                        stop_reason = "errors"
                
                # Check stop conditions
                if stop_action:
                    self.flush_proxied_requests()
                    results["stop_processing"] = True
                    results["stop_reason"] = stop_reason
                    break
                    
                # Check download limit (counter already updated above)
                if download_result["success"] and amount != 0:
                    if self.downloaded_videos >= amount:
                        results["stop_processing"] = True
                        results["stop_reason"] = "limit"
                        break

        except ProcessorInterruptedException:
            self.flush_proxied_requests()
            raise
        finally:
            if results["stop_processing"]:
                self.flush_proxied_requests()
                # Mark remaining URLs with appropriate error
                for pending in direct_requests[processed_count:]:
                    pending_url = pending["original_url"]
                    if results["stop_reason"] == "limit":
                        urls_dict[pending_url]["error"] = "Max video download limit already reached."

        return results

    def _handle_direct_download_response(self, url, response, urls_dict, results_path, max_video_size, also_indirect):
        """
        Handle a single direct download response
        
        :param str url: URL being processed
        :param response: Response object from proxied request
        :param dict urls_dict: URLs dictionary to update
        :param Path results_path: Path to staging area
        :param int max_video_size: Maximum video size in MB
        :param str also_indirect: Whether to use yt-dlp for indirect links
        :return dict: Result dictionary with success, error, fallback flags
        """
        result = {
            "success": False,
            "error": False,
            "not_a_video": False,
            "fallback_to_ytdlp": False,
            "timeout": False,
            "denied": False,
        }
        
        self.videos_downloaded_from_url = set()

        try:
            if isinstance(response, FailedProxiedRequest):
                error_context = response.context
                self.dataset.log(f"Request Error: {error_context}")
                urls_dict[url]["error"] = str(error_context)
                result["error"] = True
                result["timeout"] = isinstance(error_context, requests.exceptions.Timeout)
                return result

            filename, proxy_used = self._write_direct_response(url, response, results_path, max_video_size)
            urls_dict[url]["downloader"] = "direct_link"
            urls_dict[url]["files"] = [{
                "filename": filename,
                "metadata": {"proxy": proxy_used} if proxy_used else {},
                "success": True
            }]
            urls_dict[url]["success"] = True
            result["success"] = True
            self.videos_downloaded_from_url.add(filename)
            
        except VideoStreamUnavailable as e:
            if self._should_use_yt_dlp(url, also_indirect):
                self.dataset.log(f"{e}; trying again with yt-dlp")
                result["fallback_to_ytdlp"] = True
            elif isinstance(e, DownloadDenied):
                # the link may well lead to a video, but the website would not hand it over (e.g. because the link
                # has expired or we are being blocked), so this is a failed download rather than "not a video"; it
                # can be tried again later
                self.dataset.log(f"Request Error: {str(e)}")
                urls_dict[url]["error"] = str(e)
                result["error"] = True
                result["denied"] = True
            else:
                self.dataset.log(f"NotVideoLinkError: {str(e)}")
                urls_dict[url]["error"] = str(e)
                urls_dict[url]["reason"] = "not_a_video"
                result["not_a_video"] = True
                    
        except NotAVideo as e:
            self.dataset.log(f"Request Error: {str(e)}")
            urls_dict[url]["error"] = str(e)
            urls_dict[url]["reason"] = "not_a_video"
            result["not_a_video"] = True
                
        except (FilesizeException, FailedDownload) as e:
            self.dataset.log(f"Request Error: {str(e)}")
            urls_dict[url]["error"] = str(e)
            result["error"] = True
            
        except requests.exceptions.Timeout as e:
            self.dataset.log(f"Request Error: {str(e)}")
            urls_dict[url]["error"] = str(e)
            result["error"] = True
            result["timeout"] = True
            
        except (requests.exceptions.SSLError, requests.exceptions.ConnectionError, 
                requests.exceptions.TooManyRedirects) as e:
            self.dataset.log(f"Request Error: {str(e)}")
            urls_dict[url]["error"] = str(e)
            if not isinstance(e, requests.exceptions.TooManyRedirects):
                result["error"] = True
                
        finally:
            if hasattr(response, "close") and callable(response.close):
                try:
                    response.close()
                except Exception:
                    pass

        return result

    def _process_ytdlp_downloads(self, url_list, urls_dict, ydl_opts, results_path,
                                  amount, also_indirect, consecutive_errors):
        """
        Process downloads using YT-DLP fallback

        :param list url_list: List of URLs to download with YT-DLP
        :param dict urls_dict: URLs dictionary to update
        :param dict ydl_opts: YT-DLP options
        :param Path results_path: Path to staging area
        :param int amount: Maximum number of videos to download
        :param str also_indirect: Whether indirect downloads are allowed
        :param int consecutive_errors: Current consecutive error count
        :return dict: Results dictionary with counters
        """
        results = {
            "processed": 0,
            "failed": 0,
        }
        
        # yt-dlp borrows its proxies from the same pool as the direct
        # downloads; read the proxy settings again, in case they were changed
        self.manager.proxy_delegator.refresh_settings(self.config)

        for url in url_list:
            if self.interrupted:
                raise ProcessorInterruptedException("Interrupted while downloading videos.")
                
            # Check download limit
            if amount != 0 and self.downloaded_videos >= amount:
                urls_dict[url]["error"] = "Max video download limit already reached."
                continue

            self.videos_downloaded_from_url = set()
            # the slug is cut to 100 characters, so two long URLs can share
            # it; and `autonumber` restarts per URL because a YoutubeDL is made
            # per URL, so it cannot tell them apart either
            url_slug = self.staging_filenames.reserve(re.sub(r"[^0-9a-z]+", "_", url.lower())[:100])
            ydl_opts["outtmpl"] = str(results_path) + '/' + url_slug + '_%(autonumber)s.%(ext)s'
            
            try:
                ytdlp_result = self._download_single_ytdlp(url, ydl_opts, urls_dict)
            except NoProxiesAvailableError as e:
                # this will not change for the next links, so stop here
                urls_dict[url]["error"] = str(e)
                self.dataset.log(str(e))
                self.warning_message = f"Downloaded {self.downloaded_videos} videos. Stopped downloading with " \
                                       f"yt-dlp, because no proxy could be used for it."
                self.dataset.update_status(self.warning_message)
                break

            results["processed"] += 1
            
            if ytdlp_result["success"]:
                consecutive_errors = 0
                urls_dict[url]["success"] = True
                num_files = len(urls_dict[url].get("files", []))
                self.downloaded_videos += num_files
                self._update_download_status()
            else:
                # the reason, if yt-dlp gave one, is logged where it happened; this makes each failure explicit
                self.dataset.log(f"Could not download {url} with yt-dlp")
                results["failed"] += 1
                if ytdlp_result["site_error"]:
                    consecutive_errors += 1
                    if self._handle_consecutive_error_stop(consecutive_errors, also_indirect):
                        break

        return results

    def _download_single_ytdlp(self, url, ydl_opts, urls_dict):
        """
        Download a single URL using YT-DLP, through one of 4CAT's proxies

        yt-dlp makes its own requests, so it cannot go through 4CAT's queue of
        proxied requests. Instead it borrows one proxy from the same pool for
        the whole download. The page, the video file and anything ffmpeg
        downloads for it then all come from the same address, and the pool's
        limit per website still applies. Only http:// proxies are used: when
        ffmpeg does the downloading (e.g. for some streams), it ignores other
        kinds of proxy and connects directly.

        :param str url: URL to download
        :param dict ydl_opts: YT-DLP options
        :param dict urls_dict: URLs dictionary to update
        :return dict: Result dictionary with a `success` flag, and a `site_error` flag for failures that suggest the
        website is not letting us download
        """
        with self.manager.proxy_delegator.borrow_proxy(url, only_schemes=("http://",),
                                                       on_wait=self._stop_if_interrupted) as proxy:
            ydl_opts = dict(ydl_opts)
            if proxy != DelegatedRequestHandler.PROXY_LOCALHOST:
                ydl_opts["proxy"] = proxy
            self.ytdlp_proxy = remove_proxy_credentials(proxy)

            return self._run_ytdlp(url, ydl_opts, urls_dict)

    def _stop_if_interrupted(self):
        """
        Stop if the processor was interrupted, e.g. while waiting for a proxy
        """
        if self.interrupted:
            raise ProcessorInterruptedException("Interrupted while downloading videos.")

    def _run_ytdlp(self, url, ydl_opts, urls_dict):
        """
        Download a single URL using YT-DLP, with the given options

        :param str url: URL to download
        :param dict ydl_opts: YT-DLP options
        :param dict urls_dict: URLs dictionary to update
        :return dict: Result dictionary with a `success` flag, and a `site_error` flag for failures that suggest the
        website is not letting us download
        """
        result = {"success": False, "site_error": False}
        
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            self.url_files = {}
            self.last_dl_status = {}
            self.last_post_process_status = {}
            self.dataset.update_status(f"Downloading {self.downloaded_videos + 1}/{self.total_possible_videos} via yt-dlp: {url}")
            
            try:
                ydl.extract_info(url)
                
            except MaxDownloadsReached:
                self.dataset.log("Max videos for URL reached.")
                
            except ExistingVideoReached:
                self.dataset.log(f"Already downloaded video associated with: {url}")
                # Try to retrieve info about the existing video
                try:
                    info_opts = {"socket_timeout": 30}
                    if "proxy" in ydl_opts:
                        info_opts["proxy"] = ydl_opts["proxy"]
                    with yt_dlp.YoutubeDL(info_opts) as ydl2:
                        info2 = ydl2.extract_info(url, download=False)
                        if info2:
                            archive_key = info2.get('extractor') + info2.get('id')
                            if archive_key in self.yt_dlp_archive_map:
                                self.url_files[info2.get('_filename', {})] = self.yt_dlp_archive_map[archive_key]
                            else:
                                # yt-dlp's own archive file says this video was already downloaded,
                                # but we have no record of which file that was (e.g. the earlier
                                # download failed during post-processing after yt-dlp logged it as done)
                                message = f"Video already downloaded according to yt-dlp, but the downloaded file could not be found for: {url}"
                                urls_dict[url]['error'] = message
                                self.dataset.log(message)
                                self.log.warning(f"{message} ({self.dataset.key})")
                except Exception as e:
                    self.dataset.log(f"Error retrieving existing video info: {str(e)}")
                    
            except (DownloadError, LiveVideoException) as e:
                error_str = str(e)
                if "Requested format is not available" in error_str:
                    message = "No format available for video (check max size/resolution settings and try again)"
                elif "Unable to download webpage: The read operation timed out" in error_str:
                    message = f'DownloadError: {error_str}'
                elif "Sign in to confirm you're not a bot." in error_str:
                    message = f'Sign in required: {error_str}'
                elif "HTTP Error 429: Too Many Requests" in error_str:
                    message = f'Too Many Requests: {error_str}'
                else:
                    message = f'DownloadError: {error_str}'
                    
                urls_dict[url]['error'] = message
                self.dataset.log(message)
                # a format that is not available or a live video is down to the 4CAT settings, not the website
                result["site_error"] = not isinstance(e, LiveVideoException) and "Requested format is not available" not in error_str
                return result
                
            except Exception as e:
                self.dataset.log(f"YT-DLP raised unexpected error: {str(e)}")
                urls_dict[url]['error'] = f"YT-DLP raised unexpected error: {str(e)}"
                return result

        # Store results
        urls_dict[url]["downloader"] = "yt_dlp"
        urls_dict[url]['files'] = list(self.url_files.values())

        # Check if download was successful
        if self.last_dl_status.get('status') == 'finished' and self.last_post_process_status.get('status') == 'finished':
            result["success"] = True
            
        return result

    def _save_metadata(self, urls_dict, results_path):
        """Save metadata to .metadata.json in the staging area."""
        self.dataset.update_status("Updating and saving metadata")
        # A preset may run this downloader on a stand-in dataset it built itself.
        # Where that stand-in carries the original items' IDs, the preset names
        # the original dataset here, so the metadata credits the dataset a
        # researcher would recognise instead of the stand-in.
        from_dataset = self.parameters.get("_from_dataset") or self.source_dataset.key
        metadata = self.dataset.new_media_metadata(
            processor_type=self.type, from_dataset=from_dataset
        )
        for url, data in urls_dict.items():
            data = sets_to_lists(data)
            post_ids = list(data.get("post_ids", []))
            files = data.get("files") or []
            had_successful_file = False
            for file in files:
                if not isinstance(file, dict):
                    continue
                filename = file.get("filename")
                if not filename or not file.get("success", True):
                    continue
                extra = dict(file.get("metadata") or {})
                if data.get("downloader"):
                    extra["downloader"] = data["downloader"]
                # merge=True: one file can belong to several URLs, e.g. when
                # yt-dlp recognises a video it already downloaded for an earlier
                # URL, or the same video appears twice in a playlist. Every URL's
                # posts must stay connected to the file; the URLs after the first
                # are listed in the file's extra["other_urls"].
                metadata.add_item(filename, post_ids=post_ids, url=url,
                                  extra=extra, merge=True)
                had_successful_file = True

            if not had_successful_file:
                metadata.add_failure(
                    post_ids=post_ids,
                    reason=data.get("reason") or "error",
                    reason_description=data.get("error", "") or "",
                    url=url,
                )

        metadata.write(results_path)

    def _log_statistics(self, total_urls):
        """Log comprehensive download statistics"""
        self.dataset.log("=" * 60)
        self.dataset.log("VIDEO DOWNLOAD SUMMARY")
        self.dataset.log(f"Total URLs collected: {total_urls}")
        self.dataset.log(f"URLs processed (download attempted or copied): {self.processed_urls}")
        self.dataset.log(f"URLs skipped (previously failed, max limit, known channels): {self.skipped_urls}")
        self.dataset.log(f"URLs not reviewed: {total_urls - self.processed_urls - self.skipped_urls}")
        self.dataset.log(f"Videos successfully downloaded (new): {self.downloaded_videos}")
        self.dataset.log(f"Videos copied from previous downloads: {self.copied_videos}")
        self.dataset.log(f"Total videos in dataset: {self.downloaded_videos + self.copied_videos}")
        self.dataset.log(f"Download failures: {self.failed_downloads}")
        self.dataset.log(f"Not a video (URLs that don't lead to videos): {self.total_not_a_video}")
        self.dataset.log(f"URL review rate: {self.processed_urls}/{total_urls} ({100*self.processed_urls/total_urls if total_urls > 0 else 0:.1f}%)")
        self.dataset.log(f"Success rate (of processed URLs): {(self.downloaded_videos + self.copied_videos)}/{self.processed_urls} ({100*(self.downloaded_videos + self.copied_videos)/self.processed_urls if self.processed_urls > 0 else 0:.1f}%)")
        self.dataset.log("=" * 60)

    def _remove_unfinished_downloads(self, results_path):
        """
        Remove the files yt-dlp leaves behind for downloads that did not finish

        yt-dlp downloads to a `.part` file (or `.part-Frag` pieces, with a
        `.ytdl` file to resume from) and only gives it its real name once the
        download is complete. If a download breaks off, these stay behind;
        they are not videos, so they should not end up in the archive.

        :param Path results_path:  Staging area with the downloaded files
        :return list:  Names of the removed files
        """
        unfinished = [file for file in results_path.iterdir() if file.is_file() and (
            file.name.endswith((".part", ".ytdl")) or ".part-Frag" in file.name)]

        for file in unfinished:
            file.unlink()

        if unfinished:
            self.dataset.log(f"Removed {len(unfinished):,} file(s) of downloads that did not finish: "
                             f"{', '.join(sorted(file.name for file in unfinished))}")

        return [file.name for file in unfinished]

    def _finish_processing(self, results_path, total_urls):
        """Finish processing and create result archive"""
        self._remove_unfinished_downloads(results_path)
        self.dataset.update_status("Writing downloaded videos to zip archive")
        # videos copied from earlier downloads are in the archive too
        num_videos = self.downloaded_videos + self.copied_videos
        self.write_archive_and_finish(results_path, num_videos, finish=False)

        status_msg = f"Downloaded {self.downloaded_videos} videos"
        if self.copied_videos > 0:
            status_msg += f"; {self.copied_videos} videos copied from previous downloads"
        if self.failed_downloads > 0:
            status_msg += f"; {self.failed_downloads} downloads failed"
        if self.total_not_a_video > 0:
            status_msg += f"; {self.total_not_a_video} URLs were not videos"
        if self.processed_urls > 0:
            status_msg += f"; Processed {self.processed_urls} URLs of {total_urls}"
        
        if self.warning_message:
            self.dataset.update_status(status_msg)
            self.dataset.finish_with_warning(num_videos, f"Incomplete: {self.warning_message}")
        else:
            self.dataset.update_status(status_msg, is_final=True)
            self.dataset.finish(num_videos)

    def yt_dlp_monitor(self, d):
        """Can be used to gather information from yt-dlp while downloading"""
        self.last_dl_status = d
        if self.interrupted:
            raise ProcessorInterruptedException("Interrupted while downloading videos.")

    def yt_dlp_post_monitor(self, d):
        """Can be used to gather information from yt-dlp while post processing the downloads"""
        self.last_post_process_status = d
        if d['status'] == 'finished':
            info_dict = d.get('info_dict', {})
            self.videos_downloaded_from_url.add(info_dict.get('_filename', {}))
            file = {
                "filename": Path(info_dict.get('_filename')).name,
                # which proxy was used, without its username and password
                "metadata": {**info_dict, "proxy": self.ytdlp_proxy} if self.ytdlp_proxy else info_dict,
                "success": True
            }
            self.url_files[info_dict.get('_filename', {})] = file
            # yt-dlp named this itself, so claim it before anything else does
            self.staging_filenames.claim(file["filename"])

            # Record this in the archive map immediately, so a later video that yt-dlp recognises
            # as already-downloaded can still be matched to the file that was written for it,
            # even if this download goes on to fail during post-processing.
            archive_key = info_dict.get('extractor', '') + info_dict.get('id', '')
            if archive_key and self.yt_dlp_archive_map is not None:
                self.yt_dlp_archive_map[archive_key] = file
        if self.interrupted:
            raise ProcessorInterruptedException("Interrupted while downloading videos.")

    def _normalize_direct_url(self, url):
        """Normalize URL for direct download"""
        cleaned = (url or "").strip()
        if cleaned.startswith("//"):
            cleaned = f"https:{cleaned}"
        parsed = urlparse(cleaned)
        if not parsed.scheme:
            cleaned = f"https://{cleaned.lstrip(' :/')}"
        return cleaned

    def _write_direct_response(self, original_url, response, results_path, max_video_size):
        """Write direct download response to file"""
        try:
            max_video_size = int(max_video_size)
        except (TypeError, ValueError):
            max_video_size = 0
            
        if response.status_code == 403:
            raise DownloadDenied(f"Website denied download request (Code 403): {original_url}")
        elif 400 <= response.status_code < 500:
            raise FailedDownload(f"Website denied download request (Code {response.status_code} / Reason {response.reason}): {original_url}")
        if response.status_code != 200:
            raise FailedDownload(f"Unable to obtain URL (Code {response.status_code} / Reason {response.reason}): {original_url}")

        content_type = response.headers.get("Content-Type")
        if not content_type:
            raise VideoStreamUnavailable(f"Unable to verify video; no Content-Type provided: {original_url}")
            
        lowered_type = content_type.lower()
        if "image" in lowered_type:
            raise NotAVideo(f"Not a Video ({content_type}): {original_url}")
        if "video" not in lowered_type:
            raise VideoStreamUnavailable(f"Does not appear to be a direct to video link: {original_url}; Content-Type: {content_type}")

        extension = content_type.split(";")[0].split("/")[-1]
        if extension not in ["mp4", "mp3"]:
            self.dataset.log(f"DEBUG: Odd extension type {extension}; Notify 4CAT maintainers if video. Content-Type for url {original_url}: {content_type}")

        unique_filename = self.staging_filenames.reserve_for_url(original_url, default_ext="." + extension)
        save_location = results_path.joinpath(unique_filename)

        if max_video_size != 0:
            content_length = response.headers.get("Content-Length")
            if content_length:
                try:
                    if int(content_length) > (max_video_size * 1000000):
                        raise FilesizeException(f"Video size {content_length} larger than maximum allowed per 4CAT")
                except ValueError:
                    pass
            elif not self.config.get("video-downloader.allow-unknown-size", False):
                raise FilesizeException("Video size unknown; not allowed to download per 4CAT settings")

        original_url_str = original_url if len(original_url) < 100 else original_url[:97] + "..."
        self.dataset.update_status(f"Downloading {self.downloaded_videos + 1}/{self.total_possible_videos} via requests: {original_url_str}")
        
        bytes_written = 0
        max_bytes = max_video_size * 1000000 if max_video_size else 0
        
        with save_location.open("wb") as outfile:
            try:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if not chunk:
                        continue
                    outfile.write(chunk)
                    bytes_written += len(chunk)
                    if max_bytes and bytes_written > max_bytes:
                        raise FilesizeException("Video size larger than maximum allowed per 4CAT")
            except FilesizeException:
                outfile.close()
                save_location.unlink(missing_ok=True)
                raise
            except requests.exceptions.ChunkedEncodingError as e:
                outfile.close()
                save_location.unlink(missing_ok=True)
                raise FailedDownload(f"Failed to complete download: {e}")
            except Exception:
                outfile.close()
                save_location.unlink(missing_ok=True)
                raise
                
        return save_location.name, getattr(response, "_4cat_proxy", None)

    def _should_use_yt_dlp(self, url, also_indirect):
        """Determine if YT-DLP should be used for this URL"""
        if also_indirect == "all":
            return True
        if also_indirect == "yt_only":
            netloc = urlparse(url).netloc.lower()
            return netloc == 'youtu.be' or netloc == 'youtube.com' or netloc.endswith('.youtube.com')
        return False

    def _handle_non_video_stop(self, not_a_video, domain, last_domains, ignore_not_video=False):
        """Handle stopping condition for too many non-video URLs"""
        if ignore_not_video:
            return None
        if not_a_video < 10:
            return None
        if last_domains.count(domain) < 5:
            return None
            
        allow_indirect = self.config.get('video-downloader.allow-indirect')
        message = "Too many consecutive non-video URLs encountered; " + (
            "try again with Non-direct videos option selected" if allow_indirect else "try extracting URLs and filtering dataset first"
        )
        self.warning_message = message
        self.dataset.update_status(message)
        return message 

    def _handle_consecutive_error_stop(self, consecutive_errors, also_indirect="none"):
        """Handle stopping condition for too many consecutive errors"""
        if consecutive_errors < 5:
            return None
            
        # in a preset (e.g. for Weibo) or a downloader for one platform (e.g. TikTok), the non-direct videos setting
        # is not the user's to change
        if also_indirect != "none" and self.user_chooses_yt_dlp and not self.is_running_in_preset:
            message = f"Downloaded {self.downloaded_videos} videos. Errors {consecutive_errors} consecutive times; try deselecting the non-direct videos setting"
        else:
            message = f"Downloaded {self.downloaded_videos} videos. Errors {consecutive_errors} consecutive times; check logs to ensure video URLs are working links and you are not being blocked."
        self.warning_message = message
        self.dataset.update_status(message)
        return message 

    def _update_download_status(self):
        """Update download progress status"""
        status = f"Downloaded {self.downloaded_videos}/{self.total_possible_videos} videos"
        self.dataset.update_status(status)
        
        if self.total_possible_videos:
            progress = min(1, self.downloaded_videos / self.total_possible_videos)
            self.dataset.update_progress(progress)

    def collect_video_urls(self, *args, **kwargs):
        """Collect video URLs from the source dataset"""
        urls = {}
        
        # Fallback URLs; if a URL failed, this URL can be used as a backup
        _fallback_urls = {}
        _fallback_column = self.parameters.get("_ytdlp_fallback_column", None)
        # Whether items without a video link are tried with yt-dlp, using their fallback URL. That is right when every
        # item has a video (e.g. TikTok, once its image posts are left out), but not when an item without a video link
        # simply has no video (e.g. Weibo)
        _fallback_without_video_link = self.parameters.get("_ytdlp_fallback_without_video_link", True)

        columns = self.parameters.get("columns")
        if type(columns) is str:
            columns = [columns]

        if not columns:
            raise ProcessorException("No columns selected; cannot collect video urls.")

        self.dataset.update_status("Reading source file")
        for index, post in enumerate(self.source_dataset.iterate_items(self)):
            if self.interrupted:
                raise ProcessorInterruptedException("Interrupted while collecting video URLs.")
            item_urls = set()
            if index + 1 % 250 == 0:
                self.dataset.update_status(f"Extracting video links from item {index + 1}/{self.source_dataset.num_rows}")

            def _parse_and_collect_video_urls(value):
                if not value:
                    return set(), False
                if value is not str:
                    value = str(value)
                video_links = self.identify_video_urls_in_string(value)
                return set(video_links), bool(video_links)

            # Fallback URLs should be *known* single (post) URL columns, but may be blank. Use the URL as it is:
            # searching the value for URLs, as for the other columns, can cut a URL short (e.g. at a dot in a
            # TikTok username, so that only the profile URL is left)
            _fallback_value = post.get(_fallback_column, None)
            _fallback_url_links = [
                link for link in split_urls(str(_fallback_value)) if link.startswith(("http://", "https://"))
            ] if _fallback_value else []
            has_fallback_links = bool(_fallback_url_links)
            fallback_url = _fallback_url_links[0] if _fallback_url_links else None

            for column in columns:
                value = post.get(column)
                video_links, has_links = _parse_and_collect_video_urls(value)
                
                if has_links:
                    item_urls |= set(video_links)
            
            if item_urls:
                # Main queue (with possible fallback URL attached)
                for item_url in item_urls:
                    if item_url not in urls:
                        urls[item_url] = {
                            'post_ids': {post.get('id')},
                            "_ytdlp_fallback_url": fallback_url
                            }
                    else:
                        urls[item_url]['post_ids'].add(post.get('id'))
            elif has_fallback_links and _fallback_without_video_link:
                # Fallback queue only; no video URLs found in main columns, but fallback column has a URL that can be used
                if fallback_url not in urls:
                    _fallback_urls[fallback_url] = {
                        'post_ids': {post.get('id')},
                        "_ytdlp_fallback_url": fallback_url # Not currently used as _fallback_urls are currently only added to YT-DLP queue
                        }
                else:
                    _fallback_urls[fallback_url]['post_ids'].add(post.get('id'))

        if not urls and not _fallback_urls:
            raise ProcessorException("No video urls identified in provided data.")
        return urls, _fallback_urls

    def identify_video_urls_in_string(self, text):
        """Search string of text for URLs that may contain video links"""
        return urls_in_text(text)

    def copy_previous_video(self, hit, staging_area):
        """
        Copy the file(s) of a previously downloaded video into the current
        staging area.

        Several URLs can lead to the same earlier file (e.g. a short and a
        long link to one video). A file that was already copied for another
        URL in this run is not copied or counted again.

        :param MediaLibraryHit hit:  a successful library lookup; its
            `metadata.dataset` locates the source archive and `entries`
            lists the files to copy.
        :param Path staging_area:  where to extract the files to.
        :return int:  number of files newly copied.
        """
        source_dataset = hit.metadata.dataset
        if source_dataset is None:
            raise FailedToCopy("Previous metadata is not bound to a dataset")

        filenames = [filename for filename, _ in hit.entries]
        if not filenames:
            raise FailedToCopy("No file found in metadata")

        num_copied = 0
        with zipfile.ZipFile(source_dataset.get_results_path(), "r") as archive_file:
            archive_contents = set(archive_file.namelist())

            # check every file before copying any, so that a URL is never left
            # with only some of its files copied
            to_copy = []
            for filename in filenames:
                if filename not in archive_contents:
                    raise FailedToCopy(f"Previously downloaded video {filename} not found")
                copied_from = self.files_copied_from_library.get(filename)
                if copied_from == source_dataset.key:
                    self.dataset.log(f"Previously downloaded video {filename} was already copied for another URL")
                    continue
                if copied_from is not None:
                    # a file of the same name from a different earlier dataset
                    # may be a different video; copying it would overwrite the
                    # one already copied
                    raise FailedToCopy(f"A video named {filename} was already copied from dataset {copied_from}")
                to_copy.append(filename)

            for filename in to_copy:
                self.dataset.log(f"Copying previously downloaded video {filename} to new staging area")
                archive_file.extract(filename, staging_area)
                self.files_copied_from_library[filename] = source_dataset.key
                # keeps a later download from overwriting the copy
                self.staging_filenames.claim(filename)
                num_copied += 1

        return num_copied

    YT_DLP_EXTRACTED_FIELDS = (
        "title", "artist", "description", "view_count", "like_count",
        "repost_count", "comment_count", "uploader", "creator", "uploader_id",
    )

    @classmethod
    def map_metadata(cls, filename, item):
        """Yield CSV row(s) for a successful items[filename] entry."""
        extra = item.get("extra") or {}
        row = {
            "url": item.get("url", ""),
            "number_of_posts_with_url": len(item.get("post_ids", [])),
            "post_ids": ", ".join(item.get("post_ids", [])),
            "downloader": extra.get("downloader", ""),
            "download_successful": True,
            "filename": filename,
        }
        for field in cls.YT_DLP_EXTRACTED_FIELDS:
            row[f"extracted_{field}"] = extra.get(field, "N/A")
        row["error"] = "N/A"
        yield row

    @classmethod
    def map_failure_metadata(cls, failure):
        """Yield CSV row(s) for a failures[] entry."""
        row = {
            "url": failure.get("url", ""),
            "number_of_posts_with_url": len(failure.get("post_ids", [])),
            "post_ids": ", ".join(failure.get("post_ids", [])),
            "downloader": "",
            "download_successful": False,
            "filename": "",
        }
        for field in cls.YT_DLP_EXTRACTED_FIELDS:
            row[f"extracted_{field}"] = "N/A"
        row["error"] = failure.get("reason_description") or failure.get("reason") or "N/A"
        yield row
