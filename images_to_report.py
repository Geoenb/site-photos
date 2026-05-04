"""CLI wrapper: generate both a PDF and a GeoJSON + thumbnails from site photos."""
import sys
from site_photos import main_both

if __name__ == "__main__":
    sys.exit(main_both())
