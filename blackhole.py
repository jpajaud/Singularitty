#!/usr/bin/env python3
"""
blackhole.py - text falls into an ASCII black hole and becomes its accretion disk.

Singularitty note: this is the revised ray-tracer (exact Schwarzschild
geodesics, precomputed lens map, text-particle infall) vendored in from
``../blackhole/blackhole_v2.py``. One deliberate deviation from upstream:
``Scene`` accepts a precomputed ``lens`` map and the module-level
``get_lens()`` caches maps by camera geometry, because the GUI builds
scenes repeatedly for the same grid sizes (startup intro, every ``clear``
collapse) and ray-tracing the map costs ~0.1-0.4 s.

What it does
------------
Starts with a block of text on your terminal. A black hole fades in at the
centre, the text around it is gravitationally lensed (Einstein-ring smearing),
then every character breaks loose, spirals inwards and settles into a rotating,
glowing accretion disk made of the original letters. Whatever loses enough
angular momentum crosses the ISCO and is swallowed.

How it works
------------
* Lens map (computed ONCE at start-up, not per frame)
    Every terminal cell shoots a ray from the camera. Rays are integrated with the
    exact Schwarzschild null-geodesic equation  u'' = -u + 3 M u^2  (u = 1/r, in
    each ray's orbital plane, RK4). For each ray we store: captured / escaped, the
    exit direction (for the lensed star field) and up to 3 disk-plane crossings,
    including the Doppler + gravitational-redshift factor g at each crossing.
    That gives the correct shadow (b = 3*sqrt(3) M), photon ring, the "halo" of the
    far side of the disk bent over the top, and relativistic beaming.
* Per frame
    Cheap shading of the stored crossings: blackbody colour from the observed
    temperature g*T(r), brightness ~ T_obs^4, rotating turbulence, bloom.
* Text particles
    Each non-blank character is a particle in 3D with pseudo-Newtonian
    (Paczynski-Wiita) gravity, so the ISCO is at 6 M and the horizon at 2 M. Gas
    "drag" damps radial and vertical motion so infalling matter flattens into the
    equatorial plane and circularises. Particles are drawn through a point-mass
    lens (primary + secondary image). The density of particles in the disk drives
    how brightly the ray-traced disk glows, so the disk is literally built from
    the text.

Usage
-----
    python blackhole.py                      # built-in text, fit terminal
    python blackhole.py --text README.md     # your own text
    cat file.txt | python blackhole.py --text -
    python blackhole.py --no-text            # just the black hole + disk
    python blackhole.py --speed 20           # faster physics
    python blackhole.py --color 256          # for terminals without truecolor
    python blackhole.py --mono               # no color at all
    python blackhole.py --once               # don't restart when finished

If stdout is not a terminal, only the final frame of --frames N is printed
(handy for testing / screenshots).

Requires: numpy
"""

import argparse
import os
import shutil
import sys
import textwrap
import time

import numpy as np

# ----------------------------------------------------------------------------
# Constants (geometric units G = c = M = 1)
# ----------------------------------------------------------------------------
R_HORIZON = 2.0
B_CRIT = 3.0 * np.sqrt(3.0)      # photon-capture impact parameter (~5.196)
R_IN = 6.0                       # ISCO = disk inner edge
R_OUT = 15.0                     # disk outer edge
CAM_DIST = 40.0
FOV_DEG = 50.0
DEFAULT_ELEVATION = 10.0
DEFAULT_FPS = 24.0
N_SLOTS = 3                      # disk-plane crossings stored per ray

RAMP = " .,:;-~=+*xX#%@"         # dark -> bright (ASCII only)
RAMP_CODES = np.frombuffer(RAMP.encode("ascii"), dtype=np.uint8)

DEFAULT_TEXT = """\
Nothing that crosses the event horizon ever comes back. From far away the fall \
never seems to finish: the infalling light is stretched and dimmed until it \
fades from view, and what is left behind is a shadow, perfectly dark, \
surrounded by a ring of light that was bent around the hole.

Matter does not fall straight in. It carries angular momentum, so it circles \
and spirals, colliding with itself, heating up and flattening into a disk that \
shines brighter than a galaxy. Every word on this screen is about to become \
part of that disk. The side of the disk turning towards you is beamed and \
brighter; the side turning away is dim. Some of it will be swallowed whole.

Watch the letters closely. They are stretched, sheared, bent over the top and \
under the bottom of the hole, and finally they are only light."""

