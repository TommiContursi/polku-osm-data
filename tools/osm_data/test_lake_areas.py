import unittest

import numpy as np
import shapely

from tools.osm_data import lake_areas


def ring(x0, y0, x1, y1):
    return shapely.linestrings([(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)])


def band_at(areas, x, y):
    return [c for c, area in areas.items() if shapely.contains_xy(area, x, y)]


class LakeAreas(unittest.TestCase):
    def test_a_lake_by_its_contours(self):
        lake = shapely.box(0, 0, 1, 1)
        # 3 m reaches past the shore on the right; in it a 12 m hollow, and a shoal of 1 m in a ring of 3 m
        lines = np.array([ring(0.2, 0.1, 1.05, 0.9), ring(0.3, 0.3, 0.5, 0.5), ring(0.6, 0.3, 0.9, 0.8), ring(0.7, 0.4, 0.8, 0.6)], dtype=object)
        areas = lake_areas.bands(lake, lines, np.array([3.0, 12.0, 3.0, 1.0]))
        self.assertEqual(band_at(areas, 0.1, 0.5), [1])  # the shore's side of the first contour
        self.assertEqual(band_at(areas, 0.25, 0.5), [3])
        self.assertEqual(band_at(areas, 0.95, 0.5), [3])  # not shallow for touching the shore
        self.assertEqual(band_at(areas, 0.4, 0.4), [4])
        self.assertEqual(band_at(areas, 0.65, 0.5), [1])  # a second ring of 3 m in the first is a shoal: under 3 m
        self.assertEqual(band_at(areas, 0.75, 0.5), [1])
        self.assertAlmostEqual(sum(a.area for a in areas.values()), 1)  # none over another, and none missing

    def test_a_shore_with_a_line_among_its_areas_leaves_areas_alone(self):
        shore = shapely.GeometryCollection([shapely.box(0, 0, 1, 1), shapely.linestrings([(1, 0.5), (2, 0.5)])])
        self.assertEqual([p.geom_type for p in lake_areas.flat(shore).geoms], ['Polygon'])
        # two contours that share a side: their difference has a line along it
        areas = lake_areas.bands(lake_areas.flat(shore), np.array([ring(0.1, 0.1, 0.9, 0.9), ring(0.1, 0.1, 0.5, 0.9)], dtype=object), np.array([2.0, 5.0]))
        self.assertEqual({p.geom_type for a in areas.values() for p in shapely.get_parts(a)}, {'Polygon'})

    def test_an_island_in_the_lake_stays_out(self):
        lake = shapely.difference(shapely.box(0, 0, 1, 1), shapely.box(0.4, 0.4, 0.6, 0.6))
        areas = lake_areas.bands(lake, np.array([ring(0.1, 0.1, 0.9, 0.9)], dtype=object), np.array([5.0]))
        self.assertEqual(band_at(areas, 0.5, 0.5), [])

    def test_a_contour_in_pieces_is_joined_and_an_open_one_left_out(self):
        lake = shapely.box(0, 0, 1, 1)
        halves = [shapely.linestrings([(0.1, 0.5), (0.1, 0.1), (0.9, 0.1), (0.9, 0.5)]), shapely.linestrings([(0.9, 0.5), (0.9, 0.9), (0.1, 0.9), (0.1, 0.5)])]
        self.assertEqual(band_at(lake_areas.bands(lake, np.array(halves, dtype=object), np.array([2.0, 2.0])), 0.5, 0.5), [2])
        # sheets of a survey that cut it, each contour's ends a few metres off the next sheet's, and near another contour's
        west = [shapely.linestrings([(0.5, y0), (x, y0), (x, y1), (0.5, y1)]) for x, y0, y1 in ((0.1, 0.1, 0.9), (0.2, 0.1003, 0.8997))]
        east = [shapely.linestrings([(0.5001, y0), (x, y0), (x, y1), (0.5001, y1)]) for x, y0, y1 in ((0.9, 0.1, 0.9), (0.8, 0.1003, 0.8997))]
        cut = lake_areas.bands(lake, np.array(west + east, dtype=object), np.array([2.0, 5.0, 2.0, 5.0]))
        self.assertEqual([band_at(cut, x, 0.5) for x in (0.05, 0.15, 0.3, 0.7, 0.85, 0.95)], [[1], [2], [3], [3], [2], [1]])
        # a lake none of whose contours closes has no areas: it isn't shown as all shallow
        self.assertEqual(lake_areas.bands(lake, np.array(halves[:1], dtype=object), np.array([2.0])), {})


if __name__ == '__main__':
    unittest.main()
