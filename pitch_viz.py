"""
pitch_viz.py
============
Shared pass-map pitch drawing (matplotlib) - the exact same visual used by
both streamlit_app.py's own Pass Map/Passes Received tabs and
dashboard_app.py's read-only versions of the same charts. Pulled out into
its own module (rather than living inside streamlit_app.py, or being copy-
pasted into dashboard_app.py) for one reason: streamlit_app.py has a lot of
its own top-level Streamlit UI calls (st.set_page_config, st.title,
st.text_input, ...) that run immediately on import - importing streamlit_app
itself from dashboard_app.py would execute all of that too, which is not
what you want. This module has no top-level UI code at all, just constants
and drawing functions, so both apps can import it safely.

Real 105m x 68m pitch dimensions (same PITCH_LEN_M/PITCH_WID_M convention
whoscored_report.py uses elsewhere) - Opta's 0-100 normalized x/y are
converted to metres before plotting so the pitch/center circle/boxes render
with correct real-world proportions. Orientation: vertical, attacking goal
at the TOP of the image - the horizontal axis is pitch WIDTH (from
normalized y), the vertical axis is pitch LENGTH (from normalized x, since
higher x is always a team's own attacking direction per WhoScored/Opta
convention already used elsewhere in whoscored_report.py).

NOTE on NOT importing whoscored_report.py here: this module used to do
`import whoscored_report as wr` purely to read its PITCH_LEN_M/PITCH_WID_M
constants. That's a trap for dashboard_app.py specifically - it's the one
app in this project deliberately built with NO scraping code, meant to
deploy cleanly to Streamlit Community Cloud. But whoscored_report.py itself
imports selenium (and, transitively, utils/driver.py's own dependencies
like fake_useragent) at the top of the file, purely to support its scraper -
none of that is ever actually used here. Importing whoscored_report.py from
this module meant dashboard_app.py silently required the ENTIRE scraper
dependency stack just to draw a pitch, which surfaced as a real
ModuleNotFoundError in production (fake_useragent, found missing only after
deploying - and the next transitive import after that would've been next).
Duplicating these two float constants directly below removes that entire
dependency chain for good, rather than playing whack-a-mole with
requirements.txt one missing package at a time.
"""

import os
import re

import numpy as np
import matplotlib.pyplot as plt
import matplotlib.image as mpimg
import matplotlib.patheffects as path_effects
import matplotlib.colors as mcolors
from matplotlib.patches import Arc, Rectangle
import streamlit as st

# Duplicated from whoscored_report.py (see the module docstring above for
# why) - keep these in sync if the real pitch dimensions ever change there.
PITCH_LEN_M = 105.0
PITCH_WID_M = 68.0

PITCH_LIGHT = "#eeeeee"
PITCH_DARK = "#dcdcdc"
# The area outside the pitch's own black touchlines, AND the whole figure's
# background behind the title/subtitle/stat-line - plain white, per request.
# The striping INSIDE the pitch boundary (the PITCH_LIGHT/PITCH_DARK bands
# below) is untouched by this - only the surrounding page background changed.
MAIN_BG = "#ffffff"
N_PITCH_STRIPES = 12  # alternating bands, stacked along the pitch LENGTH (horizontal rows)
PITCH_LINE_COLOR = "#1a1a1a"  # near-black
PITCH_LINE_WIDTH = 2.4
TITLE_COLOR = "#1a1a1a"  # near-black, matches the pitch lines
PITCH_PAD_M = 1.3  # metres of padding around the pitch boundary in the plot

PASS_CATEGORY_COLORS = {
    "Completed": "#4a4a4a",       # dark charcoal - the primary category, meant to read as the boldest line
    "Incomplete": "#d9754a",      # darker dusty orange - a bit more visible, still lighter than Completed
    "Progressive": "#2f9bf0",     # sky blue
    "Key Pass": "#7b1fa2",        # bold purple - gold didn't read against a light pitch, this does
}
# Per-category line weight/opacity - Completed is drawn thicker and fully
# opaque so it dominates (it's the primary category); Incomplete is thinner
# and more transparent so it recedes rather than competing with it; Key Pass
# stays the boldest since it's the rarest/most important category.
PASS_CATEGORY_STYLE = {
    "Completed": {"lw": 2.0, "alpha": 1.0},
    "Incomplete": {"lw": 1.4, "alpha": 0.7},
    "Progressive": {"lw": 1.8, "alpha": 0.9},
    "Key Pass": {"lw": 2.6, "alpha": 1.0},
}
# Draw order matters - later categories are drawn on top, so the rarer/more
# important ones (Progressive, then Key Pass) stay visible even when a lot
# of ordinary completed passes overlap them.
PASS_CATEGORY_DRAW_ORDER = ["Incomplete", "Completed", "Progressive", "Key Pass"]

# ── Carry map categories ──
CARRY_CATEGORY_COLORS = {
    "Normal": "#4a4a4a",            # dark charcoal - same as Completed passes
    "Progressive": "#2f9bf0",       # sky blue - same as progressive passes
    "Into Final Third": "#1fa252",  # green - distinctive from passes
    "Into Box": "#1b5e20",          # dark green - carries entering the box
    "Carry to Shot": "#4a148c",     # dark purple - carries ending with a shot
}
CARRY_CATEGORY_STYLE = {
    "Normal": {"lw": 1.6, "alpha": 0.7},
    "Progressive": {"lw": 2.0, "alpha": 0.9},
    "Into Final Third": {"lw": 2.2, "alpha": 0.95},
    "Into Box": {"lw": 2.6, "alpha": 1.0},
    "Carry to Shot": {"lw": 2.8, "alpha": 1.0},
}
CARRY_CATEGORY_DRAW_ORDER = ["Normal", "Progressive", "Into Final Third", "Into Box", "Carry to Shot"]

# Touch map colormap - reuses colors already established elsewhere in this
# palette (the Progressive blue and Incomplete orange from PASS_CATEGORY_
# COLORS, plus the Key Pass purple as the "hottest" end) rather than
# introducing an unrelated new hue just for this one chart. set_bad() makes
# masked-out (low-density) cells fully transparent, so the density shading
# only tints the pitch where touches are actually concentrated - see
# plot_touch_map()'s masking below for why that matters.
TOUCHMAP_CMAP = mcolors.LinearSegmentedColormap.from_list(
    "kwest_heat", ["#2f9bf0", "#d9754a", "#7b1fa2"]
)
TOUCHMAP_CMAP.set_bad(alpha=0)
TOUCHMAP_POINT_COLOR = "#7b1fa2"  # fallback scatter color when there's too little data for a real KDE

# Home/away team name colors for the subtitle line under the main title
# (e.g. "Arsenal vs Chelsea") - per request, so the two team names read as
# clearly distinct at a glance rather than one flat color.
HOME_TEAM_COLOR = "#DC143C"  # Crimson
AWAY_TEAM_COLOR = "#1E90FF"  # Dodger Blue - more saturated/vivid than Cornflower Blue, still pops on white
ROYAL_BLUE = "#4169E1"  # a deliberately different blue from AWAY_TEAM_COLOR - see _team_name_color() below

# Player-name-line team colors (per request): a short explicit list of
# clubs get their own distinct color on the Pass Map/Passes Received/Touch
# Map title's player-name line, instead of the default black. Matched by
# lowercase SUBSTRING rather than an exact-name lookup, since WhoScored and
# FotMob don't always agree on a club's exact display name (e.g. "Manchester
# United" vs "Man Utd" - see combined_report.TEAM_NAME_ALIASES for the
# canonical version of this same problem elsewhere in the project) - so
# "Man Utd", "Man United", and "Manchester United" all resolve the same way
# regardless of which exact spelling this match's saved data happens to use.
# Deliberately self-contained rather than importing combined_report.py's own
# canonical_team_name() - that module imports whoscored_report.py (and
# transitively selenium/fake_useragent), which this module's own docstring
# above explains dashboard_app.py can never pull in.
_RED_CLUB_MARKERS = [
    "arsenal", "liverpool", "brentford", "forest", "sunderland",
    "man utd", "man united", "manchester united",
]
_BLUE_CLUB_MARKERS = [
    "chelsea", "brighton", "ipswich", "crystal palace", "everton", "coventry",
    "man city", "manchester city",
]