# blackbody-ish colour ramp over observed temperature (1.0 = peak of the disk)
BB_STOPS = [
    (0.00, (40, 8, 2)),
    (0.25, (150, 30, 8)),
    (0.50, (235, 90, 25)),
    (0.75, (255, 170, 80)),
    (1.00, (255, 232, 190)),
    (1.35, (235, 238, 255)),
    (2.00, (170, 200, 255)),
]
BB_TMAX = 2.0


def _build_bb_lut():
    ts = np.array([s[0] for s in BB_STOPS])
    cs = np.array([s[1] for s in BB_STOPS], dtype=float)
    t = np.linspace(0, BB_TMAX, 256)
    return np.stack([np.interp(t, ts, cs[:, c]) for c in range(3)], axis=1) / 255.0


BB_LUT = _build_bb_lut()


def bb_color(T):
    """Temperature array -> (…,3) float RGB in 0..1."""
    return BB_LUT[np.clip(T / BB_TMAX * 255.0, 0, 255).astype(np.int32)]


def smoothstep(x):
    x = np.clip(x, 0.0, 1.0)
    return x * x * (3.0 - 2.0 * x)


def _temp_norm():
    r = np.linspace(R_IN, R_OUT, 2000)
    x = R_IN / r
    return (x ** 0.75 * np.clip(1 - np.sqrt(x), 0, None) ** 0.25).max()


_T_NORM = _temp_norm()


def disk_temperature(r):
    """Novikov-Thorne-flavoured radial temperature profile, peak ~= 1."""
    x = R_IN / r
    return x ** 0.75 * np.clip(1 - np.sqrt(x), 0, None) ** 0.25 / _T_NORM


def disk_omega(r):
    """Angular velocity of a circular orbit in the Paczynski-Wiita potential."""
    return 1.0 / (np.sqrt(r) * np.maximum(r - 2.0, 0.3))


# ----------------------------------------------------------------------------
# Camera
# ----------------------------------------------------------------------------
class Camera:
    def __init__(self, nx, ny, elevation_deg, fov_deg=FOV_DEG, dist=CAM_DIST):
        el = np.radians(elevation_deg)
        self.nx, self.ny, self.D = nx, ny, dist
        self.rc = np.array([np.cos(el), 0.0, np.sin(el)])   # unit vector hole -> camera
        self.fwd = -self.rc
        right = np.cross(self.fwd, [0.0, 0.0, 1.0])
        self.right = right / np.linalg.norm(right)
        self.up = np.cross(self.right, self.fwd)
        self.half_h = np.tan(np.radians(fov_deg) / 2.0)
        self.half_w = self.half_h * nx / (2.0 * ny)   # cells are ~2x taller than wide

    def uv_grid(self):
        us = np.arange(self.nx) * 2.0 / max(self.nx - 1, 1) - 1.0
        vs = 1.0 - np.arange(self.ny) * 2.0 / max(self.ny - 1, 1)
        return us, vs

    def pixel_dirs(self):
        us, vs = self.uv_grid()
        d = (self.fwd
             + (us[None, :] * self.half_w)[..., None] * self.right
             + (vs[:, None] * self.half_h)[..., None] * self.up)
        return d / np.linalg.norm(d, axis=-1, keepdims=True)

    def to_cell(self, u, v):
        ci = np.rint((u + 1.0) * 0.5 * (self.nx - 1)).astype(np.int64)
        ri = np.rint((1.0 - v) * 0.5 * (self.ny - 1)).astype(np.int64)
        return ci, ri


