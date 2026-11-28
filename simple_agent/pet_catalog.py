"""Load the bundled terminal companion sprites."""

import re
import tomllib
from dataclasses import dataclass
from importlib.resources import files
from importlib.resources.abc import Traversable

_FILENAME = re.compile(r"([0-9]{3})-([a-z0-9]+(?:-[a-z0-9]+)*)\.toml")
_SYMBOL = re.compile(r"[A-Za-z0-9]")
_COLOR = re.compile(r"#[0-9A-Fa-f]{6}")
_FIELDS = {"label", "description", "default", "pixels", "palette", "mono_cutout", "poses"}
_PIXEL_WIDTH = 16
_PIXEL_HEIGHT = 14


class PetCatalogError(ValueError):
    """A bundled pet definition is missing or invalid."""


@dataclass(frozen=True)
class Pet:
    """Half-block sprite data, including any expanded animation poses."""

    name: str
    label: str
    description: str
    pixels: tuple[str, ...]
    palette: dict[str, tuple[int, int, int]]
    mono_cutout: frozenset[str] = frozenset({"k"})
    poses: tuple[tuple[str, ...], ...] = ()

    @property
    def width(self) -> int:
        return len(self.pixels[0]) if self.pixels else 0

    @property
    def height(self) -> int:
        return len(self.pixels) // 2


def _pixel_row(value: object, symbols: set[str], field: str) -> str:
    if not isinstance(value, str) or len(value) != _PIXEL_WIDTH:
        raise ValueError(f"{field} must contain {_PIXEL_WIDTH} pixels")
    if unknown := set(value) - symbols:
        raise ValueError(f"{field} uses symbols missing from the palette: {', '.join(sorted(unknown))}")
    return value


def _read_poses(
    value: object,
    pixels: tuple[str, ...],
    symbols: set[str],
) -> tuple[tuple[str, ...], ...]:
    if not isinstance(value, list) or len(value) not in (0, 2):
        raise ValueError("poses must be empty or contain two poses")

    poses = []
    for index, changes in enumerate(value):
        field = f"poses[{index}]"
        if not isinstance(changes, list) or not changes:
            raise ValueError(f"{field} must contain row replacements")

        rows = list(pixels)
        replaced: set[int] = set()
        for change in changes:
            if not isinstance(change, list) or len(change) != 2:
                raise ValueError(f"{field} replacements must be [row_index, replacement_row] pairs")
            row, replacement = change
            if type(row) is not int or not 0 <= row < len(pixels):
                raise ValueError(f"{field} row index must be an integer from 0 to {len(pixels) - 1}")
            if row in replaced:
                raise ValueError(f"{field} replaces row {row} more than once")
            rows[row] = _pixel_row(replacement, symbols, f"{field} row {row}")
            replaced.add(row)
        poses.append(tuple(rows))
    return tuple(poses)


def _read_pet(data: dict, slug: str) -> tuple[Pet, bool]:
    if unknown := data.keys() - _FIELDS:
        raise ValueError(f"unknown fields: {', '.join(sorted(unknown))}")
    label, description = data.get("label"), data.get("description")
    for field, value in (("label", label), ("description", description)):
        if not isinstance(value, str) or not value.strip() or not value.isprintable():
            raise ValueError(f"{field} must be nonempty printable text on one line")

    default = data.get("default", False)
    if not isinstance(default, bool):
        raise ValueError("default must be a boolean")

    raw_palette = data.get("palette")
    if not isinstance(raw_palette, dict) or not raw_palette:
        raise ValueError("palette must be a nonempty table")
    palette = {}
    for symbol, color in raw_palette.items():
        if not _SYMBOL.fullmatch(symbol) or not isinstance(color, str) or not _COLOR.fullmatch(color):
            raise ValueError(f"palette.{symbol} must map a single letter or digit to a #RRGGBB color")
        red, green, blue = bytes.fromhex(color[1:])
        palette[symbol] = (red, green, blue)

    cutouts = data.get("mono_cutout", ["k"])
    if not isinstance(cutouts, list) or any(
        not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol) for symbol in cutouts
    ):
        raise ValueError("mono_cutout must be a list of single letters or digits")

    raw_pixels = data.get("pixels")
    if not isinstance(raw_pixels, list) or len(raw_pixels) != _PIXEL_HEIGHT:
        raise ValueError(f"pixels must contain {_PIXEL_HEIGHT} rows")
    symbols = {".", *palette}
    pixels = tuple(_pixel_row(row, symbols, f"pixels[{index}]") for index, row in enumerate(raw_pixels))
    poses = _read_poses(data.get("poses", []), pixels, symbols)
    return Pet(slug, label, description, pixels, palette, frozenset(cutouts), poses), default


def load_pet_catalog(directory: Traversable) -> tuple[dict[str, Pet], str]:
    """Read pet definitions in filename order and return the roster and default slug."""
    try:
        sources = sorted(directory.iterdir(), key=lambda entry: entry.name)
    except OSError as error:
        raise PetCatalogError(f"Pet catalog {directory}: {error}") from error

    pets: dict[str, Pet] = {}
    orders: dict[str, str] = {}
    default_pet = None
    for source in sources:
        if not source.name.endswith(".toml") or not source.is_file():
            continue
        match = _FILENAME.fullmatch(source.name)
        if match is None:
            raise PetCatalogError(f"Pet catalog {source.name}: filename must be NNN-slug.toml")
        order, slug = match.groups()
        if slug in pets:
            raise PetCatalogError(f"Pet catalog {source.name}: duplicate pet slug {slug!r}")
        if order in orders:
            raise PetCatalogError(
                f"Pet catalog {source.name}: duplicate order number {order} also used by {orders[order]}"
            )
        try:
            pet, is_default = _read_pet(tomllib.loads(source.read_text(encoding="utf-8")), slug)
        except (OSError, ValueError) as error:
            raise PetCatalogError(f"Pet catalog {source.name}: {error}") from error
        if is_default:
            if default_pet is not None:
                raise PetCatalogError(f"Pet catalog {source.name}: default is already set by {default_pet}")
            default_pet = slug
        pets[slug] = pet
        orders[order] = source.name

    if default_pet is None:
        raise PetCatalogError(f"Pet catalog {directory.name}: exactly one file must set default = true")
    return pets, default_pet


PETS, DEFAULT_PET = load_pet_catalog(files("simple_agent").joinpath("data", "pets"))
PET_NAMES = tuple(PETS)