def _team_name_color(team_name):
    """
    Color for the player-name-line's '({team})' text: HOME_TEAM_COLOR (the
    same red used elsewhere) for Man Utd/Arsenal/Liverpool/Brentford/
    Nottingham Forest/Sunderland, ROYAL_BLUE for Chelsea/Man City/Brighton/
    Ipswich/Crystal Palace/Everton/Coventry, and plain TITLE_COLOR (black)
    for every other club - per request.
    """
    if not team_name:
        return TITLE_COLOR
    name = team_name.strip().lower()
    if any(marker in name for marker in _RED_CLUB_MARKERS):
        return HOME_TEAM_COLOR
    if any(marker in name for marker in _BLUE_CLUB_MARKERS):
        return ROYAL_BLUE
    return TITLE_COLOR

# Title/subtitle/legend font (per request - Arial specifically, not
# matplotlib's default DejaVu Sans). Assumes Arial is actually installed on
# whatever machine renders this (true by default on Windows/macOS; on Linux
# it may not be, in which case matplotlib silently falls back to its default
# rather than erroring).
PASS_MAP_FONT = "Arial"

# Small watermark-style logo drawn in the pass map's top-left corner. Kept
# next to this file (same folder) so a relative path works regardless of
# the machine's working directory - if it's ever missing, the logo is just
# skipped rather than crashing the whole Pass Map render. v3 is the
# transparent-background circular badge version (soccer-ball dots in the
# ring text) - same asset app_logo.py uses for every Streamlit page's own
# top-right corner logo, kept as one shared file rather than two copies.
LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kwest_thoughts_logo_v3.png")

# Second corner logo, top-RIGHT, drawn only when the chart's own player is on
# Man Utd (see _is_man_utd() below) - per request. Same folder/same-size
# convention as LOGO_PATH above.
MANU_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "man_utd_crest.png")

# Shared corner-logo sizing (both LOGO_PATH's top-left placement and
# MANU_LOGO_PATH's top-right placement use these same two numbers, per
# request that the Man Utd crest be "the same size as the Kwest Thoughts
# logo") - hoisted to module level (rather than a local var inside each
# plot_*() function) so _draw_title_block() can also read them, to place the
# match date directly under whichever logo sits in the top-right corner.
LOGO_H_IN = 0.65
LOGO_MARGIN_IN = 0.12


def _load_logo(path):
    """
    Read a corner-logo image fresh each call - NOT cached across reruns. (An
    earlier version cached the result in a module-level dict; if the very
    first load failed - e.g. before the file existed locally - that failure
    was cached forever for the life of the Streamlit process, so the logo
    would stay missing even after the file was added, until a full server
    restart. Re-reading a small PNG each render is cheap, so there's no real
    cost to just always trying again.)

    Returns None (and shows a one-time warning with the exact path tried) if
    the file is missing/unreadable, so a bad path is visible instead of
    silently doing nothing. Shared by both LOGO_PATH (top-left, every chart)
    and MANU_LOGO_PATH (top-right, Man Utd charts only).
    """
    try:
        return mpimg.imread(path)
    except Exception as e:
        st.warning(f"Pass Map logo not found/readable at {path} ({e}) - skipping it.")
        return None


# Man Utd name-variant markers (see _RED_CLUB_MARKERS below for the same
# "match by lowercase substring, not exact spelling" reasoning) - used only
# to decide whether to draw the top-right Man Utd crest, kept separate from
# _RED_CLUB_MARKERS since that list is about a broader "red clubs" color
# choice, not specifically Man Utd.
_MANU_MARKERS = ["man utd", "man united", "manchester united"]


# Top-right club crests, drawn when the chart's team matches. Same rule as
# the Man Utd crest: only for that club's own players / team maps. Add a
# club by dropping its crest PNG next to this file and adding a row here.
# Patterns are matched against the lowercased team name; \b keeps "hull"
# from matching e.g. "Solihull".
HULL_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hull_city_crest.png")
CHELSEA_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chelsea_crest.png")
VILLA_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "aston_villa_crest.png")
ARSENAL_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "arsenal_crest.png")
BRIGHTON_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "brighton_crest.png")
BURNLEY_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "burnley_crest.png")
BRENTFORD_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "brentford_crest.png")
COVENTRY_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "coventry_crest.png")
BOURNEMOUTH_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bournemouth_crest.png")
IPSWICH_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ipswich_crest.png")
PALACE_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "crystal_palace_crest.png")
EVERTON_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "everton_crest.png")
FULHAM_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fulham_crest.png")
LEEDS_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "leeds_crest.png")
NEWCASTLE_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "newcastle_crest.png")
MAN_CITY_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "man_city_crest.png")
FOREST_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nottingham_forest_crest.png")
LIVERPOOL_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "liverpool_crest.png")
SPURS_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tottenham_crest.png")
SUNDERLAND_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sunderland_crest.png")
WEST_HAM_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "west_ham_crest.png")
LEICESTER_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "leicester_crest.png")
SOUTHAMPTON_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "southampton_crest.png")
WOLVES_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wolves_crest.png")
_CLUB_CRESTS = [
    (r"\bman(chester)? (utd|united)\b", MANU_LOGO_PATH),
    (r"\bhull\b", HULL_LOGO_PATH),
    (r"\bchelsea\b", CHELSEA_LOGO_PATH),
    (r"\b(aston )?villa\b", VILLA_LOGO_PATH),  # \b: not Villarreal
    (r"\barsenal\b", ARSENAL_LOGO_PATH),
    (r"\bbrighton\b", BRIGHTON_LOGO_PATH),
    (r"\bburnley\b", BURNLEY_LOGO_PATH),
    (r"\bbrentford\b", BRENTFORD_LOGO_PATH),
    (r"\bcoventry\b", COVENTRY_LOGO_PATH),
    (r"\bbournemouth\b", BOURNEMOUTH_LOGO_PATH),
    (r"\bipswich\b", IPSWICH_LOGO_PATH),
    (r"\b(crystal )?palace\b", PALACE_LOGO_PATH),
    (r"\beverton\b", EVERTON_LOGO_PATH),
    (r"\bfulham\b", FULHAM_LOGO_PATH),
    (r"\bleeds\b", LEEDS_LOGO_PATH),
    (r"\bnewcastle\b", NEWCASTLE_LOGO_PATH),
    (r"\bman(chester)? city\b", MAN_CITY_LOGO_PATH),
    (r"\b(nott(ingha)?m|nott'?m) forest\b|^forest$", FOREST_LOGO_PATH),
    (r"\bliverpool\b", LIVERPOOL_LOGO_PATH),
    (r"\btottenham\b|\bspurs\b", SPURS_LOGO_PATH),
    (r"\bsunderland\b", SUNDERLAND_LOGO_PATH),
    (r"\bwest ham\b", WEST_HAM_LOGO_PATH),
    (r"\bleicester\b", LEICESTER_LOGO_PATH),
    (r"\bsouthampton\b", SOUTHAMPTON_LOGO_PATH),
    (r"\bwolves\b|\bwolverhampton\b", WOLVES_LOGO_PATH),
]


def _crest_path_for(team_name):
    """Crest image path for team_name's club, or None if we don't have one."""
    if not team_name:
        return None
    name = team_name.strip().lower()
    for pattern, path in _CLUB_CRESTS:
        if re.search(pattern, name):
            return path
    return None


def _draw_club_crest(fig, fig_w, fig_h, team_name):
    """Top-right crest for team_name's club (see _CLUB_CRESTS), if any."""
    path = _crest_path_for(team_name)
    if path:
        _draw_corner_logo(fig, fig_w, fig_h, _load_logo(path), side="right")


def _draw_crest_in_box(fig, fig_w, fig_h, path, cx_in, cy_from_top_in, box_in):
    """Draw a crest fitted inside a box_in x box_in square centred at
    (cx_in from the left, cy_from_top_in from the top), keeping its aspect
    ratio. No-op when path is None or the image can't be read."""
    if not path:
        return
    img = _load_logo(path)
    if img is None:
        return
    aspect = img.shape[1] / img.shape[0]  # width / height
    w_in, h_in = (box_in, box_in / aspect) if aspect >= 1 else (box_in * aspect, box_in)
    ax = fig.add_axes([(cx_in - w_in / 2) / fig_w, 1 - (cy_from_top_in + h_in / 2) / fig_h,
                       w_in / fig_w, h_in / fig_h])
    ax.imshow(img)
    ax.axis("off")


