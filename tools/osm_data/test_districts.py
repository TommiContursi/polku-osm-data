"""Districts' label points and names (Polku #1358)."""
import unittest

from tools.osm_data.districts import contains, label_name, label_point, names


class DistrictTests(unittest.TestCase):
    def test_a_number_alone_has_no_name_and_one_before_a_name_goes(self):
        for name, label in [('1. kaupunginosa', None), ('1. stadsdel', None), ('IX', None), ('I', None), ('', None),
                            ('VI Myllytulli', 'Myllytulli'), ('12 Kallio', 'Kallio'), ('Keskusta 1', 'Keskusta 1'),
                            ('I20-området', 'I20-området'), ('Ii', 'Ii'), ('Centrum (1)', 'Centrum (1)'), (' Kallio ', 'Kallio')]:
            self.assertEqual(label_name(name), label, name)

    def test_a_kind_after_a_name_is_the_place_of_that_name(self):
        for name, place in [('Vahastu küla', 'Vahastu'), ('Assaku alevik', 'Assaku'), ('Kesklinna linnaosa', 'Kesklinn'),
                            ('Södermalms stadsdelsområde', 'Södermalm'), ('Farsta stadsdelsområde', 'Farsta'), ('Kuokkala', 'KUOKKALA'),
                            ('VI Myllytulli', 'Myllytulli')]:
            self.assertIn(place.casefold(), names({'name': name}), name)
        self.assertEqual(names({'name': 'Keskusta 1', 'name:sv': 'Centrum 1'}), {'keskusta 1', 'centrum 1'})

    def test_the_label_point_is_furthest_from_the_edges(self):
        # an L, its centre outside it: the name goes in the middle of its wider arm
        ell = [[[0, 0], [6, 0], [6, 2], [1, 2], [1, 5], [0, 5], [0, 0]]]
        lon, lat = label_point([ell])
        self.assertAlmostEqual(lat, 1, delta=0.02)
        self.assertTrue(0.95 <= lon <= 5.05)
        # a hole in the middle pushes it aside, and of two pieces the bigger one has it
        square = [[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]
        hole = [[0.5, 0.5], [1.5, 0.5], [1.5, 1.5], [0.5, 1.5], [0.5, 0.5]]
        lon, lat = label_point([[square, hole], [[[5, 0], [5.2, 0], [5.2, 0.2], [5, 0.2], [5, 0]]]])
        self.assertTrue(contains([[square, hole]], lon, lat))
        self.assertFalse(contains([[hole]], lon, lat))

    def test_a_narrow_district_has_its_point_inside(self):
        # arms narrower than the search's first precision: it searches finer until the point is inside
        thin = [[[0, 0], [1, 0], [1, 0.0001], [0.0001, 0.0001], [0.0001, 1], [0, 1], [0, 0]]]
        self.assertTrue(contains([thin], *label_point([thin])))

    def test_a_point_in_a_hole_is_outside(self):
        square = [[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]
        hole = [[0.5, 0.5], [1.5, 0.5], [1.5, 1.5], [0.5, 1.5], [0.5, 0.5]]
        self.assertTrue(contains([[square, hole]], 0.25, 1))
        self.assertFalse(contains([[square, hole]], 1, 1))


if __name__ == '__main__':
    unittest.main()
