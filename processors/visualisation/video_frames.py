"""
Create frames of videos

This processor also requires ffmpeg to be installed in 4CAT's backend
https://ffmpeg.org/
"""
import shutil
import oslex

from backend.lib.processor import BasicProcessor
from common.lib.compatibility import Compatibility, is_executable
from common.lib.exceptions import ProcessorInterruptedException
from common.lib.helpers import UniqueFilenames
from common.lib.user_input import UserInput
from processors.visualisation.download_videos import VideoDownloaderPlus

__author__ = "Dale Wahl"
__credits__ = ["Dale Wahl"]
__maintainer__ = "Dale Wahl"
__email__ = "4cat@oilab.eu"


class VideoFrames(BasicProcessor):
	"""
	Video Frame Extracter

	Uses ffmpeg to extract a certain number of frames per second at different sizes and saves them in an archive.
	"""
	type = "video-frames"  # job type ID
	category = "Visual"  # category
	title = "Extract frames from videos"  # title displayed in UI
	description = "Extract frames from videos"  # description displayed in UI
	extension = "zip"  # extension of result file, used internally and in UI
	media_type = "image"

	# Allow on video datasets when ffmpeg is available
	compatibility = Compatibility(media_types={"video"}, type_prefixes={"video-downloader"}, required_settings={("video-downloader.ffmpeg_path", is_executable)}, preferred_followups=["video-timelines"] + VideoDownloaderPlus.followups)

	@classmethod
	def get_options(cls, parent_dataset=None, config=None) -> dict:
		"""
		Get processor options

		:param parent_dataset DataSet:  An object representing the dataset that
			the processor would be or was run on. Can be used, in conjunction with
			config, to show some options only to privileged users.
		:param config ConfigManager|None config:  Configuration reader (context-aware)
		:return dict:   Options for this processor
		"""
		return {
			"frame_interval": {
				"type": UserInput.OPTION_TEXT,
				"help": "Number of frames extracted per second to extract from video",
				"tooltip": "The default value is 1 frame per second. For 1 frame per 5 seconds pass 0.2 (1/5). For 5 fps "
						   "pass 5, and so on. Use '0' to only capture the first frame of the video.",
				"coerce_type": float,
				"default": 1,
				"min": 0,
				"max": 5,
			},
			"frame_size": {
				"type": UserInput.OPTION_CHOICE,
				"default": "432x432",
				"options": {
					"no_modify": "Do not modify",
					"144x144": "Tiny (144x144)",
					"432x432": "Medium (432x432)",
					"1026x1026": "Large (1026x1026)",
				},
				"help": "Size of extracted frames"
			},
		}

	def process(self):
		"""
		This takes a zipped set of videos, uses https://pypi.org/project/videohash/ and https://ffmpeg.org/ to collect
		frames from the videos at intervals and create image collages to hashes for comparison of videos.
		"""
		# Check processor able to run
		if self.source_dataset.num_rows == 0:
			self.dataset.finish_with_error("No videos from which to extract frames.")
			return

		# Collect parameters
		frame_interval = self.parameters.get("frame_interval", 1.0)
		frame_size = self.parameters.get("frame_size", "no_modify")

		# Prepare staging area for videos and video tracking
		staging_area = self.dataset.get_staging_area()
		self.dataset.log('Staging directory location: %s' % staging_area)

		# Output folder
		output_directory = staging_area.joinpath('frames')
		output_directory.mkdir(exist_ok=True)

		# one name per video (folder) and frames. frames are named after the 
		# video. No two frames in the archive can share a name: processors
		# loops through all files and ignore folders (better to rely on metadata).
		# The folders keep the frames tidy, but metadata stores `source_file`.
		# UniqueFilenames ensures that the names are unique, even if two videos have
		# or would have the same name (include extension for "clip.mp4" and "clip.webm").
		frame_names = UniqueFilenames(output_directory)

		# figure out the longest suffix that will be added to a frame name, so we can reserve enough space.
		frame_pattern = "_frame_%07d.jpeg"
		output_log_suffix = "_ffmpeg_output.log"
		error_log_suffix = "_ffmpeg_error.log"
		longest_name_added = max(frame_pattern % 10 ** 10, output_log_suffix, error_log_suffix, key=len)

		total_possible_videos = self.source_dataset.num_rows
		processed_videos = 0

		# create metadata file so frames can be traced back to original videos/posts
		source_metadata = self.get_media_metadata()
		metadata = self.dataset.new_media_metadata(
			processor_type=self.type,
			from_dataset=((source_metadata.from_dataset if source_metadata else None)
						  or self.source_dataset.key),
		)

		self.dataset.update_status("Extracting video frames")
		for i, video in enumerate(self.source_dataset.iterate_items(self)):
			if self.interrupted:
				raise ProcessorInterruptedException("Interrupted while determining image wall order")

			# every video numbers its frames from 1, so the video's name is what
			# tells one video's first frame from another's
			frame_name = frame_names.reserve_prefix(video.file.name, adds=longest_name_added)
			video_dir = output_directory.joinpath(frame_name)
			video_dir.mkdir()

			command = [
				shutil.which(self.config.get("video-downloader.ffmpeg_path")),
				"-y", "-nostdin", "-i", str(video.file),
			]

			if frame_interval != 0:
				command.extend(["-r", str(frame_interval)])
			else:
				command.extend(["-vframes", "1"])

			if frame_size != 'no_modify':
				command.extend(['-s', oslex.quote(frame_size)])

			command.extend([str(video_dir.joinpath(f"{frame_name}{frame_pattern}"))])

			self.dataset.log(" ".join(command))

			result = self.run_interruptable_process(command, cleanup_paths=(staging_area,))

			# Capture logs
			ffmpeg_output = result.stdout.decode("utf-8")
			ffmpeg_error = result.stderr.decode("utf-8")

			# ffmpeg names the video it was working on, so the log can hold
			# anything the file name holds
			if ffmpeg_output:
				with open(video_dir.joinpath(f"{frame_name}{output_log_suffix}"), 'w',
						  encoding="utf-8") as outfile:
					outfile.write(ffmpeg_output)

			if ffmpeg_error:
				with open(video_dir.joinpath(f"{frame_name}{error_log_suffix}"), 'w',
						  encoding="utf-8") as outfile:
					outfile.write(ffmpeg_error)

			if result.returncode != 0:
				self.dataset.update_status(
					f"Unable to extract frames from video {video.file.name} (see logs for details)")
				self.dataset.log('Error Return Code (%s) with video %s: %s' % (
					str(result.returncode), video.file.name,
					"\n".join(ffmpeg_error.split('\n')[-2:]) if ffmpeg_error else ''))
			else:
				processed_videos += 1
				self.dataset.update_status(
					"Created frames for %i of %i videos" % (processed_videos, total_possible_videos))

			# every frame of a video stands for the items that video did
			video_item = source_metadata.get_entry(video.file.name) if source_metadata else None
			post_ids = video_item.get("post_ids", []) if video_item else []
			source_url = video_item.get("url") if video_item else None

			frames = sorted(video_dir.glob("*.jpeg"))
			for frame in frames:
				metadata.add_item(frame.name, post_ids=post_ids, url=source_url,
								  source_file=video.file.name)

			if not frames:
				# ffmpeg can fail, but let's keep the items stay traceable
				metadata.add_failure(
					post_ids=post_ids, url=source_url, reason="no_frames_extracted",
					reason_description=(f"ffmpeg exited with code {result.returncode}" if result.returncode
										else "ffmpeg reported no error but wrote no frames"),
					source_file=video.file.name)

			self.dataset.update_progress(i / total_possible_videos)

		# Finish up
		# We've created a directory and folder structure here as opposed to a single folder with single files as
		# expected by self.write_archive_and_finish() so we use make_archive instead
		if not processed_videos:
			self.dataset.finish_with_error("Unable to extract frames from any videos")
			return

		metadata.write(output_directory)

		from shutil import make_archive
		make_archive(self.dataset.get_results_path().with_suffix(''), "zip", output_directory)

		if processed_videos < total_possible_videos:
			warning = "Could not extract frames for all videos. See the dataset log for details."
			self.dataset.finish_with_warning(processed_videos, warning)
		else:
			self.dataset.finish(processed_videos)
		return
