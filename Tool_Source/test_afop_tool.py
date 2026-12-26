"""Unit a live (read-only) testy pre Avatar: Frontiers of Pandora TEXT TOOL (Flego)."""

from __future__ import annotations

import os
import shutil
import struct
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

TOOL_SRC = os.path.dirname(os.path.abspath(__file__))
if TOOL_SRC not in sys.path:
    sys.path.insert(0, TOOL_SRC)

import afop_engine  # noqa: E402
from afop_fonts import SK_CS_CHARS, TYPO_QUOTES, audit_and_prepare_afop_fonts  # noqa: E402
from afop_sdf_locpack import (  # noqa: E402
    LOCPACK_TYPE_MENUS,
    LOCPACK_TYPE_SUBTITLES,
    LocPackBinFile,
    LocPackRecord,
    SdfTocReader,
    SUPPORTED_LOCPACK_TYPES,
    discover_locpackbin_entries,
    discover_sdftoc_files,
    read_lines_exact,
    write_lines_exact,
)
from afop_validator import summarize_issues, validate_pair  # noqa: E402


GAME_ROOT = r"G:\AFOP"


def _make_locpack(file_type: int, items: list[tuple[bytes, bytes, str]]) -> LocPackBinFile:
    recs = [LocPackRecord(guid=g, meta=m, text=t) for g, m, t in items]
    return LocPackBinFile(file_type=file_type, records=recs)


