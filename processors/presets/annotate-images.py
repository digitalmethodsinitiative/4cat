"""
Annotate top images
"""
from backend.lib.preset import ProcessorPreset
from common.lib.compatibility import Compatibility

from common.lib.helpers import UserInput, convert_to_int


class AnnotateImages(ProcessorPreset):
    """
    Run processor pipeline to annotate images
    """
    type = "preset-annotate-images"  # job type ID
    category = "Combined processors"  # category. 'Combined processors' are always listed first in the UI.
    title = "Annotate images with Google Vision"  # title displayed in UI
    description = "Use the Google Vision API to extract labels detected in the most-linked images from the dataset. Note that " \
                  "this is a paid service and will count towards your API credit."
    extension = "csv"

    # Allow on top-level CSV/NDJSON datasets
    compatibility = Compatibility(top_dataset_only=True, extensions={"csv", "ndjson"})

    references = [
        "[Google Vision API Documentation](https://cloud.google.com/vision/docs)",
        "[Google Vision API Pricing & Free Usage Limits](https://cloud.google.com/vision/pricing)"
    ]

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
            "amount": {
                "type": UserInput.OPTION_TEXT,
                "help": "Images to process (0 = all)",
                "coerce_type": int,
                "min": 0,
                "default": 10,
                "tooltip": "Setting this to 0 (process all images) is NOT recommended unless you have infinite Google API"
                        " credit."
            },
            "api_key": {
                "type": UserInput.OPTION_TEXT,
                "sensitive": True,
                "mandatory": True,
                "help": "API Key",
                "tooltip": "The API Key for your Google API account. You can generate and find this "
                        "key on the API dashboard."
            },
            "features": {
                "type": UserInput.OPTION_MULTI,
                "mandatory": True,
                "help": "Features",
                "options": {
                    "LABEL_DETECTION": "Label Detection",
                    "TEXT_DETECTION": "Text Detection",
                    "DOCUMENT_TEXT_DETECTION": "Document Text Detection",
                    "SAFE_SEARCH_DETECTION": "Safe Search Detection",
                    "FACE_DETECTION": "Facial Detection",
                    "LANDMARK_DETECTION": "Landmark Detection",
                    "LOGO_DETECTION": "Logo Detection",
                    "IMAGE_PROPERTIES": "Image Properties",
                    "CROP_HINTS": "Crop Hints",
                    "WEB_DETECTION": "Web Detection",
                    "OBJECT_LOCALIZATION": "Object Localization"
                },
                "default": ["LABEL_DETECTION"]
            }
        }

    def get_processor_pipeline(self):
        """
        This queues a series of post-processors to annotate images

        First, the required amount of images referenced in the dataset is
        downloaded, in order of most-referenced; then, the requested
        features are extracted using the Google Vision API; finally, the result
        is converted to a CSV file for easy processing.
        """
        amount = convert_to_int(self.parameters.get("amount", 10), 10)
        # api_key is marked sensitive, so its stored value is already removed
        # by the time this runs; the in-memory value is still available to pass
        # to the pipeline, and is scrubbed from the follow-up datasets in turn
        api_key = self.parameters.get("api_key", "")
        features = self.parameters.get("features", "")

        pipeline = [
            # first, extract top images
            {
                "type": "top-images",
                "parameters": {}
            },
            # then, download the images we want to annotate
            {
                "type": "image-downloader",
                "parameters": {
                    "amount": amount,
                    "columns": "item"
                }
            },
            # then, annotate the downloaded images with the Google Vision API
            {
                "type": "google-vision-api",
                "parameters": {
                    "features": features,
                    "amount": amount,
                    "api_key": api_key
                }
            },
            # finally, create a simplified CSV file from the download NDJSON (which can also be retrieved later)
            {
                "type": "convert-google-vision-to-csv",
                "parameters": {}
            }
        ]

        return pipeline
