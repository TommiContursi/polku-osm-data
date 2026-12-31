import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import rasterio
import shapely

from tools.osm_data import sea_depths


def bands(depths, water, box):
    return list(sea_depths.shapes(depths, 20, 61, 0.05, np.array(water), box, [10, 20], 100))


class SeaDepths(unittest.TestCase):
    def setUp(self):
        # 2 × 2 degrees, 0 m deep in the west and 40 m in the east
        self.depths = np.tile(np.linspace(1, 40, 40), (40, 1))
        (x0, y0), (x1, y1) = sea_depths.mercator(np.array([[20.5, 59.5], [21.5, 60.5]]))
        self.box = shapely.box(x0, y0, x1, y1)

    def test_the_bands_cover_the_water_once_and_no_land(self):
        x0, y0, x1, y1 = self.box.bounds
        water = shapely.difference(self.box, shapely.box(x0, y0, x0 + 20000, y0 + 20000))
        # as OpenStreetMap's: split on squares, each reaching over the next
        side = sea_depths.SQUARE
        self.assertEqual(27, y1 // side)  # (the squares' odd side is in the box: twice as large ones would miss it)
        edges = [np.arange(np.floor(a / side), np.ceil(b / side)) * side for a, b in ((x0, x1), (y0, y1))]
        split = [shapely.intersection(water, shapely.box(i - 100, j - 100, i + side + 100, j + side + 100)) for i in edges[0] for j in edges[1]]
        areas = [(d, g) for layer, d, g in bands(self.depths, [p for p in split if not p.is_empty], self.box) if layer == 'areas']
        self.assertEqual([d for d, _ in areas], [10, 20])  # (each band whole, not in the water's squares)
        self.assertAlmostEqual(sum(g.area for _, g in areas) / water.area, 1, 3)
        self.assertAlmostEqual(shapely.union_all([g for _, g in areas]).area / water.area, 1, 3)

    def test_a_line_lies_at_its_depth_and_a_band_begins_there(self):
        found = bands(self.depths, [self.box], self.box)
        line, = [g for layer, d, g in found if (layer, d) == ('lines', 20)]
        self.assertAlmostEqual(sea_depths.degrees(shapely.get_coordinates(line))[0, 0], 20 + 19.5 * 0.05, 3)
        band, = [g for layer, d, g in found if (layer, d) == ('areas', 20)]
        self.assertAlmostEqual(band.bounds[0], line.bounds[0], 0)

    def test_the_shore_has_the_nearest_seas_depth(self):
        heights = np.full((60, 60), 30.0)
        heights[:, 30:] = -50
        depths = sea_depths.smoothed(heights, True)
        np.testing.assert_allclose(depths, 50, rtol=1e-6)
        self.assertIsNone(sea_depths.smoothed(np.full((9, 9), 30.0), True))

    def test_emodnets_depths_take_gebcos_place_but_not_its_land_and_a_gap_stops_the_build(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(sea_depths, 'CELL', 4):
            def tif(name, west, north, values):
                values = np.array(values, 'f4')
                with rasterio.open(Path(tmp) / name, 'w', driver='GTiff', width=values.shape[1], height=values.shape[0], count=1, dtype='float32', nodata=-9999,
                                   crs='EPSG:4326', transform=rasterio.transform.from_origin(west, north, 0.125, 0.125)) as f:
                    f.write(values, 1)
                return str(Path(tmp) / name)
            world = tif('gebco.tif', -180, 90, np.full((1440, 2880), -100))
            sea = tif('emodnet.tif', 20, 60, [[-10, -20, 5, 5], [-30, -40, 5, 5]])
            sea_depths.grid(f'{tmp}/g.npy', [world], [sea])
            g = np.load(f'{tmp}/g.npy')
            self.assertEqual(g[120, 800:803].tolist(), [-25, -100, -100])
            half = tif('half.tif', -180, 90, np.full((720, 2880), -100))
            with self.assertRaises(SystemExit):
                sea_depths.grid(f'{tmp}/h.npy', [half], [])

    def test_a_square_at_the_edge_of_the_world_is_whole(self):
        with tempfile.TemporaryDirectory() as tmp:
            heights = f'{tmp}/g.npy'
            g = np.lib.format.open_memmap(heights, 'w+', 'f2', (180 * sea_depths.CELL, 360 * sea_depths.CELL))  # (sparse on disk)
            g[600:3000, :2400 + 200] = g[600:3000, -200:] = -300
            g.flush()
            (x0, y0), (x1, y1) = sea_depths.mercator(np.array([[-180, 71], [-177.5, 72]]))
            with mock.patch.object(sea_depths.pyogrio.raw, 'read', return_value=(None, None, shapely.to_wkb([shapely.box(x0, y0, x1, y1)]))):
                text = sea_depths.cut((heights, '', sea_depths.TIERS[2], -180, 85))
            its = [json.loads(line) for line in text.splitlines()]
            self.assertEqual({(f['tippecanoe']['layer'], f['properties']['d']) for f in its}, {('areas', 200)})
            west, _, east, _ = shapely.union_all([shapely.from_geojson(json.dumps(f['geometry'])) for f in its]).bounds
            np.testing.assert_allclose([west, east], [-180, -177.5], atol=1e-4)

    def test_the_sea_reaches_the_tiles_own_edge_in_the_north(self):
        with tempfile.TemporaryDirectory() as tmp:
            heights = f'{tmp}/g.npy'
            g = np.lib.format.open_memmap(heights, 'w+', 'f2', (180 * sea_depths.CELL, 360 * sea_depths.CELL))  # (sparse on disk)
            g[:2400, 19200:26400] = -300
            g.flush()
            half = sea_depths.HALF
            water = shapely.box(0, half - sea_depths.SQUARE, sea_depths.SQUARE, half)
            with mock.patch.object(sea_depths.pyogrio.raw, 'read', return_value=(None, None, shapely.to_wkb([water]))):
                text = sea_depths.cut((heights, '', sea_depths.TIERS[2], 0, 85))
            north = max(shapely.from_geojson(json.dumps(json.loads(line)['geometry'])).bounds[3] for line in text.splitlines())
            self.assertAlmostEqual(north, 85.051129, 5)


if __name__ == '__main__':
    unittest.main()