def _is_man_utd(team_name):
    """True when team_name is some spelling of Manchester United - see
    _MANU_MARKERS above. False (never crashes) for None/empty."""
    if not team_name:
        return False
    name = team_name.strip().lower()
    return any(marker in name for marker in _MANU_MARKERS)


def _draw_corner_logo(fig, fig_w, fig_h, logo_img, side="left"):
    """
    Draws one corner logo at the shared LOGO_H_IN/LOGO_MARGIN_IN size (fixed
    inches, not a fraction of the figure, so it stays "small" regardless of
    the pitch's own aspect ratio) - shared by the top-left Kwest Thoughts
    logo (every chart) and the top-right Man Utd crest (Man Utd charts
    only - see _is_man_utd()). No-ops cleanly if logo_img is None (the
    corresponding _load_logo() call failed/file missing).
    """
    if logo_img is None:
        return
    aspect = logo_img.shape[1] / logo_img.shape[0]  # width / height, in pixels
    logo_w_in = LOGO_H_IN * aspect
    left_in = LOGO_MARGIN_IN if side == "left" else fig_w - LOGO_MARGIN_IN - logo_w_in
    logo_ax = fig.add_axes([
        left_in / fig_w,
        1 - (LOGO_MARGIN_IN + LOGO_H_IN) / fig_h,
        logo_w_in / fig_w,
        LOGO_H_IN / fig_h,
    ])
    logo_ax.imshow(logo_img)
    logo_ax.axis("off")


def _to_m_x(x):
    """Normalized (0-100) x -> metres along the pitch LENGTH (vertical axis)."""
    return x / 100.0 * PITCH_LEN_M


def _to_m_y(y):
    """
    Normalized (0-100) y -> metres along the pitch WIDTH (horizontal axis).

    Flipped (100 - y) rather than used directly: WhoScored/Opta's x AND y
    are both given from the team's OWN attacking perspective (a full
    180-degree rotation per team/per half, not just an x-only mirror - see
    this module's docstring on x), matching the standard "imagine you're
    the coach, standing behind your own goal, facing the way your team is
    attacking" analytics convention. Under that convention, a team's real
    right side should render on the image's right when the chart is drawn
    vertically with their attack going up - which requires this flip.
    Confirmed against a real match where a player's well-known real-life
    wing (right) was rendering on the wrong side (image-left) before this
    fix - every Pass Map/Passes Received/Touch Map chart drawn before this
    was mirrored left-right, for every player, on both teams.
    """
    return (100.0 - y) / 100.0 * PITCH_WID_M


def draw_pitch(ax):
    length, width = PITCH_LEN_M, PITCH_WID_M
    lc, lw = PITCH_LINE_COLOR, PITCH_LINE_WIDTH
    pad = PITCH_PAD_M

    # The area outside the pitch boundary (the padding margin) gets its own
    # flat background color - the striping below is confined exactly to the
    # [0, width] x [0, length] pitch rectangle, not the padded area around it.
    ax.set_facecolor(MAIN_BG)

    # Alternating horizontal bands (light/dark gray), stacked along the
    # pitch LENGTH so each band runs the full WIDTH of the field - sized to
    # exactly tile [0, length], so they stay confined within the pitch's own
    # boundary lines rather than bleeding into the padding margin.
    stripe_h = length / N_PITCH_STRIPES
    for i in range(N_PITCH_STRIPES):
        color = PITCH_LIGHT if i % 2 == 0 else PITCH_DARK
        ax.add_patch(Rectangle((0, i * stripe_h), width, stripe_h,
                                color=color, lw=0, zorder=0))

    # Outer boundary: horizontal extent = width, vertical extent = length.
    ax.add_patch(Rectangle((0, 0), width, length, fill=False, color=lc, lw=lw, zorder=1))
    # Halfway line
    ax.plot([0, width], [length / 2, length / 2], color=lc, lw=lw, zorder=1)

    center_x = width / 2
    ax.add_patch(plt.Circle((center_x, length / 2), 9.15, fill=False, color=lc, lw=lw, zorder=1))
    ax.add_patch(plt.Circle((center_x, length / 2), 0.35, color=lc, zorder=1))

    box_half = 20.16
    six_half = 9.16
    # direction=1: own goal at the bottom (y=0), box opens upward.
    # direction=-1: attacking goal at the top (y=length), box opens downward.
    for y0, direction in [(0, 1), (length, -1)]:
        py = y0 if direction == 1 else y0 - 16.5
        ax.add_patch(Rectangle((center_x - box_half, py), box_half * 2, 16.5,
                                fill=False, color=lc, lw=lw, zorder=1))
        sy = y0 if direction == 1 else y0 - 5.5
        ax.add_patch(Rectangle((center_x - six_half, sy), six_half * 2, 5.5,
                                fill=False, color=lc, lw=lw, zorder=1))
        spot_y = y0 + direction * 11
        ax.add_patch(plt.Circle((center_x, spot_y), 0.35, color=lc, zorder=1))
        # Penalty arc ("D") - only the portion outside the box, bulging away
        # from the goal line (upward for the bottom box, downward for the top).
        theta1, theta2 = (37, 143) if direction == 1 else (217, 323)
        ax.add_patch(Arc((center_x, spot_y), 18.3, 18.3, angle=0, theta1=theta1, theta2=theta2,
                          color=lc, lw=lw, zorder=1))
        # Goal (drawn just outside the pitch boundary)
        goal_y = -2 if direction == 1 else length
        ax.add_patch(Rectangle((center_x - 3.66, goal_y), 7.32, 2,
                                fill=False, color=lc, lw=lw, zorder=1))

    ax.set_xlim(-pad, width + pad)
    ax.set_ylim(-pad, length + pad)
    ax.set_aspect("equal")
    ax.axis("off")

    # Watermark - positioned in pitch DATA coordinates (not axes-fraction),
    # centered on the pitch's horizontal midline (which is also the
    # horizontal center of the whole figure, since this axes sits
    # symmetrically within it). Placed in the MIDDLE of one of the LIGHTER
    # stripe bands (stripe index 4, 0-indexed from the bottom - always light
    # since PITCH_LIGHT is used at even indices), using PITCH_DARK's own
    # color for the text - so it reads as a subtle tonal shift in the turf
    # itself (dark-on-light here, the inverse of light-on-dark) rather than
    # a bold overlay competing with the passes.
    watermark_x = center_x
    watermark_y = 4.5 * stripe_h
    # zorder=1.5 - above the striping (0) and pitch markings (1), but below
    # the pass lines (2) and their endpoint markers (3), so passes drawn on
    # top of the pitch visually cover the watermark where they cross it,
    # same as they'd cover any other part of the pitch background.
    watermark_txt = ax.text(watermark_x, watermark_y, "@pkwestel", ha="center", va="center",
                             color=PITCH_DARK, fontsize=20, fontweight="bold", alpha=1.0, zorder=1.5)
    # A same-color stroke around each glyph, rather than relying on the fill
    # alone - at this contrast level (PITCH_DARK vs PITCH_LIGHT is a fairly
    # subtle 18-unit gray-on-gray difference) the anti-aliased edge pixels of
    # thin lettering otherwise make it read as softer/more "see-through"
    # than a true opaque cutout, even at alpha=1.0. Thickening the shape this
    # way (still the exact same PITCH_DARK color, no new tone introduced)
    # makes it read as solid.
    watermark_txt.set_path_effects([path_effects.withStroke(linewidth=1.8, foreground=PITCH_DARK)])


# Title block layout, in inches from the top of the figure - shared by
# plot_pass_map() and plot_touch_map() via _draw_title_block() below.
#
# Order (top to bottom - per request, title_suffix/opponent swapped from
# this project's original layout so the chart's own name reads first):
#   Line 1: {Player Name} ({Team})
#   Line 2: {title_suffix}              <- e.g. "Passes Received"
#   Line 3: vs {Opponent} (H/A)         <- or the caller's own subtitle (season views)
#   Line 4: ({Competition})             <- e.g. "(Premier League)", only when given
#
# Lines 1 and 4 sit at the exact same Y positions this project's previous
# 3-line block used for its own first and last line (0.32in / 0.98in) - per
# request NOT to grow the gap between the title block and the pitch below
# it - with the 4 lines now evenly spaced across that same total span
# (0.22in per gap) rather than the old uneven 0.34in/0.32in spacing, so the
# new competition line fits inside the SAME reserved vertical budget rather
# than pushing _TITLE_TOP_PAD_IN out any further.
_TITLE_LINE1_Y_IN = 0.32
_TITLE_LINE2_Y_IN = 0.54
_TITLE_LINE3_Y_IN = 0.76
_TITLE_LINE4_Y_IN = 0.98
_TITLE_TOP_PAD_IN = 1.12   # total reserved top margin - see callers' fig_h calculation. UNCHANGED
                           # from before this reorder - see the comment above on why.

