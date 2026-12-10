#!/usr/bin/env python3
"""
extract_pdf_parts.py - split technical / CAD drawing PDFs into separate images.

For every page it finds and saves, each as its own high-resolution PNG:

  * drawings  - every drawing / view, in one image together with its title,
                labels, notes boxes and small tables around it
  * tables    - every stand-alone ruled table, one image per table
  * sections  - every stand-alone block of boxed text (boxes that are joined
                together come out as one image)

Skipped by default: the sheet's title block (the block with the logo) and
raster photos/maps without a view title (see --keep-title-block, --keep-pictures).

It does not need extractable text: CAD exports often draw every letter as
vector strokes. The layout is analysed geometrically on a rendered bitmap
(frame, ruled lines, closed cells, ink clusters, view titles with a scale
label underneath), and every item is then rendered again from the vector PDF
at high DPI, so text stays sharp.

Usage
-----
    python extract_pdf_parts.py drawing.pdf                 # -> drawing/  (next to the PDF)
    python extract_pdf_parts.py                             # every PDF in the current folder
    python extract_pdf_parts.py drawing.pdf -o out --dpi 400
    python extract_pdf_parts.py drawing.pdf --pages 2,5-7 --debug

Output
------
    <pdf name>/page_02/p02_drawing_01.png ...  p02_table_01.png ...  p02_section_01.png
    <pdf name>/manifest.json, manifest.csv    (page, kind, file, bbox in points)
    <pdf name>/debug/page_02.png              (with --debug: overview of what was found)

Requirements: pip install pymupdf numpy
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field

import numpy as np
import pymupdf


# =============================================================== raster helpers
def _wsum(a: np.ndarray, lo: int, hi: int, axis: int) -> np.ndarray:
    """Sum of a[i+lo : i+hi] along `axis` for every i (window clipped to the array)."""
    a = a.astype(np.int32, copy=False)
    n = a.shape[axis]
    c = np.cumsum(a, axis=axis, dtype=np.int32)
    zshape = list(a.shape)
    zshape[axis] = 1
    c = np.concatenate([np.zeros(zshape, np.int32), c], axis=axis)
    idx = np.arange(n)
    return (np.take(c, np.clip(idx + hi, 0, n), axis=axis)
            - np.take(c, np.clip(idx + lo, 0, n), axis=axis))


def dilate(m: np.ndarray, k: int) -> np.ndarray:
    """Binary dilation with a k x k square."""
    if k <= 1:
        return m.copy()
    r = k // 2
    t = _wsum(m, -r, k - r, 1) > 0
    return _wsum(t, -r, k - r, 0) > 0


def open_line(m: np.ndarray, length: int, axis: int) -> np.ndarray:
    """Keep only pixels that belong to straight runs >= length along axis (1=horizontal)."""
    length = max(1, int(length))
    full = _wsum(m, 0, length, axis) >= length
    return _wsum(full, -length + 1, 1, axis) > 0


def runs_1d(idx: np.ndarray) -> list[tuple[int, int]]:
    """Group sorted integer positions into consecutive runs [(start, end_exclusive)]."""
    if idx.size == 0:
        return []
    br = np.nonzero(np.diff(idx) > 1)[0]
    starts = np.concatenate([[idx[0]], idx[br + 1]])
    ends = np.concatenate([idx[br], [idx[-1]]]) + 1
    return list(zip(starts.tolist(), ends.tolist()))


class CC:
    """Connected components of a boolean image, computed on row runs."""

    def __init__(self, mask: np.ndarray, conn8: bool = True):
        h, w = mask.shape
        self.shape = (h, w)
        p = np.zeros((h, w + 2), np.int8)
        p[:, 1:-1] = mask
        d = np.diff(p, axis=1)
        rows, starts = np.nonzero(d == 1)
        _, ends = np.nonzero(d == -1)
        n = len(rows)
        parent = list(range(n))
        ptr = np.searchsorted(rows, np.arange(h + 1)).tolist()
        S, E = starts.tolist(), ends.tolist()
        tol = 1 if conn8 else 0
        for r in range(1, h):
            i, i1, j, j1 = ptr[r - 1], ptr[r], ptr[r], ptr[r + 1]
            while i < i1 and j < j1:
                if S[i] < E[j] + tol and S[j] < E[i] + tol:
                    a = i
                    while parent[a] != a:
                        parent[a] = parent[parent[a]]
                        a = parent[a]
                    b = j
                    while parent[b] != b:
                        parent[b] = parent[parent[b]]
                        b = parent[b]
                    if a != b:
                        if a < b:
                            parent[b] = a
                        else:
                            parent[a] = b
                if E[i] < E[j]:
                    i += 1
                else:
                    j += 1
        par = np.asarray(parent, dtype=np.int64)
        while n:
            pp = par[par]
            if np.array_equal(pp, par):
                break
            par = pp
        uniq, lab = np.unique(par, return_inverse=True)
        L = len(uniq)
        self.n = L
        self.rows, self.starts, self.ends, self.lab = rows, starts, ends, lab
        self.x0 = np.full(L, w, np.int64)
        np.minimum.at(self.x0, lab, starts)
        self.x1 = np.zeros(L, np.int64)
        np.maximum.at(self.x1, lab, ends)
        self.y0 = np.full(L, h, np.int64)
        np.minimum.at(self.y0, lab, rows)
        self.y1 = np.zeros(L, np.int64)
        np.maximum.at(self.y1, lab, rows + 1)
        self.area = np.bincount(lab, weights=ends - starts, minlength=L).astype(np.int64)

    def paint(self) -> np.ndarray:
        """Label image: 0 = background, k+1 = component k."""
        h, w = self.shape
        img = np.zeros(h * w, np.int32)
        lengths = self.ends - self.starts
        total = int(lengths.sum())
        if total:
            off = np.repeat(self.rows * w + self.starts - np.cumsum(lengths) + lengths, lengths)
            img[off + np.arange(total)] = np.repeat(self.lab + 1, lengths)
        return img.reshape(h, w)

    def box(self, k: int) -> tuple[int, int, int, int]:
        return int(self.x0[k]), int(self.y0[k]), int(self.x1[k]), int(self.y1[k])


def box_gap(a, b) -> float:
    dx = max(0, a[0] - b[2], b[0] - a[2])
    dy = max(0, a[1] - b[3], b[1] - a[3])
    return float(np.hypot(dx, dy))


def box_union(a, b):
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def box_inter_area(a, b) -> int:
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    return max(0, w) * max(0, h)


def box_area(a) -> int:
    return max(0, a[2] - a[0]) * max(0, a[3] - a[1])


def box_inside(inner, outer, tol=0) -> bool:
    return (inner[0] >= outer[0] - tol and inner[1] >= outer[1] - tol
            and inner[2] <= outer[2] + tol and inner[3] <= outer[3] + tol)


def group_boxes(boxes, pad: int, cell: int) -> list[list[int]]:
    """Union boxes that touch / overlap when grown by `pad`. Returns index groups."""
    n = len(boxes)
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    grid = defaultdict(list)
    for i, (x0, y0, x1, y1) in enumerate(boxes):
        for gx in range((x0 - pad) // cell, (x1 + pad) // cell + 1):
            for gy in range((y0 - pad) // cell, (y1 + pad) // cell + 1):
                grid[(gx, gy)].append(i)
    for lst in grid.values():
        for ai in range(len(lst)):
            a = boxes[lst[ai]]
            for bi in range(ai + 1, len(lst)):
                b = boxes[lst[bi]]
                if (a[0] - pad <= b[2] and b[0] - pad <= a[2]
                        and a[1] - pad <= b[3] and b[1] - pad <= a[3]):
                    ra, rb = find(lst[ai]), find(lst[bi])
                    if ra != rb:
                        parent[max(ra, rb)] = min(ra, rb)
    groups = defaultdict(list)
    for i in range(n):
        groups[find(i)].append(i)
    return list(groups.values())


# ================================================================ data classes
@dataclass
class Structure:
    """A group of closed cells formed by ruled lines (a box, a table, a form)."""
    box: tuple
    cells: list
    kind: str | None = None          # 'title' | 'box' | 'form' | 'figure' | None
    title_label: tuple | None = None  # bbox of the "M 1:xx" label under a title box
    standalone: bool = False
    skip: bool = False                # title block (contains the logo): not exported


@dataclass
class Cluster:
    """A group of ink that belongs together (one drawing / view)."""
    box: tuple                                   # ink bbox (analysis px)
    parts: list = field(default_factory=list)    # [(bbox, bool mask)] membership regions
    titles: list = field(default_factory=list)   # [Structure]
    ink: int = 0
    attached: list = field(default_factory=list) # bboxes of small labels merged into it
    grp: bool | None = None                      # cached "is a text group" decision
    heads: list = field(default_factory=list)    # bboxes of unframed bold headings in it


@dataclass
class Item:
    kind: str           # 'drawing' | 'table' | 'section'
    box: tuple          # analysis px
    parts: list | None = None


# ============================================================== page analysis
class PageAnalyzer:
    def __init__(self, page: pymupdf.Page, opt):
        self.page = page
        self.opt = opt
        longest = max(page.rect.width, page.rect.height)
        self.adpi = int(min(opt.analysis_dpi, opt.max_analysis_px * 72.0 / longest))
        self.s = self.adpi / 72.0
        pix = page.get_pixmap(dpi=self.adpi, colorspace=pymupdf.csGRAY, alpha=False)
        g = np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.stride)[:, :pix.w]
        self.ink_all = g < opt.ink_threshold
        self.H, self.W = self.ink_all.shape

    # -------------------------------------------------------------- helpers
    def mm(self, v: float) -> int:
        return max(1, int(round(v * self.adpi / 25.4)))

    def count(self, ii, b) -> int:
        x0, y0, x1, y1 = b
        if x1 <= x0 or y1 <= y0:
            return 0
        return int(ii[y1, x1] - ii[y0, x1] - ii[y1, x0] + ii[y0, x0])

    @staticmethod
    def integral(m):
        ii = np.zeros((m.shape[0] + 1, m.shape[1] + 1), np.int64)
        ii[1:, 1:] = np.cumsum(np.cumsum(m, axis=0, dtype=np.int64), axis=1)
        return ii

    # --------------------------------------------------------------- frame
    def find_frame(self):
        ink, H, W = self.ink_all, self.H, self.W
        vl = open_line(ink, int(0.8 * H), 0)
        vcols = np.nonzero(vl.any(0))[0]
        lc, rc = vcols[vcols < W * 0.25], vcols[vcols > W * 0.75]
        x0 = int(lc.max()) + 1 if lc.size else int(W * 0.01)
        x1 = int(rc.min()) if rc.size else int(W * 0.99)
        hl = open_line(ink[:, x0:x1], int(0.95 * (x1 - x0)), 1)
        hrows = np.nonzero(hl.any(1))[0]
        tr, br = hrows[hrows < H * 0.25], hrows[hrows > H * 0.75]
        y0 = int(tr.max()) + 1 if tr.size else int(H * 0.01)
        y1 = int(br.min()) if br.size else int(H * 0.99)
        return (x0 + 1, y0 + 1, x1 - 1, y1 - 1)

    # ---------------------------------------------------------------- main
    def analyse(self) -> list[Item]:
        opt, mm = self.opt, self.mm
        self.frame = fx0, fy0, fx1, fy1 = self.find_frame()
        self.frame_area = (fx1 - fx0) * (fy1 - fy0)
        inner = np.zeros_like(self.ink_all)
        inner[fy0:fy1, fx0:fx1] = True
        self.ink = self.ink_all & inner

        # raster images (photos, maps, logos) in display coordinates
        self.images = []
        for info in self.page.get_image_info():
            r = (pymupdf.Rect(info["bbox"]) * self.page.rotation_matrix)
            r = r.intersect(self.page.rect)
            b = tuple(int(round(v * self.s)) for v in r)
            if b[2] - b[0] >= mm(3) and b[3] - b[1] >= mm(3):
                self.images.append(b)
        ink_li = self.ink.copy()
        for b in self.images:
            ink_li[b[1]:b[3], b[0]:b[2]] = False
        self.ink_noimg = ink_li

        # ruled lines and closed cells
        rule = mm(opt.min_rule)
        self.hl = open_line(ink_li, rule, 1)
        self.vl = open_line(ink_li, rule, 0)
        self.lines = self.hl | self.vl
        self.ii_text = self.integral(ink_li & ~self.lines)
        self.ii_ink = self.integral(self.ink)

        self.structures = self.find_structures()
        for st in self.structures:
            self.classify_structure(st)

        items: list[Item] = []
        # standalone text structures (touching the frame: title block etc.)
        tol = mm(2.5)
        standalone_items: list[Item] = []
        for st in self.structures:
            if st.kind in ("form", "box"):
                b = st.box
                has_img = any(box_inside(im, b, mm(1)) for im in self.images)
                st.standalone = (st.kind == "form"
                                 and (b[0] - fx0 <= tol or b[1] - fy0 <= tol
                                  or fx1 - b[2] <= tol or fy1 - b[3] <= tol)
                                 and box_area(b) >= 0.03 * self.frame_area
                                 and (has_img or self.text_weight(b) >= 0.85))
                # the sheet's title block holds the company logo (a raster image)
                st.skip = (st.standalone and not opt.keep_title_block
                           and any(box_inside(im, b, mm(1)) for im in self.images))
        # header blocks glued to the title block belong to it
        tb = [st for st in self.structures if st.skip]
        for st in self.structures:
            if (st.standalone and not st.skip and fy1 - st.box[3] <= tol
                    and any(box_gap(st.box, t.box) <= mm(3) for t in tb)):
                st.skip = True
        self.demote_view_parts()
        for _ in range(3):
            clusters = self.find_clusters()
            # a ruled block lying inside a titled view's area is part of that drawing
            views = [c for c in clusters if c.titles]
            demoted = False
            for st in self.structures:
                if (st.standalone and not st.skip
                        and any(box_inter_area(st.box, v.box) >= 0.3 * box_area(st.box) for v in views)):
                    st.standalone = False
                    demoted = True
            if not demoted:
                break
        for st in self.structures:
            if st.standalone and not st.skip:
                standalone_items += self.structure_items(st, sections=True)
        # small leftovers glued to the title block (e.g. a narrow vertical text strip)
        rest = []
        for c in clusters:
            host = None
            for st in self.structures:
                if (st.standalone and box_gap(c.box, st.box) <= mm(1.5)
                        and box_area(c.box) < 0.25 * box_area(st.box) and not c.titles):
                    host = st
                    break
            if host is None and not c.titles and (self.is_small(c) or self.is_tiny(c)):
                host = next((st for st in self.structures if st.standalone and not st.skip
                             and box_gap(c.box, st.box) <= 3 * self.G), None)
            if host is not None and host.skip:
                continue                     # part of the (skipped) title block
            if host is not None and standalone_items:
                j = min(range(len(standalone_items)),
                        key=lambda i: box_gap(c.box, standalone_items[i].box))
                standalone_items[j].box = box_union(standalone_items[j].box, c.box)
            else:
                rest.append(c)
        clusters = [c for c in rest if c.titles or not self.is_margin_strip(c)]
        if not opt.keep_pictures:            # photos / maps without a view title
            clusters = [c for c in clusters if c.titles or not self.is_picture(c)]
        clusters = self.merge_contained(clusters)
        clusters = self.join_subdetail_rows(clusters)
        clusters = self.merge_into_views(clusters)

        groups = [c for c in clusters if self.is_group(c)]
        for c in clusters:
            if c in groups:
                items += self.group_items(c)
            else:
                items += self.drawing_items(c, groups)
        return self.dedupe(standalone_items + items)

    def demote_view_parts(self):
        """A frame-touching ruled block that is connected to a titled view is part of
        that drawing (e.g. a mast drawn as stacked rectangles), not a sheet-level block."""
        cands = [st for st in self.structures if st.standalone and not st.skip]
        titles = [st for st in self.structures if st.kind == "title"]
        if not cands or not titles:
            return
        cl = self.ink.copy()
        for st in self.structures:
            if st.skip:
                b = st.box
                cl[b[1]:b[3], b[0]:b[2]] = False
        lab = CC(dilate(cl, self.mm(self.opt.gap))).paint()
        w = self.mm(1.5)
        tl = set()
        for t in titles:
            win = lab[t.box[1]:t.box[1] + w, t.box[0]:t.box[0] + w]
            tl |= set(np.unique(win[win > 0]).tolist())
        for st in cands:
            b = st.box
            if tl & set(np.unique(lab[b[1]:b[3], b[0]:b[2]]).tolist()):
                st.standalone = False

    # ---------------------------------------------------------- structures
    def find_structures(self) -> list[Structure]:
        mm = self.mm
        fx0, fy0, fx1, fy1 = self.frame
        free = np.zeros_like(self.ink)
        free[fy0:fy1, fx0:fx1] = True
        free &= ~self.lines
        cc = CC(free, conn8=False)
        bw, bh = cc.x1 - cc.x0, cc.y1 - cc.y0
        barea = bw * bh
        ok = ((bw >= mm(1.5)) & (bh >= mm(1.5)) & (cc.area >= 0.85 * barea)
              & (barea <= 0.4 * self.frame_area))
        cells = [cc.box(k) for k in np.nonzero(ok)[0]]
        if not cells:
            return []
        pad = mm(0.8)
        out = []
        grow = mm(0.4) + 1
        for g in group_boxes(cells, pad, mm(15)):
            cs = [cells[i] for i in g]
            b = cs[0]
            for c in cs[1:]:
                b = box_union(b, c)
            b = (max(fx0, b[0] - grow), max(fy0, b[1] - grow),
                 min(fx1, b[2] + grow), min(fy1, b[3] + grow))
            out.append(Structure(box=b, cells=cs))
        return out

    def texty(self, b, min_comps=3) -> bool:
        """True if the ink inside b looks like text (many small glyph components)."""
        x0, y0, x1, y1 = b
        sub = self.ink_noimg[y0 + 1:y1 - 1, x0 + 1:x1 - 1] & ~self.lines[y0 + 1:y1 - 1, x0 + 1:x1 - 1]
        if sub.size == 0 or sub.mean() > 0.35:
            return False
        cc = CC(sub)
        if cc.n < min_comps:
            return False
        h, w = cc.y1 - cc.y0, cc.x1 - cc.x0
        small = (h <= self.mm(6)) & (w <= self.mm(15))
        return small.mean() >= 0.8

    def text_weight(self, b) -> float:
        """Share of the non-ruling ink inside b that sits in glyph-sized components.
        ~1 for tables / header blocks, clearly lower for drawings (leaders, contours)."""
        x0, y0, x1, y1 = b
        sub = self.ink_noimg[y0 + 1:y1 - 1, x0 + 1:x1 - 1] & ~self.lines[y0 + 1:y1 - 1, x0 + 1:x1 - 1]
        if sub.size == 0 or not sub.any():
            return 0.0
        cc = CC(sub)
        small = ((cc.y1 - cc.y0) <= self.mm(6)) & ((cc.x1 - cc.x0) <= self.mm(15))
        return float(cc.area[small].sum()) / max(1, int(cc.area.sum()))

    def lettering(self, b, trim_mm: float = 0.0, dpi: int = 300):
        """(median letter height mm, mean stroke thickness mm, glyph count) of the ink
        in analysis box b, measured on a sharp local render (the analysis bitmap of a
        large sheet is too coarse for this)."""
        r = pymupdf.Rect(*[v / self.s for v in b])
        t = trim_mm * 72 / 25.4
        r = pymupdf.Rect(r.x0 + t, r.y0 + t, r.x1 - t, r.y1 - t)
        if r.is_empty or r.width < 2 or r.height < 2:
            return 0.0, 0.0, 0
        pix = self.page.get_pixmap(clip=r, dpi=dpi, colorspace=pymupdf.csGRAY, alpha=False)
        a = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, pix.n)[:, :, 0]
        a = a < self.opt.ink_threshold
        if not a.any():
            return 0.0, 0.0, 0
        px = 25.4 / dpi
        cc = CC(a)
        h = cc.y1 - cc.y0
        hh = h[(h * px >= 1.2) & (h * px <= 12)]
        height = float(np.median(hh)) * px if hh.size else 0.0
        core = a.copy()
        core[1:-1, 1:-1] = (a[1:-1, 1:-1] & a[:-2, 1:-1] & a[2:, 1:-1]
                            & a[1:-1, :-2] & a[1:-1, 2:])
        edge = int((a & ~core).sum())
        thick = 2.0 * float(a.sum()) / max(1, edge) * px
        return height, thick, int(hh.size)

    def is_bold_heading(self, b, trim_mm: float = 0.0) -> bool:
        """Large bold lettering, as used for view titles ("Ansicht C", "Schaltschema").
        Notes and dimension text are drawn with thin strokes (<= 0.5 mm here, titles >= 0.56)."""
        h, t, n = self.lettering(b, trim_mm)
        return n >= 3 and h >= 0.85 * self.opt.title_height and t >= self.opt.title_stroke

    def title_label(self, b, bold: bool = False):
        """If a centred scale label ("M 1:50") sits right under box b, return its bbox."""
        mm = self.mm
        bx0, by0, bx1, by1 = b
        bw, bh = bx1 - bx0, by1 - by0
        if bw < mm(12) or bh > mm(40):
            return None
        if not bold:
            # view titles are lettered much larger than notes
            m2 = mm(0.5) + 2
            inner = self.ink_noimg[by0 + m2:by1 - m2, bx0 + m2:bx1 - m2]
            icc = CC(inner)
            hh = (icc.y1 - icc.y0)[(icc.y1 - icc.y0) >= mm(1.2)]
            if hh.size < 3 or float(np.median(hh)) * 25.4 / self.adpi < self.opt.title_height:
                return None
        ry0 = by1 + 1
        ry1 = min(self.frame[3], by1 + max(int(0.9 * bh), mm(8)))
        if ry1 - ry0 < mm(2):
            return None
        sub = self.ink[ry0:ry1, bx0:bx1]
        cc = CC(sub)
        if cc.n == 0:
            return None
        cx = (cc.x0 + cc.x1) / 2
        inside = ((cc.x0 > 0) & (cc.x1 < bx1 - bx0) & (cc.y1 < ry1 - ry0)
                  & (np.abs(cx - bw / 2) <= 0.35 * bw) & (cc.y1 - cc.y0 <= mm(6)))
        if not inside.any():
            return None
        ys = cc.y0[inside]
        ymin = int(ys.min())
        if ymin > max(0.6 * bh, mm(5)):
            return None
        sel = inside & (cc.y0 <= ymin + mm(2.5))
        ux0, uy0 = int(cc.x0[sel].min()), int(cc.y0[sel].min())
        ux1, uy1 = int(cc.x1[sel].max()), int(cc.y1[sel].max())
        if not bold and self.hl[ry0:ry0 + uy1 + 2, bx0 + ux0:bx0 + ux1].any():
            return None             # another box right below: not a title
            # (skipped for bold titles: at low analysis dpi bold label glyphs can
            #  fuse into a horizontal run that looks like a ruled line)
        lw, lh = ux1 - ux0, uy1 - uy0
        if not (mm(4) <= lw <= 0.75 * bw and lh <= mm(6) and sel.sum() >= 3):
            return None
        if abs((ux0 + ux1) / 2 - bw / 2) > 0.15 * bw:
            return None
        return (bx0 + ux0, ry0 + uy0, bx0 + ux1, ry0 + uy1)

    def classify_structure(self, st: Structure):
        b = st.box
        a = box_area(b)
        img_in = sum(box_inter_area(b, im) for im in self.images)
        if img_in >= 0.5 * a:
            st.kind = "figure"
            return
        if len(st.cells) == 1:
            if not self.texty(b):
                return
            bold = (b[2] - b[0] >= self.mm(12) and b[3] - b[1] <= self.mm(40)
                    and self.is_bold_heading(b, trim_mm=0.7))
            lab = self.title_label(b, bold)
            if lab or bold:          # framed bold title, with or without "M 1:xx" label
                st.kind, st.title_label = "title", lab
            else:
                st.kind = "box"
            return
        nonempty = 0
        for c in st.cells:
            inner = (c[0] + 1, c[1] + 1, c[2] - 1, c[3] - 1)
            if self.count(self.ii_text, inner) >= max(3, 0.002 * box_area(inner)):
                nonempty += 1
        if nonempty >= 0.45 * len(st.cells) and self.texty(b, min_comps=5):
            st.kind = "form"

    # --------------------------------------------- splitting forms into parts
    def verticals(self, x0, y0, x1, y1):
        et, m = self.mm(1.2), self.mm(0.6)
        sub = self.vl[y0 + m:y1 - m, x0:x1]
        if sub.shape[0] < 2 or sub.shape[1] < 2:
            return []
        cols = runs_1d(np.nonzero(sub.mean(0) >= 0.9)[0])
        return [x0 + (a + b) // 2 for a, b in cols if a > et and b < (x1 - x0) - et]

    def matched(self, a, b) -> int:
        tol = self.mm(1)
        return sum(1 for x in a if any(abs(x - y) <= tol for y in b))

    def compatible(self, a, b) -> bool:
        return self.matched(a, b) >= 0.6 * min(len(a), len(b))

    def cut(self, box, depth=0):
        """Split a ruled form into tables and sections (recursive XY cut)."""
        mm = self.mm
        x0, y0, x1, y1 = box
        w, h = x1 - x0, y1 - y0
        et = mm(1.2)
        if depth > 6 or w < 2 * et + 2 or h < mm(3):
            return [("section", box)]
        hcov = self.hl[y0:y1, x0 + et:x1 - et].mean(1)
        lines = runs_1d(np.nonzero(hcov >= 0.95)[0])
        internal = [(a, b) for a, b in lines if a > et and b < h - et]
        if not internal:
            return self.split_columns(box, depth)
        cuts = [0] + [(a + b) // 2 for a, b in internal] + [h]
        bands = []
        for a, b in zip(cuts[:-1], cuts[1:]):
            if bands and b - a < mm(1.5):
                bands[-1] = (bands[-1][0], b)
            else:
                bands.append((a, b))
        if len(bands) == 1:
            return self.split_columns(box, depth)
        return self.process_bands(box, bands, depth)

    def column_split(self, box):
        """Column boxes if `box` splits along full-height column lines, else None."""
        x0, y0, x1, y1 = box
        vs = self.verticals(x0, y0, x1, y1)
        if not vs:
            return None
        xs = [x0] + vs + [x1]
        narrow = self.mm(12)
        while len(xs) > 2 and xs[1] - xs[0] < narrow:      # narrow strip at the left edge
            xs.pop(1)
        while len(xs) > 2 and xs[-1] - xs[-2] < narrow:    # ... or at the right edge
            xs.pop(-2)
        if len(xs) <= 2 or any(xs[i + 1] - xs[i] < narrow for i in range(len(xs) - 1)):
            return None                                    # row of small fields: keep whole
        return [(xs[i], y0, xs[i + 1], y1) for i in range(len(xs) - 1)]

    def split_columns(self, box, depth):
        cols = self.column_split(box)
        if not cols:
            return [("section", box)]
        out = []
        for c in cols:
            out += self.cut(c, depth + 1)
        return out

    def process_bands(self, box, bands, depth):
        mm = self.mm
        x0, y0, x1, y1 = box
        B = [{"y0": y0 + a, "y1": y0 + b, "v": self.verticals(x0, y0 + a, x1, y0 + b)}
             for a, b in bands]
        n = len(B)
        hgt = [b["y1"] - b["y0"] for b in B]
        used = [False] * n
        out = []
        # 1) tables: runs of bands sharing compatible column lines
        groups, i = [], 0
        while i < n:
            if B[i]["v"]:
                j = i
                shared = 99
                while j + 1 < n and B[j + 1]["v"] and self.compatible(B[j]["v"], B[j + 1]["v"]):
                    shared = min(shared, self.matched(B[j]["v"], B[j + 1]["v"]))
                    j += 1
                cnt = j - i + 1
                if cnt >= 3 or (cnt >= 2 and shared >= 2):
                    groups.append([i, j])
                i = j + 1
            else:
                i += 1
        starts = {g[0] for g in groups}
        for g in groups:
            i, j = g
            if i - 1 >= 0 and not B[i - 1]["v"] and not used[i - 1] and hgt[i - 1] <= mm(12):
                g[0] = i - 1                                  # caption row
            if (j + 1 < n and not B[j + 1]["v"] and hgt[j + 1] <= mm(10)
                    and (j + 2) not in starts
                    and not (j + 2 < n and not B[j + 2]["v"] and hgt[j + 2] >= 1.8 * hgt[j + 1])):
                g[1] = j + 1                                  # footnote row
            for k in range(g[0], g[1] + 1):
                used[k] = True
            out.append(("table", (x0, B[g[0]]["y0"], x1, B[g[1]]["y1"])))
        # 2) everything else
        k = 0
        while k < n:
            if used[k]:
                k += 1
                continue
            if B[k]["v"]:
                j = k
                while (j + 1 < n and not used[j + 1] and B[j + 1]["v"]
                       and self.compatible(B[j]["v"], B[j + 1]["v"])):
                    j += 1
                cols = self.column_split((x0, B[k]["y0"], x1, B[j]["y1"])) if j > k else None
                if cols:          # e.g. two boxes side by side, each with header + body
                    for c in cols:
                        out += self.cut(c, depth + 1)
                else:
                    for kk in range(k, j + 1):
                        out += self.split_columns((x0, B[kk]["y0"], x1, B[kk]["y1"]), depth + 1)
                k = j + 1
                continue
            if (hgt[k] <= mm(9) and k + 1 < n and not used[k + 1] and not B[k + 1]["v"]
                    and hgt[k + 1] >= 1.8 * hgt[k]):
                out.append(("section", (x0, B[k]["y0"], x1, B[k + 1]["y1"])))   # header + body
                k += 2
                continue
            out.append(("section", (x0, B[k]["y0"], x1, B[k]["y1"])))
            k += 1
        return out

    def structure_items(self, st: Structure, sections: bool) -> list[Item]:
        if st.kind == "box":
            pieces = [("section", st.box)]
        elif st.kind == "form":
            pieces = self.cut(st.box)
            if not any(k == "table" for k, _ in pieces):
                pieces = [("section", st.box)]          # joined boxes: one image
        else:
            return []
        out = []
        for kind, b in pieces:
            if kind == "section" and not sections:
                continue
            if b[2] - b[0] < self.mm(3) or b[3] - b[1] < self.mm(3):
                continue
            inner = (b[0] + 2, b[1] + 2, b[2] - 2, b[3] - 2)
            if self.count(self.ii_ink, inner) < 10:      # empty cell
                continue
            out.append(Item(kind, b))
        return out

    # ------------------------------------------------------------ clusters
    def find_clusters(self) -> list[Cluster]:
        mm, opt = self.mm, self.opt
        cl = self.ink.copy()
        masked = [st.box for st in self.structures if st.standalone]
        for b in masked:
            cl[b[1]:b[3], b[0]:b[2]] = False
        for b in self.images:
            if not any(box_inside(b, m, mm(1)) for m in masked):
                cl[b[1]:b[3], b[0]:b[2]] = True        # photos/maps act as one solid blob
        self.cl = cl
        G = mm(opt.gap)
        self.G = G
        dil = dilate(cl, G)
        cc = CC(dil)
        lab = cc.paint()
        ys, xs = np.nonzero(cl)
        L = lab[ys, xs] - 1
        n = cc.n
        bx0 = np.full(n, self.W, np.int64); np.minimum.at(bx0, L, xs)
        by0 = np.full(n, self.H, np.int64); np.minimum.at(by0, L, ys)
        bx1 = np.zeros(n, np.int64); np.maximum.at(bx1, L, xs + 1)
        by1 = np.zeros(n, np.int64); np.maximum.at(by1, L, ys + 1)
        cnt = np.bincount(L, minlength=n)
        clusters = []
        for k in range(n):
            if cnt[k] == 0:
                continue
            d = cc.box(k)
            mask = lab[d[1]:d[3], d[0]:d[2]] == (k + 1)
            clusters.append(Cluster(box=(int(bx0[k]), int(by0[k]), int(bx1[k]), int(by1[k])),
                                    parts=[(d, mask)], ink=int(cnt[k])))
        # attach view titles
        titles = [st for st in self.structures if st.kind == "title"]
        for t in titles:
            x, y = t.box[0], t.box[1]
            k = None
            for yy in range(y, min(y + mm(1.5), self.H)):
                for xx in range(x, min(x + mm(1.5), self.W)):
                    if lab[yy, xx]:
                        k = lab[yy, xx] - 1
                        break
                if k is not None:
                    break
            if k is None:
                continue
            for c in clusters:
                d, m = c.parts[0]
                if d == cc.box(k):
                    c.titles.append(t)
                    break
        # split clusters that hold more than one view title
        out = []
        for c in clusters:
            if len(c.titles) >= 2:
                out += self.split_cluster(c)
            else:
                out.append(c)
        clusters = out
        clusters = self.attach_orphan_titles(clusters)
        clusters = self.absorb_small_titled(clusters)
        clusters = self.attach_headings(clusters)
        clusters = self.merge_tiny(clusters)
        return clusters

    def attach_headings(self, clusters):
        """An unframed bold heading line ("Kabelkanal bis MFA1") joins the drawing
        right below it. Unlike framed titles it never splits a view."""
        mm = self.mm
        heads = []
        for c in clusters:
            w, h = c.box[2] - c.box[0], c.box[3] - c.box[1]
            if (not c.titles and mm(2) <= h <= mm(8) and w >= mm(15)
                    and self.is_bold_heading(c.box)):
                heads.append(c)
        for hd in heads:
            if hd not in clusters:
                continue
            hx0, _, hx1, hy1 = hd.box
            best, bd = None, None
            for c in clusters:
                if c is hd or c.box[1] < hy1 - mm(1):
                    continue                          # only drawings below the heading
                ov = min(hx1, c.box[2]) - max(hx0, c.box[0])
                if ov < 0.3 * min(hx1 - hx0, c.box[2] - c.box[0]):
                    continue
                d = box_gap(hd.box, c.box)
                if d <= mm(15) and (bd is None or d < bd):
                    best, bd = c, d
            if best is not None:
                m = self.merge(best, hd)
                m.heads.append(hd.box)
                clusters[clusters.index(best)] = m
                clusters.remove(hd)
        return clusters

    def join_subdetail_rows(self, clusters):
        """A framed title centred over a row of captioned sub-details
        ("Roxtec-Durchführungen" over "Rox R-200 (R1)", "Rox R-150 (R2)", ...)
        takes the whole row into its view."""
        mm = self.mm
        for v in [c for c in clusters if c.titles]:
            if v not in clusters:
                continue
            t = v.titles[0].box
            tcx = (t[0] + t[2]) / 2
            rows = defaultdict(list)          # heading row y -> clusters
            for c in clusters:
                if c.titles or not c.heads:
                    continue
                for hb in c.heads:
                    cy = (hb[1] + hb[3]) / 2
                    if t[3] <= cy <= t[3] + mm(60) and v.box[1] <= cy <= v.box[3]:
                        key = next((k for k in rows if abs(k - cy) <= mm(3)), cy)
                        if c not in rows[key]:
                            rows[key].append(c)
                        break
            for cy, row in sorted(rows.items()):
                x0 = min([v.box[0]] + [c.box[0] for c in row])
                x1 = max([v.box[2]] + [c.box[2] for c in row])
                if abs((x0 + x1) / 2 - tcx) > 0.1 * (x1 - x0):
                    continue
                for c in row:
                    if c in clusters:
                        i = clusters.index(v)
                        v = self.merge(v, c)
                        clusters[i] = v
                        clusters.remove(c)
        return clusters

    def split_cluster(self, c: Cluster) -> list[Cluster]:
        (d, mask) = c.parts[0]
        x0, y0, x1, y1 = d
        sub = self.cl[y0:y1, x0:x1] & mask
        titles = c.titles
        best = None
        g = int(self.G * 0.66)
        while True:
            scc = CC(dilate(sub, g) if g > 1 else sub)
            slab = scc.paint()
            tids = []
            for t in titles:
                tx, ty = t.box[0] - x0, t.box[1] - y0
                win = slab[ty:ty + self.mm(1.5), tx:tx + self.mm(1.5)]
                nz = win[win > 0]
                tids.append(int(nz[0]) - 1 if nz.size else -1)
            best = (scc, slab, tids, g)
            if -1 not in tids and len(set(tids)) == len(tids):
                break
            if g <= 1:
                break
            g = max(1, int(g * 0.66))
        scc, slab, tids, g = best
        groups = defaultdict(list)          # comp id of a title -> [comp ids]
        tcomps = sorted({t for t in tids if t >= 0})
        if not tcomps:
            return [c]
        for k in range(scc.n):
            if k in tcomps:
                groups[k].append(k)
                continue
            kb = scc.box(k)
            nearest = min(tcomps, key=lambda t: box_gap(kb, scc.box(t)))
            groups[nearest].append(k)
        out = []
        grow = self.mm(0.6)
        for tc, comps in groups.items():
            m = np.isin(slab, np.asarray(comps) + 1)
            ink = sub & m
            yy, xx = np.nonzero(ink)
            if yy.size == 0:
                continue
            b = (x0 + int(xx.min()), y0 + int(yy.min()), x0 + int(xx.max()) + 1, y0 + int(yy.max()) + 1)
            out.append(Cluster(box=b, parts=[(d, dilate(m, grow) & mask)],
                               titles=[t for t, ti in zip(titles, tids) if ti == tc],
                               ink=int(yy.size)))
        return out

    def is_orphan_title(self, c: Cluster) -> bool:
        if len(c.titles) != 1:
            return False
        t = c.titles[0]
        tb = box_union(t.box, t.title_label) if t.title_label else t.box
        return box_inside(c.box, tb, self.mm(1.5))

    def merge(self, a: Cluster, b: Cluster, attach: bool = False) -> Cluster:
        return Cluster(box=box_union(a.box, b.box), parts=a.parts + b.parts,
                       titles=a.titles + b.titles, ink=a.ink + b.ink,
                       attached=a.attached + b.attached + ([b.box] if attach else []),
                       heads=a.heads + b.heads)

    def attach_orphan_titles(self, clusters):
        orphans = [c for c in clusters if self.is_orphan_title(c)]
        rest = [c for c in clusters if not self.is_orphan_title(c)]
        limit = 0.3 * (self.frame[3] - self.frame[1])
        for o in orphans:
            cands = [c for c in rest if not c.titles and not self.is_tiny(c)]
            if not cands:
                cands = [c for c in rest if not self.is_tiny(c)]
            best, bd = None, None
            for c in cands:
                dd = box_gap(o.box, c.box)
                if (c.box[1] + c.box[3]) / 2 < o.box[3]:      # prefer drawings below the title
                    dd = dd * 1.5 + self.mm(3)
                if bd is None or dd < bd:
                    best, bd = c, dd
            if best is not None and bd <= limit:
                rest[rest.index(best)] = self.merge(best, o)
            else:
                rest.append(o)
        return rest

    def is_tiny(self, c: Cluster) -> bool:
        return (c.box[2] - c.box[0] < self.mm(6) and c.box[3] - c.box[1] < self.mm(6)) or c.ink < 15

    def is_small(self, c: Cluster) -> bool:
        return (not c.titles and max(c.box[2] - c.box[0], c.box[3] - c.box[1]) < self.mm(15)
                and not self.text_structures(c))

    def absorb_small_titled(self, clusters):
        """A title with a little stuff under it belongs to the big drawing next to it."""
        mm = self.mm
        for t in sorted([c for c in clusters if c.titles], key=lambda c: c.ink):
            if t not in clusters:
                continue
            # compare drawing content, not the (bold, ink-heavy) title lettering
            tink = sum(self.count(self.ii_ink, x.box) for x in t.titles)
            core = max(t.ink - tink, t.ink // 4)
            cands = [c for c in clusters if c is not t and not c.titles and not self.is_tiny(c)
                     and not self.is_group(c) and c.ink >= 2 * core
                     and box_gap(t.box, c.box) <= mm(15)]
            if not cands:
                continue

            def score(c, t=t):
                d = box_gap(t.box, c.box)
                return d * 1.5 + mm(3) if (c.box[1] + c.box[3]) / 2 < t.box[3] else d
            # don't take a drawing that sits closer to another view title
            others = [o for o in clusters if o is not t and o.titles]
            cands = [c for c in cands if all(score(c, o) >= score(c) for o in others)]
            if not cands:
                continue
            best = min(cands, key=score)
            clusters[clusters.index(best)] = self.merge(best, t)
            clusters.remove(t)
        return clusters

    def merge_tiny(self, clusters):
        """Glue tiny specks and small loose labels to the nearest real cluster."""
        big = [c for c in clusters if not self.is_tiny(c) and not self.is_small(c)]
        out_small = []
        for t in [c for c in clusters if self.is_tiny(c) or self.is_small(c)]:
            if big:
                j = min(range(len(big)), key=lambda i: box_gap(t.box, big[i].box))
                limit = 2 * self.G if self.is_tiny(t) else 3 * self.G
                if box_gap(t.box, big[j].box) <= limit:
                    big[j] = self.merge(big[j], t, attach=True)
                    continue
            if not self.is_tiny(t):
                out_small.append(t)         # isolated small drawing: keep it
        return big + out_small

    def text_structures(self, c: Cluster):
        return [st for st in self.structures
                if st.kind in ("form", "box") and not st.standalone
                and box_inside(st.box, c.box, self.mm(1))]

    def text_fraction(self, c: Cluster) -> float:
        texts = self.text_structures(c)
        if not texts:
            return 0.0
        in_text = sum(self.count(self.ii_ink, st.box) for st in texts)
        return in_text / max(1, self.count(self.ii_ink, c.box))

    def is_group(self, c: Cluster) -> bool:
        """A cluster made (almost) only of boxed text / tables, not a drawing."""
        if c.titles:
            return False
        if c.grp is None:
            c.grp = self.text_fraction(c) >= 0.7 and self.text_weight(c.box) >= 0.75
        return c.grp

    def group_items(self, c: Cluster) -> list[Item]:
        items = []
        for st in self.text_structures(c):
            items += self.structure_items(st, sections=True)
        # small loose labels (revision markers etc.) go with the nearest box/table
        for a in c.attached:
            if items:
                j = min(range(len(items)), key=lambda i: box_gap(a, items[i].box))
                if box_gap(a, items[j].box) <= 3 * self.G:
                    items[j].box = box_union(items[j].box, a)
        if self.text_fraction(c) < 0.85 or not items:   # loose content: keep the whole group too
            items.append(Item("drawing", c.box, c.parts))
        return items

    def drawing_items(self, c: Cluster, groups) -> list[Item]:
        parts = list(c.parts)
        for g in groups:      # boxes/tables inside the drawing's area stay visible in its image
            if box_inter_area(g.box, c.box) >= 0.8 * box_area(g.box):
                parts += g.parts
        items = [Item("drawing", c.box, parts)]
        if self.opt.also_embedded:
            for st in self.text_structures(c):
                items += self.structure_items(st, sections=True)
        return items

    def is_margin_strip(self, c: Cluster) -> bool:
        """Long thin strip along the frame edge (sheet margin: grid letters, copyright note)."""
        fx0, fy0, fx1, fy1 = self.frame
        x0, y0, x1, y1 = c.box
        w, h = x1 - x0, y1 - y0
        t = self.mm(2)
        if w < self.mm(20) and h > 0.25 * (fy1 - fy0) and (x0 - fx0 <= t or fx1 - x1 <= t):
            return True
        if h < self.mm(20) and w > 0.25 * (fx1 - fx0) and (y0 - fy0 <= t or fy1 - y1 <= t):
            return True
        return False

    def is_picture(self, c: Cluster) -> bool:
        """Cluster that is essentially a raster photo / map."""
        img = sum(box_inter_area(c.box, im) for im in self.images)
        return img >= 0.6 * box_area(c.box)

    def merge_contained(self, clusters):
        """Ink lying completely inside another cluster's box (text in a wide table cell) joins it."""
        clusters = sorted(clusters, key=lambda c: box_area(c.box))     # smallest first
        i = 0
        while i < len(clusters):
            c = clusters[i]
            if not c.titles:
                host = next((j for j in range(i + 1, len(clusters))
                             if box_inside(c.box, clusters[j].box)), None)
                if host is not None:
                    clusters[host] = self.merge(clusters[host], c, attach=True)
                    del clusters[i]
                    continue
            i += 1
        return clusters

    def merge_into_views(self, clusters):
        """Labels, notes boxes, small tables, scale bars ... around a titled view
        become part of that view (one image per view)."""
        limit = self.mm(self.opt.attach)
        changed = True
        while changed:
            changed = False
            views = [c for c in clusters if c.titles]
            if not views:
                break
            for c in [c for c in clusters if not c.titles]:
                v = min(views, key=lambda v: (box_gap(c.box, v.box), -box_inter_area(c.box, v.box)))
                if box_gap(c.box, v.box) > limit:
                    continue
                if self.is_group(c) and box_area(c.box) > box_area(v.box):
                    continue                 # a big table block is not a label
                m = self.merge(v, c)
                clusters[clusters.index(v)] = m
                clusters.remove(c)
                views[views.index(v)] = m
                changed = True
        return clusters

    def dedupe(self, items):
        out = []
        for it in items:
            dup = False
            for o in out:
                if o.kind == it.kind:
                    ia = box_inter_area(o.box, it.box)
                    if ia >= 0.9 * max(box_area(o.box), box_area(it.box)):
                        dup = True
                        break
            if not dup:
                out.append(it)
        return out