# ----------------------------------------------------------------------------
# Lens map: exact Schwarzschild ray tracing, done once
# ----------------------------------------------------------------------------
class LensMap:
    def __init__(self, cam, dphi=0.02):
        self.cam = cam
        self._trace(dphi)
        self._make_stars()

    def _trace(self, dphi):
        cam, D = self.cam, self.cam.D
        n = cam.nx * cam.ny
        dirs = cam.pixel_dirs().reshape(n, 3)

        cosa = np.clip(dirs @ cam.fwd, 1e-6, 1.0)
        sina = np.sqrt(1.0 - cosa ** 2)
        ehat = dirs - cosa[:, None] * cam.fwd
        nrm = np.linalg.norm(ehat, axis=1)
        small = nrm < 1e-9
        ehat[~small] /= nrm[~small, None]
        ehat[small] = cam.right

        b = np.maximum(D * sina / np.sqrt(1.0 - 2.0 / D), 1e-6)
        self.b = b

        u = np.full(n, 1.0 / D)
        w = cosa / b                                  # exact du/dphi at the camera
        phi = np.zeros(n)
        f_prev = np.full(n, cam.rc[2])                # z-sign function at phi = 0
        c_z = ehat[:, 2]
        a_z = cam.rc[2]

        status = np.full(n, 2, dtype=np.int8)         # 0 escaped, 1 captured, 2 trapped
        exit_dir = np.zeros((n, 3))
        h_r = np.zeros((n, N_SLOTS))
        h_az = np.zeros((n, N_SLOTS))
        h_T = np.zeros((n, N_SLOTS))
        h_ok = np.zeros((n, N_SLOTS), dtype=bool)
        nslot = np.zeros(n, dtype=np.int32)

        idx = np.arange(n)
        u_esc = 1.0 / 70.0
        sqrt_cam = np.sqrt(1.0 - 2.0 / D)
        for _ in range(int((N_SLOTS * np.pi + 0.3) / dphi)):
            if idx.size == 0:
                break
            uu, ww, pp = u[idx], w[idx], phi[idx]
            h = dphi
            k1u, k1w = ww, -uu + 3 * uu * uu
            u2, w2 = uu + 0.5 * h * k1u, ww + 0.5 * h * k1w
            k2u, k2w = w2, -u2 + 3 * u2 * u2
            u3, w3 = uu + 0.5 * h * k2u, ww + 0.5 * h * k2w
            k3u, k3w = w3, -u3 + 3 * u3 * u3
            u4, w4 = uu + h * k3u, ww + h * k3w
            k4u, k4w = w4, -u4 + 3 * u4 * u4
            un = uu + h / 6.0 * (k1u + 2 * k2u + 2 * k3u + k4u)
            wn = ww + h / 6.0 * (k1w + 2 * k2w + 2 * k3w + k4w)
            pn = pp + h

            # ---- disk plane crossings (z = 0) ----
            fn = a_z * np.cos(pn) + c_z[idx] * np.sin(pn)
            fp = f_prev[idx]
            sel = np.flatnonzero((fp * fn) < 0.0)
            if sel.size:
                gi = idx[sel]
                tau = fp[sel] / (fp[sel] - fn[sel])
                u_h = uu[sel] + tau * (un[sel] - uu[sel])
                w_h = ww[sel] + tau * (wn[sel] - ww[sel])
                p_h = pp[sel] + tau * h
                with np.errstate(divide="ignore", invalid="ignore"):
                    r_h = 1.0 / u_h
                ok = (r_h >= R_IN) & (r_h <= R_OUT) & (nslot[gi] < N_SLOTS)
                if ok.any():
                    gi, r, ph, wh = gi[ok], r_h[ok], p_h[ok], w_h[ok]
                    e = ehat[gi]
                    cph, sph = np.cos(ph)[:, None], np.sin(ph)[:, None]
                    rhat = cph * cam.rc + sph * e
                    phat = -sph * cam.rc + cph * e
                    x, y = r * rhat[:, 0], r * rhat[:, 1]
                    # local direction of the (backwards) traced ray in the static frame
                    nphi = np.clip(b[gi] / r * np.sqrt(1 - 2 / r), 0, 1)
                    nr = -np.sign(wh) * np.sqrt(1 - nphi ** 2)
                    ntr = nr[:, None] * rhat + nphi[:, None] * phat
                    orb = np.stack([-y, x, np.zeros_like(x)], axis=1) / r[:, None]
                    beta = 1.0 / np.sqrt(r - 2.0)
                    gamma = 1.0 / np.sqrt(1 - beta ** 2)
                    cosd = (orb * ntr).sum(axis=1)
                    g = np.sqrt(1 - 2 / r) / (gamma * (1 + beta * cosd)) / sqrt_cam
                    slot = nslot[gi]
                    h_r[gi, slot] = r
                    h_az[gi, slot] = np.arctan2(y, x)
                    h_T[gi, slot] = g * disk_temperature(r)
                    h_ok[gi, slot] = True
                    nslot[gi] += 1

            # ---- termination ----
            cap = un > 0.5
            esc = (un < u_esc) & (wn < 0) & ~cap
            if esc.any():
                ge = idx[esc]
                pv = pn[esc] + np.arctan2(un[esc], -wn[esc])
                exit_dir[ge] = (np.cos(pv)[:, None] * cam.rc
                                + np.sin(pv)[:, None] * ehat[ge])
                status[ge] = 0
            status[idx[cap]] = 1

            u[idx], w[idx], phi[idx], f_prev[idx] = un, wn, pn, fn
            idx = idx[~(cap | esc)]

        self.status, self.exit_dir = status, exit_dir
        self.h_r, self.h_az, self.h_T, self.h_ok = h_r, h_az, h_T, h_ok

        # faint photon-ring glow for rays that skim the photon sphere
        ring = np.exp(-((b - B_CRIT - 0.15) / 0.55) ** 2)
        ring[status == 1] = 0.0
        ring[status == 2] = 1.0
        self.ring = ring

    def _make_stars(self, cell=0.016, density=0.045):
        e = self.exit_dir
        lon = np.arctan2(e[:, 1], e[:, 0])
        lat = np.arcsin(np.clip(e[:, 2], -1, 1))
        i = np.floor(lon / cell).astype(np.int64) + 100000
        j = np.floor(lat / cell).astype(np.int64) + 100000
        x = (i * 374761393 + j * 668265263) & 0xFFFFFFFF
        x = ((x ^ (x >> 13)) * 1274126177) & 0xFFFFFFFF
        x ^= x >> 16
        val = (x & 0xFFFF) / 65535.0
        star = np.where((val < density) & (self.status == 0), val / density, -1.0)
        self.star = star                                  # -1 = none, else 0..1
        self.star_phase = (x >> 8 & 0xFF) / 255.0 * 6.2832


