"""
Avatar: Frontiers of Pandora — Audit a fallback oprava latinkových UI fontov (SK + CS).

Skontroluje všetky latinkové UI fonty v `blue/baked/ui/fonts/` a prípadných
budúcich DLC `*/baked/ui/fonts/` priečinkoch (automaticky preskakuje CJK a arabské fonty).

Overuje oboje:
  1. prítomnosť znaku v `cmap` tabuľke,
  2. skutočný neprázdny vektorový obrys (`BoundsPen`) pre:
     - 40 slovenských a českých znakov: áäčďéěíĺľňóôŕřšťúůýžÁÄČĎÉĚÍĹĽŇÓÔŔŘŠŤÚŮÝŽ
     - 8 typografických úvodzoviek a pomlčiek: „“”‚‘’–—

Pre prípad budúceho patchu/DLC, ktorý by pridal latinkový `.ttf` font bez
SK/CS diakritiky, modul obsahuje kompozitný TrueType glyph syntetizátor (`TTGlyphPen`).
"""

from __future__ import annotations

import io
import os
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from fontTools.pens.boundsPen import BoundsPen
from fontTools.pens.recordingPen import RecordingPen
from fontTools.pens.transformPen import TransformPen
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.ttLib import TTFont

from afop_sdf_locpack import SdfEntry, SdfTocReader


SK_CS_CHARS = "áäčďéěíĺľňóôŕřšťúůýžÁÄČĎÉĚÍĹĽŇÓÔŔŘŠŤÚŮÝŽ"
TYPO_QUOTES = "„“”‚‘’–—"
TARGET_CHARS = SK_CS_CHARS + TYPO_QUOTES

# Non-Latin fallback font name tokens to skip during Latin SK+CS audit
_SKIP_FONT_TOKENS: Tuple[str, ...] = (
    "arabic",
    "dinnextltarabic",
    "mxianghehei",
    "seolsans",
    "tazugane",
    "notosanscjk",
    "asian",
    "hgrsmsj",
    "korean",
    "japanese",
    "chinese",
    "cjk",
    "hangul",
    "thai",
    "hebrew",
)


@dataclass
class AfopFontReport:
    sdf_path: str
    status: str  # "already_complete" | "patched" | "needs_patch" | "skipped_non_latin" | "error"
    sk_cs_ok: int = 0
    sk_cs_total: int = len(SK_CS_CHARS)
    quotes_ok: int = 0
    quotes_total: int = len(TYPO_QUOTES)
    missing_chars: List[str] = field(default_factory=list)
    added_chars: List[str] = field(default_factory=list)
    detail: str = ""


def is_non_latin_font_path(sdf_path: str) -> bool:
    name = os.path.basename(sdf_path).lower()
    return any(tok in name for tok in _SKIP_FONT_TOKENS)


def _glyph_has_outline(glyph_set, glyph_name: str) -> bool:
    try:
        pen = BoundsPen(glyph_set)
        glyph_set[glyph_name].draw(pen)
        if pen.bounds is None:
            return False
        x0, y0, x1, y1 = pen.bounds
        return (x1 > x0) or (y1 > y0)
    except Exception:
        return False


def inspect_font_bytes(data: bytes) -> Tuple[int, int, List[str], List[str], bool]:
    """
    Vráti: (sk_cs_ok, quotes_ok, missing_sk_cs, missing_quotes, is_ttf_glyf)
    """
    tt = TTFont(io.BytesIO(data))
    try:
        cmap = tt.getBestCmap() or {}
        glyph_set = tt.getGlyphSet()
        is_ttf = "glyf" in tt
        missing_sk: List[str] = []
        missing_q: List[str] = []
        for ch in SK_CS_CHARS:
            gn = cmap.get(ord(ch))
            if not gn or not _glyph_has_outline(glyph_set, gn):
                missing_sk.append(ch)
        for ch in TYPO_QUOTES:
            gn = cmap.get(ord(ch))
            if not gn or not _glyph_has_outline(glyph_set, gn):
                missing_q.append(ch)
        return (
            len(SK_CS_CHARS) - len(missing_sk),
            len(TYPO_QUOTES) - len(missing_q),
            missing_sk,
            missing_q,
            is_ttf,
        )
    finally:
        tt.close()