# ================================================================== rendering
def render_item(page, an: PageAnalyzer, it: Item, opt, path: str):
    s = an.s
    fx0, fy0, fx1, fy1 = an.frame
    pad = opt.pad if it.kind == "drawing" else opt.pad_table
    x0, y0, x1, y1 = it.box
    r = pymupdf.Rect(x0 / s - pad, y0 / s - pad, x1 / s + pad, y1 / s + pad)
    r = r.intersect(pymupdf.Rect(fx0 / s - 1, fy0 / s - 1, fx1 / s + 1, fy1 / s + 1))
    pix = page.get_pixmap(clip=r, dpi=opt.dpi, alpha=False, colorspace=pymupdf.csRGB)
    if opt.isolate and it.parts:
        z = opt.dpi / 72.0
        ax = ((r.x0 + (np.arange(pix.w) + 0.5) / z) * s).astype(np.int64)
        ay = ((r.y0 + (np.arange(pix.h) + 0.5) / z) * s).astype(np.int64)
        ox, oy = int(ax.min()), int(ay.min())
        K = np.zeros((int(ay.max()) - oy + 1, int(ax.max()) - ox + 1), bool)
        for (d, m) in it.parts:
            dx0, dy0, dx1, dy1 = d
            sx0, sy0 = max(dx0, ox), max(dy0, oy)
            sx1, sy1 = min(dx1, ox + K.shape[1]), min(dy1, oy + K.shape[0])
            if sx1 <= sx0 or sy1 <= sy0:
                continue
            K[sy0 - oy:sy1 - oy, sx0 - ox:sx1 - ox] |= m[sy0 - dy0:sy1 - dy0, sx0 - dx0:sx1 - dx0]
        keep = K[(ay - oy)[:, None], (ax - ox)[None, :]]
        if not keep.all():
            arr = np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.stride)[:, :pix.w * 3]
            arr = arr.reshape(pix.h, pix.w, 3).copy()
            arr[~keep] = 255
            pix = pymupdf.Pixmap(pymupdf.csRGB, pix.w, pix.h, arr.tobytes(), False)
    pix.set_dpi(opt.dpi, opt.dpi)
    pix.save(path)
    return r, pix.w, pix.h