# Match date sits just under the top-right corner logo (Kwest Thoughts'
# usual top-left one has no top-right counterpart unless this is a Man Utd
# chart - see _is_man_utd()/MANU_LOGO_PATH above) - reserving the same
# vertical space either way keeps the date in the same spot regardless of
# which team's chart this is, rather than jumping around depending on
# whether a logo happens to be drawn there.
_TITLE_DATE_Y_IN = LOGO_MARGIN_IN + LOGO_H_IN + 0.15


def _draw_title_block(fig, fig_h, player_name, player_team, home_name, away_name,
                       subtitle, title_suffix, match_date, competition=None,
                       show_team_in_title=True):
    """
    Draws the shared 4-line title (plus an optional top-right date) used by
    both plot_pass_map() and plot_touch_map():

        {Player Name} ({Team})          <- colored per _team_name_color()
        {title_suffix}                  <- e.g. "Pass Map"
        vs {Opponent} (H/A)             <- smaller, plain TITLE_COLOR
        ({Competition})                 <- e.g. "(Premier League)", only when given

    with the match date (if given) in small text in the figure's top-right
    corner, just under wherever the top-right logo would sit (see
    _TITLE_DATE_Y_IN above).

    Line 3 defaults to "vs {opponent} (H/A)" when home_name/away_name are
    both given AND no explicit subtitle was passed - player_team is matched
    against home_name/away_name to figure out which one is the opponent and
    whether this was a home or away match for them. Passing an explicit
    subtitle (e.g. "Season - 12 match(es)") overrides this entirely, for a
    season-aggregated view where there's no single opponent/home-or-away to
    name (see dashboard_app.py's season tabs) - match_date should also be
    omitted (None) in that case, since there's no one fixture date either.

    competition (e.g. "Premier League") is wrapped in parentheses here and
    drawn as Line 4 - omitted entirely (leaving a blank final line, same as
    an empty Line 3 today) when not given, which every season-view caller
    and the live WhoScored-only report currently do (neither has a single
    competition value to show - season views already fold the league name
    into their own subtitle instead, see dashboard_app.py's season tabs).
    """
    # show_team_in_title=False for team-level maps, whose title already IS the
    # team (otherwise it reads "Manchester United (Man Utd)").
    title_line = (f"{player_name} ({player_team})" if player_team and show_team_in_title
                  else player_name)
    fig.text(0.5, 1 - _TITLE_LINE1_Y_IN / fig_h, title_line, color=_team_name_color(player_team),
              fontsize=20, fontweight="bold", fontname=PASS_MAP_FONT, ha="center", va="center")

    fig.text(0.5, 1 - _TITLE_LINE2_Y_IN / fig_h, title_suffix, color=TITLE_COLOR, fontsize=15,
              fontweight="bold", fontname=PASS_MAP_FONT, ha="center", va="center")

    if subtitle is not None:
        line3 = subtitle
    elif home_name and away_name:
        if player_team == home_name:
            line3 = f"vs {away_name} (H)"
        elif player_team == away_name:
            line3 = f"vs {home_name} (A)"
        else:
            # Genuine team-name mismatch (player_team matches neither side) -
            # falls back to the plain "{home} vs {away}" this project has
            # always shown in that case, rather than guessing wrong.
            line3 = f"{home_name} vs {away_name}"
    else:
        line3 = ""
    fig.text(0.5, 1 - _TITLE_LINE3_Y_IN / fig_h, line3, color=TITLE_COLOR, fontsize=13,
              fontweight="bold", fontname=PASS_MAP_FONT, ha="center", va="center")

    if competition:
        fig.text(0.5, 1 - _TITLE_LINE4_Y_IN / fig_h, f"({competition})", color=TITLE_COLOR,
                  fontsize=11, fontweight="normal", fontname=PASS_MAP_FONT, ha="center", va="center")

    if match_date:
        fig.text(0.97, 1 - _TITLE_DATE_Y_IN / fig_h, match_date, color=TITLE_COLOR, fontsize=9,
                  fontweight="normal", fontname=PASS_MAP_FONT, ha="right", va="center")


def plot_pass_map(passes_df, player_name, player_team, home_name, away_name, stat_items,
                   title_suffix="Pass Map", subtitle=None, match_date=None, competition=None):
    """
    Shared drawing code for both the outgoing Pass Map and the Passes
    Received map - same pitch/logo/watermark, same per-category coloring
    (passes_df just needs 'category', 'x', 'y', 'endX', 'endY' columns).
    title_suffix distinguishes the two ("Pass Map" vs "Passes Received") in
    the figure's title. stat_items is a caller-built list of (text, color)
    tuples for the stat line below the pitch, since the two charts don't
    track the same stats (e.g. "Completion %" doesn't apply to a received-
    passes view, where everything shown is already complete by definition).

    Title is 4 lines (see _draw_title_block()'s docstring for the full
    layout): "{player_name} ({player_team})" colored per _team_name_color(),
    then title_suffix, then "vs {opponent} (H/A)" (or an explicit subtitle
    override - pass home_name=None, away_name=None, subtitle="Season - N
    matches" for a season-long map aggregated across several matches, where
    there's no one fixture/opponent to name - see dashboard_app.py's season
    tabs), then "({competition})" if given. match_date (if given) is drawn
    small in the top-right corner, under the Man Utd crest when player_team
    is Man Utd (see _is_man_utd()) - omit match_date for season views, which
    have no single fixture date either.
    """
    length, width = PITCH_LEN_M, PITCH_WID_M
    pad = PITCH_PAD_M
    # Figure size matches the pitch's real aspect ratio exactly, so there's
    # no leftover whitespace inside the axes from a mismatched box shape -
    # this is what actually "zooms in": the pitch fills the whole frame.
    # Title/subtitle/stat-line and the color key get small, fixed-inch
    # margins (not a fraction of the whole figure) so there's no dead space
    # between the pitch and any of them.
    pitch_h = 9.0
    top_pad_in = _TITLE_TOP_PAD_IN  # 3-line title block + top-right date - see that constant's comment
    bottom_pad_in = 0.8 if len(stat_items) >= 4 else 0.5  # two rows when 4+ stat items
    fig_h = pitch_h + top_pad_in + bottom_pad_in
    fig_w = pitch_h * (width + 2 * pad) / (length + 2 * pad)
    fig = plt.figure(figsize=(fig_w, fig_h))
    fig.patch.set_facecolor(MAIN_BG)

    bottom_frac = bottom_pad_in / fig_h
    axes_h_frac = pitch_h / fig_h
    ax = fig.add_axes([0.03, bottom_frac, 0.94, axes_h_frac])
    draw_pitch(ax)

    # Top-left Kwest Thoughts logo (every chart), top-right Man Utd crest
    # (only when this chart's own player is on Man Utd - see _is_man_utd()),
    # both at the same fixed size (see _draw_corner_logo()/LOGO_H_IN).
    _draw_corner_logo(fig, fig_w, fig_h, _load_logo(LOGO_PATH), side="left")
    _draw_club_crest(fig, fig_w, fig_h, player_team)

    for category in PASS_CATEGORY_DRAW_ORDER:
        cat_passes = passes_df[passes_df["category"] == category]
        color = PASS_CATEGORY_COLORS[category]
        style = PASS_CATEGORY_STYLE[category]
        lw, alpha = style["lw"], style["alpha"]
        for _, p in cat_passes.iterrows():
            x0, y0 = _to_m_y(p["y"]), _to_m_x(p["x"])
            x1, y1 = _to_m_y(p["endY"]), _to_m_x(p["endX"])
            # Circle-with-tail style: a plain line (no arrowhead) traces the
            # pass, with an open circle marking where it ENDED.
            ax.plot([x0, x1], [y0, y1], color=color, lw=lw, alpha=alpha,
                    solid_capstyle="round", zorder=2)
            ax.scatter([x1], [y1], s=38, facecolors="white", edgecolors=color,
                       linewidths=1.3, alpha=alpha, zorder=3)

    _draw_title_block(fig, fig_h, player_name, player_team, home_name, away_name,
                       subtitle, title_suffix, match_date, competition)

    # Stat line: moved below the pitch (per request - the color key that
    # used to live down here is gone entirely). Caller decides exactly which
    # stats/colors go here (see docstring above).
    # Use two rows when there are 4+ items to avoid overlapping text.
    n = len(stat_items)
    if n >= 4:
        row1 = stat_items[:3]
        row2 = stat_items[3:]
        row1_y = 0.30 / fig_h
        row2_y = 0.10 / fig_h
        for i, (text, color) in enumerate(row1):
            x = (i + 0.5) / len(row1)
            fig.text(x, row1_y, text, color=color, fontsize=11.5, fontweight="bold",
                      fontname=PASS_MAP_FONT, ha="center", va="center")
        for i, (text, color) in enumerate(row2):
            x = (i + 0.5) / len(row2)
            fig.text(x, row2_y, text, color=color, fontsize=11.5, fontweight="bold",
                      fontname=PASS_MAP_FONT, ha="center", va="center")
    else:
        stats_y = 0.22 / fig_h
        for i, (text, color) in enumerate(stat_items):
            x = (i + 0.5) / n
            fig.text(x, stats_y, text, color=color, fontsize=11.5, fontweight="bold",
                      fontname=PASS_MAP_FONT, ha="center", va="center")

    return fig