# =============================================================================
# Future-proof TrueType Composite Glyph Synthesizer
# =============================================================================

def _replay_transformed(glyph_set, glyph_name: str, dest_pen, matrix: Tuple[float, float, float, float, float, float]) -> None:
    rec = RecordingPen()
    glyph_set[glyph_name].draw(rec)
    rec.replay(TransformPen(dest_pen, matrix))


def synthesize_missing_ttf_glyphs(ttf_bytes: bytes, required_chars: str = SK_CS_CHARS) -> Tuple[bytes, List[str]]:
    """Doplní chýbajúce SK/CS glyfy do TrueType (.ttf) fontu z bázy + akcentu."""
    tt = TTFont(io.BytesIO(ttf_bytes))
    try:
        if "glyf" not in tt:
            return ttf_bytes, []
        cmap = tt.getBestCmap() or {}
        glyph_set = tt.getGlyphSet()
        missing = [
            ch for ch in required_chars
            if ord(ch) not in cmap or not _glyph_has_outline(glyph_set, cmap[ord(ch)])
        ]
        if not missing:
            return ttf_bytes, []

        glyf = tt["glyf"]
        hmtx = tt["hmtx"].metrics
        glyph_order = list(tt.getGlyphOrder())
        upm = float(tt["head"].unitsPerEm)
        asc = float(tt["OS/2"].sTypoAscender) if "OS/2" in tt else upm * 0.75

        decomp: Dict[str, Tuple[str, Tuple[str, ...], str]] = {
            "č": ("c", ("caron", "\u02c7"), "top"), "Č": ("C", ("caron", "\u02c7"), "top_cap"),
            "ď": ("d", ("quoteright", "caron", "commaaccent"), "side"), "Ď": ("D", ("caron", "\u02c7"), "top_cap"),
            "ě": ("e", ("caron", "\u02c7"), "top"), "Ě": ("E", ("caron", "\u02c7"), "top_cap"),
            "ĺ": ("l", ("acute", "\u00b4"), "top_tall"), "Ĺ": ("L", ("acute", "\u00b4"), "top_cap_left"),
            "ľ": ("l", ("quoteright", "commaaccent"), "side"), "Ľ": ("L", ("quoteright", "commaaccent"), "side_cap"),
            "ň": ("n", ("caron", "\u02c7"), "top"), "Ň": ("N", ("caron", "\u02c7"), "top_cap"),
            "ŕ": ("r", ("acute", "\u00b4"), "top"), "Ŕ": ("R", ("acute", "\u00b4"), "top_cap"),
            "ř": ("r", ("caron", "\u02c7"), "top"), "Ř": ("R", ("caron", "\u02c7"), "top_cap"),
            "š": ("s", ("caron", "\u02c7"), "top"), "Š": ("S", ("caron", "\u02c7"), "top_cap"),
            "ť": ("t", ("quoteright", "commaaccent"), "side_t"), "Ť": ("T", ("caron", "\u02c7"), "top_cap"),
            "ů": ("u", ("ring", "\u02da"), "top"), "Ů": ("U", ("ring", "\u02da"), "top_cap"),
            "ý": ("y", ("acute", "\u00b4"), "top"), "Ý": ("Y", ("acute", "\u00b4"), "top_cap"),
            "ž": ("z", ("caron", "\u02c7"), "top"), "Ž": ("Z", ("caron", "\u02c7"), "top_cap"),
            "á": ("a", ("acute", "\u00b4"), "top"), "Á": ("A", ("acute", "\u00b4"), "top_cap"),
            "ä": ("a", ("dieresis", "\u00a8"), "top"), "Ä": ("A", ("dieresis", "\u00a8"), "top_cap"),
            "é": ("e", ("acute", "\u00b4"), "top"), "É": ("E", ("acute", "\u00b4"), "top_cap"),
            "í": ("dotlessi", ("acute", "\u00b4"), "top"), "Í": ("I", ("acute", "\u00b4"), "top_cap"),
            "ó": ("o", ("acute", "\u00b4"), "top"), "Ó": ("O", ("acute", "\u00b4"), "top_cap"),
            "ô": ("o", ("circumflex", "\u02c6"), "top"), "Ô": ("O", ("circumflex", "\u02c6"), "top_cap"),
            "ú": ("u", ("acute", "\u00b4"), "top"), "Ú": ("U", ("acute", "\u00b4"), "top_cap"),
        }

        def find_glyph(tok: str) -> Optional[str]:
            if len(tok) == 1 and ord(tok) in cmap:
                return cmap[ord(tok)]
            if tok in glyph_set:
                return tok
            return None

        def g_bounds(gn: str) -> Optional[Tuple[int, int, int, int]]:
            g = glyf[gn]
            g.recalcBounds(glyf)
            if g.numberOfContours == 0:
                return None
            return (int(g.xMin), int(g.yMin), int(g.xMax), int(g.yMax))

        added: List[str] = []
        new_cmap: Dict[int, str] = {}
        for ch in missing:
            spec = decomp.get(ch)
            if not spec:
                continue
            base_tok, acc_cands, mode = spec
            base_gn = find_glyph(base_tok)
            if base_gn is None and base_tok == "dotlessi":
                base_gn = find_glyph("i")
            acc_gn = None
            for ac in acc_cands:
                acc_gn = find_glyph(ac)
                if acc_gn:
                    break
            if not base_gn or not acc_gn:
                continue
            bb = g_bounds(base_gn)
            ab = g_bounds(acc_gn)
            if not bb or not ab:
                continue
            bx0, by0, bx1, by1 = bb
            ax0, ay0, ax1, ay1 = ab
            bcx = 0.5 * (bx0 + bx1)
            acx = 0.5 * (ax0 + ax1)
            base_adv = hmtx[base_gn][0]
            gap = max(20.0, upm * 0.04)

            if mode.startswith("side"):
                sc = 0.85
                tx = bx1 - ax0 * sc + upm * 0.02
                ty = (by1 if mode != "side_t" else min(by1, asc * 0.92)) - ay1 * sc
                mat = (sc, 0.0, 0.0, sc, tx, ty)
                new_adv = max(base_adv, int(tx + (ax1 - ax0) * sc + upm * 0.04))
            else:
                sc = 0.92 if mode.startswith("top_cap") else 1.0
                if mode == "top_cap_left":
                    cx = bx0 + 0.32 * (bx1 - bx0)
                else:
                    cx = bcx
                tx = cx - acx * sc
                ty = by1 + gap - ay0 * sc
                mat = (sc, 0.0, 0.0, sc, tx, ty)
                new_adv = base_adv

            pen = TTGlyphPen(glyph_set)
            _replay_transformed(glyph_set, base_gn, pen, (1.0, 0.0, 0.0, 1.0, 0.0, 0.0))
            _replay_transformed(glyph_set, acc_gn, pen, mat)
            new_glyph = pen.glyph()
            new_gn = f"uni{ord(ch):04X}"
            if new_gn in glyf:
                new_gn = f"flego_{ord(ch):04X}"
            glyf[new_gn] = new_glyph
            new_glyph.recalcBounds(glyf)
            hmtx[new_gn] = (new_adv, new_glyph.xMin)
            if new_gn not in glyph_order:
                glyph_order.append(new_gn)
            new_cmap[ord(ch)] = new_gn
            added.append(ch)

        if not added:
            return ttf_bytes, []

        tt.setGlyphOrder(glyph_order)
        for sub in tt["cmap"].tables:
            if sub.isUnicode():
                sub.cmap.update(new_cmap)
        tt["maxp"].numGlyphs = len(glyph_order)
        out = io.BytesIO()
        tt.save(out)
        return out.getvalue(), added
    finally:
        tt.close()