# ----------------------------------------------------------------------------
# Lens map cache (Singularitty addition)
# ----------------------------------------------------------------------------
# Ray-tracing the lens map is the expensive part of building a Scene. The GUI
# rebuilds scenes for the same grid sizes repeatedly (the startup intro and
# every `clear` collapse), so cache maps by camera geometry. The cache is
# deliberately tiny and clears wholesale: window resizes create a handful of
# distinct sizes per session, and each map is a few MB at most.
_LENS_CACHE = {}
_LENS_CACHE_MAX = 8


def get_lens(cam, elevation_deg):
    """Return the cached LensMap for this camera geometry, tracing if needed."""
    key = (cam.nx, cam.ny, round(float(elevation_deg), 3))
    lens = _LENS_CACHE.get(key)
    if lens is None:
        if len(_LENS_CACHE) >= _LENS_CACHE_MAX:
            _LENS_CACHE.clear()
        lens = LensMap(cam)
        _LENS_CACHE[key] = lens
    return lens


# ----------------------------------------------------------------------------
# Text particles
# ----------------------------------------------------------------------------
# presence-grid geometry (polar bins covering the disk)
PR_LO, PR_HI, NR_BINS, NA_BINS = R_IN - 1.0, R_OUT + 2.0, 24, 96


def layout_text(text, nx, ny):
    width = max(10, nx - 6)
    lines = []
    for par in text.replace("\t", "    ").split("\n"):
        lines.extend(textwrap.wrap(par, width) or [""])
    base = lines[:] or [""]
    while len(lines) < ny:
        lines += [""] + base
    lines = lines[:ny]
    return [("   " + ln).ljust(nx)[:nx] for ln in lines]