class TestAfopLocPackAndValidator(unittest.TestCase):
    def test_synthetic_type6_and_type7_roundtrip_diacritics(self) -> None:
        sample = f"Príliš žltý kôň {SK_CS_CHARS} {TYPO_QUOTES}\nNový riadok"
        g1 = uuid.uuid4().bytes
        g2 = uuid.uuid4().bytes

        lp6 = _make_locpack(LOCPACK_TYPE_MENUS, [
            (g1, b"\x01\x02\x03\x04\x05\x06\x07\x08", sample),
            (g2, b"\xAA" * 8, ""),
        ])
        blob6 = lp6.serialize(verify_roundtrip=True, source_name="menus.locpackbin")
        rep6 = LocPackBinFile.parse(blob6, source_name="menus.locpackbin")
        self.assertEqual(rep6.file_type, LOCPACK_TYPE_MENUS)
        self.assertEqual(rep6.records[0].text, sample)
        self.assertEqual(rep6.records[1].text, "")

        lp7 = _make_locpack(LOCPACK_TYPE_SUBTITLES, [
            (g1, b"\x11" * 16, sample),
            (g2, b"\x22" * 16, "[smiech] <split norm=\"0.81\">Ahoj {0?peklovlk,peklovlci}!"),
        ])
        blob7 = lp7.serialize(verify_roundtrip=True, source_name="subtitles.locpackbin")
        rep7 = LocPackBinFile.parse(blob7, source_name="subtitles.locpackbin")
        self.assertEqual(rep7.file_type, LOCPACK_TYPE_SUBTITLES)
        self.assertEqual(rep7.records[1].meta, b"\x22" * 16)

    def test_validator_rules(self) -> None:
        # Allowed: prose brackets [laughs] -> [smiech] and translated plural {0?viperwolf,viperwolves} -> {0?peklovlk,peklovlci}
        ok_issues = validate_pair(
            1,
            "[laughs] Found {0} {0?viperwolf,viperwolves} [Na'vi call]",
            "[smiech] Nájdený {0} {0?peklovlk,peklovlci} [volanie Na'vi]",
        )
        self.assertEqual(ok_issues, [])

        # Catch broken <split> tag
        tag_issues = validate_pair(2, '<split norm="0.81">Hello', "Ahoj")
        self.assertTrue(any(i.severity == "UI_ERROR" and i.code == "TAG_MISMATCH" for i in tag_issues))

        # Catch missing {0}
        ph_issues = validate_pair(3, "Press {0} to climb", "Stlač pre lezenie")
        self.assertTrue(any(i.severity == "UI_ERROR" and i.code == "PLACEHOLDER_MISMATCH" for i in ph_issues))

        # Catch broken plural comma structure
        pl_issues = validate_pair(4, "{0?wolf,wolves}", "{0?vlk}")
        self.assertTrue(any(i.severity == "UI_ERROR" and i.code == "PLURAL_PLACEHOLDER_MISMATCH" for i in pl_issues))

        # Catch mojibake
        mj_issues = validate_pair(5, "Hello", "Ahoj Ã¡")
        self.assertTrue(any(i.severity == "CRITICAL" and i.code == "MOJIBAKE" for i in mj_issues))

        # Catch UTF-8 > 65535 B
        big_issues = validate_pair(6, "Short", "á" * 33000)
        self.assertTrue(any(i.severity == "CRITICAL" and i.code == "UTF8_OVERFLOW" for i in big_issues))

        # Catch ALL_CAPS engine token mismatch
        eng_issues = validate_pair(7, "Hold [ACTION_PRIMARY] now", "Drž teraz")
        self.assertTrue(any(i.severity == "UI_ERROR" and i.code == "ENGINE_TOKEN_MISMATCH" for i in eng_issues))

    def test_dedup_nodedup_unify_update_seed_and_restore(self) -> None:
        g1 = uuid.uuid4().bytes
        g2 = uuid.uuid4().bytes
        g3 = uuid.uuid4().bytes
        lp_menus = _make_locpack(LOCPACK_TYPE_MENUS, [
            (g1, b"\x01" * 8, "Play Game"),
            (g2, b"\x02" * 8, "Play Game"),
            (g3, b"\x03" * 8, "Quit"),
        ])
        lp_subs = _make_locpack(LOCPACK_TYPE_SUBTITLES, [
            (uuid.uuid4().bytes, b"\x04" * 16, "[laughs] Let's go!"),
        ])
        fake_clean = [
            ("blue/localization/packages/english/menus.locpackbin", lp_menus),
            ("blue/localization/packages/english/subtitles.locpackbin", lp_subs),
        ]

        with tempfile.TemporaryDirectory() as td:
            game_dir = os.path.join(td, "game")
            work_dir = os.path.join(td, "work")
            work_nodedup = os.path.join(td, "work_nd")
            seed_dir = os.path.join(td, "seed")
            tm_dir = os.path.join(td, "localappdata")
            os.makedirs(game_dir)
            os.makedirs(seed_dir)
            os.makedirs(tm_dir)

            # Create a seed translated menus.locpackbin matching g1
            seed_lp = _make_locpack(LOCPACK_TYPE_MENUS, [
                (g1, b"\x01" * 8, "Hrať hru"),
                (g2, b"\x02" * 8, "Play Game"),
                (g3, b"\x03" * 8, "Ukončiť"),
            ])
            seed_file = os.path.join(seed_dir, "test", "menus.locpackbin")
            os.makedirs(os.path.dirname(seed_file), exist_ok=True)
            Path(seed_file).write_bytes(seed_lp.serialize(verify_roundtrip=True))

            # Pre-existing loose file to verify backup+restore keeps it
            pre_loose = os.path.join(game_dir, "blue", "localization", "packages", "english", "menus.locpackbin")
            os.makedirs(os.path.dirname(pre_loose), exist_ok=True)
            pre_bytes = lp_menus.serialize(verify_roundtrip=True)
            Path(pre_loose).write_bytes(pre_bytes)

            def clone_clean(*_a, **_kw):
                return (
                    [(p, LocPackBinFile(lp.file_type, [LocPackRecord(r.guid, r.meta, r.text) for r in lp.records])) for p, lp in fake_clean],
                    [],
                )

            with (
                mock.patch.dict(os.environ, {"LOCALAPPDATA": tm_dir}),
                mock.patch.object(afop_engine, "_load_readers", return_value=(["fake.sdftoc"], [])),
                mock.patch.object(afop_engine, "_load_clean_locpacks", side_effect=clone_clean),
                mock.patch.object(afop_engine, "ensure_afop_not_running"),
                mock.patch.object(afop_engine, "audit_and_prepare_afop_fonts", return_value=([], {})),
            ):
                # 1. Dedup export with --seed-from
                rep = afop_engine.export_or_update(
                    game_dir, work_dir, seed_dir=seed_dir, audit_fonts=False
                )
                self.assertEqual(rep.nonempty_occurrences, 4)
                self.assertEqual(rep.dedup_merged, 1)
                self.assertEqual(rep.written_lines, 3)
                self.assertEqual(rep.reused_from_seed, 2)
                self.assertEqual(
                    read_lines_exact(os.path.join(work_dir, "PREKLAD.TXT")),
                    ["Hrať hru", "Ukončiť", "[laughs] Let's go!"],
                )

                # 2. Non-dedup export + unify
                rep_nd = afop_engine.export_or_update(
                    game_dir, work_nodedup, dedup=False, audit_fonts=False
                )
                self.assertEqual(rep_nd.written_lines, 4)
                t_nd = read_lines_exact(os.path.join(work_nodedup, "PREKLAD.TXT"))
                # Translate only first "Play Game" occurrence
                hdr0, _ = t_nd[0].split("\t", 1)
                t_nd[0] = f"{hdr0}\tSpustiť hru"
                write_lines_exact(os.path.join(work_nodedup, "PREKLAD.TXT"), t_nd)
                ust = afop_engine.unify_translations(work_nodedup)
                self.assertEqual(ust.propagated, 1)
                self.assertEqual(ust.conflicts, 0)

                # 3. Import (writes loose files + auto-installs version.dll/version.ini)
                irep = afop_engine.import_translations(
                    game_dir, work_dir, patch_fonts=False, install_modloader=True
                )
                self.assertTrue(irep.installed_modloader)
                self.assertTrue(os.path.isfile(os.path.join(game_dir, "version.dll")))
                self.assertTrue(os.path.isfile(os.path.join(game_dir, "version.ini")))
                installed_menus = LocPackBinFile.parse(Path(pre_loose).read_bytes())
                self.assertEqual(installed_menus.records[0].text, "Hrať hru")
                self.assertEqual(installed_menus.records[1].text, "Hrať hru")
                self.assertEqual(installed_menus.records[2].text, "Ukončiť")

                # 4. Update mode retains translation via TM
                rep_upd = afop_engine.export_or_update(
                    game_dir, work_dir, update_mode=True, audit_fonts=False
                )
                self.assertEqual(rep_upd.reused_from_existing, 2)

                # 5. Restore reverts preexisting menus.locpackbin and removes Flego modloader
                restored, removed = afop_engine.restore_backup(game_dir)
                self.assertEqual(restored, 1)
                self.assertEqual(removed, 2)  # version.dll + version.ini
                self.assertEqual(Path(pre_loose).read_bytes(), pre_bytes)
                self.assertFalse(os.path.isfile(os.path.join(game_dir, "version.dll")))
                self.assertFalse(os.path.exists(os.path.join(game_dir, afop_engine.BACKUP_DIR_NAME)))


