"""
Avatar: Frontiers of Pandora — 3-úrovňový validátor preložených textov.

Úrovne:
  - CRITICAL  : Vždy blokuje import (počet riadkov, poškodená @AFOP/ hlavička,
                surový TAB/newline, riadiace znaky, UTF-8 > 65535 B, mojibake).
  - UI_ERROR  : Blokuje import ak nie je zadaný `--allow-ui-warnings`
                (rozdiel v XML/UI tagoch `<...>`, číselných `{0}` placeholderov,
                indexoch/čiarach v `{0?singular,plural}`, alebo ALL_CAPS_TOKEN hranatých zátvoriek).
  - WARNING   : Informatívne varovanie (extrémny pomer dĺžok, počet `\\n`).

Poznámka k AFOP textom:
  - Hranaté zátvorky ako `[laughs]`, `[sighs]`, `[Na'vi call]` sú preložiteľné
    closed-caption titulky a NEOZNAČUJÚ sa ako chyba.
  - Pluralové konštrukcie `{0?viperwolf,viperwolves}` umožňujú preklad slov
    vo vnútri — kontroluje sa len zachovanie indexu `0` a štruktúry `,`.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from afop_sdf_locpack import atomic_write_bytes, read_lines_exact, unescape_txt


AFOP_HEADER_RE = re.compile(r"^@AFOP/([^|\t]+)\|([0-9A-Fa-f]{32})\|(\d+)\t")

# XML / Snowdrop UI tags like <color name="Font_Highlight">, </color>, <split norm="0.81">
_ANGLE_TAG_RE = re.compile(r"</?[A-Za-z][^>]*>")

# Brace placeholders: {0}, {1}, {0?,s}, {0?viperwolf,viperwolves}
_BRACE_TOKEN_RE = re.compile(r"\{(\d+)(\?[^}]*)?\}")

# Strictly engine-like bracket tokens (ALL_CAPS_WITH_UNDERSCORE >= 2 tokens)
_ENGINE_BRACKET_RE = re.compile(r"\[[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\]")

# Control characters except \n, \r, \t
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Mojibake patterns (UTF-8 decoded as CP1250/CP1252 or replacement char)
_MOJIBAKE_RE = re.compile(r"(?:\uFFFD|Ã[\x80-\xBF]|Ä[\x80-\xBF]|Å[\x80-\xBF]|Ĺ[\x80-\xBF]|â€[œž™”’–—]|Â[\xA0-\xFF])")


@dataclass(frozen=True)
class ValidationIssue:
    severity: str       # "CRITICAL" | "UI_ERROR" | "WARNING"
    line_no: int        # 1-indexed, 0 = file-level
    code: str
    message: str
    source_snippet: str = ""
    target_snippet: str = ""


def split_header(line: str) -> Tuple[Optional[str], str]:
    m = AFOP_HEADER_RE.match(line)
    if not m:
        return None, line
    return m.group(0), line[m.end():]


def _short(s: str, limit: int = 120) -> str:
    s = s.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    return s if len(s) <= limit else s[:limit] + "…"


def _extract_braces(text: str) -> Tuple[Counter[str], List[Tuple[str, int]]]:
    """
    Vráti:
      - Counter jednoduchých placeholderov `{0}` (bez `?`)
      - Zoznam (index, počet_čiarok) pre pluralové `{0?a,b}` konštrukcie
    """
    simple: Counter[str] = Counter()
    plurals: List[Tuple[str, int]] = []
    for m in _BRACE_TOKEN_RE.finditer(text):
        idx = m.group(1)
        tail = m.group(2)
        if tail is None:
            simple[f"{{{idx}}}"] += 1
        else:
            plurals.append((idx, tail.count(",")))
    plurals.sort()
    return simple, plurals


def validate_pair(line_no: int, orig_line: str, trans_line: str) -> List[ValidationIssue]:
    issues: List[ValidationIssue] = []

    orig_hdr, orig_body_esc = split_header(orig_line)
    trans_hdr, trans_body_esc = split_header(trans_line)

    if orig_hdr is not None and trans_hdr != orig_hdr:
        issues.append(
            ValidationIssue(
                severity="CRITICAL",
                line_no=line_no,
                code="HEADER_MISMATCH",
                message="Chýbajúca alebo upravená @AFOP/ hlavička na začiatku riadku.",
                source_snippet=_short(orig_hdr),
                target_snippet=_short(trans_line[:len(orig_hdr) + 12]),
            )
        )
        return issues

    if orig_hdr is None and trans_hdr is not None:
        issues.append(
            ValidationIssue(
                severity="CRITICAL",
                line_no=line_no,
                code="UNEXPECTED_HEADER",
                message="V PREKLAD.TXT pribudla @AFOP/ hlavička, ktorá v ORIGINAL.TXT nie je.",
                source_snippet=_short(orig_line),
                target_snippet=_short(trans_line),
            )
        )
        return issues

    # Raw unescaped TAB inside body is unsafe for format integrity
    if "\t" in trans_body_esc:
        issues.append(
            ValidationIssue(
                severity="CRITICAL",
                line_no=line_no,
                code="RAW_TAB",
                message="Neescapovaný znak TAB v preklade (použite \\t).",
                source_snippet=_short(orig_body_esc),
                target_snippet=_short(trans_body_esc),
            )
        )

    src = unescape_txt(orig_body_esc)
    dst = unescape_txt(trans_body_esc)

    if _CTRL_RE.search(dst):
        issues.append(
            ValidationIssue(
                severity="CRITICAL",
                line_no=line_no,
                code="CONTROL_CHAR",
                message="Preklad obsahuje nepovolené riadiace znaky.",
                source_snippet=_short(src),
                target_snippet=_short(dst),
            )
        )

    dst_bytes = len(dst.encode("utf-8"))
    if dst_bytes > 65535:
        issues.append(
            ValidationIssue(
                severity="CRITICAL",
                line_no=line_no,
                code="UTF8_OVERFLOW",
                message=f"Preklad presahuje limit 65535 B UTF-8 pre .locpackbin ({dst_bytes} B).",
                source_snippet=_short(src),
                target_snippet=_short(dst),
            )
        )

    if _MOJIBAKE_RE.search(dst) and not _MOJIBAKE_RE.search(src):
        issues.append(
            ValidationIssue(
                severity="CRITICAL",
                line_no=line_no,
                code="MOJIBAKE",
                message="Zistené poškodené kódovanie znakov (mojibake / náhradný znak).",
                source_snippet=_short(src),
                target_snippet=_short(dst),
            )
        )

    # Identical / untranslated lines skip UI & length warnings
    if dst == src:
        return issues

    # XML / Snowdrop tags (<color ...>, </color>, <split norm="...">, </font>)
    src_tags = Counter(_ANGLE_TAG_RE.findall(src))
    dst_tags = Counter(_ANGLE_TAG_RE.findall(dst))
    if src_tags != dst_tags:
        issues.append(
            ValidationIssue(
                severity="UI_ERROR",
                line_no=line_no,
                code="TAG_MISMATCH",
                message=f"Nezhoda v <...> tagoch: orig={dict(src_tags)} vs prekl={dict(dst_tags)}",
                source_snippet=_short(src),
                target_snippet=_short(dst),
            )
        )

    # Brace placeholders: {N} exact parity, {N?a,b} preserve index + comma count
    src_simple, src_plurals = _extract_braces(src)
    dst_simple, dst_plurals = _extract_braces(dst)
    if src_simple != dst_simple:
        issues.append(
            ValidationIssue(
                severity="UI_ERROR",
                line_no=line_no,
                code="PLACEHOLDER_MISMATCH",
                message=f"Nezhoda v {{N}} placeholderov: orig={dict(src_simple)} vs prekl={dict(dst_simple)}",
                source_snippet=_short(src),
                target_snippet=_short(dst),
            )
        )
    if src_plurals != dst_plurals:
        issues.append(
            ValidationIssue(
                severity="UI_ERROR",
                line_no=line_no,
                code="PLURAL_PLACEHOLDER_MISMATCH",
                message=f"Nezhoda v štruktúre pluralových {{N?a,b}} značiek: orig={src_plurals} vs prekl={dst_plurals}",
                source_snippet=_short(src),
                target_snippet=_short(dst),
            )
        )

    # Engine-only ALL_CAPS_WITH_UNDERSCORE bracket tokens (NOT prose like [laughs] / [Na'vi call])
    src_eng = Counter(_ENGINE_BRACKET_RE.findall(src))
    dst_eng = Counter(_ENGINE_BRACKET_RE.findall(dst))
    if src_eng != dst_eng:
        issues.append(
            ValidationIssue(
                severity="UI_ERROR",
                line_no=line_no,
                code="ENGINE_TOKEN_MISMATCH",
                message=f"Nezhoda v engine tokenoch [...]: orig={dict(src_eng)} vs prekl={dict(dst_eng)}",
                source_snippet=_short(src),
                target_snippet=_short(dst),
            )
        )

    # Warnings: line-break count & extreme length ratio
    src_nl = src.count("\n")
    dst_nl = dst.count("\n")
    if src_nl != dst_nl:
        issues.append(
            ValidationIssue(
                severity="WARNING",
                line_no=line_no,
                code="NEWLINE_COUNT",
                message=f"Iný počet zalomení riadkov: orig={src_nl} vs prekl={dst_nl}",
                source_snippet=_short(src),
                target_snippet=_short(dst),
            )
        )

    if len(src) >= 15 and len(dst) > 0:
        ratio = len(dst) / len(src)
        if ratio > 3.0 or ratio < 0.25:
            issues.append(
                ValidationIssue(
                    severity="WARNING",
                    line_no=line_no,
                    code="LENGTH_RATIO",
                    message=f"Extrémny pomer dĺžky textu ({ratio:.2f}x: {len(src)} -> {len(dst)} znakov).",
                    source_snippet=_short(src),
                    target_snippet=_short(dst),
                )
            )

    return issues


def validate_text_files(orig_path: str, trans_path: str) -> Tuple[List[ValidationIssue], int, int]:
    """Vráti `(issues, total_lines, translated_count)`."""
    orig_lines = read_lines_exact(orig_path)
    trans_lines = read_lines_exact(trans_path)
    issues: List[ValidationIssue] = []

    if len(orig_lines) != len(trans_lines):
        issues.append(
            ValidationIssue(
                severity="CRITICAL",
                line_no=0,
                code="LINE_COUNT_MISMATCH",
                message=(
                    f"Počet riadkov sa nezhoduje: ORIGINAL.TXT={len(orig_lines):,} vs "
                    f"PREKLAD.TXT={len(trans_lines):,}. Nepresúvajte ani nemažte riadky."
                ),
            )
        )
        return issues, min(len(orig_lines), len(trans_lines)), 0

    translated = 0
    for idx, (o, t) in enumerate(zip(orig_lines, trans_lines), start=1):
        if o != t:
            translated += 1
        issues.extend(validate_pair(idx, o, t))
    return issues, len(orig_lines), translated


def summarize_issues(issues: List[ValidationIssue]) -> Dict[str, int]:
    counts = {"CRITICAL": 0, "UI_ERROR": 0, "WARNING": 0}
    for iss in issues:
        counts[iss.severity] = counts.get(iss.severity, 0) + 1
    return counts


def write_validation_report(path: str, issues: List[ValidationIssue], total_lines: int) -> None:
    counts = summarize_issues(issues)
    lines = [
        "Avatar: Frontiers of Pandora — TEXT TOOL (Flego) | Validácia PREKLAD.TXT",
        "=" * 74,
        f"Celkom riadkov          : {total_lines:,}",
        f"CRITICAL (blokuje vždy) : {counts['CRITICAL']:,}",
        f"UI_ERROR (tagy/tokeny)  : {counts['UI_ERROR']:,}",
        f"WARNING  (dĺžka / \\n)   : {counts['WARNING']:,}",
        "",
    ]
    for iss in issues:
        loc = f"Riadok {iss.line_no}" if iss.line_no > 0 else "Súbor"
        lines.append(f"[{iss.severity}] {loc} | {iss.code}: {iss.message}")
        if iss.source_snippet:
            lines.append(f"  ORIG : {iss.source_snippet}")
        if iss.target_snippet:
            lines.append(f"  PREKL: {iss.target_snippet}")
    atomic_write_bytes(path, ("\n".join(lines) + "\n").encode("utf-8"))