def plot_carry_map(carries_df, player_name, player_team, home_name, away_name, stat_items,
                    title_suffix="Carries Map", subtitle=None, match_date=None, competition=None):
    """
    Carries Map: same layout/pitch/logo/watermark as plot_pass_map(), but
    draws inferred carries instead of passes. Each carry is rendered as a
    line from start to end with an arrowhead (rather than the circle-at-end
    style used for passes) to visually distinguish carries from passes at
    a glance. carries_df needs 'category', 'x', 'y', 'endX', 'endY' columns.
    """
    length, width = PITCH_LEN_M, PITCH_WID_M
    pad = PITCH_PAD_M
    pitch_h = 9.0
    top_pad_in = _TITLE_TOP_PAD_IN
    bottom_pad_in = 0.8 if len(stat_items) >= 4 else 0.5
    fig_h = pitch_h + top_pad_in + bottom_pad_in
    fig_w = pitch_h * (width + 2 * pad) / (length + 2 * pad)
    fig = plt.figure(figsize=(fig_w, fig_h))
    fig.patch.set_facecolor(MAIN_BG)

    bottom_frac = bottom_pad_in / fig_h
    axes_h_frac = pitch_h / fig_h
    ax = fig.add_axes([0.03, bottom_frac, 0.94, axes_h_frac])
    draw_pitch(ax)

    _draw_corner_logo(fig, fig_w, fig_h, _load_logo(LOGO_PATH), side="left")
    _draw_club_crest(fig, fig_w, fig_h, player_team)

    for category in CARRY_CATEGORY_DRAW_ORDER:
        cat_carries = carries_df[carries_df["category"] == category]
        color = CARRY_CATEGORY_COLORS[category]
        style = CARRY_CATEGORY_STYLE[category]
        lw, alpha = style["lw"], style["alpha"]
        for _, c in cat_carries.iterrows():
            x0, y0 = _to_m_y(c["y"]), _to_m_x(c["x"])
            x1, y1 = _to_m_y(c["endY"]), _to_m_x(c["endX"])
            # Arrow style for carries: a line with a small arrowhead at the
            # end, distinguishing carries from passes (which use circle-at-end).
            dx, dy = x1 - x0, y1 - y0
            ax.annotate("", xy=(x1, y1), xytext=(x0, y0),
                         arrowprops=dict(arrowstyle="-|>", color=color, lw=lw,
                                         mutation_scale=12, alpha=alpha),
                         zorder=2)

    _draw_title_block(fig, fig_h, player_name, player_team, home_name, away_name,
                       subtitle, title_suffix, match_date, competition)

    # Stat line below pitch - same two-row logic as plot_pass_map()
    n = len(stat_items)
    if n >= 4:
        row1 = stat_items[:3]
        row2 = stat_items[3:]
        row1_y = 0.30 / fig_h
        row2_y = 0.10 / fig_h
        for i, (text, color) in enumerate(row1):
            x = (i + 0.5) / len(row1)
            fig.text(x, row1_y, text, color=color, fontsize=11.5, fontweight="bold",
                      fontname=PASS_MAP_FONT, ha="center", va="center")
        for i, (text, color) in enumerate(row2):
            x = (i + 0.5) / len(row2)
            fig.text(x, row2_y, text, color=color, fontsize=11.5, fontweight="bold",
                      fontname=PASS_MAP_FONT, ha="center", va="center")
    else:
        stats_y = 0.22 / fig_h
        for i, (text, color) in enumerate(stat_items):
            x = (i + 0.5) / n
            fig.text(x, stats_y, text, color=color, fontsize=11.5, fontweight="bold",
                      fontname=PASS_MAP_FONT, ha="center", va="center")

    return fig


def plot_touch_map(touches_df, player_name, player_team=None, home_name=None, away_name=None,
                    title_suffix="Touch Map", subtitle=None, stat_items=None, match_date=None,
                    competition=None):
    """
    Touch map: every (x, y) touch location in touches_df plotted on the
    pitch, shaded with a smoothed density estimate (scipy's gaussian_kde,
    evaluated on a grid and drawn with imshow) when there's enough data to
    support one, on the same pitch/logo/watermark as plot_pass_map() for
    visual consistency.
    touches_df needs 'x' and 'y' columns, normalized 0-100 (whoscored_
    report.compute_all_touches()'s own output, or history_db.fetch_touches()'s -
    single match or, with rows from several match_ids concatenated
    together, a season-long map over the exact same pitch).

    Title is the same 4-line block as plot_pass_map() (see
    _draw_title_block()'s docstring) - home_name/away_name build the
    default "vs {opponent} (H/A)" line for a single match; pass subtitle=
    directly instead for a season view (e.g. "Season - 12 matches"), where
    there's no one fixture/opponent to name, and leave match_date=None
    there too (no single fixture date). competition (e.g. "Premier League")
    draws as its own "(Premier League)" line - omit for season views, which
    already fold the league name into their own subtitle. stat_items
    defaults to a single "N Touches" stat if not given - pass your own list
    of (text, color) tuples for anything more specific.
    """
    length, width = PITCH_LEN_M, PITCH_WID_M
    pad = PITCH_PAD_M
    pitch_h = 9.0
    top_pad_in = _TITLE_TOP_PAD_IN  # 3-line title block + top-right date - see that constant's comment
    bottom_pad_in = 0.5
    fig_h = pitch_h + top_pad_in + bottom_pad_in
    fig_w = pitch_h * (width + 2 * pad) / (length + 2 * pad)
    fig = plt.figure(figsize=(fig_w, fig_h))
    fig.patch.set_facecolor(MAIN_BG)

    bottom_frac = bottom_pad_in / fig_h
    axes_h_frac = pitch_h / fig_h
    ax = fig.add_axes([0.03, bottom_frac, 0.94, axes_h_frac])
    draw_pitch(ax)

    _draw_corner_logo(fig, fig_w, fig_h, _load_logo(LOGO_PATH), side="left")
    _draw_club_crest(fig, fig_w, fig_h, player_team)

    xs = _to_m_y(touches_df["y"].to_numpy(dtype=float))
    ys = _to_m_x(touches_df["x"].to_numpy(dtype=float))

    drew_kde = False
    if len(xs) >= 5 and np.std(xs) > 1e-6 and np.std(ys) > 1e-6:
        # A degenerate point cloud (near-zero spread, or a singular
        # covariance matrix scipy can't invert) raises inside gaussian_kde
        # rather than producing a meaningless density - caught below so a
        # handful of touches all bunched at one spot falls back to the
        # scatter plot instead of crashing the whole page.
        try:
            from scipy.stats import gaussian_kde
            kde = gaussian_kde(np.vstack([xs, ys]))
            grid_x, grid_y = np.mgrid[0:width:100j, 0:length:154j]
            density = kde(np.vstack([grid_x.ravel(), grid_y.ravel()])).reshape(grid_x.shape)
            # Mask out the low end of the density range so the shading only
            # tints the pitch where touches are actually concentrated - a
            # Gaussian KDE's support is technically the whole plane, so
            # without this the entire pitch would show a faint tint even far
            # from any real touch.
            threshold = density.max() * 0.12
            density_masked = np.ma.masked_where(density < threshold, density)
            ax.imshow(density_masked.T, origin="lower", extent=[0, width, 0, length],
                      cmap=TOUCHMAP_CMAP, alpha=0.85, zorder=1.2, aspect="auto")
            drew_kde = True
        except Exception:
            pass
    if not drew_kde:
        ax.scatter(xs, ys, s=70, color=TOUCHMAP_POINT_COLOR, alpha=0.55,
                   edgecolors="white", linewidths=0.8, zorder=2)

    _draw_title_block(fig, fig_h, player_name, player_team, home_name, away_name,
                       subtitle, title_suffix, match_date, competition)

    if stat_items is None:
        stat_items = [(f"{len(touches_df)} Touches", TITLE_COLOR)]
    stats_y = 0.22 / fig_h
    n = len(stat_items)
    for i, (text, color) in enumerate(stat_items):
        x = (i + 0.5) / n
        fig.text(x, stats_y, text, color=color, fontsize=11.5, fontweight="bold",
                  fontname=PASS_MAP_FONT, ha="center", va="center")

    return fig


