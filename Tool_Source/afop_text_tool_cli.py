"""
Avatar: Frontiers of Pandora — TEXT TOOL (Flego)
Samostatný slovenský a český lokalizačný nástroj pre hru Avatar: Frontiers of Pandora
(Ubisoft Snowdrop Engine, WEST v41 SDF / .locpackbin).

Zdieľajú sa LEN 3 súbory:
  1. Avatar Frontiers of Pandora_TEXT_TOOL_Flego.exe
  2. ORIGINAL.TXT
  3. PREKLAD.TXT (preložený)

2-krokový režim:
  - 1. spustenie (neexistuje ORIGINAL.TXT ani PREKLAD.TXT):
      -> Extrahuje všetky dostupné anglické texty (základná hra + budúce DLC),
         deduplikuje ich, skontroluje SK+CS fonty a vytvorí ORIGINAL.TXT + PREKLAD.TXT.
  - 2. spustenie (existuje ORIGINAL.TXT aj PREKLAD.TXT):
      -> Skontroluje UI tagy/placeholdery/kódovanie, skontroluje SK+CS fonty,
         zálohuje prípadné existujúce loose súbory do `_FLEGO_AFOP_BACKUP`,
         zapíše preložené `.locpackbin` súbory, overí SHA-256 + round-trip
         a ak treba automaticky nainštaluje modloader (`version.dll` + `version.ini`).
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import List, Optional

from afop_engine import (
    export_or_update,
    find_game_root,
    import_translations,
    resolve_pair_paths,
    restore_backup,
    unify_translations,
)
from afop_fonts import AfopFontReport, audit_and_prepare_afop_fonts
from afop_sdf_locpack import OodleDecoder, SdfTocReader, discover_sdftoc_files
from afop_validator import summarize_issues, validate_text_files, write_validation_report


def _configure_stdio() -> None:
    for stream_name in ("stdout", "stderr"):
        st = getattr(sys, stream_name, None)
        if st is not None and hasattr(st, "reconfigure"):
            try:
                st.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _default_work_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    here = os.path.dirname(os.path.abspath(__file__))
    if os.path.basename(here).lower() == "tool_source":
        return os.path.dirname(here)
    return here


def _print_font_summary(reports: List[AfopFontReport]) -> None:
    latin = [r for r in reports if r.status != "skipped_non_latin"]
    if not latin:
        return
    complete = sum(1 for r in latin if r.status == "already_complete")
    patched = [r for r in latin if r.status in ("patched", "needs_patch")]
    errors = [r for r in latin if r.status == "error"]
    print("\nPrehľad kontroly latinkových UI fontov (40 SK+CS znakov + 8 úvodzoviek/pomlčiek):")
    print(f"  [OK] Kompletné fonty                 : {complete}/{len(latin)}")
    for r in latin:
        if r.status == "already_complete":
            print(f"       [OK] {r.sdf_path} (SK/CS: {r.sk_cs_ok}/{r.sk_cs_total}, úvodzovky: {r.quotes_ok}/{r.quotes_total})")
    if patched:
        lbl = "Doplnené TTF fonty" if any(r.status == "patched" for r in patched) else "Vyžadujú doplnenie"
        print(f"  [OK] {lbl:<31s} : {len(patched)}")
        for r in patched:
            print(f"       [+] {r.sdf_path}: {r.detail}")
    for r in errors:
        miss = "".join(r.missing_chars)
        print(f"  [!!] {r.sdf_path}: {r.detail}" + (f" (chýbajú: {miss})" if miss else ""))


def _print_blocking_preview(issues, allow_ui_warnings: bool) -> None:
    blocking_sevs = {"CRITICAL"} if allow_ui_warnings else {"CRITICAL", "UI_ERROR"}
    blocking = [i for i in issues if i.severity in blocking_sevs]
    if not blocking:
        return
    print("\nPrvé nájdené chyby:")
    for iss in blocking[:10]:
        loc = f"Riadok {iss.line_no}" if iss.line_no > 0 else "Súbor"
        print(f"  - [{iss.severity}] {loc} ({iss.code}): {iss.message}")
        if iss.source_snippet:
            print(f"      ORIG : {iss.source_snippet}")
        if iss.target_snippet:
            print(f"      PREKL: {iss.target_snippet}")
    if len(blocking) > 10:
        print(f"  ... a ďalších {len(blocking) - 10:,} chýb (celý zoznam v VALIDACIA_CHYBY.txt).")


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Avatar: Frontiers of Pandora — TEXT TOOL (Flego): Extrakcia, deduplikácia, validácia, fonty a import"
    )
    p.add_argument(
        "--mode",
        choices=("export", "import", "update", "verify", "unify", "restore", "fonts"),
        help="Režim nástroja (bez zadania: 1. spustenie = export, 2. spustenie = import)",
    )
    p.add_argument("--export", action="store_true", help="Skratka pre --mode export")
    p.add_argument("--import", dest="do_import", action="store_true", help="Skratka pre --mode import")
    p.add_argument("--update", action="store_true", help="Skratka pre --mode update (po patchi / DLC)")
    p.add_argument("--verify", "--check", action="store_true", help="Skratka pre --mode verify (kontrola PREKLAD.TXT)")
    p.add_argument("--unify", action="store_true", help="Skratka pre --mode unify (zjednotenie prekladov)")
    p.add_argument("--restore", action="store_true", help="Skratka pre --mode restore (obnova zálohy)")
    p.add_argument("--fonts", action="store_true", help="Skratka pre --mode fonts (audit/oprava SK+CS fontov)")
    p.add_argument("--game", "--game-dir", dest="game_dir", help="Cesta k priečinku Avatar: Frontiers of Pandora")
    p.add_argument("--texts", "--work-dir", dest="work_dir", help="Priečinok pre ORIGINAL.TXT a PREKLAD.TXT")
    p.add_argument("--lang", default="english", help="Zdrojový jazyk (predvolené: english)")
    p.add_argument("--seed-from", dest="seed_from", help="Priečinok s predchádzajúcim prekladom (Flego alebo staré .locpackbin)")
    p.add_argument("--keyfile", dest="keyfile", help="Voliteľný JSON súbor s DES key/iv pre budúce verzie WEST TOC")
    p.add_argument("--no-dedup", action="store_true", help="Vypnúť deduplikáciu (@AFOP/... hlavička na každom riadku)")
    p.add_argument("--no-fonts", action="store_true", help="Importovať len texty bez auditu/opravy SK+CS fontov")
    p.add_argument("--no-modloader", action="store_true", help="Neinštalovať pribalený version.dll + version.ini automaticky")
    p.add_argument("--allow-ui-warnings", action="store_true", help="Povoliť import aj pri UI_ERROR (CRITICAL vždy blokujú)")
    p.add_argument("--dry-run", action="store_true", help="Simulovať import / fonty bez zápisu do súborov hry")
    p.add_argument("--no-wait", "--no-pause", dest="no_wait", action="store_true", help="Nečakať na Enter na konci")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    _configure_stdio()
    args = _build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    work_dir = os.path.abspath(args.work_dir) if args.work_dir else _default_work_dir()
    os.makedirs(work_dir, exist_ok=True)
    orig_path, trans_path = resolve_pair_paths(work_dir)
    orig_exists = os.path.isfile(orig_path)
    trans_exists = os.path.isfile(trans_path)

    exit_code = 0
    try:
        mode = args.mode
        if not mode:
            if args.export:
                mode = "export"
            elif args.do_import:
                mode = "import"
            elif args.update:
                mode = "update"
            elif args.verify:
                mode = "verify"
            elif args.unify:
                mode = "unify"
            elif args.restore:
                mode = "restore"
            elif args.fonts:
                mode = "fonts"
            else:
                if orig_exists != trans_exists:
                    print("[CHYBA] Našiel sa iba jeden zo súborov ORIGINAL.TXT / PREKLAD.TXT.")
                    print("        Pre import sú potrebné OBA súbory; pre novú extrakciu oba odlož bokom.")
                    exit_code = 1
                    mode = "_abort"
                else:
                    mode = "import" if orig_exists else "export"

        print("======================================================================")
        print("  Avatar: Frontiers of Pandora — TEXT TOOL (Flego) | SK + CS")
        print("======================================================================")

        if mode == "_abort":
            pass

        elif mode == "verify":
            if not (orig_exists and trans_exists):
                raise FileNotFoundError("Chýba ORIGINAL.TXT alebo PREKLAD.TXT na kontrolu.")
            print("[*] Spúšťam 3-úrovňovú kontrolu PREKLAD.TXT...")
            issues, total, translated = validate_text_files(orig_path, trans_path)
            counts = summarize_issues(issues)
            rep_path = os.path.join(work_dir, "VALIDACIA_CHYBY.txt")
            if issues:
                write_validation_report(rep_path, issues, total)
            elif os.path.isfile(rep_path):
                os.remove(rep_path)
            print(f"    Skontrolovaných riadkov : {total:,} (preložených: {translated:,})")
            print(f"    Kritické chyby          : {counts['CRITICAL']:,}")
            print(f"    Chyby značiek / UI      : {counts['UI_ERROR']:,}")
            print(f"    Varovania (dĺžka / \\n)  : {counts['WARNING']:,}")
            if counts["CRITICAL"] > 0 or (counts["UI_ERROR"] > 0 and not args.allow_ui_warnings):
                print(f"\n[CHYBA] Nájdené blokujúce chyby! Detailný report: {rep_path}")
                _print_blocking_preview(issues, args.allow_ui_warnings)
                exit_code = 1
            else:
                print("\n[OK] Kontrola prešla bez blokujúcich chýb.")

        elif mode == "unify":
            st = unify_translations(work_dir, lang=args.lang)
            print(
                f"[OK] Zjednotenie dokončené: riadkov={st.total_rows:,}, "
                f"doplnených duplikátov={st.propagated:,}, konfliktov={st.conflicts:,}."
            )
            if st.conflicts > 0:
                print(f"     Rozdielne preklady rovnakých viet: {os.path.join(work_dir, 'ZJEDNOTENIE_KONFLIKTY.txt')}")

        elif mode == "restore":
            game_root = find_game_root(args.game_dir, work_dir, interactive=not args.no_wait)
            print(f"[*] Hra: {game_root}")
            restored, removed = restore_backup(game_root)
            print(f"[OK] Hra obnovená ({restored} obnovených, {removed} odstránených súborov).")

        elif mode == "fonts":
            game_root = find_game_root(args.game_dir, work_dir, interactive=not args.no_wait)
            print(f"[*] Hra: {game_root}")
            toc_paths = discover_sdftoc_files(game_root)
            oodle = OodleDecoder()
            readers = [SdfTocReader(tp, keyfile=args.keyfile, oodle=oodle, progress_cb=print) for tp in toc_paths]
            lbl = "Auditujem SK+CS fonty (--dry-run)" if args.dry_run else "Auditujem a kontrolujem SK+CS fonty"
            print(f"[*] {lbl}...")
            reps, _patches = audit_and_prepare_afop_fonts(readers, dry_run=args.dry_run, progress_cb=print)
            _print_font_summary(reps)
            if any(r.status == "error" for r in reps):
                exit_code = 1

        elif mode in ("export", "update"):
            game_root = find_game_root(args.game_dir, work_dir, interactive=not args.no_wait)
            print(f"[*] Hra: {game_root}")
            print(f"[*] {'Aktualizujem texty (patch / DLC)' if mode == 'update' else 'Extrahujem texty'} zo Snowdrop SDF ({args.lang})...")
            rep = export_or_update(
                game_root,
                work_dir,
                lang=args.lang,
                dedup=not args.no_dedup,
                update_mode=(mode == "update"),
                seed_dir=args.seed_from,
                keyfile=args.keyfile,
                audit_fonts=True,
                progress_cb=print,
            )
            print(f"\n[OK] {'Aktualizácia' if mode == 'update' else 'Extrakcia'} dokončená:")
            print(f"    Nájdených .sdftoc archívov : {len(rep.toc_files)}")
            print(f"    Extrahovaných .locpackbin  : {len(rep.scanned_locpacks)}")
            print(f"    Celkom záznamov            : {rep.total_occurrences:,}")
            print(f"    Neprázdnych textov         : {rep.nonempty_occurrences:,}")
            print(f"    Zlúčených duplikátov       : {rep.dedup_merged:,}")
            print(f"    Riadkov v ORIGINAL.TXT     : {rep.written_lines:,}")
            if mode == "update" or args.seed_from or rep.reused_from_tm:
                print(f"    Prevzatých z PREKLAD.TXT   : {rep.reused_from_existing:,}")
                print(f"    Prevzatých zo --seed-from  : {rep.reused_from_seed:,}")
                print(f"    Prevzatých z TM pamäte     : {rep.reused_from_tm:,}")
                print(f"    Nových nepreložených       : {rep.new_lines:,}")
            _print_font_summary(rep.font_reports)
            print(f"\nVýstupné súbory:\n  - {orig_path}\n  - {trans_path}\n  - {os.path.join(work_dir, 'EXTRACTION_REPORT.txt')}")
            print("\nĎalší krok: Preložte PREKLAD.TXT (nemažte ani nepresúvajte riadky) a spustite nástroj znova pre import.")

        elif mode == "import":
            if not (orig_exists and trans_exists):
                raise FileNotFoundError("Pre import musia existovať oba súbory: ORIGINAL.TXT aj PREKLAD.TXT.")
            game_root = find_game_root(args.game_dir, work_dir, interactive=not args.no_wait)
            print(f"[*] Hra: {game_root}")
            if args.dry_run:
                print("[*] Spúšťam SIMULÁCIU importu (--dry-run) — do hry sa nič nezapíše.")
            rep = import_translations(
                game_root,
                work_dir,
                lang=args.lang,
                keyfile=args.keyfile,
                patch_fonts=not args.no_fonts,
                install_modloader=not args.no_modloader,
                allow_ui_warnings=args.allow_ui_warnings,
                dry_run=args.dry_run,
                progress_cb=print,
            )
            counts = summarize_issues(rep.validation_issues)
            print(f"\n[OK] {'Simulácia importu (--dry-run)' if rep.dry_run else 'Import'} dokončený:")
            print(f"    Skontrolovaných riadkov : {rep.validated_lines:,} (preložených: {rep.translated_lines:,})")
            print(f"    Upravených súborov      : {len(rep.modified_files)}")
            print(f"    Aplikovaných zmien      : {rep.applied_replacements:,}")
            if rep.unmatched_lines:
                print(f"    Nenájdených v tejto verzii hry : {rep.unmatched_lines:,}")
            if counts["WARNING"] or counts["UI_ERROR"]:
                print(f"    Validácia: CRITICAL={counts['CRITICAL']}, UI_ERROR={counts['UI_ERROR']}, WARNING={counts['WARNING']}")
            print(f"    Modloader               : {rep.modloader_status}")
            for w in rep.modloader_warnings:
                print(f"    [!] VAROVANIE: {w}")
            _print_font_summary(rep.font_reports)

    except Exception as exc:
        print(f"\n[CHYBA] {exc}")
        exit_code = 1

    if not args.no_wait and sys.stdin and sys.stdin.isatty():
        try:
            input("\nStlačte Enter pre ukončenie...")
        except EOFError:
            pass
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