# =============================================================================
# Full AFOP UI Font Discovery & Audit
# =============================================================================

def discover_ui_font_entries(readers: Sequence[SdfTocReader]) -> List[SdfEntry]:
    by_path: Dict[str, SdfEntry] = {}
    for reader in readers:
        entries = reader.walk_entries(
            extensions=(".otf", ".ttf"),
            contains=("/baked/ui/fonts/",),
        )
        for ent in entries:
            by_path[ent.path.replace("\\", "/").lower()] = ent
    return [by_path[k] for k in sorted(by_path.keys())]


def audit_and_prepare_afop_fonts(
    readers: Sequence[SdfTocReader],
    *,
    dry_run: bool = False,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> Tuple[List[AfopFontReport], Dict[str, bytes]]:
    """
    Skontroluje všetky latinkové UI fonty v načítaných `.sdftoc`.
    Vráti `(reports, patches_by_sdf_path)`.
    Ak je niektorý font neúplný `.ttf`, pripraví opravený `.ttf` loose override.
    """
    reader_by_toc: Dict[str, SdfTocReader] = {r.toc_path: r for r in readers}
    font_entries = discover_ui_font_entries(readers)
    reports: List[AfopFontReport] = []
    patches: Dict[str, bytes] = {}

    for ent in font_entries:
        norm_path = ent.path.replace("\\", "/")
        if is_non_latin_font_path(norm_path):
            reports.append(
                AfopFontReport(
                    sdf_path=norm_path,
                    status="skipped_non_latin",
                    detail="CJK / arabský fallback font (preskočený)",
                )
            )
            continue

        reader = reader_by_toc.get(ent.toc_path)
        if reader is None:
            continue
        try:
            data = reader.extract_entry(ent)
            sk_ok, q_ok, miss_sk, miss_q, is_ttf = inspect_font_bytes(data)
            if not miss_sk and not miss_q:
                reports.append(
                    AfopFontReport(
                        sdf_path=norm_path,
                        status="already_complete",
                        sk_cs_ok=sk_ok,
                        quotes_ok=q_ok,
                    )
                )
                continue

            if is_ttf and miss_sk:
                if dry_run:
                    reports.append(
                        AfopFontReport(
                            sdf_path=norm_path,
                            status="needs_patch",
                            sk_cs_ok=sk_ok,
                            quotes_ok=q_ok,
                            missing_chars=miss_sk + miss_q,
                            detail="Chýbajúce SK/CS glyfy v TTF (možno automaticky doplniť)",
                        )
                    )
                else:
                    patched, added = synthesize_missing_ttf_glyphs(data, "".join(miss_sk))
                    if added:
                        patches[norm_path] = patched
                        sk_ok2, q_ok2, miss_sk2, miss_q2, _ = inspect_font_bytes(patched)
                        reports.append(
                            AfopFontReport(
                                sdf_path=norm_path,
                                status="patched",
                                sk_cs_ok=sk_ok2,
                                quotes_ok=q_ok2,
                                missing_chars=miss_sk2 + miss_q2,
                                added_chars=added,
                                detail=f"Doplnených {len(added)} glyfov do TTF",
                            )
                        )
                        if progress_cb:
                            progress_cb(f"    [+] Doplnených {len(added)} SK+CS glyfov do {norm_path}")
                    else:
                        reports.append(
                            AfopFontReport(
                                sdf_path=norm_path,
                                status="error",
                                sk_cs_ok=sk_ok,
                                quotes_ok=q_ok,
                                missing_chars=miss_sk + miss_q,
                                detail="Nepodarilo sa syntetizovať chýbajúce glyfy",
                            )
                        )
            else:
                reports.append(
                    AfopFontReport(
                        sdf_path=norm_path,
                        status="error",
                        sk_cs_ok=sk_ok,
                        quotes_ok=q_ok,
                        missing_chars=miss_sk + miss_q,
                        detail="Chýbajúce SK/CS znaky v OTF/CFF fonte (vyžaduje manuálnu úpravu)",
                    )
                )
        except Exception as exc:
            reports.append(
                AfopFontReport(
                    sdf_path=norm_path,
                    status="error",
                    detail=str(exc),
                )
            )
    return reports, patches
