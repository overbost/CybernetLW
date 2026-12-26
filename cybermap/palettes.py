"""Colour palettes for the Cybermap renderer.

Every palette is tuned for a dark wallpaper: deep ocean background, dark land
with neon coastlines, and two high-contrast signal colours (inbound/outbound).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Palette:
    name: str
    bg: str          # deepest background
    glow: str        # ambient glow around the map / home node
    ocean: str       # ocean fill
    land: str        # land fill
    land_hi: str     # land highlight near the home node
    edge: str        # coastline glow
    border: str      # country borders
    grid: str        # graticule, ticks, frames
    inbound: str     # downloaded data (remote -> home)
    outbound: str    # uploaded data (home -> remote)
    accent: str      # alerts, home marker, decorative highlights
    text: str        # primary HUD text
    dim: str         # secondary HUD text


PALETTES: dict[str, Palette] = {
    "netrunner": Palette(
        name="netrunner",
        bg="#05090f",
        glow="#0c2230",
        ocean="#060d16",
        land="#0d1c28",
        land_hi="#173242",
        edge="#2bd9ea",
        border="#1c6d7c",
        grid="#1d5262",
        inbound="#00f0ff",
        outbound="#fcee0a",
        accent="#ff2d55",
        text="#dcf7ff",
        dim="#5f96a4",
    ),
    "synthwave": Palette(
        name="synthwave",
        bg="#0b0518",
        glow="#2a1150",
        ocean="#100826",
        land="#24123f",
        land_hi="#3d1d6b",
        edge="#ff5ad9",
        border="#7b47b8",
        grid="#4b2d86",
        inbound="#22f4ff",
        outbound="#ffb347",
        accent="#ff3d81",
        text="#fdeaff",
        dim="#a184c4",
    ),
    "ghost": Palette(
        name="ghost",
        bg="#030908",
        glow="#0a261f",
        ocean="#051210",
        land="#0a211b",
        land_hi="#12382d",
        edge="#47ffb0",
        border="#1f7d5d",
        grid="#185442",
        inbound="#5cffd0",
        outbound="#e9ff9e",
        accent="#ff7070",
        text="#e7fff5",
        dim="#6c9c8c",
    ),
}


def get_palette(name: str) -> Palette:
    return PALETTES.get(name, PALETTES["netrunner"])