class Infall:
    # tunables for the gas-like behaviour
    HALO_R0, HALO_W, HALO_OMEGA2 = 20.0, 15.0, 0.0009   # speeds up far-out text
    DRAG_R0, DRAG_W = 34.0, 14.0                        # drag switches on inside this
    GAMMA_RHO, GAMMA_Z, ETA_L = 0.05, 0.09, 0.00035     # radial, vertical, ang-mom bleed
    OMEGA_Z2 = 0.002                                    # vertical confinement (flattens the disk)
    NSUB = 4

    def __init__(self, cam, lines, speed, fps, rng, text_depth=30.0):
        self.cam, self.rng = cam, rng
        self.dt = speed / fps / self.NSUB
        ny, nx = len(lines), len(lines[0])
        rows, cols = [], []
        chars = []
        for j, ln in enumerate(lines):
            for i, ch in enumerate(ln):
                if ch != " ":
                    rows.append(j)
                    cols.append(i)
                    o = ord(ch)
                    chars.append(o if 32 < o < 127 else ord("?"))
        rows, cols = np.array(rows), np.array(cols)
        self.chars = np.array(chars, dtype=np.uint8)
        n = self.n0 = len(rows)

        u = cols * 2.0 / max(nx - 1, 1) - 1.0
        v = 1.0 - rows * 2.0 / max(ny - 1, 1)
        Ltot = cam.D + text_depth
        self.pos = (-text_depth * cam.rc
                    + (Ltot * cam.half_w * u)[:, None] * cam.right
                    + (Ltot * cam.half_h * v)[:, None] * cam.up)
        self.vel = np.zeros((n, 3))
        self.alive = np.ones(n, dtype=bool)

        # angular momentum chosen so that a particle circularises at radius r_c
        r_c = R_IN + 0.5 + (R_OUT - R_IN - 1.0) * rng.random(n) ** 0.9
        L = r_c ** 1.5 / (r_c - 2.0)
        plunge = rng.random(n) < 0.16
        L[plunge] = 1.8 + 1.6 * rng.random(plunge.sum())
        rho = np.hypot(self.pos[:, 0], self.pos[:, 1])
        vphi = L / rho
        self.vel_release = np.stack([-self.pos[:, 1] / rho * vphi,
                                     self.pos[:, 0] / rho * vphi,
                                     0.02 * rng.standard_normal(n)], axis=1)
        self.released = False
        self.presence_grid = np.zeros((NR_BINS, NA_BINS))

    def release(self):
        self.vel = self.vel_release.copy()
        self.released = True

    # -- dynamics ------------------------------------------------------------
    def advance(self, mass=1.0):
        if not self.released:
            return
        dt = self.dt
        pos, vel = self.pos, self.vel
        for _ in range(self.NSUB):
            r = np.sqrt((pos * pos).sum(axis=1))
            d = np.maximum(r - R_HORIZON, 0.35)
            acc = -(mass / (d * d * r))[:, None] * pos
            h = np.clip((r - self.HALO_R0) / self.HALO_W, 0, 1)
            acc -= (self.HALO_OMEGA2 * h * h)[:, None] * pos
            vel += acc * dt

            f = np.clip((self.DRAG_R0 - r) / self.DRAG_W, 0, 1)
            x, y = pos[:, 0], pos[:, 1]
            rho = np.hypot(x, y) + 1e-9
            vrho = (vel[:, 0] * x + vel[:, 1] * y) / rho
            vphi = (-vel[:, 0] * y + vel[:, 1] * x) / rho
            dvr = self.GAMMA_RHO * f * vrho * dt
            fi = np.clip((R_OUT + 12.0 - rho) / 6.0, 0, 1)
            dvp = self.ETA_L * fi * vphi * dt
            vel[:, 0] += -dvr * x / rho - dvp * (-y / rho)
            vel[:, 1] += -dvr * y / rho - dvp * (x / rho)
            vel[:, 2] += (-self.OMEGA_Z2 * pos[:, 2] - self.GAMMA_Z * vel[:, 2]) * f * dt

            pos += vel * dt
        r = np.sqrt((pos * pos).sum(axis=1))
        dead = r < 2.15
        if dead.any():
            keep = ~dead
            self.pos, self.vel = pos[keep], vel[keep]
            self.chars = self.chars[keep]
            self.vel_release = self.vel_release[keep]

    @property
    def count(self):
        return len(self.chars)

    # -- disk presence field -------------------------------------------------
    def presence(self):
        p = self.pos
        rho = np.hypot(p[:, 0], p[:, 1])
        m = (np.abs(p[:, 2]) < 3.5) & (rho > PR_LO) & (rho < PR_HI)
        grid = np.zeros((NR_BINS, NA_BINS))
        if m.any():
            ir = ((rho[m] - PR_LO) / (PR_HI - PR_LO) * NR_BINS).astype(int)
            ia = ((np.arctan2(p[m, 1], p[m, 0]) + np.pi) / (2 * np.pi) * NA_BINS).astype(int) % NA_BINS
            cnt = np.bincount(ir * NA_BINS + ia, minlength=NR_BINS * NA_BINS)
            grid = cnt.reshape(NR_BINS, NA_BINS).astype(float)
            ker = np.array([1, 2, 3, 2, 1], dtype=float)
            ker /= ker.sum()
            grid = sum(k * np.roll(grid, s, axis=1) for s, k in zip(range(-2, 3), ker))
            pad = np.pad(grid, ((1, 1), (0, 0)), mode="edge")
            grid = 0.25 * pad[:-2] + 0.5 * pad[1:-1] + 0.25 * pad[2:]
            rmid = PR_LO + (np.arange(NR_BINS) + 0.5) * (PR_HI - PR_LO) / NR_BINS
            area = rmid * ((PR_HI - PR_LO) / NR_BINS) * (2 * np.pi / NA_BINS)
            ref = 0.22 * self.n0 / (np.pi * (R_OUT ** 2 - R_IN ** 2))
            grid = np.clip(grid / area[:, None] / ref, 0, 1) ** 0.8
        return grid


