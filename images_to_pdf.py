"""CLI wrapper: generate a PDF from site photos."""
import sys
from site_photos import main_pdf

if __name__ == "__main__":
    sys.exit(main_pdf())