def save_debug(page, an: PageAnalyzer, named, path):
    colors = {"drawing": (0, 0.35, 1), "table": (0, 0.6, 0), "section": (1, 0.45, 0)}
    dbg = pymupdf.open()
    p = dbg.new_page(width=page.rect.width, height=page.rect.height)
    p.insert_image(p.rect, pixmap=page.get_pixmap(dpi=110))
    s = an.s
    f = an.frame
    p.draw_rect(pymupdf.Rect(f[0] / s, f[1] / s, f[2] / s, f[3] / s), color=(0.6, 0.6, 0.6), width=0.5)
    fs = 9 * page.rect.width / 1191
    for it, name in named:
        b = it.box
        r = pymupdf.Rect(b[0] / s, b[1] / s, b[2] / s, b[3] / s)
        col = colors[it.kind]
        p.draw_rect(r, color=col, width=1.4 * page.rect.width / 1191)
        p.insert_text((r.x0 + 1, r.y0 + fs), name, fontsize=fs, color=col)
    dbg[0].get_pixmap(dpi=110).save(path)


# ======================================================================= main
def parse_pages(spec: str | None, n: int) -> list[int]:
    if not spec:
        return list(range(1, n + 1))
    out = []
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            out += list(range(int(a), int(b) + 1))
        elif part:
            out.append(int(part))
    return [p for p in out if 1 <= p <= n]


