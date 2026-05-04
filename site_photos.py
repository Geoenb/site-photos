"""
Generate a PDF report and/or a GeoJSON map layer from a folder of
site-inspection photos.

Three CLI entry points are provided in sibling scripts:
  * images_to_pdf.py       - PDF only
  * images_to_geojson.py   - GeoJSON + thumbnails only
  * images_to_report.py    - both, sharing one sort pass

Library usage:
    from site_photos import generate_pdf, generate_geojson, generate_both
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import URLError

from PIL import Image, ImageDraw, ImageFont, ExifTags
from pillow_heif import register_heif_opener
from fpdf import FPDF
from tqdm import tqdm

register_heif_opener()

log = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".heic", ".heif", ".png", ".tif", ".tiff"}

FONT_CANDIDATES = [
    "arial.ttf", "Arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "C:/Windows/Fonts/arial.ttf",
]

# ---------------------------------------------------------------------------
# Basemap providers. Each entry: (url_template, attribution).
# URL templates use {z}, {x}, {y} placeholders.
# ---------------------------------------------------------------------------

BASEMAPS = {
    "kartverket-topo": (
        "https://cache.kartverket.no/v1/wmts/1.0.0/topo/default/webmercator/{z}/{y}/{x}.png",
        "© Kartverket",
    ),
    "kartverket-graatone": (
        "https://cache.kartverket.no/v1/wmts/1.0.0/topograatone/default/webmercator/{z}/{y}/{x}.png",
        "© Kartverket",
    ),
    "osm": (
        "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        "© OpenStreetMap contributors",
    ),
}

DEFAULT_TILE_USER_AGENT = "site-photos-script/1.0 (geotechnical befaring tool)"
TILE_SIZE = 256
MAX_ZOOM = 18


# ===========================================================================
# EXIF
# ===========================================================================

@dataclass
class ExifData:
    description: str = ""
    make: str = ""
    model: str = ""
    datetime: str = ""
    artist: str = ""  # EXIF 'Artist' field - typically photographer name/initials
    gps_lat: float | None = None
    gps_lon: float | None = None
    gps_direction: float | None = None

    @property
    def camera(self) -> str:
        return f"{self.make} {self.model}".strip()

    @property
    def gps_str(self) -> str:
        if self.gps_lat is None or self.gps_lon is None:
            return ""
        return f"{self.gps_lat:.5f}, {self.gps_lon:.5f}"

    @property
    def has_gps(self) -> bool:
        return self.gps_lat is not None and self.gps_lon is not None


def _dms_to_decimal(dms, ref: str) -> float | None:
    try:
        d, m, s = [float(x[0]) / float(x[1]) if isinstance(x, tuple) else float(x) for x in dms]
        value = d + m / 60 + s / 3600
        if ref in ("S", "W"):
            value = -value
        return value
    except Exception:
        return None


def get_exif_data(image: Image.Image) -> ExifData:
    data = ExifData()
    try:
        exif = image.getexif()
        if not exif:
            return data
        tagged = {ExifTags.TAGS.get(k, k): v for k, v in exif.items()}
        data.description = str(tagged.get("ImageDescription", "") or "")
        data.make = str(tagged.get("Make", "") or "").strip()
        data.model = str(tagged.get("Model", "") or "").strip()
        data.datetime = str(tagged.get("DateTime", "") or "")
        # Artist is where photographer name/initials live. Fall back to
        # Copyright if Artist is empty, since some workflows use that instead.
        artist = str(tagged.get("Artist", "") or "").strip()
        if not artist:
            artist = str(tagged.get("Copyright", "") or "").strip()
        data.artist = artist

        gps_ifd = exif.get_ifd(ExifTags.IFD.GPSInfo)
        if gps_ifd:
            gps = {ExifTags.GPSTAGS.get(k, k): v for k, v in gps_ifd.items()}
            data.gps_lat = _dms_to_decimal(gps.get("GPSLatitude"), gps.get("GPSLatitudeRef", "N"))
            data.gps_lon = _dms_to_decimal(gps.get("GPSLongitude"), gps.get("GPSLongitudeRef", "E"))
            direction = gps.get("GPSImgDirection")
            if direction is not None:
                try:
                    data.gps_direction = float(direction) % 360
                except (TypeError, ValueError):
                    pass
    except Exception as e:
        log.debug("EXIF read failed: %s", e)
    return data


def read_datetime_fast(path: Path) -> str:
    """Read only the EXIF DateTime header without decoding pixels."""
    try:
        with Image.open(path) as img:
            exif = img.getexif()
            if not exif:
                return ""
            dt = exif.get(306)  # DateTime
            return str(dt) if dt else ""
    except Exception:
        return ""


def parse_azimuth(exif: ExifData) -> int | None:
    if exif.gps_direction is not None:
        return round(exif.gps_direction / 10) * 10
    upper = (exif.description or "").upper()
    if "AZIMUTH=" not in upper:
        return None
    try:
        token = upper.split("AZIMUTH=", 1)[1].split()[0].rstrip(",;")
        return round(int(float(token)) / 10) * 10
    except (ValueError, IndexError):
        return None


def read_gps_fast(path: Path) -> tuple[float | None, float | None, float | None]:
    """
    Read GPS lat/lon/heading from EXIF without decoding pixel data.
    Returns (lat, lon, heading) — any of which may be None.
    """
    try:
        with Image.open(path) as img:
            exif = img.getexif()
            if not exif:
                return (None, None, None)
            gps_ifd = exif.get_ifd(ExifTags.IFD.GPSInfo)
            if not gps_ifd:
                return (None, None, None)
            gps = {ExifTags.GPSTAGS.get(k, k): v for k, v in gps_ifd.items()}
            lat = _dms_to_decimal(gps.get("GPSLatitude"), gps.get("GPSLatitudeRef", "N"))
            lon = _dms_to_decimal(gps.get("GPSLongitude"), gps.get("GPSLongitudeRef", "E"))
            heading = None
            d = gps.get("GPSImgDirection")
            if d is not None:
                try:
                    heading = float(d) % 360
                except (TypeError, ValueError):
                    pass
            return (lat, lon, heading)
    except Exception:
        return (None, None, None)


# ===========================================================================
# Minimap: tile math, fetching, rendering
# ===========================================================================

def _meters_per_pixel(lat_deg: float, zoom: int) -> float:
    """Web Mercator ground resolution at a given latitude and zoom."""
    return 156543.03392 * math.cos(math.radians(lat_deg)) / (2 ** zoom)


def _pick_zoom(lat_deg: float, extent_m: float, target_px: int,
               max_zoom: int = MAX_ZOOM) -> int:
    """
    Pick the largest zoom level z where `extent_m` fits within `target_px`
    native pixels. This gives the most detail without needing to upsample.
    """
    for z in range(max_zoom, 0, -1):
        mpp = _meters_per_pixel(lat_deg, z)
        if extent_m / mpp <= target_px:
            return z
    return 1


def _lonlat_to_global_pixel(lon: float, lat: float, zoom: int) -> tuple[float, float]:
    """Convert lon/lat to global pixel coordinates at the given zoom (Web Mercator)."""
    n = 2 ** zoom
    x = (lon + 180.0) / 360.0 * n * TILE_SIZE
    lat_rad = math.radians(lat)
    y = (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * n * TILE_SIZE
    return (x, y)


def _tile_path(cache_dir: Path, basemap: str, z: int, x: int, y: int) -> Path:
    return cache_dir / basemap / str(z) / str(x) / f"{y}.png"


def _fetch_tile(z: int, x: int, y: int, basemap: str, cache_dir: Path,
                user_agent: str = DEFAULT_TILE_USER_AGENT,
                timeout: float = 10.0) -> Image.Image | None:
    """Fetch one tile, using disk cache. Returns a PIL Image or None on failure."""
    cache_path = _tile_path(cache_dir, basemap, z, x, y)
    if cache_path.exists():
        try:
            with Image.open(cache_path) as im:
                return im.convert("RGBA")
        except Exception:
            cache_path.unlink(missing_ok=True)  # corrupted, refetch

    if basemap not in BASEMAPS:
        log.error("Unknown basemap: %s", basemap)
        return None
    url_template, _ = BASEMAPS[basemap]
    url = url_template.format(z=z, x=x, y=y)
    try:
        req = Request(url, headers={"User-Agent": user_agent})
        with urlopen(req, timeout=timeout) as resp:
            data = resp.read()
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        # Atomic write: temp file + rename so partial reads can't see corrupted data
        tmp = cache_path.with_suffix(".part")
        tmp.write_bytes(data)
        tmp.replace(cache_path)
        with Image.open(BytesIO(data)) as im:
            return im.convert("RGBA")
    except (URLError, OSError, TimeoutError) as e:
        log.warning("Tile fetch failed (%s/%d/%d/%d): %s", basemap, z, x, y, e)
        return None


def _tiles_covering_extent(center_lon: float, center_lat: float,
                           extent_m: float, zoom: int) -> tuple[set[tuple[int, int]],
                                                                 tuple[float, float],
                                                                 tuple[float, float]]:
    """
    Return:
      - set of (tile_x, tile_y) covering a square `extent_m` around the center
      - the global pixel coordinates of the top-left of the bounding box
      - the global pixel coordinates of the bottom-right of the bounding box
    """
    cx, cy = _lonlat_to_global_pixel(center_lon, center_lat, zoom)
    mpp = _meters_per_pixel(center_lat, zoom)
    half_px = (extent_m / mpp) / 2.0
    px0, py0 = cx - half_px, cy - half_px
    px1, py1 = cx + half_px, cy + half_px

    tx0 = int(math.floor(px0 / TILE_SIZE))
    ty0 = int(math.floor(py0 / TILE_SIZE))
    tx1 = int(math.floor(px1 / TILE_SIZE))
    ty1 = int(math.floor(py1 / TILE_SIZE))
    tiles = {(x, y) for x in range(tx0, tx1 + 1) for y in range(ty0, ty1 + 1)}
    return tiles, (px0, py0), (px1, py1)


def prefetch_tiles(points: list[tuple[float, float]], extent_m: float,
                   target_px: int, basemap: str, cache_dir: Path,
                   user_agent: str = DEFAULT_TILE_USER_AGENT) -> dict[tuple[float, float], int]:
    """
    For each point, figure out the tiles it needs and download any not in cache.
    Returns a mapping {(lon, lat): zoom_used} so workers know which zoom to use.
    """
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)

    # Group all points by their picked zoom (varies slightly with latitude)
    point_zoom = {}
    all_tiles_by_zoom: dict[int, set[tuple[int, int]]] = {}
    for lon, lat in points:
        z = _pick_zoom(lat, extent_m, target_px)
        point_zoom[(lon, lat)] = z
        tiles, _, _ = _tiles_covering_extent(lon, lat, extent_m, z)
        all_tiles_by_zoom.setdefault(z, set()).update(tiles)

    total = sum(len(t) for t in all_tiles_by_zoom.values())
    log.info("Minimap basemap '%s': %d unique tiles needed across %d photo(s)",
             basemap, total, len(points))

    # Fetch what's missing. Sequential to be polite to tile servers.
    fetched, cached = 0, 0
    with tqdm(total=total, desc="Tiles", unit="tile") as bar:
        for z, tiles in all_tiles_by_zoom.items():
            for x, y in tiles:
                if _tile_path(cache_dir, basemap, z, x, y).exists():
                    cached += 1
                else:
                    if _fetch_tile(z, x, y, basemap, cache_dir, user_agent) is not None:
                        fetched += 1
                bar.update(1)
    log.info("Tiles: %d cached, %d newly fetched", cached, fetched)
    return point_zoom


def _stitch_minimap(center_lon: float, center_lat: float, extent_m: float,
                    zoom: int, basemap: str, cache_dir: Path,
                    output_size_px: int) -> Image.Image:
    """Build the basemap part of the minimap (no markers yet)."""
    cache_dir = Path(cache_dir)
    tiles, (px0, py0), (px1, py1) = _tiles_covering_extent(
        center_lon, center_lat, extent_m, zoom,
    )
    # Compute bounding box in tile-pixel space
    tx_min = min(t[0] for t in tiles)
    ty_min = min(t[1] for t in tiles)
    tx_max = max(t[0] for t in tiles)
    ty_max = max(t[1] for t in tiles)
    canvas_w = (tx_max - tx_min + 1) * TILE_SIZE
    canvas_h = (ty_max - ty_min + 1) * TILE_SIZE
    canvas = Image.new("RGBA", (canvas_w, canvas_h), (240, 240, 240, 255))

    for tx, ty in tiles:
        tile_img = _fetch_tile(zoom, tx, ty, basemap, cache_dir)
        if tile_img is not None:
            canvas.paste(tile_img, ((tx - tx_min) * TILE_SIZE, (ty - ty_min) * TILE_SIZE))

    # Crop to the requested extent
    crop_x0 = px0 - tx_min * TILE_SIZE
    crop_y0 = py0 - ty_min * TILE_SIZE
    crop_x1 = px1 - tx_min * TILE_SIZE
    crop_y1 = py1 - ty_min * TILE_SIZE
    cropped = canvas.crop((int(crop_x0), int(crop_y0), int(crop_x1), int(crop_y1)))

    # Resize to the requested final size
    return cropped.resize((output_size_px, output_size_px), Image.LANCZOS)


def render_minimap(
    center_lon: float, center_lat: float,
    all_points: list[tuple[float, float]],
    current_index: int,
    heading: float | None,
    extent_m: float,
    output_size_px: int,
    basemap: str,
    cache_dir: Path,
) -> Image.Image:
    """
    Build a complete minimap: basemap + grey dots for other photos +
    red dot/arrow for the current photo. Returns an RGBA image of size
    output_size_px x output_size_px with a thin border.
    """
    zoom = _pick_zoom(center_lat, extent_m, output_size_px)
    basemap_img = _stitch_minimap(
        center_lon, center_lat, extent_m, zoom, basemap, cache_dir, output_size_px,
    )

    # Compute pixel position of any (lon, lat) within the minimap
    cx_global, cy_global = _lonlat_to_global_pixel(center_lon, center_lat, zoom)
    mpp = _meters_per_pixel(center_lat, zoom)
    half_px_native = (extent_m / mpp) / 2.0
    scale = output_size_px / (extent_m / mpp)  # output px per native px

    def project(lon, lat):
        gx, gy = _lonlat_to_global_pixel(lon, lat, zoom)
        # Position relative to the minimap's top-left in native pixels
        dx_native = gx - (cx_global - half_px_native)
        dy_native = gy - (cy_global - half_px_native)
        return (dx_native * scale, dy_native * scale)

    draw = ImageDraw.Draw(basemap_img)

    # Draw other photo locations as small grey circles
    other_r = max(3, output_size_px // 100)
    for i, (lon, lat) in enumerate(all_points):
        if i == current_index:
            continue
        x, y = project(lon, lat)
        if 0 <= x < output_size_px and 0 <= y < output_size_px:
            draw.ellipse((x - other_r, y - other_r, x + other_r, y + other_r),
                         fill=(80, 80, 80, 255), outline=(255, 255, 255, 255), width=1)

    # Draw current photo: red dot, plus heading arrow if known
    cx, cy = project(center_lon, center_lat)
    cur_r = max(6, output_size_px // 50)
    if heading is not None:
        arrow_len = output_size_px // 5
        rad = math.radians(heading)
        ax = cx + arrow_len * math.sin(rad)
        ay = cy - arrow_len * math.cos(rad)
        # Arrow shaft
        draw.line((cx, cy, ax, ay), fill=(220, 30, 30, 230), width=max(3, output_size_px // 100))
        # Arrowhead (simple triangle)
        head = arrow_len // 4
        left_rad = rad + math.radians(150)
        right_rad = rad - math.radians(150)
        draw.polygon([
            (ax, ay),
            (ax + head * math.sin(left_rad), ay - head * math.cos(left_rad)),
            (ax + head * math.sin(right_rad), ay - head * math.cos(right_rad)),
        ], fill=(220, 30, 30, 230))
    draw.ellipse((cx - cur_r, cy - cur_r, cx + cur_r, cy + cur_r),
                 fill=(220, 30, 30, 255), outline=(255, 255, 255, 255), width=2)

    # Border
    draw.rectangle((0, 0, output_size_px - 1, output_size_px - 1),
                   outline=(0, 0, 0, 255), width=2)

    # Scale bar (lower-left): show actual distance for ~1/4 of the minimap width
    scale_target_m = extent_m / 4
    # Round to a nice number
    nice_values = [1, 2, 5, 10, 20, 25, 50, 100, 200, 500, 1000]
    scale_m = min(nice_values, key=lambda v: abs(v - scale_target_m))
    scale_px = scale_m / extent_m * output_size_px
    bar_y = output_size_px - 12
    bar_x0 = 8
    bar_x1 = bar_x0 + scale_px
    # White bg under the scale bar for legibility
    draw.rectangle((bar_x0 - 4, bar_y - 14, bar_x1 + 4, bar_y + 4),
                   fill=(255, 255, 255, 200))
    draw.line((bar_x0, bar_y, bar_x1, bar_y), fill=(0, 0, 0, 255), width=2)
    draw.line((bar_x0, bar_y - 3, bar_x0, bar_y + 3), fill=(0, 0, 0, 255), width=2)
    draw.line((bar_x1, bar_y - 3, bar_x1, bar_y + 3), fill=(0, 0, 0, 255), width=2)
    sf = load_font(max(10, output_size_px // 30))
    draw.text((bar_x0, bar_y - 14), f"{scale_m} m", fill=(0, 0, 0, 255), font=sf)

    return basemap_img


# ===========================================================================
# Drawing
# ===========================================================================

def load_font(size: int) -> ImageFont.ImageFont:
    for candidate in FONT_CANDIDATES:
        try:
            return ImageFont.truetype(candidate, size=size)
        except (OSError, IOError):
            continue
    return ImageFont.load_default()


def draw_north_arrow(image: Image.Image, azimuth: int) -> Image.Image:
    draw = ImageDraw.Draw(image)
    width, height = image.size
    cx, cy = width - width // 12, height // 12
    length = max(40, width // 25)
    rad = math.radians(azimuth)
    x_end = cx + length * math.sin(rad)
    y_end = cy - length * math.cos(rad)
    draw.ellipse(
        (cx - length - 8, cy - length - 8, cx + length + 8, cy + length + 8),
        fill=(255, 255, 255, 180),
    )
    draw.line((cx, cy, x_end, y_end), fill="red", width=max(4, length // 12))
    font = load_font(max(16, length // 2))
    draw.text((x_end + 4, y_end - 8), "N", fill="red", font=font)
    return image


def add_metadata_strip(
    image: Image.Image,
    text: str,
    description: str = "",
) -> Image.Image:
    """
    Append a white strip below the image with the main metadata line and,
    optionally, a second line containing the user-written description from
    EXIF.
    """
    width, height = image.size
    font_size = max(14, width // 70)
    font = load_font(font_size)
    line_h = int(font_size * 1.4)
    padding = int(font_size * 0.6)

    lines = 2 if description else 1
    strip_h = max(40, padding * 2 + line_h * lines)

    canvas = Image.new("RGB", (width, height + strip_h), "white")
    canvas.paste(image, (0, 0))
    draw = ImageDraw.Draw(canvas)

    draw.text((10, height + padding), text, fill="black", font=font)
    if description:
        draw.text(
            (10, height + padding + line_h),
            description,
            fill=(60, 60, 60),
            font=font,
        )
    return canvas


def clean_description(description: str) -> str:
    """
    Remove the AZIMUTH=<deg> token (script metadata, not user-facing) and
    collapse whitespace. Returns the human-readable remainder.
    """
    if not description:
        return ""
    # Match 'AZIMUTH=<value>' case-insensitively and strip it out
    cleaned = re.sub(
        r"\s*AZIMUTH\s*=\s*\S+\s*", " ", description, flags=re.IGNORECASE
    )
    return " ".join(cleaned.split()).strip()


# ===========================================================================
# File discovery / sorting
# ===========================================================================

def find_images(folder: Path) -> list[Path]:
    return [p for p in folder.iterdir()
            if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS]


def sort_images(paths: list[Path], by: str = "name", workers: int = 1) -> list[Path]:
    if by != "datetime":
        return sorted(paths, key=lambda p: p.name.lower())

    log.info("Reading EXIF datetimes for sort...")
    if workers > 1 and len(paths) > 10:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            times = list(tqdm(
                pool.map(read_datetime_fast, paths),
                total=len(paths), desc="Sorting", unit="img",
            ))
    else:
        times = [read_datetime_fast(p) for p in tqdm(paths, desc="Sorting", unit="img")]
    paired = [(t or p.name, p) for t, p in zip(times, paths)]
    paired.sort(key=lambda x: x[0])
    return [p for _, p in paired]


# ===========================================================================
# Per-image worker (PDF page)
# ===========================================================================

@dataclass
class PageJob:
    index: int
    src_path: str
    tmp_path: str
    max_width: int | None
    project_name: str
    project_number: str
    draw_arrow: bool
    include_gps: bool
    # Minimap params - set when minimap rendering is enabled
    minimap_enabled: bool = False
    minimap_extent_m: float = 100.0
    minimap_size_px: int = 400
    minimap_basemap: str = "kartverket-topo"
    minimap_cache_dir: str = ""
    # Full list of (lon, lat) for all photos in this run; current photo's
    # index in that list. Empty if minimaps are disabled.
    all_points: list = field(default_factory=list)
    point_index: int = -1
    # Current photo's heading (degrees, 0-360) or None
    heading: float | None = None


@dataclass
class PageResult:
    index: int
    tmp_path: str
    width: int
    height: int
    src_name: str
    # Also carry EXIF bits needed by GeoJSON - so we only decode once if
    # both outputs are requested.
    gps_lat: float | None = None
    gps_lon: float | None = None
    gps_direction: float | None = None
    azimuth: int | None = None
    datetime: str = ""
    camera: str = ""
    artist: str = ""
    description: str = ""
    error: str | None = None


def _resize_if_needed(image: Image.Image, max_width: int | None) -> Image.Image:
    if max_width is None or image.width <= max_width:
        return image
    ratio = max_width / image.width
    return image.resize((max_width, int(image.height * ratio)), Image.BILINEAR)


def process_one_image(job: PageJob) -> PageResult:
    try:
        src = Path(job.src_path)
        with Image.open(src) as img:
            img.load()
            if img.mode != "RGB":
                img = img.convert("RGB")

            exif = get_exif_data(img)
            azimuth = parse_azimuth(exif)
            description = clean_description(exif.description)

            img = _resize_if_needed(img, job.max_width)

            # Decide annotation: minimap (if enabled and we have GPS) or
            # north arrow (legacy fallback).
            minimap_used = False
            if (job.minimap_enabled and exif.has_gps
                    and job.point_index >= 0 and job.all_points):
                try:
                    mm_size = min(
                        job.minimap_size_px,
                        # Don't let minimap exceed 30% of image width
                        int(img.width * 0.30),
                    )
                    minimap = render_minimap(
                        center_lon=exif.gps_lon, center_lat=exif.gps_lat,
                        all_points=job.all_points,
                        current_index=job.point_index,
                        heading=job.heading,
                        extent_m=job.minimap_extent_m,
                        output_size_px=mm_size,
                        basemap=job.minimap_basemap,
                        cache_dir=Path(job.minimap_cache_dir),
                    )
                    # Paste minimap in top-right corner with a small inset
                    inset = max(10, img.width // 100)
                    paste_x = img.width - mm_size - inset
                    paste_y = inset
                    img_rgba = img.convert("RGBA")
                    img_rgba.paste(minimap, (paste_x, paste_y), minimap)
                    img = img_rgba.convert("RGB")
                    minimap_used = True
                except Exception as e:
                    log.warning("Minimap failed for %s: %s", src.name, e)

            if not minimap_used and job.draw_arrow and azimuth is not None:
                img = draw_north_arrow(img, azimuth)

            parts = [src.name]
            if exif.artist:
                parts.append(exif.artist)
            if exif.camera:
                parts.append(exif.camera)
            if exif.datetime:
                parts.append(exif.datetime)
            if job.include_gps and exif.gps_str:
                parts.append(f"GPS {exif.gps_str}")
            if job.project_number or job.project_name:
                parts.append(f"{job.project_number} - {job.project_name}".strip(" -"))
            meta_text = " | ".join(parts)

            annotated = add_metadata_strip(img, meta_text, description=description)
            annotated.save(job.tmp_path, "JPEG", quality=85, optimize=False)
            return PageResult(
                index=job.index, tmp_path=job.tmp_path,
                width=annotated.size[0], height=annotated.size[1],
                src_name=src.name,
                gps_lat=exif.gps_lat, gps_lon=exif.gps_lon,
                gps_direction=exif.gps_direction, azimuth=azimuth,
                datetime=exif.datetime, camera=exif.camera,
                artist=exif.artist, description=description,
            )
    except Exception as e:
        return PageResult(
            index=job.index, tmp_path="", width=0, height=0,
            src_name=Path(job.src_path).name, error=str(e),
        )


# ===========================================================================
# Thumbnail worker (GeoJSON)
# ===========================================================================

@dataclass
class ThumbJob:
    index: int
    src_path: str
    thumb_path: str
    max_width: int = 640


@dataclass
class ThumbResult:
    index: int
    thumb_path: str
    src_name: str
    gps_lat: float | None = None
    gps_lon: float | None = None
    gps_direction: float | None = None
    azimuth: int | None = None
    datetime: str = ""
    camera: str = ""
    artist: str = ""
    description: str = ""
    error: str | None = None


def process_one_thumbnail(job: ThumbJob) -> ThumbResult:
    try:
        src = Path(job.src_path)
        with Image.open(src) as img:
            img.load()
            if img.mode != "RGB":
                img = img.convert("RGB")
            exif = get_exif_data(img)
            azimuth = parse_azimuth(exif)
            description = clean_description(exif.description)
            thumb = _resize_if_needed(img, job.max_width)
            thumb.save(job.thumb_path, "JPEG", quality=78, optimize=True)
            return ThumbResult(
                index=job.index, thumb_path=job.thumb_path, src_name=src.name,
                gps_lat=exif.gps_lat, gps_lon=exif.gps_lon,
                gps_direction=exif.gps_direction, azimuth=azimuth,
                datetime=exif.datetime, camera=exif.camera,
                artist=exif.artist, description=description,
            )
    except Exception as e:
        return ThumbResult(
            index=job.index, thumb_path="", src_name=Path(job.src_path).name,
            error=str(e),
        )


# ===========================================================================
# Output builders
# ===========================================================================

def _build_pdf_from_results(results: list[PageResult], output_pdf: Path) -> int:
    pdf = FPDF(unit="pt")
    written = 0
    for res in results:
        if res is None or res.error or not res.tmp_path:
            continue
        pdf.add_page(format=(res.width, res.height))
        pdf.image(res.tmp_path, x=0, y=0)
        written += 1
    pdf.output(str(output_pdf))
    return written


def _build_geojson(
    features_data: list[dict],
    output_geojson: Path,
    pdf_filename: str | None = None,
) -> int:
    """Write a GeoJSON FeatureCollection from a list of attribute dicts."""
    features = []
    for attrs in features_data:
        lon = attrs.pop("_lon")
        lat = attrs.pop("_lat")
        if pdf_filename and "pdf_page" in attrs:
            attrs["pdf_page_link"] = f"{pdf_filename}#page={attrs['pdf_page']}"
        features.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [lon, lat]},
            "properties": attrs,
        })
    fc = {"type": "FeatureCollection", "features": features}
    output_geojson.write_text(json.dumps(fc, indent=2), encoding="utf-8")
    return len(features)


# ===========================================================================
# Public API
# ===========================================================================

def _resolve_workers(workers: int | None) -> int:
    if workers is None:
        workers = min(8, os.cpu_count() or 4)
    return max(1, workers)


def _gather_points(images: list[Path], workers: int
                   ) -> tuple[list[tuple[float | None, float | None, float | None]],
                              list[int]]:
    """
    Read GPS for every image in parallel. Returns a list of (lat, lon, heading)
    tuples (one per image, in input order) and a list of indices of images
    that have valid GPS.
    """
    log.info("Reading GPS data for minimap pre-pass...")
    if workers > 1 and len(images) > 10:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            triples = list(tqdm(
                pool.map(read_gps_fast, images),
                total=len(images), desc="GPS scan", unit="img",
            ))
    else:
        triples = [read_gps_fast(p) for p in tqdm(images, desc="GPS scan", unit="img")]
    has_gps = [i for i, (lat, lon, _) in enumerate(triples)
               if lat is not None and lon is not None]
    return triples, has_gps


def generate_pdf(
    folder_path: str | Path,
    output_pdf: str | Path,
    project_name: str = "",
    project_number: str = "",
    max_width: int | None = 2000,
    sort_by: str = "name",
    draw_arrow: bool = True,
    include_gps: bool = True,
    workers: int | None = None,
    # Minimap options
    minimap: bool = True,
    minimap_extent_m: float = 100.0,
    minimap_size_px: int = 400,
    minimap_basemap: str = "kartverket-topo",
    tile_cache_dir: str | Path | None = None,
) -> Path:
    """Build a PDF from images in a folder. Returns the PDF path."""
    folder = Path(folder_path)
    output = Path(output_pdf)
    if not folder.is_dir():
        raise FileNotFoundError(f"Folder not found: {folder}")
    output.parent.mkdir(parents=True, exist_ok=True)

    workers = _resolve_workers(workers)
    images = find_images(folder)
    if not images:
        raise ValueError(f"No supported images found in {folder}")
    log.info("Found %d images. Using %d worker(s).", len(images), workers)
    images = sort_images(images, by=sort_by, workers=workers)

    # Minimap pre-pass: read GPS for all images, fetch all unique tiles.
    triples: list = []
    points: list[tuple[float, float]] = []
    point_indices: list[int] = []
    if minimap:
        if tile_cache_dir is None:
            tile_cache_dir = Path.home() / ".cache" / "site_photos" / "tiles"
        tile_cache_dir = Path(tile_cache_dir)
        triples, has_gps = _gather_points(images, workers)
        if has_gps:
            points = [(triples[i][1], triples[i][0]) for i in has_gps]  # (lon, lat)
            # Map image-index -> point-index
            point_indices = [-1] * len(images)
            for j, i in enumerate(has_gps):
                point_indices[i] = j
            try:
                prefetch_tiles(
                    points, minimap_extent_m, minimap_size_px,
                    minimap_basemap, tile_cache_dir,
                )
            except Exception as e:
                log.warning("Tile prefetch failed: %s; minimaps may be incomplete", e)
        else:
            log.info("No images have GPS data; minimaps disabled, falling back to north arrow.")
            minimap = False

    start = time.time()
    with tempfile.TemporaryDirectory(prefix="imgpdf_") as tmp_dir:
        tmp = Path(tmp_dir)
        jobs = []
        for i, p in enumerate(images):
            job = PageJob(
                index=i, src_path=str(p),
                tmp_path=str(tmp / f"page_{i:05}.jpg"),
                max_width=max_width,
                project_name=project_name, project_number=project_number,
                draw_arrow=draw_arrow, include_gps=include_gps,
            )
            if minimap and triples:
                lat, lon, heading = triples[i]
                if lat is not None and lon is not None:
                    job.minimap_enabled = True
                    job.minimap_extent_m = minimap_extent_m
                    job.minimap_size_px = minimap_size_px
                    job.minimap_basemap = minimap_basemap
                    job.minimap_cache_dir = str(tile_cache_dir)
                    job.all_points = points
                    job.point_index = point_indices[i]
                    job.heading = heading
            jobs.append(job)
        results = _run_parallel(jobs, process_one_image, workers, "Processing")
        log.info("Assembling PDF...")
        written = _build_pdf_from_results(results, output)

    elapsed = round(time.time() - start, 1)
    log.info("PDF saved to %s (%d pages, %.1fs)", output, written, elapsed)
    return output


def generate_geojson(
    folder_path: str | Path,
    output_geojson: str | Path,
    project_name: str = "",
    project_number: str = "",
    thumbnail_dir: str | Path | None = None,
    thumbnail_base_url: str = "",
    thumbnail_width: int = 640,
    sort_by: str = "name",
    workers: int | None = None,
    pdf_filename: str | None = None,
    page_numbers: dict[str, int] | None = None,
) -> Path:
    """
    Build a GeoJSON FeatureCollection of points (one per geotagged image)
    and write JPEG thumbnails alongside. Returns the GeoJSON path.

    If `page_numbers` is provided (mapping src filename -> 1-based page),
    features get a pdf_page attribute matching the PDF layout.
    """
    folder = Path(folder_path)
    output = Path(output_geojson)
    if not folder.is_dir():
        raise FileNotFoundError(f"Folder not found: {folder}")
    output.parent.mkdir(parents=True, exist_ok=True)

    if thumbnail_dir is None:
        thumbnail_dir = output.parent / "thumbnails"
    thumb_dir = Path(thumbnail_dir)
    thumb_dir.mkdir(parents=True, exist_ok=True)

    workers = _resolve_workers(workers)
    images = find_images(folder)
    if not images:
        raise ValueError(f"No supported images found in {folder}")
    log.info("Found %d images. Using %d worker(s).", len(images), workers)
    images = sort_images(images, by=sort_by, workers=workers)

    start = time.time()
    jobs = [
        ThumbJob(
            index=i, src_path=str(p),
            thumb_path=str(thumb_dir / f"{p.stem}.jpg"),
            max_width=thumbnail_width,
        )
        for i, p in enumerate(images)
    ]
    results: list[ThumbResult] = _run_parallel(
        jobs, process_one_thumbnail, workers, "Thumbnails"
    )

    features_data = []
    skipped_no_gps = 0
    skipped_error = 0
    for res in results:
        if res.error:
            skipped_error += 1
            continue
        if res.gps_lat is None or res.gps_lon is None:
            skipped_no_gps += 1
            continue

        thumb_name = Path(res.thumb_path).name
        if thumbnail_base_url:
            thumb_url = f"{thumbnail_base_url.rstrip('/')}/{thumb_name}"
        else:
            # Relative path - works in ArcGIS Pro, not AGOL
            thumb_url = f"thumbnails/{thumb_name}"

        attrs = {
            "filename": res.src_name,
            "datetime": res.datetime,
            "artist": res.artist,
            "camera": res.camera,
            "description": res.description,
            "azimuth": res.azimuth,
            "heading_exact": res.gps_direction,
            "project_number": project_number,
            "project_name": project_name,
            "thumbnail_url": thumb_url,
            # HTML snippet that AGOL popups can render via a Rich Text element
            "thumbnail_html": f'<img src="{thumb_url}" style="max-width:400px;">',
            "_lon": res.gps_lon,
            "_lat": res.gps_lat,
        }
        if page_numbers is not None:
            attrs["pdf_page"] = page_numbers.get(res.src_name)
        features_data.append(attrs)

    written = _build_geojson(features_data, output, pdf_filename=pdf_filename)

    elapsed = round(time.time() - start, 1)
    log.info(
        "GeoJSON saved to %s (%d features, %d no-GPS, %d errors, %.1fs)",
        output, written, skipped_no_gps, skipped_error, elapsed,
    )
    log.info("Thumbnails in %s", thumb_dir)
    if not thumbnail_base_url:
        log.warning(
            "No --thumbnail-base-url set. Thumbnail paths are relative, which "
            "works in ArcGIS Pro but NOT ArcGIS Online. Upload the thumbnails "
            "folder somewhere web-accessible and re-run with --thumbnail-base-url "
            "https://... to bake absolute URLs into the GeoJSON."
        )
    return output


def generate_both(
    folder_path: str | Path,
    output_dir: str | Path,
    project_name: str = "",
    project_number: str = "",
    max_width: int | None = 2000,
    thumbnail_width: int = 640,
    thumbnail_base_url: str = "",
    sort_by: str = "name",
    draw_arrow: bool = True,
    include_gps: bool = True,
    workers: int | None = None,
    basename: str = "report",
    # Minimap options
    minimap: bool = True,
    minimap_extent_m: float = 100.0,
    minimap_size_px: int = 400,
    minimap_basemap: str = "kartverket-topo",
    tile_cache_dir: str | Path | None = None,
) -> tuple[Path, Path]:
    """
    Produce both a PDF and a GeoJSON from the same sorted input, so page
    numbers in the GeoJSON match the PDF.
    """
    folder = Path(folder_path)
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    workers = _resolve_workers(workers)
    images = find_images(folder)
    if not images:
        raise ValueError(f"No supported images found in {folder}")
    log.info("Found %d images. Using %d worker(s).", len(images), workers)
    images = sort_images(images, by=sort_by, workers=workers)

    # Map filename -> 1-based page index (same order for both outputs)
    page_numbers = {p.name: i + 1 for i, p in enumerate(images)}

    # Minimap pre-pass
    triples: list = []
    points: list[tuple[float, float]] = []
    point_indices: list[int] = []
    if minimap:
        if tile_cache_dir is None:
            tile_cache_dir = Path.home() / ".cache" / "site_photos" / "tiles"
        tile_cache_dir = Path(tile_cache_dir)
        triples, has_gps = _gather_points(images, workers)
        if has_gps:
            points = [(triples[i][1], triples[i][0]) for i in has_gps]
            point_indices = [-1] * len(images)
            for j, i in enumerate(has_gps):
                point_indices[i] = j
            try:
                prefetch_tiles(
                    points, minimap_extent_m, minimap_size_px,
                    minimap_basemap, tile_cache_dir,
                )
            except Exception as e:
                log.warning("Tile prefetch failed: %s; minimaps may be incomplete", e)
        else:
            log.info("No images have GPS data; minimaps disabled.")
            minimap = False

    pdf_path = out_dir / f"{basename}.pdf"
    geojson_path = out_dir / f"{basename}.geojson"

    # --- PDF pass ---
    start = time.time()
    with tempfile.TemporaryDirectory(prefix="imgpdf_") as tmp_dir:
        tmp = Path(tmp_dir)
        page_jobs = []
        for i, p in enumerate(images):
            job = PageJob(
                index=i, src_path=str(p),
                tmp_path=str(tmp / f"page_{i:05}.jpg"),
                max_width=max_width,
                project_name=project_name, project_number=project_number,
                draw_arrow=draw_arrow, include_gps=include_gps,
            )
            if minimap and triples:
                lat, lon, heading = triples[i]
                if lat is not None and lon is not None:
                    job.minimap_enabled = True
                    job.minimap_extent_m = minimap_extent_m
                    job.minimap_size_px = minimap_size_px
                    job.minimap_basemap = minimap_basemap
                    job.minimap_cache_dir = str(tile_cache_dir)
                    job.all_points = points
                    job.point_index = point_indices[i]
                    job.heading = heading
            page_jobs.append(job)
        page_results: list[PageResult] = _run_parallel(
            page_jobs, process_one_image, workers, "PDF pages"
        )
        log.info("Assembling PDF...")
        written_pages = _build_pdf_from_results(page_results, pdf_path)
    log.info("PDF: %d pages in %.1fs", written_pages, time.time() - start)

    # --- Thumbnails pass ---
    start = time.time()
    thumb_dir = out_dir / "thumbnails"
    thumb_dir.mkdir(exist_ok=True)
    thumb_jobs = [
        ThumbJob(
            index=i, src_path=str(p),
            thumb_path=str(thumb_dir / f"{p.stem}.jpg"),
            max_width=thumbnail_width,
        )
        for i, p in enumerate(images)
    ]
    thumb_results: list[ThumbResult] = _run_parallel(
        thumb_jobs, process_one_thumbnail, workers, "Thumbnails"
    )

    features_data = []
    skipped_no_gps = 0
    for res in thumb_results:
        if res.error or res.gps_lat is None or res.gps_lon is None:
            if not res.error:
                skipped_no_gps += 1
            continue
        thumb_name = Path(res.thumb_path).name
        if thumbnail_base_url:
            thumb_url = f"{thumbnail_base_url.rstrip('/')}/{thumb_name}"
        else:
            thumb_url = f"thumbnails/{thumb_name}"
        attrs = {
            "filename": res.src_name,
            "pdf_page": page_numbers.get(res.src_name),
            "datetime": res.datetime,
            "artist": res.artist,
            "camera": res.camera,
            "description": res.description,
            "azimuth": res.azimuth,
            "heading_exact": res.gps_direction,
            "project_number": project_number,
            "project_name": project_name,
            "thumbnail_url": thumb_url,
            "thumbnail_html": f'<img src="{thumb_url}" style="max-width:400px;">',
            "_lon": res.gps_lon,
            "_lat": res.gps_lat,
        }
        features_data.append(attrs)

    written_features = _build_geojson(
        features_data, geojson_path, pdf_filename=pdf_path.name,
    )
    log.info(
        "GeoJSON: %d features (%d skipped, no GPS) in %.1fs",
        written_features, skipped_no_gps, time.time() - start,
    )
    log.info("Outputs in %s", out_dir)
    if not thumbnail_base_url:
        log.warning(
            "No --thumbnail-base-url set. Thumbnail paths are relative. "
            "For ArcGIS Online you must upload 'thumbnails/' somewhere "
            "web-accessible and re-generate with --thumbnail-base-url."
        )
    return pdf_path, geojson_path


# ===========================================================================
# Parallel runner
# ===========================================================================

def _run_parallel(jobs, fn, workers: int, desc: str):
    """Run `fn` over `jobs` in a process pool, returning results in input order."""
    results = [None] * len(jobs)
    if workers == 1:
        for job in tqdm(jobs, desc=desc, unit="img"):
            res = fn(job)
            results[res.index] = res
        return results
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(fn, job): job.index for job in jobs}
        with tqdm(total=len(jobs), desc=desc, unit="img") as bar:
            for fut in as_completed(futures):
                res = fut.result()
                results[res.index] = res
                bar.update(1)
                if getattr(res, "error", None):
                    bar.write(f"  ! {res.src_name}: {res.error}")
    return results


# ===========================================================================
# CLI entry points
# ===========================================================================

def _add_common_args(p):
    p.add_argument("folder", help="Folder containing images")
    p.add_argument("--project-name", default="")
    p.add_argument("--project-number", default="")
    p.add_argument("--sort", choices=["name", "datetime"], default="name")
    p.add_argument("--workers", type=int, default=None)
    p.add_argument("-v", "--verbose", action="store_true")


def _add_minimap_args(p):
    p.add_argument("--no-minimap", action="store_true",
                   help="Disable minimap rendering (falls back to a north arrow).")
    p.add_argument("--minimap-extent", type=float, default=100.0,
                   help="Side length in meters of the square minimap (default: 100).")
    p.add_argument("--minimap-size", type=int, default=400,
                   help="Minimap pixel size on the photo (default: 400).")
    p.add_argument("--basemap", choices=list(BASEMAPS.keys()),
                   default="kartverket-topo",
                   help="Tile basemap (default: kartverket-topo).")
    p.add_argument("--tile-cache-dir", default=None,
                   help="Where to cache downloaded tiles. "
                        "Default: ~/.cache/site_photos/tiles")


def main_pdf(argv=None):
    p = argparse.ArgumentParser(description="Generate a PDF from site photos.")
    _add_common_args(p)
    _add_minimap_args(p)
    p.add_argument("-o", "--output")
    p.add_argument("--max-width", type=int, default=2000)
    p.add_argument("--no-arrow", action="store_true")
    p.add_argument("--no-gps", action="store_true")
    args = p.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )
    folder = Path(args.folder)
    output = Path(args.output) if args.output else folder / "report.pdf"
    generate_pdf(
        folder, output,
        project_name=args.project_name, project_number=args.project_number,
        max_width=args.max_width or None, sort_by=args.sort,
        draw_arrow=not args.no_arrow, include_gps=not args.no_gps,
        workers=args.workers,
        minimap=not args.no_minimap,
        minimap_extent_m=args.minimap_extent,
        minimap_size_px=args.minimap_size,
        minimap_basemap=args.basemap,
        tile_cache_dir=args.tile_cache_dir,
    )
    return 0


def main_geojson(argv=None):
    p = argparse.ArgumentParser(description="Generate a GeoJSON + thumbnails from site photos.")
    _add_common_args(p)
    p.add_argument("-o", "--output", help="Output .geojson path")
    p.add_argument("--thumbnail-dir")
    p.add_argument("--thumbnail-base-url", default="",
                   help="Absolute URL prefix for thumbnails, e.g. "
                        "https://cloud.example.com/s/xyz/download?files=")
    p.add_argument("--thumbnail-width", type=int, default=640)
    args = p.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )
    folder = Path(args.folder)
    output = Path(args.output) if args.output else folder / "photos.geojson"
    generate_geojson(
        folder, output,
        project_name=args.project_name, project_number=args.project_number,
        thumbnail_dir=args.thumbnail_dir,
        thumbnail_base_url=args.thumbnail_base_url,
        thumbnail_width=args.thumbnail_width,
        sort_by=args.sort, workers=args.workers,
    )
    return 0


def main_both(argv=None):
    p = argparse.ArgumentParser(description="Generate PDF + GeoJSON from site photos.")
    _add_common_args(p)
    _add_minimap_args(p)
    p.add_argument("-o", "--output-dir",
                   help="Output directory (default: <folder>)")
    p.add_argument("--basename", default="report",
                   help="Base filename for outputs (default: 'report')")
    p.add_argument("--max-width", type=int, default=2000)
    p.add_argument("--thumbnail-width", type=int, default=640)
    p.add_argument("--thumbnail-base-url", default="")
    p.add_argument("--no-arrow", action="store_true")
    p.add_argument("--no-gps", action="store_true")
    args = p.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )
    folder = Path(args.folder)
    out_dir = Path(args.output_dir) if args.output_dir else folder
    generate_both(
        folder, out_dir,
        project_name=args.project_name, project_number=args.project_number,
        max_width=args.max_width or None,
        thumbnail_width=args.thumbnail_width,
        thumbnail_base_url=args.thumbnail_base_url,
        sort_by=args.sort, draw_arrow=not args.no_arrow,
        include_gps=not args.no_gps, workers=args.workers,
        basename=args.basename,
        minimap=not args.no_minimap,
        minimap_extent_m=args.minimap_extent,
        minimap_size_px=args.minimap_size,
        minimap_basemap=args.basemap,
        tile_cache_dir=args.tile_cache_dir,
    )
    return 0


if __name__ == "__main__":
    # When imported directly rather than through one of the wrappers, default
    # to the combined mode.
    sys.exit(main_both())
