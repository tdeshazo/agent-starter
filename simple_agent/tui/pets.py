"""Render companion pets as half-block pixel sprites."""
from ..pet_catalog import DEFAULT_PET, PETS
from ..preferences import normalize_pet

PET_GAP = 2
PET_FRAME_INTERVAL = 0.2
_PET_IDLE_CYCLE = (0, 0, 0, 0, 0, 0, 1, 2, 1, 0)

_HALF_BLOCKS = {
    (False, False): " ",
    (True, False): "▀",
    (False, True): "▄",
    (True, True): "█",
}


def _cube_index(rgb: tuple[int, int, int]) -> int:
    r, g, b = (round(c / 255 * 5) for c in rgb)
    return 16 + 36 * r + 6 * g + b


def _color_code(rgb: tuple[int, int, int], *, background: bool, true_color: bool) -> str:
    """Return an SGR foreground or background color code."""
    prefix = 48 if background else 38
    if true_color:
        return f"{prefix};2;{rgb[0]};{rgb[1]};{rgb[2]}"
    return f"{prefix};5;{_cube_index(rgb)}"


def _same_rendered_color(
    top: tuple[int, int, int], bot: tuple[int, int, int], true_color: bool
) -> bool:
    if true_color:
        return top == bot
    return _cube_index(top) == _cube_index(bot)


def pet_width(pet: str = DEFAULT_PET) -> int:
    """Return the unstyled display column width of the given pet."""
    chosen = PETS[normalize_pet(pet) or DEFAULT_PET]
    return chosen.width


def pet_frame(elapsed: float, *, pet: str = DEFAULT_PET) -> int:
    """Return a frame for the elapsed time, or zero for a pet without a loop."""
    if not PETS[normalize_pet(pet) or DEFAULT_PET].poses:
        return 0
    tick = int(elapsed / PET_FRAME_INTERVAL)
    return _PET_IDLE_CYCLE[tick % len(_PET_IDLE_CYCLE)]


def pet_rows(
    pet: str = DEFAULT_PET,
    color: bool = True,
    *,
    true_color: bool = False,
    frame: int = 0,
) -> list[str]:
    """Render a half-block sprite, using the static pose if the frame is unavailable."""
    chosen = PETS[normalize_pet(pet) or DEFAULT_PET]
    pixels = chosen.poses[frame - 1] if 0 < frame <= len(chosen.poses) else chosen.pixels
    rows: list[str] = []
    for y in range(0, len(pixels), 2):
        upper = pixels[y]
        lower = pixels[y + 1] if y + 1 < len(pixels) else "." * chosen.width
        cells: list[str] = []
        for top_key, bot_key in zip(upper, lower, strict=True):
            top_rgb = chosen.palette.get(top_key)
            bot_rgb = chosen.palette.get(bot_key)
            if not color:
                top_on = top_rgb is not None and top_key not in chosen.mono_cutout
                bot_on = bot_rgb is not None and bot_key not in chosen.mono_cutout
                cells.append(_HALF_BLOCKS[(top_on, bot_on)])
                continue
            if top_rgb is None and bot_rgb is None:
                cells.append(" ")
            elif top_rgb is None:
                code = _color_code(bot_rgb, background=False, true_color=true_color)
                cells.append(f"\x1b[{code}m▄\x1b[0m")
            elif bot_rgb is None:
                code = _color_code(top_rgb, background=False, true_color=true_color)
                cells.append(f"\x1b[{code}m▀\x1b[0m")
            elif _same_rendered_color(top_rgb, bot_rgb, true_color):
                code = _color_code(top_rgb, background=False, true_color=true_color)
                cells.append(f"\x1b[{code}m█\x1b[0m")
            else:
                fg = _color_code(top_rgb, background=False, true_color=true_color)
                bg = _color_code(bot_rgb, background=True, true_color=true_color)
                cells.append(f"\x1b[{fg};{bg}m▀\x1b[0m")
        rows.append("".join(cells))
    return rows