@unittest.skipUnless(os.path.isfile(os.path.join(GAME_ROOT, "rogue", "sdf", "pc", "data", "sdf.sdftoc")), "G:\\AFOP not present")
class TestAfopLiveReadOnly(unittest.TestCase):
    def test_live_toc_locpacks_and_fonts(self) -> None:
        tocs = discover_sdftoc_files(GAME_ROOT)
        self.assertGreaterEqual(len(tocs), 1)
        reader = SdfTocReader(tocs[0])
        self.assertEqual(reader.version, 41)

        lps = discover_locpackbin_entries([reader], lang="english")
        supported = []
        for ent in lps:
            raw = reader.extract_entry(ent)
            ft = LocPackBinFile.peek_type(raw)
            if ft not in SUPPORTED_LOCPACK_TYPES:
                continue
            lp = LocPackBinFile.parse(raw, source_name=ent.path)
            ser = lp.serialize(verify_roundtrip=True, source_name=ent.path)
            self.assertEqual(ser, raw, f"Non-exact round-trip on {ent.path}")
            supported.append(lp)
        self.assertEqual(len(supported), 4)

        # Verify all 5 Latin UI .otf fonts are 40/40 + 8/8
        freps, _ = audit_and_prepare_afop_fonts([reader], dry_run=True)
        latin = [r for r in freps if r.status != "skipped_non_latin"]
        self.assertEqual(len(latin), 5)
        for r in latin:
            self.assertEqual(r.status, "already_complete", f"Font incomplete: {r}")
            self.assertEqual(r.sk_cs_ok, 40)
            self.assertEqual(r.quotes_ok, 8)


if __name__ == "__main__":
    unittest.main()
