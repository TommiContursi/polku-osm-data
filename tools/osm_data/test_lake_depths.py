import unittest

import shapely

from tools.osm_data import lake_depths

FEET = [1.5, 3.0, 6.1, 9.1, 12.2, 15.2]


class LakeDepths(unittest.TestCase):
    def test_a_lake_is_thinned_by_its_own_depths_not_by_a_lake_round_it(self):
        # an L-shaped lake surveyed every metre, whose box covers a small lake surveyed in feet
        big = shapely.Polygon([(0, 0), (1, 0), (1, 0.1), (0.1, 0.1), (0.1, 1), (0, 1)])
        small = shapely.box(0.5, 0.5, 0.51, 0.51)
        metres = [float(d) for d in range(1, 21)]
        points = shapely.points([(0.05, 0.5)] * 20 + [(0.505, 0.505)] * 6 + [(0.51015, 0.505), (3, 3)])
        lake = lake_depths.lakes(points, [big, small])
        self.assertEqual(lake, [0] * 20 + [1] * 7 + [None])
        zooms = lake_depths.zooms(metres + FEET + [3.0, 7.0], lake)
        self.assertEqual([d for d, z in zip(metres, zooms) if z <= 12], [2, 5, 10, 15, 20])
        self.assertEqual([d for d, z in zip(metres, zooms) if z == 10], [10, 20])
        self.assertEqual(zooms[20:], [12, 12, 12, 10, 12, 12, 12, 12])

    def test_a_shallow_lake_shows_one_depth_from_zoom_10(self):
        self.assertEqual(lake_depths.zooms([1.5, 3.0, 4.6, 6.1, 4.6], [0] * 5), [12, 10, 12, 12, 12])
        # of all its depths, not of those the thinning keeps (2 and 5 here), whose deepest is often a dot
        self.assertEqual(lake_depths.zooms([1.0, 2.0, 3.0, 4.0, 5.0], [0] * 5), [16, 12, 10, 16, 12])
        self.assertEqual(lake_depths.zooms([2.0], [0]), [10])

    def test_a_dense_lake_keeps_its_own_depths_nearest_the_round_ones(self):
        self.assertEqual(lake_depths.shown({0.9, 1.8, 2.7, 3.7, 4.6, 5.5, 6.4, 7.3, 8.2, 9.1, 10.1}), {1.8, 4.6, 10.1})
        self.assertEqual(lake_depths.shown({1.0, 2.0, 3.0, 4.0}), {2.0, 4.0})
        self.assertEqual(lake_depths.shown({7.0}), {7.0})


if __name__ == '__main__':
    unittest.main()