def reading_order(items):
    # top-to-bottom in coarse bands, then left-to-right
    return sorted(items, key=lambda it: (it.box[1] // 40, it.box[0]))


def process_pdf(pdf: str, out_dir: str, opt, log=print, progress=None) -> int:
    """Extract all parts of one PDF into out_dir. Returns the number of images.

    log(text)              receives one line per page (default: print)
    progress(frac, text)   if given, is called often with 0..1 and what is being done
    """
    def prog(frac, text):
        if progress:
            progress(min(1.0, max(0.0, frac)), text)

    os.makedirs(out_dir, exist_ok=True)
    doc = pymupdf.open(pdf)
    pages = parse_pages(opt.pages, doc.page_count)
    n_pages = max(1, len(pages))
    manifest = []
    t_all = time.time()
    log(f"{pdf}  ->  {out_dir}/")
    for pi, pno in enumerate(pages):
        t0 = time.time()
        page = doc[pno - 1]
        prog(pi / n_pages, f"page {pno}/{doc.page_count}: analysing layout")
        an = PageAnalyzer(page, opt)
        items = an.analyse()
        n_items = max(1, len(items))
        done_items = 0
        pdir = os.path.join(out_dir, f"page_{pno:02d}")
        os.makedirs(pdir, exist_ok=True)
        for old in os.listdir(pdir):          # images from an earlier run of this page
            if re.fullmatch(rf"p{pno:02d}_(drawing|table|section)_\d+\.png", old):
                os.remove(os.path.join(pdir, old))
        named = []
        counts = {}
        for kind in ("drawing", "table", "section"):
            for it in reading_order([i for i in items if i.kind == kind]):
                counts[kind] = counts.get(kind, 0) + 1
                name = f"p{pno:02d}_{kind}_{counts[kind]:02d}"
                path = os.path.join(pdir, name + ".png")
                prog((pi + 0.5 + 0.5 * done_items / n_items) / n_pages,
                     f"page {pno}/{doc.page_count}: saving {name}.png")
                r, w, h = render_item(page, an, it, opt, path)
                done_items += 1
                named.append((it, name))
                manifest.append({"page": pno, "kind": kind, "index": counts[kind],
                                 "file": os.path.relpath(path, out_dir),
                                 "bbox_pt": [round(v, 1) for v in (r.x0, r.y0, r.x1, r.y1)],
                                 "width_px": w, "height_px": h})
        if opt.debug:
            os.makedirs(os.path.join(out_dir, "debug"), exist_ok=True)
            save_debug(page, an, named, os.path.join(out_dir, "debug", f"page_{pno:02d}.png"))
        log(f"  page {pno:2d}: {counts.get('drawing', 0):2d} drawings, {counts.get('table', 0):2d} tables, "
            f"{counts.get('section', 0):2d} sections  ({time.time() - t0:.1f}s)")

    with open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=1)
    with open(os.path.join(out_dir, "manifest.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["page", "kind", "index", "file", "bbox_pt", "width_px", "height_px"])
        w.writeheader()
        w.writerows(manifest)
    prog(1.0, "finished")
    log(f"  done: {len(manifest)} images in {out_dir}/  ({time.time() - t_all:.0f}s)")
    return len(manifest)


def default_options(**overrides):
    """The default settings, as used by the command line (for other front ends)."""
    opt = build_parser().parse_args([])
    for k, v in overrides.items():
        setattr(opt, k, v)
    return opt


def main(argv=None):
    ap = build_parser()
    opt = ap.parse_args(argv)
    run(ap, opt)


def build_parser():
    ap = argparse.ArgumentParser(
        description="Extract every drawing, table and section of a PDF as separate images. "
                    "Results go into a folder named after the PDF, next to the PDF.")
    ap.add_argument("pdf", nargs="*",
                    help="input PDF file(s); default: every .pdf in the current directory")
    ap.add_argument("-o", "--out",
                    help="output folder (default: <folder of the PDF>/<PDF name without .pdf>)")
    ap.add_argument("--pages", help="pages to process, e.g. 1,3-5 (default: all)")
    ap.add_argument("--dpi", type=int, default=300, help="output resolution (default 300)")
    ap.add_argument("--analysis-dpi", type=float, default=150, help="resolution used for layout analysis (default 150)")
    ap.add_argument("--max-analysis-px", type=int, default=4200, help="cap on the analysis bitmap's long side (default 4200)")
    ap.add_argument("--gap", type=float, default=4.0, help="max gap in mm between parts of the same drawing (default 4)")
    ap.add_argument("--min-rule", type=float, default=4.0, help="min length in mm of a ruled table/box line (default 4)")
    ap.add_argument("--ink-threshold", type=int, default=200, help="gray level below which a pixel is ink (default 200)")
    ap.add_argument("--pad", type=float, default=6.0, help="padding in points around drawings (default 6)")
    ap.add_argument("--pad-table", type=float, default=2.0, help="padding in points around tables/sections (default 2)")
    ap.add_argument("--no-isolate", dest="isolate", action="store_false",
                    help="do not blank out neighbouring content inside a drawing's crop")
    ap.add_argument("--title-height", type=float, default=2.7,
                    help="min letter height in mm of a view title like 'Schnitt A-A' (default 2.7)")
    ap.add_argument("--title-stroke", type=float, default=0.53,
                    help="min stroke thickness in mm of bold title lettering (default 0.53)")
    ap.add_argument("--attach", type=float, default=30.0,
                    help="labels/boxes within this many mm of a titled view join that view's image (default 30)")
    ap.add_argument("--also-embedded", action="store_true",
                    help="additionally export tables/boxes that are part of a drawing as separate images")
    ap.add_argument("--keep-title-block", action="store_true",
                    help="also export the title block (the block with the logo)")
    ap.add_argument("--keep-pictures", action="store_true",
                    help="also export raster photos / maps that have no view title")
    ap.add_argument("--progress", action="store_true",
                    help="print machine-readable '@@PROGRESS <0..1> <text>' lines (used by start.py)")
    ap.add_argument("--debug", action="store_true", help="write an overview image per page to <out>/debug")
    return ap


def run(ap, opt):
    pdfs = opt.pdf or sorted(f for f in os.listdir(".") if f.lower().endswith(".pdf"))
    if not pdfs:
        ap.error("no PDF given and none found in the current directory")
    for pdf in pdfs:
        if not os.path.isfile(pdf):
            ap.error(f"file not found: {pdf}")
    if opt.out and len(pdfs) > 1:
        ap.error("--out can only be used with a single PDF")
    for pdf in pdfs:
        stem = os.path.splitext(os.path.basename(pdf))[0]
        out_dir = opt.out or os.path.join(os.path.dirname(os.path.abspath(pdf)), stem)
        if opt.progress:
            def prog(frac, text):
                print(f"@@PROGRESS {frac:.4f} {text}", flush=True)
            process_pdf(pdf, out_dir, opt, log=lambda t: print(t, flush=True), progress=prog)
        else:
            process_pdf(pdf, out_dir, opt)


if __name__ == "__main__":
    sys.exit(main())