# ----------------------------------------------------------------------------
# Scene: lens map + particles + compositing
# ----------------------------------------------------------------------------
class Scene:
    def __init__(self, nx, ny, args, text, lens=None):
        self.args = args
        self.nx, self.ny = nx, ny
        self.cam = Camera(nx, ny, args.elevation)
        # Singularitty: reuse a cached lens map when the caller has one
        # (see get_lens); trace a fresh map otherwise.
        self.lens = lens if lens is not None else LensMap(self.cam)
        self.rng = np.random.default_rng(args.seed)
        self.text = text
        self.reset()

    def reset(self):
        self.frame = 0
        self.t_end = None
        self.pgrid = np.zeros((NR_BINS, NA_BINS))
        self.sim = None
        if self.text is not None:
            lines = layout_text(self.text, self.nx, self.ny)
            self.sim = Infall(self.cam, lines, self.args.speed, self.args.fps, self.rng)

    # ---- timeline ----------------------------------------------------------
    def mass(self, t):
        if self.sim is None:
            return 1.0
        a = self.args
        return float(smoothstep((t - a.intro) / a.grow))

    # ---- disk shading ------------------------------------------------------
    def shade_disk(self, t_sim, pgrid):
        lm = self.lens
        n = self.nx * self.ny
        rgb = np.zeros((n, 3))
        trans = np.ones(n)
        for k in range(N_SLOTS):
            ok = lm.h_ok[:, k]
            if not ok.any():
                continue
            ii = np.flatnonzero(ok)
            r, az, T = lm.h_r[ii, k], lm.h_az[ii, k], lm.h_T[ii, k]
            azp = az - disk_omega(r) * t_sim
            lr = np.log(r)
            turb = (0.78 + 0.13 * np.sin(2 * azp + 3.1 * lr)
                    + 0.09 * np.sin(5 * azp - 2.3 * lr + 1.7))
            if pgrid is None:
                m = 1.0
            else:
                ir = np.clip(((r - PR_LO) / (PR_HI - PR_LO) * NR_BINS).astype(int), 0, NR_BINS - 1)
                ia = ((az + np.pi) / (2 * np.pi) * NA_BINS).astype(int) % NA_BINS
                m = pgrid[ir, ia]
            I = (T ** 4) * turb * m * (R_IN / r) ** 0.6
            a = 0.92 * m
            rgb[ii] += (trans[ii] * a * I)[:, None] * bb_color(T) * 1.7
            trans[ii] *= 1.0 - a
        return rgb

    # ---- particles through a point-mass lens ----------------------------------
    def project(self, pos, mass):
        cam = self.cam
        s = pos @ cam.rc
        xs, ys = pos @ cam.right, pos @ cam.up
        dz = cam.D - s
        rho = np.hypot(xs, ys) + 1e-9
        ang = np.arctan2(rho, dz)
        dx, dy = xs / rho, ys / rho
        behind = (s < 0) & (mass > 1e-3)
        dls = np.maximum(-s, 0.0)
        te2 = 4.0 * mass * dls / (cam.D * (cam.D + dls))
        sq = np.sqrt(ang ** 2 + 4.0 * te2)
        th1 = np.where(behind, 0.5 * (ang + sq), ang)
        th2 = 0.5 * (ang - sq)
        shadow = B_CRIT * mass * 1.03

        def uv(th):
            t = np.tan(np.clip(th, -1.2, 1.2))
            return t * dx / cam.half_w, t * dy / cam.half_h

        u1, v1 = uv(th1)
        vis1 = np.abs(th1) * cam.D > shadow
        u2, v2 = uv(th2)
        vis2 = behind & (np.abs(th2) * cam.D > shadow)
        return (u1, v1, vis1), (u2, v2, vis2), dz

    def draw_particles(self, chars, cols, t_sim):
        sim, cam = self.sim, self.cam
        if sim is None or sim.count == 0:
            return
        mass = self.cur_mass
        pos = sim.pos
        (u1, v1, vis1), (u2, v2, vis2), dz = self.project(pos, mass)
        r = np.sqrt((pos * pos).sum(axis=1))

        heat = np.clip((26.0 - r) / 19.0, 0, 1) ** 1.2
        fade = np.clip((r - 2.2) / 3.0, 0, 1) ** 0.5
        base = np.array([210.0, 210.0, 220.0])
        col = base[None, :] * (1 - heat[:, None]) + bb_color(0.45 + 0.7 * heat) * 255.0 * heat[:, None]
        col *= (0.75 + 0.25 * heat)[:, None] * fade[:, None]

        # inner-disk matter smears into streaks instead of legible letters
        vx, vy = sim.vel @ cam.right, sim.vel @ cam.up
        theta = np.mod(np.arctan2(vy, vx), np.pi)
        streak = np.array([ord("-"), ord("/"), ord("|"), ord("\\")], dtype=np.uint8)
        sidx = (np.rint(theta / (np.pi / 4)).astype(int)) % 4
        ch = np.where((r < 8.5) & (sim.released), streak[sidx], sim.chars)

        U = np.concatenate([u1, u2])
        V = np.concatenate([v1, v2])
        vis = np.concatenate([vis1, vis2])
        depth = np.concatenate([dz, dz])
        C = np.concatenate([col, col * 0.55])
        CH = np.concatenate([ch, ch])
        ci, ri = cam.to_cell(U, V)
        vis &= (ci >= 0) & (ci < self.nx) & (ri >= 0) & (ri < self.ny)
        if not vis.any():
            return
        sel = np.flatnonzero(vis)
        sel = sel[np.argsort(-depth[sel])]            # far first, near overwrites
        chars[ri[sel], ci[sel]] = CH[sel]
        cols[ri[sel], ci[sel]] = C[sel]

    # ---- one frame -------------------------------------------------------------
    def step(self):
        a = self.args
        t = self.frame / a.fps
        mass = self.cur_mass = self.mass(t)
        sim = self.sim
        t_sim = t * a.speed

        if sim is not None:
            if not sim.released and t >= a.intro + a.grow:
                sim.release()
                self.t_release = t
            sim.advance(mass)
            # smoothed disk-presence field
            self.pgrid = 0.85 * self.pgrid + 0.15 * sim.presence()
            pgrid = self.pgrid
            if sim.released and sim.count < 0.02 * sim.n0 and self.t_end is None:
                self.t_end = t
        else:
            pgrid = None

        nx, ny = self.nx, self.ny
        lm = self.lens
        n = nx * ny

        rgb = self.shade_disk(t_sim, pgrid)
        ring = lm.ring[:, None] * np.array([1.0, 0.82, 0.55])[None, :] * 0.22 * mass
        rgb = rgb + ring

        # bloom (separable 5-tap blur), kept out of the shadow
        img = rgb.reshape(ny, nx, 3)
        k = np.array([1, 4, 6, 4, 1], dtype=float) / 16.0
        pad = np.pad(img, ((2, 2), (0, 0), (0, 0)), mode="edge")
        bl = sum(k[i] * pad[i:i + ny] for i in range(5))
        pad = np.pad(bl, ((0, 0), (2, 2), (0, 0)), mode="edge")
        bl = sum(k[i] * pad[:, i:i + nx] for i in range(5))
        shadow_mask = (lm.status == 1).reshape(ny, nx)[..., None]
        img = img + 0.45 * bl * (~shadow_mask)

        # tone map (per channel, so bright areas desaturate to white)
        lin = 1.0 - np.exp(-1.5 * img)
        lum = lin.max(axis=2)

        # star field (fades in as the hole forms, hidden where the disk glows)
        stars = lm.star.reshape(ny, nx)
        twinkle = 0.75 + 0.25 * np.sin(t * 2.3 + lm.star_phase.reshape(ny, nx))
        star_on = (stars >= 0) & (lum < 0.03) & (not a.no_stars)
        star_amt = np.where(star_on, (0.35 + 0.65 * stars) * twinkle, 0.0) * smoothstep(mass * 1.5) ** 2

        # char + colour for the glow layer
        li = np.clip((lum ** 0.85 * len(RAMP)).astype(np.int32), 0, len(RAMP) - 1)
        chars = RAMP_CODES[li].copy()
        hue = lin / np.maximum(lum, 1e-6)[..., None]
        shown = 0.30 + 0.70 * lum ** 0.6
        cols = hue * shown[..., None] * 255.0
        cols[li == 0] = 0.0

        # stars
        s_i = star_amt > 0.2
        s_char = np.where(star_amt > 0.65, ord("*"), np.where(star_amt > 0.4, ord("+"), ord(".")))
        chars = np.where(s_i, s_char, chars).astype(np.uint8)
        cols = np.where(s_i[..., None], (star_amt * 150.0 + 40.0)[..., None]
                        * np.array([0.8, 0.88, 1.0]), cols)

        # text particles on top
        self.draw_particles(chars, cols, t_sim)

        self.frame += 1
        return chars, np.clip(cols, 0, 255).astype(np.uint8)

    @property
    def finished(self):
        return (self.t_end is not None) and (self.frame / self.args.fps - self.t_end > self.args.linger)


