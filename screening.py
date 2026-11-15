"""Automatic 2-D site screening. No obstacle heights or beam-blockage model.

OSM supplies buildings, mapped vegetation, water/developed land and roads.
WorldCover 2021 supplements tree, built-up, water and wetland coverage.
All exclusions are computed on a conservative 10 m local metric grid, then
polygonized for local site review. Missing coverage is excluded.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from datetime import datetime, timezone
from functools import lru_cache

import numpy as np
import osm2geojson
import rasterio
import requests
from pyproj import CRS, Transformer
from rasterio.features import rasterize, shapes
from rasterio.transform import from_origin
from rasterio.warp import reproject, Resampling, transform_bounds
from rasterio.windows import from_bounds, Window
from scipy.signal import oaconvolve
from shapely import make_valid, get_num_coordinates
from shapely.geometry import Point, Polygon, box, mapping, shape
from shapely.ops import nearest_points, transform, unary_union

from hrrr import CACHE

RESOLUTION = 10.0
SECTOR_DISTANCE = 500.0
MAX_PIXELS = 10_000_000
MAX_VERTICES = 20_000
# Public North America mirror listed by OpenStreetMap; fits the HRRR domain.
OVERPASS_URL = 'https://ovp.dresel.systems/api-na/interpreter'
WORLD_COVER_ROOT = 'https://esa-worldcover.s3.eu-central-1.amazonaws.com/v200/2021/map'
DEVELOPED = {'residential', 'commercial', 'retail', 'industrial', 'construction',
             'brownfield', 'landfill', 'quarry', 'railway', 'garages'}
ROAD_TYPES = {'primary', 'secondary', 'tertiary', 'unclassified', 'residential',
              'living_street', 'service'}
PUBLIC_CAR_ACCESS = {'yes', 'designated', 'permissive'}


def polygonal(geometry):
    """Drop line remnants without filling holes or joining separate areas."""
    if geometry.is_empty:
        return Polygon()
    if geometry.geom_type in ('Polygon', 'MultiPolygon'):
        return geometry
    return unary_union([polygonal(g) for g in geometry.geoms
                        if g.geom_type in ('Polygon', 'MultiPolygon', 'GeometryCollection')])


def fetch_osm(bounds):
    w, s, e, n = (round(v, 6) for v in bounds)
    bbox = f'{s},{w},{n},{e}'
    query = f'''[out:json][timeout:35][maxsize:67108864];(
      nwr[building]({bbox});
      nwr[natural~"^(tree|tree_row|wood|water|wetland)$"]({bbox});
      nwr[landuse~"^(forest|reservoir|basin|{ '|'.join(sorted(DEVELOPED)) })$"]({bbox});
      nwr[water]({bbox}); nwr[waterway]({bbox});
      way[highway]({bbox});
    );out geom;'''
    key = 'screen-osm-v1:' + hashlib.sha256(query.encode()).hexdigest()
    cached = CACHE.get(key)
    if cached is not None:
        return cached
    started = time.monotonic()
    try:
        with requests.get(OVERPASS_URL, params={'data': query}, stream=True,
                           timeout=(8, 45), headers={'User-Agent': 'RadarDeploymentExplorer/2.0'}) as response:
            response.raise_for_status()
            chunks, size = [], 0
            for chunk in response.iter_content(65536):
                size += len(chunk)
                if size > 24 * 1024**2 or time.monotonic() - started > 60:
                    raise ValueError('The map-data request is too large. Reduce the search radius.')
                chunks.append(chunk)
            payload = json.loads(b''.join(chunks))
        if payload.get('remark') or not isinstance(payload.get('elements'), list):
            raise ValueError('OpenStreetMap returned incomplete data. Try again or draw a smaller area.')
        converted = osm2geojson.json2geojson(payload, raise_on_failure=True)
        result = {'features': converted['features'],
                  'retrieved_at': datetime.now(timezone.utc).isoformat(),
                  'endpoint': OVERPASS_URL,
                  'osm_timestamp': payload.get('osm3s', {}).get('timestamp_osm_base')}
    except (requests.RequestException, json.JSONDecodeError) as exc:
        raise ValueError('OpenStreetMap screening data are unavailable. Optimization was not run; try again later.') from exc
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError('OpenStreetMap geometry could not be read completely. Optimization was not run.') from exc
    CACHE.set(key, result, expire=86400)
    return result


def road_allowed(tags):
    if tags.get('highway') not in ROAD_TYPES:
        return False
    access = next((tags[key] for key in ('motorcar', 'motor_vehicle', 'vehicle', 'access')
                   if key in tags), None)
    if access is not None and access not in PUBLIC_CAR_ACCESS:
        return False
    if tags.get('service') == 'emergency_access':
        return False
    if tags.get('service') == 'driveway' and access not in PUBLIC_CAR_ACCESS:
        return False
    if tags.get('surface') in {'sand', 'mud'} or tags.get('smoothness') in {
        'very_bad', 'horrible', 'very_horrible', 'impassable'
    }:
        return False
    return not (tags.get('bridge', 'no') != 'no' or tags.get('tunnel', 'no') != 'no')


def osm_layers(features, forward, clip):
    layers = {key: [] for key in ('obstacles', 'water', 'developed', 'roads')}
    counts = {key: 0 for key in layers}
    for feature in features:
        tags = feature.get('properties', {}).get('tags', {})
        geom = make_valid(transform(forward.transform, shape(feature['geometry'])))
        geom = geom.intersection(clip)
        if geom.is_empty:
            continue
        categories = []
        if (tags.get('building') not in (None, 'no') or
            tags.get('natural') in {'tree', 'tree_row', 'wood'} or tags.get('landuse') == 'forest'):
            categories.append('obstacles')
        if (tags.get('natural') in {'water', 'wetland'} or tags.get('landuse') in {'reservoir', 'basin'}
            or 'water' in tags or 'waterway' in tags):
            categories.append('water')
        if tags.get('landuse') in DEVELOPED:
            categories.append('developed')
        if road_allowed(tags) and geom.geom_type in {'LineString', 'MultiLineString'}:
            categories.append('roads')
        for category in categories:
            layers[category].append(geom)
            counts[category] += 1
    return layers, counts


def read_worldcover(bounds, crs, affine, grid_shape):
    """Read native COG windows only; aggregate each exclusion class by maximum.

    Binary class reprojection avoids nearest-neighbor loss of small exclusion
    pixels. Zeros in the known-coverage mask remain ineligible.
    """
    key_spec = [list(bounds), crs.to_string(), list(affine), list(grid_shape)]
    key = 'screen-wc-v1:' + hashlib.sha256(json.dumps(key_spec).encode()).hexdigest()
    cached = CACHE.get(key)
    if cached is not None:
        return cached
    masks = {name: np.zeros(grid_shape, dtype=np.uint8)
             for name in ('trees', 'developed', 'water', 'known')}
    groups = {'trees': [10, 95], 'developed': [50], 'water': [80, 90]}
    w, s, e, n = bounds
    sources = []
    started = time.monotonic()
    try:
        with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN='EMPTY_DIR',
                          CPL_VSIL_CURL_ALLOWED_EXTENSIONS='.tif', GDAL_HTTP_TIMEOUT='25',
                          GDAL_HTTP_MAX_RETRY='0', GDAL_CACHEMAX=32 * 1024**2):
            for lat in range(3 * math.floor(s/3), 3 * math.floor(n/3) + 1, 3):
                for lon in range(3 * math.floor(w/3), 3 * math.floor(e/3) + 1, 3):
                    if time.monotonic() - started > 65:
                        raise ValueError('Land-cover retrieval timed out. Try a smaller deployment area.')
                    tile = f'{"N" if lat >= 0 else "S"}{abs(lat):02d}{"E" if lon >= 0 else "W"}{abs(lon):03d}'
                    url = f'{WORLD_COVER_ROOT}/ESA_WorldCover_10m_2021_v200_{tile}_Map.tif'
                    with rasterio.open(url) as src:
                        left, bottom = max(w, src.bounds.left), max(s, src.bounds.bottom)
                        right, top = min(e, src.bounds.right), min(n, src.bounds.top)
                        if left >= right or bottom >= top:
                            continue
                        window = from_bounds(left, bottom, right, top, src.transform)
                        x0, y0 = math.floor(window.col_off), math.floor(window.row_off)
                        x1, y1 = math.ceil(window.col_off+window.width), math.ceil(window.row_off+window.height)
                        window = Window(x0, y0, x1-x0, y1-y0)
                        if window.width * window.height > 10_000_000:
                            raise ValueError('Land-cover window is too large. Reduce the search radius.')
                        data = src.read(1, window=window)
                        for name in masks:
                            source = (np.isin(data, groups[name]) if name != 'known' else data != 0).astype(np.uint8)
                            target = np.zeros(grid_shape, dtype=np.uint8)
                            reproject(source, target, src_transform=src.window_transform(window),
                                      src_crs=src.crs, dst_transform=affine, dst_crs=crs,
                                      resampling=Resampling.max, dst_nodata=0, num_threads=1)
                            np.maximum(masks[name], target, out=masks[name])
                    sources.append(url)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError('WorldCover land-cover data are unavailable. Optimization was not run; try again later.') from exc
    result = {'masks': masks, 'tiles': sources, 'retrieved_at': datetime.now(timezone.utc).isoformat()}
    CACHE.set(key, result, expire=7*86400)
    return result


@lru_cache(maxsize=4)
def southern_sector_kernel(resolution=RESOLUTION, distance=SECTOR_DISTANCE):
    """SE–S–SW (135–225 degrees clockwise from north), in image row order.

    A convex circumscribed arc and cell-overlap tests round exclusions outward.
    A source cell represents its whole area, not just its center.
    """
    angles = np.linspace(math.radians(135), math.radians(225), 65)
    radius = distance / math.cos((angles[1]-angles[0])/2)
    sector = Polygon([(0, 0)] + [(radius*math.sin(a), radius*math.cos(a)) for a in angles])
    half = math.ceil(distance/resolution) + 2
    kernel = np.zeros((2*half+1, 2*half+1), dtype=bool)
    for row in range(-half, half+1):
        for col in range(-half, half+1):
            x, y = col*resolution, -row*resolution
            kernel[row+half, col+half] = sector.intersects(box(x-resolution, y-resolution, x+resolution, y+resolution))
    return kernel


def exclusion_mask(obstacles, water, developed, known):
    # Overlap-add keeps the 500 m sector practical on a regional raster.
    kernel = southern_sector_kernel().astype(np.float32)
    directional = oaconvolve(obstacles.astype(np.float32), kernel, mode='same') > 0.5
    return directional | water.astype(bool) | developed.astype(bool) | ~known.astype(bool)


def prepare_feasible_area(polygon, crs, road_distance_m=100):
    start = time.monotonic()
    road_distance_m = float(road_distance_m)
    if not math.isfinite(road_distance_m) or not 10 <= road_distance_m <= 500:
        raise ValueError('Road proximity must be between 10 and 500 metres.')
    forward = Transformer.from_crs(4326, crs, always_xy=True)
    projected = transform(forward.transform, polygon)
    margin = max(road_distance_m, SECTOR_DISTANCE) + 4*RESOLUTION
    west, south, east, north = projected.buffer(margin).bounds
    west, south = math.floor(west/RESOLUTION)*RESOLUTION, math.floor(south/RESOLUTION)*RESOLUTION
    east, north = math.ceil(east/RESOLUTION)*RESOLUTION, math.ceil(north/RESOLUTION)*RESOLUTION
    width, height = round((east-west)/RESOLUTION), round((north-south)/RESOLUTION)
    if width*height > MAX_PIXELS:
        raise ValueError('The local screening window exceeds 1,000 km². Reduce the search radius.')
    affine = from_origin(west, north, RESOLUTION, RESOLUTION)
    grid_shape = (height, width)
    bounds = transform_bounds(crs, 'EPSG:4326', west, south, east, north, densify_pts=21)
    osm = fetch_osm(bounds)
    layers, counts = osm_layers(osm['features'], forward, box(west, south, east, north))
    if not layers['roads']:
        raise ValueError('No eligible mapped roads were found. Choose another deployment area.')
    wc = read_worldcover(bounds, crs, affine, grid_shape)
    masks = {name: value.astype(bool) for name, value in wc['masks'].items()}
    for name, target in [('obstacles', 'trees'), ('water', 'water'), ('developed', 'developed')]:
        if layers[name]:
            masks[target] |= rasterize(((g, 1) for g in layers[name]), out_shape=grid_shape,
                                        transform=affine, all_touched=True, dtype='uint8').astype(bool)
    blocked = exclusion_mask(masks['trees'], masks['water'], masks['developed'], masks['known'])
    inside = rasterize([(projected, 1)], out_shape=grid_shape, transform=affine,
                       all_touched=True, dtype='uint8').astype(bool)
    eligible = inside & ~blocked
    if not eligible.any():
        raise ValueError('No deployment space remains after obstacle and land-cover screening.')
    pieces, coordinates = [], 0
    for geometry, value in shapes(eligible.astype('uint8'), mask=eligible, transform=affine):
        if value:
            piece = shape(geometry)
            coordinates += get_num_coordinates(piece)
            pieces.append(piece)
        if len(pieces) > 5000 or coordinates > 100_000:
            raise ValueError('The screened area is too fragmented. Reduce the search radius.')
    open_land = unary_union(pieces).intersection(projected)
    roads = unary_union(layers['roads'])
    corridor = roads.buffer(road_distance_m, quad_segs=8)
    feasible = polygonal(make_valid(open_land.intersection(corridor)))
    # No simplification: it could reopen a blocked cell or fill a water hole.
    if feasible.is_empty or feasible.area < 1:
        raise ValueError('No deployment space remains near eligible roads. Increase road proximity or draw another area.')
    if get_num_coordinates(feasible) > MAX_VERTICES:
        raise ValueError('The screened area is too detailed for this server. Reduce the search radius.')
    metadata = {
        'method': 'Automatic 2-D exclusions; conservative 10 m grid; road proximity',
        'grid_resolution_m': RESOLUTION, 'obstacle_sector_distance_m': SECTOR_DISTANCE,
        'obstacle_sector_bearings_deg': [135, 225],
        'sector_direction': 'From each building/tree feature toward SE through S to SW',
        'road_proximity_m': road_distance_m,
        'drawn_area_km2': projected.area/1e6, 'feasible_area_km2': feasible.area/1e6,
        'excluded_percent': 100*(1-feasible.area/projected.area),
        'osm_feature_counts': counts, 'osm_retrieved_at': osm['retrieved_at'],
        'osm_timestamp': osm.get('osm_timestamp'),
        'osm_endpoint': osm.get('endpoint', OVERPASS_URL),
        'worldcover': 'ESA WorldCover 2021 v200', 'worldcover_tiles': wc['tiles'],
        'worldcover_retrieved_at': wc['retrieved_at'],
        'sources': ['© OpenStreetMap contributors, ODbL', 'ESA WorldCover 2021 v200, CC BY 4.0'],
        'limitations': 'Historical/incomplete mapping; conservative cell-edge rounding; road proximity does not verify access or permission; no height, beam blockage or attenuation model.',
        'seconds': time.monotonic()-start,
    }
    return feasible, metadata


def review_sites(result, search_radius_km, road_distance_m):
    """Screen the intersection of the drawn area and a circle around the BTST result."""
    radius = float(search_radius_km)
    if not math.isfinite(radius) or not 0.25 <= radius <= 15:
        raise ValueError('Choose a site search radius between 0.25 and 15 km.')
    lon, lat = result['longitude'], result['latitude']
    crs = CRS.from_proj4(f'+proj=aeqd +lat_0={lat} +lon_0={lon} +datum=WGS84 +units=m')
    forward = Transformer.from_crs(4326, crs, always_xy=True)
    backward = Transformer.from_crs(crs, 4326, always_xy=True)
    origin = Point(0, 0)
    drawn = transform(forward.transform, shape(result['deployment_polygon']))
    window = polygonal(drawn.intersection(origin.buffer(radius * 1000, quad_segs=64)))
    if window.is_empty:
        raise ValueError('There is no drawn deployment area within the search radius.')
    feasible, metadata = prepare_feasible_area(
        transform(backward.transform, window), crs, road_distance_m)
    metadata['search_radius_km'] = radius
    metadata['search_area_km2'] = metadata.pop('drawn_area_km2')
    parts = list(feasible.geoms) if feasible.geom_type == 'MultiPolygon' else [feasible]
    nearest_parts = sorted(parts, key=origin.distance)[:5]
    candidates = []
    for part in nearest_parts:
        # Move inside the patch where space allows, rather than selecting its boundary.
        interior = part.buffer(-RESOLUTION / 2)
        site = part.representative_point() if interior.is_empty else nearest_points(origin, interior)[1]
        x, y = backward.transform(site.x, site.y)
        candidates.append({'longitude': x, 'latitude': y,
                           'distance_m': origin.distance(site), 'patch_area_m2': part.area})
    candidates.sort(key=lambda site: site['distance_m'])
    return {'screening': metadata, 'search_polygon': mapping(transform(backward.transform, window)),
            'feasible_polygon': mapping(transform(backward.transform, feasible)),
            'candidates': candidates}
