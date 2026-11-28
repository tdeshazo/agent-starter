import tempfile
import unittest
from pathlib import Path

from simple_agent.pet_catalog import PetCatalogError, load_pet_catalog

_ROW = "aaaaaaaaaaaaaaaa"
_ROWS = ", ".join(f'"{_ROW}"' for _ in range(14))
_PET = f'label = "Test pet"\ndescription = "A test pet"\npixels = [{_ROWS}]\n'
_PALETTE = '[palette]\na = "#112233"\n'
_DEFAULT = "default = true\n"


class PetCatalogTests(unittest.TestCase):
    def test_discovers_added_pet_and_expands_poses_from_the_base_sprite(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            original = directory / "020-first-pet.toml"
            original.write_text(_DEFAULT + _PET + _PALETTE, encoding="utf-8")
            pets, default = load_pet_catalog(directory)
            self.assertEqual(tuple(pets), ("first-pet",))
            self.assertEqual(default, "first-pet")
            self.assertEqual(pets["first-pet"].poses, ())

            added = directory / "010-added-pet.toml"
            added.write_text(
                _PET + 'poses = [[[0, ".aaaaaaaaaaaaaaa"]], [[1, "aaaaaaaaaaaaaaa."]]]\n' + _PALETTE,
                encoding="utf-8",
            )
            pets, default = load_pet_catalog(directory)
            self.assertEqual(tuple(pets), ("added-pet", "first-pet"))
            self.assertEqual(default, "first-pet")
            pet = pets["added-pet"]
            self.assertEqual(pet.palette["a"], (17, 34, 51))
            self.assertEqual(pet.poses[0][:2], (".aaaaaaaaaaaaaaa", _ROW))
            self.assertEqual(pet.poses[1][:2], (_ROW, "aaaaaaaaaaaaaaa."))

    def test_reports_invalid_files_and_fields(self):
        cases = (
            ("pet.toml", _DEFAULT + _PET + _PALETTE, "filename"),
            ("010-pet.toml", "label =", "Invalid value"),
            ("010-pet.toml", _DEFAULT + _PET + _PALETTE.replace("#112233", "blue"), r"palette\.a"),
            ("010-pet.toml", _DEFAULT + _PET.replace(_ROW, "aaa", 1) + _PALETTE, r"pixels\[0\]"),
            ("010-pet.toml", _DEFAULT + _PET.replace(_ROW, "baaaaaaaaaaaaaaa", 1) + _PALETTE, "symbols"),
            (
                "010-pet.toml",
                _DEFAULT + _PET + f'poses = [[[14, "{_ROW}"]], []]\n' + _PALETTE,
                r"poses\[0\] row index",
            ),
            (
                "010-pet.toml",
                _DEFAULT + _PET + f'poses = [[[0, "{_ROW}"], [0, "{_ROW}"]], []]\n' + _PALETTE,
                r"poses\[0\] replaces row 0 more than once",
            ),
        )
        for name, contents, field in cases:
            with self.subTest(name=name, field=field), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                (directory / name).write_text(contents, encoding="utf-8")
                with self.assertRaisesRegex(PetCatalogError, rf"{name}: .*{field}"):
                    load_pet_catalog(directory)

    def test_rejects_duplicate_orders_slugs_and_defaults(self):
        cases = (
            ("010-zebra.toml", _PET, "duplicate order number"),
            ("020-pet.toml", _PET, "duplicate pet slug"),
            ("020-other.toml", _DEFAULT + _PET, "default is already set"),
        )
        for name, contents, message in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                (directory / "010-pet.toml").write_text(_DEFAULT + _PET + _PALETTE, encoding="utf-8")
                (directory / name).write_text(contents + _PALETTE, encoding="utf-8")
                with self.assertRaisesRegex(PetCatalogError, rf"{name}: {message}"):
                    load_pet_catalog(directory)

    def test_requires_a_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "010-pet.toml").write_text(_PET + _PALETTE, encoding="utf-8")
            with self.assertRaisesRegex(PetCatalogError, "exactly one file must set default"):
                load_pet_catalog(directory)