# ----------------------------------------------------------------------------
# Terminal output
# ----------------------------------------------------------------------------
def to_256(c):
    """(…,3) uint8 -> xterm-256 colour index (6x6x6 cube + grey ramp)."""
    c = c.astype(np.int32)
    q = np.rint(c / 255.0 * 5).astype(np.int32)
    cube = 16 + 36 * q[..., 0] + 6 * q[..., 1] + q[..., 2]
    grey = np.rint((c.mean(axis=-1) - 8) / 247.0 * 23).astype(np.int32)
    is_grey = (c.max(axis=-1) - c.min(axis=-1)) < 14
    return np.where(is_grey, 232 + np.clip(grey, 0, 23), cube)


def build_frame(chars, cols, mode):
    ny, nx = chars.shape
    if mode == "none":
        return "\n".join(r.tobytes().decode("ascii") for r in chars)
    if mode == "truecolor":
        q = (cols >> 3) << 3
        key = ((q[..., 0].astype(np.int64) << 16) | (q[..., 1].astype(np.int64) << 8)
               | q[..., 2].astype(np.int64))
    else:
        key = to_256(cols).astype(np.int64)
    out = []
    ch_l, key_l = chars.tolist(), key.tolist()
    for j in range(ny):
        parts, last = [], None
        for c, k in zip(ch_l[j], key_l[j]):
            if c == 32:
                parts.append(" ")
                continue
            if k != last:
                if mode == "truecolor":
                    parts.append(f"\033[38;2;{k >> 16 & 255};{k >> 8 & 255};{k & 255}m")
                else:
                    parts.append(f"\033[38;5;{k}m")
                last = k
            parts.append(chr(c))
        parts.append("\033[0m")
        out.append("".join(parts))
    return "\n".join(out)


