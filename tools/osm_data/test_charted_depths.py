import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tools.osm_data import charted_depths, wfs


def contour(number, depth, line=((24, 60), (24.1, 60.1))):
    return {'id': f'DepthContour_L.{number}', 'geometry': {'type': 'LineString', 'coordinates': [list(p) for p in line]}, 'properties': {'VALDCO': depth}}


class ChartedDepths(unittest.TestCase):
    def build(self, pages, matched, fewest=1):
        answers = [{'numberMatched': matched, 'features': page} for page in pages]
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(wfs, 'page', side_effect=answers), \
                mock.patch.object(charted_depths, 'PAUSE', 0), mock.patch.object(charted_depths, 'FEWEST', fewest):
            out = Path(folder) / 'out.geojsonl'
            charted_depths.main(out)
            return [json.loads(line) for line in out.read_text().splitlines()]

    def test_every_line_keeps_its_place_and_its_depth(self):
        found = self.build([[contour(1, 3), contour(2, 20.0)], [contour(3, 7)]], 3)
        self.assertEqual([f['properties'] for f in found], [{'d': 3}, {'d': 20}, {'d': 7}])
        self.assertEqual(found[0]['geometry']['coordinates'], [[24, 60], [24.1, 60.1]])

    def test_a_depth_or_a_place_the_map_would_show_wrong_stops_the_build(self):
        for wrong in (contour(1, 2.5), contour(1, None), contour(1, 0), contour(1, 3, ((60, 24), (60.1, 24)))):
            with self.assertRaises(ValueError):
                self.build([[wrong]], 1)

    def test_an_answer_cut_short_stops_the_build(self):
        with self.assertRaises(ValueError):
            self.build([[contour(1, 3)], []], 2)
        with self.assertRaises(ValueError):
            self.build([[contour(1, 3)]], 1, fewest=2)


if __name__ == '__main__':
    unittest.main()
