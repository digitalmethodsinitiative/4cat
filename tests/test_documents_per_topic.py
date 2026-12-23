import importlib.util
import json
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

"""
The 'Count documents per topic' processor names each topic after the token file it was modelled from.
"""

# the processor's folder has a dash in its name, so it cannot be imported by name
_spec = importlib.util.spec_from_file_location(
	"documents_per_topic", Path(__file__).parent.parent / "processors" / "text-analysis" / "documents_per_topic.py")
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)
TopicModelWordExtractor = _module.TopicModelWordExtractor


def run_processor(tmp_path, interval):
	"""
	Run the processor on a topic model with one interval and two topics

	:param str interval:  Interval (the token file is called `<interval>.json`)
	:return list:  The rows that the processor writes
	"""
	token_metadata = {
		"parameters": {"intervals": [interval]},
		"post1": {interval: {"interval": interval, "document_numbers": [0], "filename": interval + ".json"}},
	}
	model_metadata = {
		"parameters": {"topics": 2},
		interval + ".json": {
			"predictions": {"0": {"0": 0.9, "1": 0.1}},
			"model_topics": {
				"0": {"topic_index": 0, "top_five_features": {"word": 0.5}},
				"1": {"topic_index": 1, "top_five_features": {"other": 0.5}},
			},
		},
	}
	source_file = tmp_path / "source.zip"
	with zipfile.ZipFile(source_file, "w") as archive:
		archive.writestr(".token_metadata.json", json.dumps(token_metadata))
		archive.writestr(".model_metadata.json", json.dumps(model_metadata))

	processor = TopicModelWordExtractor.__new__(TopicModelWordExtractor)
	processor.source_file = source_file
	processor.dataset = MagicMock()
	processor.dataset.get_staging_area.return_value = tmp_path
	processor.interrupted = False
	processor.write_csv_items_and_finish = MagicMock()

	processor.process()

	return processor.write_csv_items_and_finish.call_args.args[0]


@pytest.mark.parametrize("interval", [
	"2020-08",  # a normal interval
	"all",
	"john",  # a thread ID that ends in a character of ".json"
	"x1s",
])
def test_topic_interval_keeps_name_of_token_file(tmp_path, interval):
	rows = run_processor(tmp_path, interval)

	assert [row["topic_interval"] for row in rows] == [interval, interval]
	assert [row["number_of_documents"] for row in rows] == [1, 0]