# ── Shot map ─────────────────────────────────────────────────────────
# Color palette for shot outcomes
SHOT_OUTCOME_COLORS = {
    "Goal":       "#2e7d32",   # strong green
    "Saved":      "#1565c0",   # blue
    "Off Target": "#e53935",   # red
    "Blocked":    "#888888",   # grey
    "Off Post":   "#f9a825",   # yellow
}
# Legacy label mapping — DB stores "Hit Post" but display is "Off Post"
_SHOT_OUTCOME_LABEL_MAP = {"Hit Post": "Off Post"}

SHOT_OUTCOME_DEFAULT_COLOR = "#888888"  # fallback for unlabeled outcomes

# FotMob situation values classified as set pieces for the black-ring treatment.
_SHOT_MAP_SET_PIECE_SITUATIONS = {
    "SetPiece", "FromCorner", "FreeKick", "ThrowInSetPiece",
}

# Shared marker transparency
_SHOT_ALPHA = 0.70
# Marker area multiplier for every shot square/triangle (1.25 = 25% more
# area, ~12% wider). Tweak here to resize all shot maps at once.
_SHOT_SIZE_SCALE = 1.25


def _draw_half_pitch(ax):
    """
    Draw the attacking half (goal on the right) on *ax* in real metres.
    Horizontal layout: x-axis = pitch length (52.5 m visible), y-axis = pitch width (68 m).
    """
    length, width = PITCH_LEN_M, PITCH_WID_M
    half = length / 2.0  # 52.5
    lc, lw = PITCH_LINE_COLOR, PITCH_LINE_WIDTH

    ax.set_facecolor(MAIN_BG)

    # Alternating vertical stripes (along the length)
    n_stripes = N_PITCH_STRIPES // 2
    stripe_w = half / n_stripes
    for i in range(n_stripes):
        color = PITCH_LIGHT if i % 2 == 0 else PITCH_DARK
        ax.add_patch(Rectangle((i * stripe_w, 0), stripe_w, width,
                                color=color, lw=0, zorder=0))

    # Boundary
    ax.add_patch(Rectangle((0, 0), half, width, fill=False, color=lc, lw=lw, zorder=1))

    center_y = width / 2.0

    # Center circle arc (the half visible in the attacking half)
    ax.add_patch(Arc((0, center_y), 18.3, 18.3, angle=0,
                      theta1=-90, theta2=90, color=lc, lw=lw, zorder=1))

    # Penalty box
    box_half = 20.16
    ax.add_patch(Rectangle((half - 16.5, center_y - box_half), 16.5, box_half * 2,
                            fill=False, color=lc, lw=lw, zorder=1))
    # 6-yard box
    six_half = 9.16
    ax.add_patch(Rectangle((half - 5.5, center_y - six_half), 5.5, six_half * 2,
                            fill=False, color=lc, lw=lw, zorder=1))
    # Penalty spot
    ax.add_patch(plt.Circle((half - 11, center_y), 0.35, color=lc, zorder=1))
    # Penalty arc (D)
    ax.add_patch(Arc((half - 11, center_y), 18.3, 18.3, angle=0,
                      theta1=127, theta2=233, color=lc, lw=lw, zorder=1))
    # Goal
    ax.add_patch(Rectangle((half, center_y - 3.66), 2, 7.32,
                            fill=False, color=lc, lw=lw, zorder=1))

    # Watermark — darker so the grey stripes don't wash it out
    watermark_x = half * 0.45
    watermark_y = center_y
    wm_color = "#b0b0b0"
    wtxt = ax.text(watermark_x, watermark_y, "@pkwestel", ha="center", va="center",
                    color=wm_color, fontsize=20, fontweight="bold", alpha=1.0, zorder=1.5)
    wtxt.set_path_effects([path_effects.withStroke(linewidth=1.8, foreground=wm_color)])

    pad = PITCH_PAD_M
    ax.set_xlim(-pad, half + pad + 2.5)   # extra 2.5 for the goal posts
    ax.set_ylim(-pad, width + pad)
    ax.set_aspect("equal")
    ax.axis("off")


def _draw_full_pitch_h(ax):
    """
    Draw a full pitch in **horizontal** layout (landscape).
    x-axis = pitch length (0-105 m), y-axis = pitch width (0-68 m).
    Left goal at x=0, right goal at x=105.
    """
    length, width = PITCH_LEN_M, PITCH_WID_M
    half = length / 2.0
    lc, lw = PITCH_LINE_COLOR, PITCH_LINE_WIDTH

    ax.set_facecolor(MAIN_BG)

    # Alternating vertical stripes along the length
    n_stripes = N_PITCH_STRIPES
    stripe_w = length / n_stripes
    for i in range(n_stripes):
        color = PITCH_LIGHT if i % 2 == 0 else PITCH_DARK
        ax.add_patch(Rectangle((i * stripe_w, 0), stripe_w, width,
                                color=color, lw=0, zorder=0))

    # Outer boundary
    ax.add_patch(Rectangle((0, 0), length, width,
                            fill=False, color=lc, lw=lw, zorder=1))

    center_y = width / 2.0

    # Halfway line
    ax.plot([half, half], [0, width], color=lc, lw=lw, zorder=1)

    # Center circle + spot
    ax.add_patch(plt.Circle((half, center_y), 9.15,
                             fill=False, color=lc, lw=lw, zorder=1))
    ax.add_patch(plt.Circle((half, center_y), 0.35, color=lc, zorder=1))

    box_half = 20.16
    six_half = 9.16

    # ----- LEFT penalty area (goal at x=0) -----
    ax.add_patch(Rectangle((0, center_y - box_half), 16.5, box_half * 2,
                            fill=False, color=lc, lw=lw, zorder=1))
    ax.add_patch(Rectangle((0, center_y - six_half), 5.5, six_half * 2,
                            fill=False, color=lc, lw=lw, zorder=1))
    ax.add_patch(plt.Circle((11, center_y), 0.35, color=lc, zorder=1))
    ax.add_patch(Arc((11, center_y), 18.3, 18.3, angle=0,
                      theta1=-53, theta2=53, color=lc, lw=lw, zorder=1))
    # Left goal
    ax.add_patch(Rectangle((-2, center_y - 3.66), 2, 7.32,
                            fill=False, color=lc, lw=lw, zorder=1))

    # ----- RIGHT penalty area (goal at x=105) -----
    ax.add_patch(Rectangle((length - 16.5, center_y - box_half), 16.5, box_half * 2,
                            fill=False, color=lc, lw=lw, zorder=1))
    ax.add_patch(Rectangle((length - 5.5, center_y - six_half), 5.5, six_half * 2,
                            fill=False, color=lc, lw=lw, zorder=1))
    ax.add_patch(plt.Circle((length - 11, center_y), 0.35, color=lc, zorder=1))
    ax.add_patch(Arc((length - 11, center_y), 18.3, 18.3, angle=0,
                      theta1=127, theta2=233, color=lc, lw=lw, zorder=1))
    # Right goal
    ax.add_patch(Rectangle((length, center_y - 3.66), 2, 7.32,
                            fill=False, color=lc, lw=lw, zorder=1))

    # Watermark
    wm_color = "#b0b0b0"
    wtxt = ax.text(half, center_y, "@pkwestel", ha="center", va="center",
                    color=wm_color, fontsize=20, fontweight="bold",
                    alpha=1.0, zorder=1.5)
    wtxt.set_path_effects([path_effects.withStroke(linewidth=1.8,
                                                    foreground=wm_color)])

    pad = PITCH_PAD_M
    ax.set_xlim(-pad - 2.5, length + pad + 2.5)   # extra for goal posts
    ax.set_ylim(-pad, width + pad)
    ax.set_aspect("equal")
    ax.axis("off")


