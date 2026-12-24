import unittest

from tools.osm_data import lake_depths


class LakeDepths(unittest.TestCase):
    def test_a_lake_drawn_every_metre_is_thinned_and_its_neighbour_is_not(self):
        nested = [(i / 100, i / 100, 1 - i / 100, 1 - i / 100) for i in range(20)]  # 1–20 m
        other = [(5, 5, 6, 6), (5.1, 5.1, 5.9, 5.9), (5.2, 5.2, 5.8, 5.8)]
        lake = lake_depths.lakes(nested + other)
        self.assertEqual([len(set(lake[:20])), len(set(lake[20:])), len(set(lake))], [1, 1, 2])
        zooms = lake_depths.zooms([float(d) for d in range(1, 21)] + [3.0, 6.0, 9.1], lake)
        self.assertEqual([d for d, z in enumerate(zooms[:20], 1) if z <= 12], [2, 5, 10, 15, 20])
        self.assertEqual([d for d, z in enumerate(zooms[:20], 1) if z == 10], [10, 20])
        self.assertEqual(zooms[20:], [12, 12, 10])


if __name__ == '__main__':
    unittest.main()
