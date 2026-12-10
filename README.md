# PDF Parts Extractor

Splits technical drawing PDFs (CAD plan sheets) into separate high-resolution
PNG images: **one image per drawing, per table and per text section**.

- Every drawing view (e.g. "Ansicht", "Schnitt A-A", "Grundriss") is saved on
  its own. Labels, callouts and boxes that belong to the view stay in the same
  image.
- Every table is saved separately, together with its caption and footnotes.
- Text sections and blocks (notes, legends, address blocks) are saved
  separately.
- The title block (the one with the company logo) and raster photos or maps
  are skipped by default.
- Images are rendered straight from the vector PDF at 300 dpi, so text stays
  sharp.

The tool works even on PDFs that have **no extractable text**, where all
lettering is vector strokes, which is common for CAD exports. The layout is
analysed geometrically: frame, ruled lines, closed cells and clusters of ink.

## Requirements

- Python 3.8 or newer
- Windows, Linux or macOS
- The Python packages [PyMuPDF](https://pymupdf.readthedocs.io/) and numpy.
  Setup installs them into a local `.venv`, so you don't install them yourself.

## Quick start

1. Put the PDF(s) in this folder.
2. Start the launcher:
   - **Windows:** double-click `start.bat`
   - **Linux / macOS:** run `./start.sh`. On Linux, `setup.sh` also creates a
     double-clickable `PDF Extractor.desktop` file.
3. Pick a PDF with the arrow keys (or type its number) and press **Enter**. A
   progress bar and a log show what is happening.

On first start the launcher creates the virtual environment and installs the
packages automatically. You can also do this yourself:

- `setup.bat` (Windows) or `./setup.sh` (Linux/macOS)
- or press **S** in the launcher menu

To rebuild the environment from scratch, add `--fresh` (`setup.bat --fresh`,
`./setup.sh --fresh`).

### Launcher keys

| Key            | Action                                   |
|----------------|------------------------------------------|
| Up / Down      | select a PDF                             |
| Enter          | extract the selected PDF                 |
| 1-9            | jump to a PDF by number                  |
| S              | setup (install/update or fresh rebuild)  |
| R              | refresh the file list                    |
| Q              | quit                                     |
| Ctrl+C         | cancel a running extraction              |

## Output

Results go into a folder named after the PDF, next to the PDF:

```
My-Plan.pdf
My-Plan/
├── manifest.json        # every image with page, kind, bounding box, size
├── manifest.csv
├── page_01/
│   ├── p01_section_01.png
│   └── p01_section_02.png
├── page_02/
│   ├── p02_drawing_01.png
│   ├── p02_drawing_02.png
│   ├── p02_table_01.png
│   └── ...
└── ...
```

The images on each page are numbered in reading order (top to bottom, left to
right).

## Command line

The extractor can also be used directly, without the launcher:

```bash
# all PDFs in the current folder
.venv/bin/python extract_pdf_parts.py

# one PDF, only some pages, custom output folder, overview images for checking
.venv/bin/python extract_pdf_parts.py My-Plan.pdf --pages 1,3-5 -o out --debug
```

On Windows use `.venv\Scripts\python.exe` instead of `.venv/bin/python`.

| Option | Default | Meaning |
|---|---|---|
| `-o, --out` | `<pdf folder>/<pdf name>` | output folder |
| `--pages` | all | pages to process, e.g. `1,3-5` |
| `--dpi` | 300 | output resolution |
| `--analysis-dpi` | 150 | resolution used for layout analysis |
| `--max-analysis-px` | 4200 | cap on the analysis bitmap's long side (large sheets) |
| `--gap` | 4 | max gap in mm between parts of the same drawing |
| `--min-rule` | 4 | min length in mm of a ruled table/box line |
| `--ink-threshold` | 200 | gray level below which a pixel counts as ink |
| `--pad` / `--pad-table` | 6 / 2 | padding in points around drawings / tables |
| `--title-height` | 2.7 | min letter height in mm of a view title |
| `--title-stroke` | 0.53 | min stroke thickness in mm of bold title lettering |
| `--attach` | 30 | labels/boxes within this many mm of a titled view join that view |
| `--no-isolate` | off | don't blank out neighbouring content inside a drawing's crop |
| `--also-embedded` | off | also export tables/boxes inside a drawing as separate images |
| `--keep-title-block` | off | also export the title block (the block with the logo) |
| `--keep-pictures` | off | also export raster photos/maps |
| `--debug` | off | write an overview image per page to `<out>/debug` |

## How it works

1. **Render.** Each page is rendered to a grayscale bitmap for analysis.
2. **Find the frame.** The drawing frame and the margin strips are located.
3. **Find ruled structures.** Long horizontal and vertical lines are found,
   and the closed cells between them are grouped into structures. Each
   structure is classified as a title box, a box, a form/table or a figure.
4. **Split forms.** Forms are cut recursively (XY-cut) into bands and columns,
   which gives the individual tables and sections.
5. **Find drawings.** The remaining ink is grouped into clusters. Then:
   - view titles (large lettering with a scale label such as `M 1:50`) anchor
     the views;
   - nearby labels and boxes are attached to their view;
   - tiny fragments are merged into their neighbours.
6. **Save.** Every item is rendered from the vector PDF at full resolution.
   Neighbouring content that falls inside a drawing's crop is blanked out.

Only PyMuPDF and numpy are used (no OpenCV, no OCR).

## Limitations

- The heuristics were tuned on German CAD plan sheets: framed plans
  with title blocks, view titles, and tables drawn with ruled lines. Other
  layouts may need the options above adjusted. Use `--debug` to check.
- Very small separate symbols, such as a north arrow or a scale bar, may come
  out as their own small images.
- The Windows launcher has not been tested as thoroughly as the Linux one.