def _shot_outcome_color(outcome):
    """Resolve display label and color for a shot outcome."""
    display = _SHOT_OUTCOME_LABEL_MAP.get(outcome, outcome)
    return display, SHOT_OUTCOME_COLORS.get(display, SHOT_OUTCOME_DEFAULT_COLOR)


def _plot_shots_on_ax(ax, shots_df, half, width, flip_x=False):
    """
    Plot shot markers on *ax* (half-pitch, goal on right at x=half).

    FotMob coordinates are in **real metres** on a 105 × 68 pitch (NOT
    0-100 normalised).  x = metres from the team's own goal line
    (high x → near opponent's goal).  y = metres from one touchline,
    per-team perspective (y=0 is the team's left when facing their
    attacking direction).

    Silently skips shots whose x/y are NULL or 0 (matches scraped before
    coordinate capture was added).
    """
    import pandas as _pd

    for _, shot in shots_df.iterrows():
        raw_x = shot.get("x")
        raw_y = shot.get("y")
        # Skip shots with missing coordinates
        if raw_x is None or raw_y is None or _pd.isna(raw_x) or _pd.isna(raw_y):
            continue
        raw_x = float(raw_x)
        raw_y = float(raw_y)
        if raw_x == 0 and raw_y == 0:
            continue

        xg = float(shot.get("xg", 0) or 0)

        # FotMob coords are real metres.  Half-pitch: x=0 at halfway,
        # x=half (52.5) at the goal line.  raw_x is from the team's own
        # goal, so distance into the attacking half = raw_x - half.
        plot_x = raw_x - half  # 0 at halfway, half at goal line

        # y: team's left (y=0) when facing attack direction = top of image,
        # team's right (y=width) = bottom.  Flip: plot_y = width - raw_y.
        plot_y = width - raw_y

        if flip_x:
            plot_x = half - plot_x

        # Clamp to visible area
        plot_x = max(0, min(half, plot_x))
        plot_y = max(0, min(width, plot_y))

        # Size from xG (min 60, max 450 marker area)
        size = max(60, min(450, xg * 550 + 40)) * _SHOT_SIZE_SCALE

        # Color from outcome
        outcome = shot.get("outcome", "")
        _, color = _shot_outcome_color(outcome)

        # Edge: black ring for set pieces, thin white otherwise
        situation = shot.get("situation", "")
        is_set_piece = situation in _SHOT_MAP_SET_PIECE_SITUATIONS
        edge_color = "#000000" if is_set_piece else "white"
        edge_width = 2.0 if is_set_piece else 0.8

        # Shape: triangle for headers, square for everything else
        body_part = shot.get("body_part", "")
        marker = "^" if body_part == "Head" else "s"

        ax.scatter(plot_x, plot_y, s=size, c=color, marker=marker,
                   edgecolors=edge_color, linewidths=edge_width,
                   zorder=3, alpha=_SHOT_ALPHA)


def _draw_shot_legend(fig, ax, fig_h):
    """Shared shot-map legend, directly under the pitch: outcome color key on
    row 1, shape / set-piece key on row 2.

    Positioned in INCHES below the pitch's actual drawn edge (after the
    equal-aspect adjustment) - fixed figure fractions put row 2 below the
    bottom of the image on the taller half-pitch map, so it disappeared."""
    ax.apply_aspect()
    pitch_bottom_in = ax.get_position().y0 * fig_h

    def _y(inches_below_pitch):
        return (pitch_bottom_in - inches_below_pitch) / fig_h

    legend_items = list(SHOT_OUTCOME_COLORS.items())
    n = len(legend_items)

    # Row 1: outcome color swatches + labels (centered)
    for i, (label, color) in enumerate(legend_items):
        x_pos = (i + 0.5) / n
        fig.text(x_pos, _y(0.22), "■", color=color, fontsize=14,
                  fontname=PASS_MAP_FONT, ha="center", va="center")
        fig.text(x_pos, _y(0.42), label, color=TITLE_COLOR, fontsize=8,
                  fontname=PASS_MAP_FONT, ha="center", va="center")

    # Row 2: shape key + set-piece key (centered underneath)
    fig.text(0.35, _y(0.72), "■ = Foot   ▲ = Header", color=TITLE_COLOR, fontsize=8.5,
              fontname=PASS_MAP_FONT, ha="center", va="center")
    fig.text(0.65, _y(0.72), "Black ring = Set Piece", color=TITLE_COLOR, fontsize=8.5,
              fontname=PASS_MAP_FONT, ha="center", va="center")


def plot_shot_map(shots_df, title, subtitle=None, stat_items=None,
                   team_name=None, competition=None, show_team_in_title=True,
                   title_suffix="Shot Map"):
    """
    Half-pitch shot map.

    shots_df needs columns: x, y (0-100 normalized, attacking direction),
    xg (float), outcome (Goal/Saved/Off Target/Blocked/Hit Post),
    body_part (Head/Left Foot/Right Foot/Other), situation (FotMob situation string).

    Shots with NULL/0 x,y are silently skipped.
    Stat items are displayed ABOVE the pitch under the title.
    """
    length, width = PITCH_LEN_M, PITCH_WID_M
    half = length / 2.0
    pad = PITCH_PAD_M

    # Figure sizing — horizontal half-pitch
    pitch_w_in = 9.0
    aspect = (width + 2 * pad) / (half + pad + 2.5)
    pitch_h_in = pitch_w_in * aspect

    top_pad_in = _TITLE_TOP_PAD_IN
    stat_line_in = 0.35 if stat_items else 0.0  # space between title and pitch for stats
    bottom_pad_in = 0.90   # two-row legend (color row + shape/set-piece row)
    fig_h = pitch_h_in + top_pad_in + stat_line_in + bottom_pad_in
    fig_w = pitch_w_in

    fig = plt.figure(figsize=(fig_w, fig_h))
    fig.patch.set_facecolor(MAIN_BG)

    bottom_frac = bottom_pad_in / fig_h
    axes_h_frac = pitch_h_in / fig_h
    ax = fig.add_axes([0.03, bottom_frac, 0.94, axes_h_frac])
    _draw_half_pitch(ax)

    # Logos
    _draw_corner_logo(fig, fig_w, fig_h, _load_logo(LOGO_PATH), side="left")
    _draw_club_crest(fig, fig_w, fig_h, team_name)

    # Plot shots
    _plot_shots_on_ax(ax, shots_df, half, width)

    # Title block
    _draw_title_block(fig, fig_h, title, team_name, None, None,
                       subtitle, title_suffix, None, competition,
                       show_team_in_title=show_team_in_title)

    # Stat line — ABOVE the pitch, below title block
    if stat_items:
        stats_y = 1.0 - (top_pad_in + stat_line_in * 0.5) / fig_h
        # One centered line with a fixed small gap between items (instead of
        # spreading them evenly across the full width): measure each item,
        # then lay them out left to right from a centered start.
        gap_in = 0.28
        texts = [fig.text(0, stats_y, text, color=color, fontsize=11.5, fontweight="bold",
                          fontname=PASS_MAP_FONT, ha="left", va="center")
                 for text, color in stat_items]
        renderer = fig.canvas.get_renderer()
        fig_w_px = fig.get_figwidth() * fig.dpi
        widths = [t.get_window_extent(renderer=renderer).width / fig_w_px for t in texts]
        gap = gap_in / fig.get_figwidth()
        x = 0.5 - (sum(widths) + gap * (len(texts) - 1)) / 2
        for t, w in zip(texts, widths):
            t.set_x(x)
            x += w + gap

    # Legend — at the bottom
    _draw_shot_legend(fig, ax, fig_h)

    return fig


