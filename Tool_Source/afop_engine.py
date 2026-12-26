"""
Avatar: Frontiers of Pandora — Hlavný lokalizačný engine (export, update, unify, import, restore).

Zabezpečuje:
  - Automatické vyhľadanie inštalácie hry (CLI, rodičovské priečinky, Ubisoft Connect,
    Steam AppID 2840770, Epic Games, disky, interaktívny vstup).
  - Kontrolu, či hra práve nebeží (`afop.exe`, `afop_plus.exe`).
  - Extrakciu čistých oficiálnych súborov zo všetkých `.sdftoc` archívov (základ + budúce DLC).
  - Deduplikáciu (predvolená) alebo `@AFOP/` per-record režim (`--no-dedup`).
  - Prekladovú pamäť (TM) v `%LOCALAPPDATA%\\Flego_AFOP_Tool\\tm_english.json`.
  - Migráciu starého prekladu (`--seed-from`) z Flego páru alebo zo starých `.locpackbin`.
  - Bezpečný zápis loose override súborov + zálohu do `_FLEGO_AFOP_BACKUP\\`.
  - Automatickú inštaláciu `version.dll` + `version.ini` (ak ešte nie je modloader).
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import shutil
import subprocess
import winreg
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from afop_fonts import AfopFontReport, audit_and_prepare_afop_fonts
from afop_sdf_locpack import (
    AfopFormatError,
    LocPackBinFile,
    OodleDecoder,
    SUPPORTED_LOCPACK_TYPES,
    SdfEntry,
    SdfTocReader,
    atomic_write_bytes,
    discover_locpackbin_entries,
    discover_sdftoc_files,
    escape_txt,
    get_resource_path,
    read_lines_exact,
    sha256_bytes,
    sha256_file,
    unescape_txt,
    write_lines_exact,
)
from afop_validator import (
    ValidationIssue,
    split_header,
    summarize_issues,
    validate_text_files,
    write_validation_report,
)


STEAM_APP_ID = "2840770"
BACKUP_DIR_NAME = "_FLEGO_AFOP_BACKUP"
STATE_FILE_NAME = "flego_state.json"
PREEXISTING_DIR_NAME = "preexisting_loose"
ORIGINAL_TXT_NAME = "ORIGINAL.TXT"
PREKLAD_TXT_NAME = "PREKLAD.TXT"


@dataclass
class ExportReport:
    toc_files: List[str] = field(default_factory=list)
    scanned_locpacks: List[str] = field(default_factory=list)
    skipped_locpacks: List[str] = field(default_factory=list)
    total_occurrences: int = 0
    nonempty_occurrences: int = 0
    dedup_merged: int = 0
    written_lines: int = 0
    reused_from_existing: int = 0
    reused_from_seed: int = 0
    reused_from_tm: int = 0
    new_lines: int = 0
    font_reports: List[AfopFontReport] = field(default_factory=list)


@dataclass
class UnifyStats:
    total_rows: int = 0
    propagated: int = 0
    conflicts: int = 0


@dataclass
class ImportReport:
    validated_lines: int = 0
    translated_lines: int = 0
    modified_files: List[str] = field(default_factory=list)
    applied_replacements: int = 0
    unmatched_lines: int = 0
    installed_modloader: bool = False
    modloader_status: str = ""
    modloader_warnings: List[str] = field(default_factory=list)
    font_reports: List[AfopFontReport] = field(default_factory=list)
    validation_issues: List[ValidationIssue] = field(default_factory=list)
    dry_run: bool = False


# =============================================================================
# Paths, Game Root Discovery & Process Check
# =============================================================================

def resolve_pair_paths(work_dir: str) -> Tuple[str, str]:
    return (
        os.path.join(work_dir, ORIGINAL_TXT_NAME),
        os.path.join(work_dir, PREKLAD_TXT_NAME),
    )


def _tm_path(lang: str) -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    safe_lang = re.sub(r"[^a-zA-Z0-9_-]", "_", lang.lower())
    return os.path.join(base, "Flego_AFOP_Tool", f"tm_{safe_lang}.json")


def _load_tm(lang: str) -> Tuple[Dict[str, str], Dict[str, str]]:
    p = _tm_path(lang)
    if not os.path.isfile(p):
        return {}, {}
    try:
        with open(p, "r", encoding="utf-8") as f:
            obj = json.load(f)
        by_guid = {str(k): str(v) for k, v in obj.get("by_guid", {}).items()}
        by_src = {str(k): str(v) for k, v in obj.get("by_source", {}).items()}
        return by_guid, by_src
    except Exception:
        return {}, {}


def _save_tm(lang: str, by_guid: Dict[str, str], by_src: Dict[str, str]) -> None:
    p = _tm_path(lang)
    payload = {
        "updated_at": _dt.datetime.now().isoformat(timespec="seconds"),
        "by_guid": by_guid,
        "by_source": by_src,
    }
    atomic_write_bytes(p, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))


def _is_afop_root(path: str) -> bool:
    if not path or not os.path.isdir(path):
        return False
    toc = os.path.join(path, "rogue", "sdf", "pc", "data", "sdf.sdftoc")
    exe1 = os.path.join(path, "afop.exe")
    exe2 = os.path.join(path, "afop_plus.exe")
    return os.path.isfile(toc) and (os.path.isfile(exe1) or os.path.isfile(exe2))


def _steam_install_candidates() -> List[str]:
    out: List[str] = []
    steam_roots: List[str] = []
    for hive, subkey in (
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Valve\Steam"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam"),
    ):
        try:
            with winreg.OpenKey(hive, subkey) as k:
                for val_name in ("SteamPath", "InstallPath"):
                    try:
                        val, _ = winreg.QueryValueEx(k, val_name)
                        if val:
                            steam_roots.append(str(val))
                    except OSError:
                        pass
        except OSError:
            pass

    libs: List[str] = []
    for sr in steam_roots:
        libs.append(sr)
        vdf = os.path.join(sr, "steamapps", "libraryfolders.vdf")
        if os.path.isfile(vdf):
            try:
                txt = Path(vdf).read_text(encoding="utf-8", errors="ignore")
                for m in re.finditer(r'"path"\s*"([^"]+)"', txt):
                    libs.append(m.group(1).replace("\\\\", "\\"))
            except OSError:
                pass

    for lib in libs:
        acf = os.path.join(lib, "steamapps", f"appmanifest_{STEAM_APP_ID}.acf")
        if os.path.isfile(acf):
            try:
                txt = Path(acf).read_text(encoding="utf-8", errors="ignore")
                m = re.search(r'"installdir"\s*"([^"]+)"', txt)
                if m:
                    out.append(os.path.join(lib, "steamapps", "common", m.group(1)))
            except OSError:
                pass
        out.append(os.path.join(lib, "steamapps", "common", "Avatar Frontiers of Pandora"))
    return out


def _ubisoft_install_candidates() -> List[str]:
    out: List[str] = []
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for base_key in (
            r"SOFTWARE\WOW6432Node\Ubisoft\Launcher\Installs",
            r"SOFTWARE\Ubisoft\Launcher\Installs",
        ):
            try:
                with winreg.OpenKey(hive, base_key) as root:
                    idx = 0
                    while True:
                        try:
                            sub = winreg.EnumKey(root, idx)
                            idx += 1
                        except OSError:
                            break
                        try:
                            with winreg.OpenKey(root, sub) as sk:
                                val, _ = winreg.QueryValueEx(sk, "InstallDir")
                                if val:
                                    out.append(str(val).rstrip("\\/"))
                        except OSError:
                            pass
            except OSError:
                pass
    return out


def _epic_install_candidates() -> List[str]:
    out: List[str] = []
    prog = os.environ.get("ProgramData", r"C:\ProgramData")
    man_dir = os.path.join(prog, "Epic", "EpicGamesLauncher", "Data", "Manifests")
    if not os.path.isdir(man_dir):
        return out
    for name in os.listdir(man_dir):
        if not name.lower().endswith(".item"):
            continue
        p = os.path.join(man_dir, name)
        try:
            with open(p, "r", encoding="utf-8", errors="ignore") as f:
                obj = json.load(f)
            loc = obj.get("InstallLocation") or ""
            dname = obj.get("DisplayName") or ""
            if loc and ("avatar" in dname.lower() or "pandora" in dname.lower() or "afop" in loc.lower()):
                out.append(str(loc))
        except Exception:
            pass
    return out


def _drive_candidates() -> List[str]:
    out: List[str] = []
    suffixes = (
        "AFOP",
        "Avatar Frontiers of Pandora",
        r"Games\AFOP",
        r"Games\Avatar Frontiers of Pandora",
        r"Ubisoft\Games\Avatar Frontiers of Pandora",
        r"Ubisoft Game Launcher\games\Avatar Frontiers of Pandora",
        r"SteamLibrary\steamapps\common\Avatar Frontiers of Pandora",
        r"Program Files (x86)\Ubisoft\Ubisoft Game Launcher\games\Avatar Frontiers of Pandora",
    )
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        root = f"{letter}:\\"
        if not os.path.isdir(root):
            continue
        for suf in suffixes:
            out.append(os.path.join(root, suf))
    return out


def find_game_root(
    cli_dir: Optional[str],
    work_dir: str,
    *,
    interactive: bool = True,
) -> str:
    if cli_dir:
        cand = os.path.abspath(cli_dir)
        if _is_afop_root(cand):
            return cand
        raise FileNotFoundError(
            f"V zadanom priečinku sa nenašla hra Avatar: Frontiers of Pandora: {cand}"
        )

    candidates: List[str] = []
    # Check work_dir and parents
    cur = os.path.abspath(work_dir)
    for _ in range(5):
        candidates.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent

    candidates.extend(_ubisoft_install_candidates())
    candidates.extend(_steam_install_candidates())
    candidates.extend(_epic_install_candidates())
    candidates.extend(_drive_candidates())

    seen = set()
    for c in candidates:
        nc = os.path.normcase(os.path.abspath(c))
        if nc in seen:
            continue
        seen.add(nc)
        if _is_afop_root(c):
            return os.path.abspath(c)

    if interactive:
        print("\n[!] Nepodarilo sa automaticky nájsť priečinok hry Avatar: Frontiers of Pandora.")
        while True:
            ans = input("    Zadajte cestu k priečinku hry (kde je afop.exe): ").strip().strip('"')
            if not ans:
                break
            if _is_afop_root(ans):
                return os.path.abspath(ans)
            print(f"    [CHYBA] '{ans}' neobsahuje afop.exe ani rogue\\sdf\\pc\\data\\sdf.sdftoc.")

    raise FileNotFoundError(
        "Hra Avatar: Frontiers of Pandora sa nenašla. Použite prepínač --game \"CESTA_K_HRE\"."
    )


def ensure_afop_not_running() -> None:
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    for exe in ("afop.exe", "afop_plus.exe"):
        try:
            res = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {exe}", "/NH"],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=creation_flags,
            )
            if exe.lower() in (res.stdout or "").lower():
                raise RuntimeError(
                    f"Hra momentálne beží ({exe}). Pred importom alebo obnovou ju prosím ukončite."
                )
        except FileNotFoundError:
            break
        except subprocess.TimeoutExpired:
            pass


# =============================================================================
# SDF Loading & Seed Helpers
# =============================================================================

def _load_readers(
    game_root: str,
    *,
    keyfile: Optional[str] = None,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> Tuple[List[str], List[SdfTocReader]]:
    toc_paths = discover_sdftoc_files(game_root)
    if not toc_paths:
        raise FileNotFoundError(f"V priečinku hry sa nenašli žiadne .sdftoc súbory: {game_root}")
    oodle = OodleDecoder()
    readers: List[SdfTocReader] = []
    for tp in toc_paths:
        readers.append(SdfTocReader(tp, keyfile=keyfile, oodle=oodle, progress_cb=progress_cb))
    return toc_paths, readers


def _load_clean_locpacks(
    readers: Sequence[SdfTocReader],
    *,
    lang: str,
) -> Tuple[List[Tuple[str, LocPackBinFile]], List[str]]:
    entries = discover_locpackbin_entries(readers, lang=lang)
    reader_by_toc = {r.toc_path: r for r in readers}
    loaded: List[Tuple[str, LocPackBinFile]] = []
    skipped: List[str] = []
    for ent in entries:
        norm_path = ent.path.replace("\\", "/")
        raw = reader_by_toc[ent.toc_path].extract_entry(ent)
        ft = LocPackBinFile.peek_type(raw)
        if ft not in SUPPORTED_LOCPACK_TYPES:
            skipped.append(f"{norm_path} (type={ft})")
            continue
        lp = LocPackBinFile.parse(raw, source_name=norm_path)
        loaded.append((norm_path, lp))
    return loaded, skipped


def _load_seed_mappings(
    seed_dir: str,
    clean_locpacks: Sequence[Tuple[str, LocPackBinFile]],
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """
    Načíta predchádzajúci preklad z `--seed-from`:
      1. Ak obsahuje ORIGINAL.TXT + PREKLAD.TXT (Flego formát), načíta ich priamo.
      2. Ak obsahuje `.locpackbin` súbory (starý formát zálohy), spáruje záznamy
         podľa GUID s čistými oficiálnymi `.locpackbin` súbormi hry.
    """
    by_guid: Dict[str, str] = {}
    by_src: Dict[str, str] = {}
    seed_root = os.path.abspath(seed_dir)
    if not os.path.isdir(seed_root):
        raise FileNotFoundError(f"Seed priečinok neexistuje: {seed_root}")

    s_orig, s_trans = resolve_pair_paths(seed_root)
    if os.path.isfile(s_orig) and os.path.isfile(s_trans):
        o_lines = read_lines_exact(s_orig)
        t_lines = read_lines_exact(s_trans)
        if len(o_lines) == len(t_lines):
            for o, t in zip(o_lines, t_lines):
                oh, ob = split_header(o)
                th, tb = split_header(t)
                if ob != tb and tb != "":
                    src_txt = unescape_txt(ob)
                    dst_txt = unescape_txt(tb)
                    if oh and th == oh:
                        m = re.match(r"^@AFOP/([^|\t]+)\|([0-9A-Fa-f]{32})\|", oh)
                        if m:
                            by_guid[f"{m.group(1)}|{m.group(2).upper()}"] = dst_txt
                    by_src[src_txt] = dst_txt
            return by_guid, by_src

    # Build GUID -> (rel_path, clean_text) lookup from clean game locpacks
    clean_by_filename: Dict[str, List[Tuple[str, Dict[str, str]]]] = defaultdict(list)
    for rel_path, lp in clean_locpacks:
        gmap = {r.guid_hex: r.text for r in lp.records}
        clean_by_filename[os.path.basename(rel_path).lower()].append((rel_path, gmap))

    # Walk seed_root for candidate translated .locpackbin files
    candidates: List[Tuple[int, str]] = []
    for p in Path(seed_root).rglob("*.locpackbin"):
        pl = str(p).lower()
        name_l = p.name.lower()
        if name_l not in clean_by_filename:
            continue
        # Skip clearly-original backup folders
        if any(tok in pl for tok in ("export z hry", "raw_files", "originál", "original")):
            continue
        prio = 1
        if "test" in pl:
            prio = 3
        elif "do hry" in pl or "final" in pl:
            prio = 4
        elif "old" in pl:
            prio = 2
        candidates.append((prio, str(p)))

    candidates.sort(key=lambda x: (x[0], x[1].lower()))
    for _prio, lp_path in candidates:
        try:
            raw = Path(lp_path).read_bytes()
            if LocPackBinFile.peek_type(raw) not in SUPPORTED_LOCPACK_TYPES:
                continue
            seed_lp = LocPackBinFile.parse(raw, source_name=lp_path)
        except Exception:
            continue
        fname_l = os.path.basename(lp_path).lower()
        for rel_path, clean_map in clean_by_filename[fname_l]:
            for rec in seed_lp.records:
                clean_txt = clean_map.get(rec.guid_hex)
                if clean_txt is None or clean_txt == "":
                    continue
                if rec.text != "" and rec.text != clean_txt:
                    by_guid[f"{rel_path}|{rec.guid_hex}"] = rec.text
                    by_src[clean_txt] = rec.text

    return by_guid, by_src


def _load_existing_pair(work_dir: str) -> Tuple[Dict[str, str], Dict[str, str]]:
    orig_path, trans_path = resolve_pair_paths(work_dir)
    if not (os.path.isfile(orig_path) and os.path.isfile(trans_path)):
        return {}, {}
    o_lines = read_lines_exact(orig_path)
    t_lines = read_lines_exact(trans_path)
    if len(o_lines) != len(t_lines):
        return {}, {}
    by_guid: Dict[str, str] = {}
    by_src: Dict[str, str] = {}
    for o, t in zip(o_lines, t_lines):
        oh, ob = split_header(o)
        th, tb = split_header(t)
        if ob != tb and tb != "":
            src_txt = unescape_txt(ob)
            dst_txt = unescape_txt(tb)
            if oh and th == oh:
                m = re.match(r"^@AFOP/([^|\t]+)\|([0-9A-Fa-f]{32})\|", oh)
                if m:
                    by_guid[f"{m.group(1)}|{m.group(2).upper()}"] = dst_txt
            by_src[src_txt] = dst_txt
    return by_guid, by_src


# =============================================================================
# Export / Update
# =============================================================================

def export_or_update(
    game_root: str,
    work_dir: str,
    *,
    lang: str = "english",
    dedup: bool = True,
    update_mode: bool = False,
    seed_dir: Optional[str] = None,
    keyfile: Optional[str] = None,
    audit_fonts: bool = True,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> ExportReport:
    os.makedirs(work_dir, exist_ok=True)
    rep = ExportReport()

    toc_paths, readers = _load_readers(game_root, keyfile=keyfile, progress_cb=progress_cb)
    rep.toc_files = toc_paths

    if progress_cb:
        progress_cb(f"[*] Vyhľadávam všetky .locpackbin súbory ({lang})...")
    clean_locpacks, skipped = _load_clean_locpacks(readers, lang=lang)
    rep.skipped_locpacks = skipped
    if not clean_locpacks:
        raise AfopFormatError(f"Nenašli sa žiadne podporované .locpackbin súbory pre jazyk '{lang}'.")

    # Preload reuse sources (priority: existing PREKLAD.TXT > --seed-from > TM)
    ex_guid, ex_src = _load_existing_pair(work_dir) if update_mode else ({}, {})
    seed_guid, seed_src = _load_seed_mappings(seed_dir, clean_locpacks) if seed_dir else ({}, {})
    tm_guid, tm_src = _load_tm(lang)

    orig_out: List[str] = []
    trans_out: List[str] = []
    changed_notes: List[str] = []
    seen_dedup: set[str] = set()

    for rel_path, lp in clean_locpacks:
        rep.scanned_locpacks.append(f"{rel_path} (type={lp.file_type}, recs={len(lp.records):,})")
        for idx, rec in enumerate(lp.records):
            rep.total_occurrences += 1
            if rec.text == "":
                continue
            rep.nonempty_occurrences += 1
            src_txt = rec.text
            guid_key = f"{rel_path}|{rec.guid_hex}"

            if dedup:
                if src_txt in seen_dedup:
                    rep.dedup_merged += 1
                    continue
                seen_dedup.add(src_txt)
                esc_src = escape_txt(src_txt)
                orig_line = esc_src
                prefix = ""
            else:
                prefix = f"@AFOP/{rel_path}|{rec.guid_hex}|{idx}\t"
                esc_src = escape_txt(src_txt)
                orig_line = prefix + esc_src

            dst_txt = src_txt
            reused = False
            if guid_key in ex_guid:
                dst_txt = ex_guid[guid_key]
                rep.reused_from_existing += 1
                reused = True
            elif src_txt in ex_src:
                dst_txt = ex_src[src_txt]
                rep.reused_from_existing += 1
                reused = True
            elif guid_key in seed_guid:
                dst_txt = seed_guid[guid_key]
                rep.reused_from_seed += 1
                reused = True
            elif src_txt in seed_src:
                dst_txt = seed_src[src_txt]
                rep.reused_from_seed += 1
                reused = True
            elif guid_key in tm_guid:
                dst_txt = tm_guid[guid_key]
                rep.reused_from_tm += 1
                reused = True
            elif src_txt in tm_src:
                dst_txt = tm_src[src_txt]
                rep.reused_from_tm += 1
                reused = True

            if not reused:
                rep.new_lines += 1
                if update_mode:
                    changed_notes.append(f"[NOVÝ] Riadok {len(orig_out) + 1}: {escape_txt(src_txt)[:160]}")

            orig_out.append(orig_line)
            trans_out.append(prefix + escape_txt(dst_txt))

    rep.written_lines = len(orig_out)
    orig_path, trans_path = resolve_pair_paths(work_dir)
    write_lines_exact(orig_path, orig_out)
    write_lines_exact(trans_path, trans_out)

    if update_mode and changed_notes:
        upd_path = os.path.join(work_dir, "UPDATE_ZMENENE_TEXTY.txt")
        write_lines_exact(upd_path, changed_notes)

    if audit_fonts:
        if progress_cb:
            progress_cb("[*] Auditujem latinkové UI fonty (40 SK+CS znakov + 8 úvodzoviek/pomlčiek)...")
        freps, _ = audit_and_prepare_afop_fonts(readers, dry_run=True, progress_cb=progress_cb)
        rep.font_reports = freps

    # Write EXTRACTION_REPORT.txt
    report_lines = [
        "Avatar: Frontiers of Pandora — TEXT TOOL (Flego) | Report extrakcie",
        "=" * 74,
        f"Dátum               : {_dt.datetime.now().isoformat(timespec='seconds')}",
        f"Priečinok hry       : {game_root}",
        f"Jazyk               : {lang}",
        f"Deduplikácia        : {'ÁNO' if dedup else 'NIE (@AFOP/ hlavičky)'}",
        "",
        f"Nájdené .sdftoc archívy ({len(rep.toc_files)}):",
    ]
    for tf in rep.toc_files:
        report_lines.append(f"  - {tf}")
    report_lines.append("")
    report_lines.append(f"Extrahované .locpackbin súbory ({len(rep.scanned_locpacks)}):")
    for sc in rep.scanned_locpacks:
        report_lines.append(f"  - {sc}")
    if rep.skipped_locpacks:
        report_lines.append(f"Preskočené netextové .locpackbin súbory ({len(rep.skipped_locpacks)}):")
        for sk in rep.skipped_locpacks:
            report_lines.append(f"  - {sk}")
    report_lines.extend([
        "",
        f"Celkom záznamov            : {rep.total_occurrences:,}",
        f"Neprázdnych textov         : {rep.nonempty_occurrences:,}",
        f"Zlúčených duplikátov       : {rep.dedup_merged:,}",
        f"Zapísaných riadkov (.TXT)  : {rep.written_lines:,}",
    ])
    if update_mode or seed_dir or rep.reused_from_tm:
        report_lines.extend([
            f"Prevzatých z PREKLAD.TXT   : {rep.reused_from_existing:,}",
            f"Prevzatých zo --seed-from  : {rep.reused_from_seed:,}",
            f"Prevzatých z TM pamäte     : {rep.reused_from_tm:,}",
            f"Nových nepreložených       : {rep.new_lines:,}",
        ])
    if rep.font_reports:
        report_lines.append("")
        report_lines.append("Audit latinkových UI fontov (40 SK+CS znakov + 8 úvodzoviek/pomlčiek):")
        for fr in rep.font_reports:
            if fr.status == "skipped_non_latin":
                continue
            report_lines.append(
                f"  - [{fr.status}] {fr.sdf_path} (SK/CS: {fr.sk_cs_ok}/{fr.sk_cs_total}, úvodzovky: {fr.quotes_ok}/{fr.quotes_total})"
                + (f" — {fr.detail}" if fr.detail else "")
            )
    atomic_write_bytes(
        os.path.join(work_dir, "EXTRACTION_REPORT.txt"),
        ("\n".join(report_lines) + "\n").encode("utf-8"),
    )
    return rep


# =============================================================================
# Unify Duplicate Translations
# =============================================================================

def unify_translations(work_dir: str, *, lang: str = "english") -> UnifyStats:
    orig_path, trans_path = resolve_pair_paths(work_dir)
    if not (os.path.isfile(orig_path) and os.path.isfile(trans_path)):
        raise FileNotFoundError("Chýba ORIGINAL.TXT alebo PREKLAD.TXT na zjednotenie.")
    o_lines = read_lines_exact(orig_path)
    t_lines = read_lines_exact(trans_path)
    if len(o_lines) != len(t_lines):
        raise ValueError(
            f"Počet riadkov sa nezhoduje: ORIGINAL.TXT={len(o_lines):,} vs PREKLAD.TXT={len(t_lines):,}"
        )

    counts_by_src: Dict[str, Counter[str]] = defaultdict(Counter)
    rows: List[Tuple[str, str, str]] = []  # (hdr, src_raw, dst_raw)
    for o, t in zip(o_lines, t_lines):
        oh, ob = split_header(o)
        _th, tb = split_header(t)
        src_raw = unescape_txt(ob)
        dst_raw = unescape_txt(tb)
        rows.append((oh or "", src_raw, dst_raw))
        if dst_raw != src_raw and dst_raw != "":
            counts_by_src[src_raw][dst_raw] += 1

    winners: Dict[str, str] = {}
    conflict_lines: List[str] = [
        "Avatar: Frontiers of Pandora — Konflikty pri zjednotení prekladov",
        "=" * 74,
        "",
    ]
    stats = UnifyStats(total_rows=len(rows))
    for src_raw, ctr in counts_by_src.items():
        top = ctr.most_common()
        winners[src_raw] = top[0][0]
        if len(top) > 1:
            stats.conflicts += 1
            conflict_lines.append(f"ORIG: {escape_txt(src_raw)}")
            for variant, cnt in top:
                conflict_lines.append(f"  [{cnt}x] {escape_txt(variant)}")
            conflict_lines.append("")

    new_trans: List[str] = []
    for hdr, src_raw, dst_raw in rows:
        if dst_raw == src_raw and src_raw in winners:
            dst_raw = winners[src_raw]
            stats.propagated += 1
        new_trans.append(hdr + escape_txt(dst_raw))

    write_lines_exact(trans_path, new_trans)
    conflict_path = os.path.join(work_dir, "ZJEDNOTENIE_KONFLIKTY.txt")
    if stats.conflicts > 0:
        write_lines_exact(conflict_path, conflict_lines)
    elif os.path.isfile(conflict_path):
        os.remove(conflict_path)

    # Also update TM with unified winners
    tm_guid, tm_src = _load_tm(lang)
    tm_src.update(winners)
    _save_tm(lang, tm_guid, tm_src)
    return stats


# =============================================================================
# Backup, Modloader & Import
# =============================================================================

def _backup_dir(game_root: str) -> str:
    return os.path.join(game_root, BACKUP_DIR_NAME)


def _state_path(game_root: str) -> str:
    return os.path.join(_backup_dir(game_root), STATE_FILE_NAME)


def _load_state(game_root: str) -> Dict:
    p = _state_path(game_root)
    if not os.path.isfile(p):
        return {
            "installed_files": {},
            "installed_modloader": False,
            "modloader_files": [],
        }
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)


def _save_state(game_root: str, state: Dict) -> None:
    atomic_write_bytes(
        _state_path(game_root),
        json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8"),
    )


def _check_version_ini_warnings(ini_path: str) -> List[str]:
    warnings: List[str] = []
    if not os.path.isfile(ini_path):
        return warnings
    try:
        txt = Path(ini_path).read_text(encoding="utf-8", errors="ignore")
        m = re.search(r"^\s*EnableMods\s*=\s*(\S+)", txt, flags=re.IGNORECASE | re.MULTILINE)
        if m and m.group(1).strip().lower() in ("false", "0", "no"):
            warnings.append(
                f"Súbor {ini_path} má nastavené EnableMods={m.group(1).strip()} — hra nenačíta preklad, kým ho nezmeníte na true!"
            )
    except OSError:
        pass
    return warnings


def _detect_or_install_modloader(
    game_root: str,
    *,
    allow_install: bool,
    dry_run: bool,
    state: Dict,
) -> Tuple[bool, str, List[str]]:
    version_dll = os.path.join(game_root, "version.dll")
    version_ini = os.path.join(game_root, "version.ini")
    dbgcore_old = os.path.join(game_root, "dbgcore_old.dll")

    if os.path.isfile(version_dll):
        warns = _check_version_ini_warnings(version_ini)
        return False, "Modloader (version.dll) je už v hre nainštalovaný.", warns

    if os.path.isfile(dbgcore_old):
        return False, "Zistený existujúci Snowdrop modloader (dbgcore_old.dll).", []

    if not allow_install:
        return False, "Modloader nebol nainštalovaný (--no-modloader).", [
            "V priečinku hry chýba version.dll / dbgcore_old.dll — loose preklad sa nemusí načítať bez modloadera."
        ]

    src_dll = get_resource_path("version.dll")
    src_ini = get_resource_path("version.ini")
    if not (os.path.isfile(src_dll) and os.path.isfile(src_ini)):
        return False, "Pribalený modloader (version.dll / version.ini) chýba.", [
            "Chýbajú zdroje version.dll / version.ini pre automatickú inštaláciu modloadera."
        ]

    if dry_run:
        return True, "(--dry-run) Nainštaloval by sa pribalený version.dll + version.ini.", []

    installed_list: List[str] = []
    if not os.path.isfile(version_dll):
        shutil.copy2(src_dll, version_dll)
        installed_list.append("version.dll")
    if not os.path.isfile(version_ini):
        shutil.copy2(src_ini, version_ini)
        installed_list.append("version.ini")

    state["installed_modloader"] = True
    prev_ml = list(state.get("modloader_files", []))
    for fn in installed_list:
        if fn not in prev_ml:
            prev_ml.append(fn)
    state["modloader_files"] = prev_ml
    warns = _check_version_ini_warnings(version_ini)
    return True, "Automaticky nainštalovaný modloader (version.dll + version.ini).", warns


def _cleanup_empty_dirs(start_dir: str, stop_root: str) -> None:
    root_abs = os.path.normcase(os.path.abspath(stop_root))
    cur = os.path.abspath(start_dir)
    while os.path.normcase(cur) != root_abs:
        try:
            if os.path.isdir(cur) and not os.listdir(cur):
                os.rmdir(cur)
                cur = os.path.dirname(cur)
            else:
                break
        except OSError:
            break


def import_translations(
    game_root: str,
    work_dir: str,
    *,
    lang: str = "english",
    keyfile: Optional[str] = None,
    patch_fonts: bool = True,
    install_modloader: bool = True,
    allow_ui_warnings: bool = False,
    dry_run: bool = False,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> ImportReport:
    orig_path, trans_path = resolve_pair_paths(work_dir)
    if not (os.path.isfile(orig_path) and os.path.isfile(trans_path)):
        raise FileNotFoundError("Pre import musia existovať oba súbory: ORIGINAL.TXT aj PREKLAD.TXT.")

    if not dry_run:
        ensure_afop_not_running()

    rep = ImportReport(dry_run=dry_run)

    # 1. Validate
    if progress_cb:
        progress_cb("[*] Kontrolujem PREKLAD.TXT (3-úrovňový validátor)...")
    issues, total_lines, translated_lines = validate_text_files(orig_path, trans_path)
    rep.validation_issues = issues
    rep.validated_lines = total_lines
    rep.translated_lines = translated_lines
    counts = summarize_issues(issues)
    val_report_path = os.path.join(work_dir, "VALIDACIA_CHYBY.txt")
    if issues:
        write_validation_report(val_report_path, issues, total_lines)
    elif os.path.isfile(val_report_path):
        os.remove(val_report_path)

    if counts["CRITICAL"] > 0 or (counts["UI_ERROR"] > 0 and not allow_ui_warnings):
        raise ValueError(
            f"Validácia zistila blokujúce chyby (CRITICAL={counts['CRITICAL']}, UI_ERROR={counts['UI_ERROR']}). "
            f"Pozri: {val_report_path}"
        )

    # 2. Load translation mapping & update TM
    o_lines = read_lines_exact(orig_path)
    t_lines = read_lines_exact(trans_path)
    by_guid: Dict[str, str] = {}
    by_src: Dict[str, str] = {}
    is_headed = any(split_header(o)[0] is not None for o in o_lines[:10])
    for o, t in zip(o_lines, t_lines):
        oh, ob = split_header(o)
        _th, tb = split_header(t)
        src_txt = unescape_txt(ob)
        dst_txt = unescape_txt(tb)
        if dst_txt == src_txt:
            continue
        if oh:
            m = re.match(r"^@AFOP/([^|\t]+)\|([0-9A-Fa-f]{32})\|", oh)
            if m:
                by_guid[f"{m.group(1)}|{m.group(2).upper()}"] = dst_txt
        by_src[src_txt] = dst_txt

    if not dry_run and (by_guid or by_src):
        tm_g, tm_s = _load_tm(lang)
        tm_g.update(by_guid)
        tm_s.update(by_src)
        _save_tm(lang, tm_g, tm_s)

    # 3. Read clean SDF TOC & .locpackbin files
    _toc_paths, readers = _load_readers(game_root, keyfile=keyfile, progress_cb=progress_cb)
    clean_locpacks, _skipped = _load_clean_locpacks(readers, lang=lang)
    if not clean_locpacks:
        raise AfopFormatError(f"Nenašli sa žiadne podporované .locpackbin súbory pre jazyk '{lang}'.")

    # 4. Apply translations & serialize with round-trip verification
    payloads: Dict[str, Tuple[bytes, bool]] = {}  # rel_sdf_path -> (bytes, is_locpack)
    matched_keys: set[str] = set()
    for rel_path, lp in clean_locpacks:
        file_changed = 0
        for rec in lp.records:
            if rec.text == "":
                continue
            gkey = f"{rel_path}|{rec.guid_hex}"
            if is_headed and gkey in by_guid:
                new_txt = by_guid[gkey]
                matched_keys.add(gkey)
            elif not is_headed and rec.text in by_src:
                new_txt = by_src[rec.text]
                matched_keys.add(rec.text)
            else:
                continue
            if new_txt != rec.text:
                rec.text = new_txt
                file_changed += 1
                rep.applied_replacements += 1
        if file_changed > 0:
            blob = lp.serialize(verify_roundtrip=True, source_name=rel_path)
            payloads[rel_path] = (blob, True)

    expected_keys = set(by_guid.keys()) if is_headed else set(by_src.keys())
    rep.unmatched_lines = len(expected_keys - matched_keys)

    # 5. Fonts audit / fallback patch
    if patch_fonts:
        if progress_cb:
            progress_cb("[*] Auditujem latinkové UI fonty (SK + CS)...")
        freps, fpatches = audit_and_prepare_afop_fonts(
            readers, dry_run=dry_run, progress_cb=progress_cb
        )
        rep.font_reports = freps
        for fpath, fbytes in fpatches.items():
            payloads[fpath] = (fbytes, False)

    rep.modified_files = sorted(payloads.keys())

    # 6. Modloader check / install
    state = _load_state(game_root)
    installed_ml, ml_status, ml_warns = _detect_or_install_modloader(
        game_root,
        allow_install=install_modloader,
        dry_run=dry_run,
        state=state,
    )
    rep.installed_modloader = installed_ml
    rep.modloader_status = ml_status
    rep.modloader_warnings = ml_warns

    if dry_run:
        return rep

    # 7. Backup pre-existing loose files & write new loose overrides atomically
    pre_dir = os.path.join(_backup_dir(game_root), PREEXISTING_DIR_NAME)
    installed_map: Dict[str, Dict] = dict(state.get("installed_files", {}))
    written_info: List[Tuple[str, str, bool]] = []

    for rel_sdf_path, (blob, is_locpack) in sorted(payloads.items()):
        win_rel = rel_sdf_path.replace("/", os.sep)
        dst_path = os.path.join(game_root, win_rel)
        if rel_sdf_path not in installed_map:
            if os.path.isfile(dst_path):
                bak_rel = win_rel
                bak_path = os.path.join(pre_dir, bak_rel)
                os.makedirs(os.path.dirname(bak_path), exist_ok=True)
                shutil.copy2(dst_path, bak_path)
                installed_map[rel_sdf_path] = {
                    "had_preexisting": True,
                    "preexisting_backup": bak_rel,
                    "sha256": sha256_bytes(blob),
                }
            else:
                installed_map[rel_sdf_path] = {
                    "had_preexisting": False,
                    "preexisting_backup": "",
                    "sha256": sha256_bytes(blob),
                }
        else:
            installed_map[rel_sdf_path]["sha256"] = sha256_bytes(blob)

        atomic_write_bytes(dst_path, blob)
        written_info.append((dst_path, sha256_bytes(blob), is_locpack))

    # 8. Post-install verification (re-read every written file)
    for dst_path, expected_sha, is_locpack in written_info:
        actual_sha = sha256_file(dst_path)
        if actual_sha != expected_sha:
            raise IOError(f"Kontrola po zápise zlyhala (SHA-256 nezhoda): {dst_path}")
        if is_locpack:
            with open(dst_path, "rb") as f:
                LocPackBinFile.parse(f.read(), source_name=dst_path)

    state["installed_files"] = installed_map
    state["installed_at"] = _dt.datetime.now().isoformat(timespec="seconds")
    state["lang"] = lang
    _save_state(game_root, state)
    return rep


def restore_backup(game_root: str) -> Tuple[int, int]:
    """
    Obnoví pôvodný stav hry:
      - Ak mal súbor pred Flego importom svoju loose verziu, obnoví ju zo zálohy.
      - Inak odstráni loose súbor vytvorený týmto nástrojom.
      - Ak modloader (`version.dll` / `version.ini`) nainštaloval Flego, odstráni ho.
    """
    ensure_afop_not_running()
    sp = _state_path(game_root)
    if not os.path.isfile(sp):
        raise FileNotFoundError(f"Nenašla sa žiadna záloha Flego nástroja v {game_root}\\{BACKUP_DIR_NAME}")

    state = _load_state(game_root)
    pre_dir = os.path.join(_backup_dir(game_root), PREEXISTING_DIR_NAME)
    restored = 0
    removed = 0

    for rel_sdf_path, meta in state.get("installed_files", {}).items():
        win_rel = rel_sdf_path.replace("/", os.sep)
        dst_path = os.path.join(game_root, win_rel)
        if meta.get("had_preexisting") and meta.get("preexisting_backup"):
            bak_path = os.path.join(pre_dir, meta["preexisting_backup"])
            if os.path.isfile(bak_path):
                os.makedirs(os.path.dirname(dst_path), exist_ok=True)
                shutil.copy2(bak_path, dst_path)
                restored += 1
        else:
            if os.path.isfile(dst_path):
                os.remove(dst_path)
                removed += 1
            _cleanup_empty_dirs(os.path.dirname(dst_path), game_root)

    if state.get("installed_modloader"):
        for fn in state.get("modloader_files", []):
            p = os.path.join(game_root, fn)
            if os.path.isfile(p):
                os.remove(p)
                removed += 1

    # Remove backup directory after successful restore
    shutil.rmtree(_backup_dir(game_root), ignore_errors=True)
    return restored, removed
