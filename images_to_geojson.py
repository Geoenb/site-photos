"""CLI wrapper: generate GeoJSON + thumbnails from site photos."""
import sys
from site_photos import main_geojson

if __name__ == "__main__":
    sys.exit(main_geojson())