def clamp_size(text):
    try:
        w, h = (int(x) for x in text.lower().split("x"))
    except ValueError:
        raise argparse.ArgumentTypeError("size must be WxH, e.g. 120x40")
    return (max(20, min(w, 220)), max(8, min(h, 90)))


def read_text(path):
    if path == "-":
        return sys.stdin.read()
    with open(path, "r", errors="replace") as fh:
        return fh.read()


def term_grid(args):
    if args.size is not None:
        return args.size
    cols, rows = shutil.get_terminal_size((120, 41))
    return max(40, min(cols, 200)), max(12, min(rows - 1, 70))


def main():
    ap = argparse.ArgumentParser(description="Text falls into an ASCII black hole")
    ap.add_argument("--text", metavar="FILE", help="text to feed the hole ('-' = stdin)")
    ap.add_argument("--no-text", action="store_true", help="just the black hole and disk")
    ap.add_argument("--mono", action="store_true", help="no color")
    ap.add_argument("--color", choices=["auto", "truecolor", "256", "none"], default="auto")
    ap.add_argument("--fps", type=float, default=DEFAULT_FPS)
    ap.add_argument("--frames", type=int, default=0, help="render N frames then exit")
    ap.add_argument("--size", type=clamp_size, default=None, help="grid WxH (default: fit terminal)")
    ap.add_argument("--elevation", type=float, default=DEFAULT_ELEVATION,
                    help="camera degrees above the disk plane (default %(default)s)")
    ap.add_argument("--speed", type=float, default=12.0, help="simulation time scale (default %(default)s)")
    ap.add_argument("--intro", type=float, default=1.5, help="seconds of static text first")
    ap.add_argument("--grow", type=float, default=4.0, help="seconds for the hole to form")
    ap.add_argument("--linger", type=float, default=6.0, help="seconds to linger when all text is gone")
    ap.add_argument("--once", action="store_true", help="do not restart when finished")
    ap.add_argument("--no-stars", action="store_true")
    ap.add_argument("--seed", type=int, default=1)
    args = ap.parse_args()

    tty = sys.stdout.isatty()
    if args.mono:
        mode = "none"
    elif args.color != "auto":
        mode = args.color
    elif not tty:
        mode = "none"
    else:
        mode = "truecolor" if os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit") else "256"

    text = None
    if not args.no_text:
        text = read_text(args.text) if args.text else DEFAULT_TEXT

    nx, ny = term_grid(args)
    if tty:
        sys.stderr.write("computing lens map...\r")
    scene = Scene(nx, ny, args, text)

    out = sys.stdout
    if tty:
        out.write("\033[?1049h\033[?25l\033[2J")
    try:
        while True:
            t0 = time.perf_counter()
            if args.size is None and term_grid(args) != (scene.nx, scene.ny):
                nx, ny = term_grid(args)
                scene = Scene(nx, ny, args, text)
                if tty:
                    out.write("\033[2J")
            chars, cols = scene.step()
            if tty:
                out.write("\033[H" + build_frame(chars, cols, mode))
                out.flush()
            if args.frames and scene.frame >= args.frames:
                if not tty:
                    out.write(build_frame(chars, cols, "none") + "\n")
                break
            if scene.finished:
                if args.once:
                    break
                scene.reset()
            delay = 1.0 / args.fps - (time.perf_counter() - t0)
            if tty and delay > 0:
                time.sleep(delay)
    except KeyboardInterrupt:
        pass
    finally:
        if tty:
            out.write("\033[0m\033[?25h\033[?1049l")
            out.flush()


if __name__ == "__main__":
    main()
