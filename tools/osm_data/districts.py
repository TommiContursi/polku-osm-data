"""Districts' names (Polku #1358): a label point for each admin level 9 or 10 district the map doesn't already name."""
import heapq
import math
import re

# the place points the base map draws (OpenFreeMap's tiles have no locality): a district with one of its names inside is
# named already, whatever its kind
DRAWN = {'city', 'town', 'village', 'hamlet', 'suburb', 'quarter', 'neighbourhood', 'isolated_dwelling', 'island', 'islet'}
NUMBER = r'(?:\d+\.?|[IVXLC]+\.?)'
GENERIC = {'kaupunginosa', 'stadsdel'}  # "1. kaupunginosa", "1. stadsdel": a number alone
# a kind after a name, in the genitive: "Vahastu küla" and "Södermalms stadsdelsområde" are the places named Vahastu and Södermalm
KIND = re.compile(r'(?:s|a)?\s+(?:küla|alevik|alev|linn|linnaosa|asum|stadsdelsområde|stadsområde|stadsdel)$')


def is_district(tags):
    return tags.get('boundary') == 'administrative' and tags.get('admin_level') in {'9', '10'}


def label_name(name):
    """The name to draw, without a number before it ("VI Myllytulli" is Myllytulli); None for a number alone
    ("1. kaupunginosa", Turku's "IX")."""
    name = re.sub(rf'^{NUMBER}\s+', '', (name or '').strip())
    return None if not name or re.fullmatch(NUMBER, name) or name.casefold() in GENERIC else name


def names(tags):
    """Every name a place or district goes by, as compared: with a kind after it, also without, in the genitive or not."""
    found = set()
    for n in {label_name(tags.get(k)) for k in ('name', 'name:fi', 'name:sv')} - {None}:
        found.add(n)
        if KIND.search(n):  # "Farsta stadsdelsområde" is Farsta, "Södermalms stadsdelsområde" Södermalm
            found |= {KIND.sub('', n), n.rsplit(None, 1)[0]}
    return {n.casefold() for n in found}


def contains(polygons, lon, lat):
    """Whether a point is in a multipolygon (lists of closed rings, the outer first)."""
    for rings in polygons:
        inside = False
        for ring in rings:
            for (ax, ay), (bx, by) in zip(ring, ring[1:]):
                if (ay > lat) != (by > lat) and lon < (bx - ax) * (lat - ay) / (by - ay) + ax:
                    inside = not inside
        if inside:
            return True
    return False


def _distance(x, y, rings):
    """From inside, the distance to the nearest edge; from outside, minus that."""
    inside, best = False, math.inf
    for ring in rings:
        for (ax, ay), (bx, by) in zip(ring, ring[1:]):
            if (ay > y) != (by > y) and x < (bx - ax) * (y - ay) / (by - ay) + ax:
                inside = not inside
            dx, dy = bx - ax, by - ay
            t = max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy))) if dx or dy else 0.0
            best = min(best, (ax + t * dx - x) ** 2 + (ay + t * dy - y) ** 2)
    return math.sqrt(best) * (1 if inside else -1)


def _pole(rings, precision):
    """Mapbox's polylabel: the point of a polygon furthest from its edges, to within `precision`, and that distance."""
    xs, ys = [p[0] for p in rings[0]], [p[1] for p in rings[0]]
    x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
    size = min(x1 - x0, y1 - y0)
    if not size:
        return x0, y0, 0.0
    cell = lambda x, y, h: (lambda d: (-(d + h * math.sqrt(2)), x, y, h, d))(_distance(x, y, rings))
    queue = [cell(x0 + size * (i + 0.5), y0 + size * (j + 0.5), size / 2)
             for i in range(math.ceil((x1 - x0) / size)) for j in range(math.ceil((y1 - y0) / size))]
    heapq.heapify(queue)
    best = cell((x0 + x1) / 2, (y0 + y1) / 2, 0)
    while queue:
        top = heapq.heappop(queue)
        if top[4] > best[4]:
            best = top
        if -top[0] - best[4] <= precision:
            break  # (the queue is by the best each cell could hold: no other can do better)
        h = top[3] / 2
        for dx in (-h, h):
            for dy in (-h, h):
                heapq.heappush(queue, cell(top[1] + dx, top[2] + dy, h))
    return best[1], best[2], best[4]


def label_point(polygons):
    """A district's label point, [lon, lat]: the point furthest from its edges, in its piece where that's furthest, measured
    in a plane where a degree of longitude is as long as at its latitude."""
    lats = [p[1] for rings in polygons for p in rings[0]]
    k = math.cos(math.radians((min(lats) + max(lats)) / 2))
    best = None
    for rings in polygons:
        flat = [[(lon * k, lat) for lon, lat in ring] for ring in rings]
        xs, ys = [p[0] for p in flat[0]], [p[1] for p in flat[0]]
        extent = max(max(xs) - min(xs), max(ys) - min(ys))
        precision = extent / 500
        x, y, d = _pole(flat, precision)
        while d <= 0 and precision > extent * 1e-9:  # arms narrower than the precision: search finer, till it's inside
            precision /= 10
            x, y, d = _pole(flat, precision)
        if best is None or d > best[2]:
            best = (x, y, d)
    return [round(best[0] / k, 7), round(best[1], 7)]


class Districts:
    """The place points' names as a staging pass reads them, then each district's label point where none of its names
    lies inside it. Areas come after every node in a sorted extract, so the names are all there when a district comes."""
    def __init__(self):
        self.places = {}  # name -> [(lon, lat)]
        self.tagged = self.built = self.named = self.numbered = 0

    def place(self, tags, lon, lat):
        if tags.get('place') in DRAWN:
            for n in names(tags):
                self.places.setdefault(n, []).append((lon, lat))

    def label(self, ref, tags, polygons):
        """The district's label point as a product element, or None where the map names it already or it has no name."""
        self.built += 1
        own = names(tags)
        name = label_name(tags.get('name'))
        if not name:
            self.numbered += 1
            return None
        if any(contains(polygons, lon, lat) for n in own for lon, lat in self.places.get(n, ())):
            self.named += 1
            return None
        lon, lat = label_point(polygons)
        sv = label_name(tags.get('name:sv'))
        return {'type': 'district', 'id': ref, 'lon': lon, 'lat': lat, 'level': int(tags['admin_level']), 'name': name,
                **({'name:sv': sv} if sv and sv != name else {})}