def plot_match_shot_map(home_shots, away_shots, home_name, away_name,
                         match_date=None, competition=None):
    """
    Full-pitch shot map for a single match — **horizontal** layout.
    Home team shoots LEFT (toward x=0 goal), away team shoots RIGHT
    (toward x=105 goal).

    FotMob coordinate convention (per-team perspective):
        x: 0 = own goal line, 100 = opponent's goal line
        y: 0 = left touchline when facing attacking direction, 100 = right
    """
    import pandas as _pd
    from matplotlib.offsetbox import HPacker, TextArea, AnchoredOffsetbox

    length, width = PITCH_LEN_M, PITCH_WID_M
    half = length / 2.0
    pad = PITCH_PAD_M

    # Figure sizing — horizontal full pitch
    pitch_w_in = 11.0
    aspect = (width + 2 * pad) / (length + 2 * pad + 5)  # extra for both goals
    pitch_h_in = pitch_w_in * aspect

    top_pad_in = _TITLE_TOP_PAD_IN
    stat_line_in = 0.35
    bottom_pad_in = 0.90   # two-row legend
    fig_h = pitch_h_in + top_pad_in + stat_line_in + bottom_pad_in
    fig_w = pitch_w_in

    fig = plt.figure(figsize=(fig_w, fig_h))
    fig.patch.set_facecolor(MAIN_BG)

    bottom_frac = bottom_pad_in / fig_h
    axes_h_frac = pitch_h_in / fig_h
    ax = fig.add_axes([0.02, bottom_frac, 0.96, axes_h_frac])

    # Draw horizontal full pitch
    _draw_full_pitch_h(ax)

    # --- Plot shots -----------------------------------------------------------
    def _plot_team_shots(df, shoots_left):
        """Plot one team's shots with correct coordinate mapping."""
        for _, shot in df.iterrows():
            raw_x = shot.get("x")
            raw_y = shot.get("y")
            if raw_x is None or raw_y is None or _pd.isna(raw_x) or _pd.isna(raw_y):
                continue
            raw_x, raw_y = float(raw_x), float(raw_y)
            if raw_x == 0 and raw_y == 0:
                continue

            xg_val = float(shot.get("xg", 0) or 0)

            # FotMob coords are real metres on a 105×68 pitch.
            # raw_x = metres from team's own goal line (high = near opponent's goal).
            # raw_y = metres from touchline, per-team perspective.
            if shoots_left:
                # Home shoots LEFT: opponent's goal at x=0.
                # raw_x=94 (penalty spot, 11m from goal) → plot_x=11.
                plot_x = length - raw_x
                # Home faces left: team's left (y=0) = bottom of image.
                plot_y = raw_y
            else:
                # Away shoots RIGHT: opponent's goal at x=105.
                # raw_x=94 → plot_x=94 (11m from right goal at 105).
                plot_x = raw_x
                # Away faces right: team's left (y=0) = top of image.
                plot_y = width - raw_y

            # Clamp to pitch
            plot_x = max(0, min(length, plot_x))
            plot_y = max(0, min(width, plot_y))

            size = max(60, min(450, xg_val * 550 + 40)) * _SHOT_SIZE_SCALE
            _, color = _shot_outcome_color(shot.get("outcome", ""))
            situation = shot.get("situation", "")
            is_sp = situation in _SHOT_MAP_SET_PIECE_SITUATIONS
            ec = "#000000" if is_sp else "white"
            ew = 2.0 if is_sp else 0.8
            marker = "^" if shot.get("body_part", "") == "Head" else "s"
            ax.scatter(plot_x, plot_y, s=size, c=color, marker=marker,
                       edgecolors=ec, linewidths=ew, zorder=3, alpha=_SHOT_ALPHA)

    _plot_team_shots(home_shots, shoots_left=True)
    _plot_team_shots(away_shots, shoots_left=False)

    # --- Logos ----------------------------------------------------------------
    _draw_corner_logo(fig, fig_w, fig_h, _load_logo(LOGO_PATH), side="left")

    # --- Title block (custom multi-color) -------------------------------------
    # Line 1: "Home vs Away" — home in red, " vs " in black, away in blue
    title_y = 1 - _TITLE_LINE1_Y_IN / fig_h
    _tp = dict(fontsize=20, fontweight="bold", fontfamily=PASS_MAP_FONT)
    box = HPacker(children=[
        TextArea(home_name, textprops={**_tp, "color": HOME_TEAM_COLOR}),
        TextArea(" vs ", textprops={**_tp, "color": TITLE_COLOR}),
        TextArea(away_name, textprops={**_tp, "color": AWAY_TEAM_COLOR}),
    ], align="baseline", pad=0, sep=0)
    ab = AnchoredOffsetbox(loc="center", child=box, pad=0, frameon=False,
                            bbox_to_anchor=(0.5, title_y),
                            bbox_transform=fig.transFigure)
    fig.add_artist(ab)

    # Line 2: "Shot Map"
    _center_texts = [fig.text(0.5, 1 - _TITLE_LINE2_Y_IN / fig_h, "Shot Map",
                              color=TITLE_COLOR, fontsize=15, fontweight="bold",
                              fontname=PASS_MAP_FONT, ha="center", va="center")]

    # Line 3: "(Competition)"
    if competition:
        _center_texts.append(fig.text(0.5, 1 - _TITLE_LINE3_Y_IN / fig_h, f"({competition})",
                                      color=TITLE_COLOR, fontsize=11, fontweight="normal",
                                      fontname=PASS_MAP_FONT, ha="center", va="center"))

    # Club crests flanking "Shot Map / (Competition)": home on the left, away
    # on the right, each fitted into the same square box so they read as the
    # same size, and both the same distance from the centre text. A club
    # without a crest just leaves its side blank.
    _renderer = fig.canvas.get_renderer()
    _half_text_in = max(t.get_window_extent(renderer=_renderer).width for t in _center_texts) / fig.dpi / 2
    _box_in = 0.50
    _gap_in = 0.35
    # Nudged below the "Shot Map / (Competition)" midpoint so the crest's top
    # clears the "Home vs Away" title line above it.
    _cy_in = (_TITLE_LINE2_Y_IN + (_TITLE_LINE3_Y_IN if competition else _TITLE_LINE2_Y_IN)) / 2 + 0.16
    for _team, _sign in ((home_name, -1), (away_name, +1)):
        _cx_in = fig_w / 2 + _sign * (_half_text_in + _gap_in + _box_in / 2)
        _draw_crest_in_box(fig, fig_w, fig_h, _crest_path_for(_team), _cx_in, _cy_in, _box_in)

    # Date (top-right, same style as other maps)
    if match_date:
        fig.text(0.97, 1 - _TITLE_DATE_Y_IN / fig_h, match_date,
                 color=TITLE_COLOR, fontsize=9, fontweight="normal",
                 fontname=PASS_MAP_FONT, ha="right", va="center")

    # --- Stat line above pitch ------------------------------------------------
    def _shot_stats(df):
        valid = df.dropna(subset=["x", "y"])
        valid = valid[(valid["x"] != 0) | (valid["y"] != 0)]
        n = len(valid)
        g = int((valid["outcome"] == "Goal").sum()) if n else 0
        xg = valid["xg"].sum() if n else 0
        return n, g, xg

    h_n, h_g, h_xg = _shot_stats(home_shots)
    a_n, a_g, a_xg = _shot_stats(away_shots)
    stats_y = 1.0 - (top_pad_in + stat_line_in * 0.5) / fig_h
    stat_texts = [
        (f"{home_name}: {h_n} Shots, {h_g} Goals, {h_xg:.2f} xG", HOME_TEAM_COLOR),
        (f"{away_name}: {a_n} Shots, {a_g} Goals, {a_xg:.2f} xG", AWAY_TEAM_COLOR),
    ]
    for i, (text, color) in enumerate(stat_texts):
        x = (i + 0.5) / len(stat_texts)
        fig.text(x, stats_y, text, color=color, fontsize=10.5, fontweight="bold",
                  fontname=PASS_MAP_FONT, ha="center", va="center")

    # --- Legend at bottom -----------------------------------------------------
    _draw_shot_legend(fig, ax, fig_h)

    return fig
