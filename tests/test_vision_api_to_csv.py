"""
Test converting Google Vision API results to CSV
"""
import csv

from unittest.mock import MagicMock

from processors.conversion.vision_api_to_csv import ConvertVisionOutputToCSV


def convert(items, tmp_path):
    """
    Run the converter on a list of API results and read back the CSV
    """
    results_file = tmp_path / "result.csv"
    processor = ConvertVisionOutputToCSV.__new__(ConvertVisionOutputToCSV)
    processor.dataset = MagicMock()
    processor.dataset.get_results_path.return_value = results_file
    processor.source_dataset = MagicMock(num_rows=len(items))
    processor.source_dataset.iterate_items.return_value = items
    processor.source_file = MagicMock()
    processor.parameters = {}
    processor.interrupted = False

    processor.process()

    with results_file.open(encoding="utf-8", newline="") as infile:
        return list(csv.DictReader(infile))


def test_images_with_different_results(tmp_path):
    """
    The API leaves out a feature if it found nothing for an image, so images
    can have different results. All of them should end up in the CSV.
    """
    labels = {"file_name": "labels.jpg", "labelAnnotations": [{"description": "cat"}]}
    web = {"file_name": "web.jpg", "webDetection": {"bestGuessLabels": [{"label": "dog"}]}}

    for items in ([labels, web], [web, labels]):
        rows = {row["image_file"]: row for row in convert(items, tmp_path)}

        assert rows["labels.jpg"]["labelAnnotations"] == "cat"
        assert rows["labels.jpg"]["labelGuess"] == ""
        assert rows["web.jpg"]["labelAnnotations"] == ""
        assert "dog" in rows["web.jpg"]["labelGuess"]
