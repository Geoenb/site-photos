# site-photos

Generate a PDF report and a GIS-ready map layer from a folder of geotagged
site-inspection photos. Designed for geotechnical, civil engineering, and
construction *befaring* (site visit) workflows in Norway, but works anywhere.

For each photo the tool reads EXIF metadata (camera, datetime, GPS, heading,
photographer, free-text description) and produces:

- **A multi-page PDF** with one image per page, a metadata strip, and a
  minimap in the corner showing the photo's location relative to all other
  photos in the same set.
- **A GeoJSON layer** (one point per geotagged photo) ready to upload to
  ArcGIS Online or open in QGIS, with attributes including the PDF page
  number for cross-reference.
- **JPEG thumbnails** for embedding in popups.

![example](docs/images/example.png)

## Features

- Handles JPEG, HEIC (iPhone), PNG, and TIFF in the same folder.
- Reads compass heading from EXIF `GPSImgDirection` (written automatically
  by phones with location services enabled) — no special camera app needed.
- Renders Norwegian Kartverket topo basemaps in the per-photo minimap.
  OpenStreetMap and grayscale Kartverket alternatives also available.
- Tile caching: tiles are downloaded once and reused across runs.
- Parallel processing: scales to hundreds of photos.
- Two-line metadata strip on each PDF page: filename / photographer /
  camera / datetime / GPS / project, with the user-written EXIF
  `ImageDescription` on a second line.
- GeoJSON includes `pdf_page` and `pdf_page_link` attributes for direct
  cross-reference back into the report.

## Install

### Option A: Just run the scripts (recommended for non-developers)

Clone this repository or download a ZIP, then install the dependencies:

```
pip install -r requirements.txt
```

That's it. The four scripts in the repo root can be run directly with
`python <script>.py`.

### Option B: Install as a package

```
pip install .
```

This registers three console commands: `images-to-pdf`, `images-to-geojson`,
and `images-to-report`.

## Quick start

The most common use case — generate both a PDF and a GeoJSON from a folder
of photos, sorted by capture time:

```
python images_to_report.py "C:\path\to\photos" \
    --project-number 10216575 \
    --project-name "Befaring byggeplass 2121" \
    --sort datetime
```

This produces `report.pdf`, `report.geojson`, and a `thumbnails/` folder
inside the photo directory.

### PDF only

```
python images_to_pdf.py "C:\path\to\photos" \
    --project-number 10216575 --project-name "Befaring 2121"
```

### GeoJSON only

```
python images_to_geojson.py "C:\path\to\photos" \
    --project-number 10216575 --project-name "Befaring 2121" \
    --thumbnail-base-url "https://your-cloud.example.com/thumbnails"
```

## Common flags

| Flag                   | Default            | Notes                                   |
|------------------------|--------------------|-----------------------------------------|
| `--sort {name,datetime}` | `name`            | `datetime` reads EXIF, fast pre-pass    |
| `--max-width N`        | `2000`             | Resize images wider than N px           |
| `--workers N`          | min(8, CPUs)       | Parallel image processing               |
| `--minimap-extent M`   | `100`              | Minimap side length, in meters          |
| `--minimap-size PX`    | `400`              | Minimap pixel size on the photo         |
| `--basemap NAME`       | `kartverket-topo`  | `kartverket-graatone`, `osm` available  |
| `--no-minimap`         |                    | Disable minimap, use a north arrow      |
| `--tile-cache-dir DIR` | `~/.cache/site_photos/tiles` | Tile cache location           |
| `--thumbnail-base-url URL` | none           | Required for ArcGIS Online thumbnails  |
| `-v`                   |                    | Verbose logging                         |

Run any script with `-h` for the full list.

## Photographer initials

The PDF metadata line includes the photographer's initials read from the
EXIF `Artist` field (with `Copyright` as a fallback). iPhones don't write
this field by default. To set it for an existing folder:

```
exiftool -Artist="ENB" -overwrite_original *.HEIC
```

(Install ExifTool from <https://exiftool.org>.)

## ArcGIS Online upload

The GeoJSON is WGS84 (EPSG:4326) and uploads directly via *Add → Add Layer
from File* in ArcGIS Online. Each feature carries:

- `filename`, `pdf_page`, `pdf_page_link`
- `datetime`, `artist`, `camera`
- `description` (user-written EXIF caption)
- `azimuth` (rounded to 10°, suitable for symbol rotation)
- `heading_exact` (full precision)
- `thumbnail_url`, `thumbnail_html`
- `project_number`, `project_name`

For thumbnails to display in popups, the thumbnail folder must be hosted
somewhere reachable by HTTPS. Re-run with `--thumbnail-base-url` set to
that URL prefix to bake absolute paths into the GeoJSON.

## Limits and caveats

- Recursive folder traversal is not yet supported. Subfolders are ignored.
- iPhone EXIF heading depends on the compass being calibrated. Stale
  calibration can give 20–30° errors. For precise bearings, a dedicated
  app like Solocator is more reliable.
- Tile servers are throttled. The script fetches sequentially and respects
  cache, but for very large or geographically dispersed photo sets, consider
  pre-warming the cache offline.
- Kartverket basemaps cover Norway only. Outside Norway, use `--basemap osm`.

## License

MIT. See [LICENSE](LICENSE).
