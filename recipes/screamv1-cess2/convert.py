#!/usr/bin/env python3
"""SCREAMv1 Cess2 (EAMxx, ne1024pg2 and ne120pg2) to HEALPix Zarr v3 (km-scale/data-forge#15).

One store, one zarr datatree (``xr.open_datatree``), Waterpark layout and metadata::

    screamv1-cess2-wp1.zarr/
      1hr/point/level_10 ... level_00    1hi stream (ne1024)
      3hr/point/level_10 ... level_00    3hi stream (ne1024), the hourly fields every 3 h,
                                         ne120 fields not in 3hi (pressure levels; levels 8 ... 0)

Nested HEALPix on WGS 84, conservative remapping (grid-doctor), coarser levels as the mean
of 4 children, float32, chunks of 16 time steps x 4**8 cells, shards up to 32 MiB.
The attributes of the root, every group and every level come from ``recipe.yaml``
(``attributes``, ``facets``, ``store``), so a reader of one level finds the licence,
the source and the search facets.

Sample, in one process::

    pixi run convert <folder of EAMxx files> <folder of SCRIP files> <output store>

Full simulation, as a Slurm workflow (reflow; one array element per 16 time steps)::

    pixi run submit --run-dir RUNS --source DIR --grids DIR --work DIR --target STORE
    python convert.py status <run-id> --run-dir RUNS
    python convert.py retry <run-id> --run-dir RUNS --task write

The workflow has five steps; ``convert`` runs the same steps one after the other::

    index ──┐
            ├──> plan ──> write (array) ──> check
    weights ┘

Start with ``--days 2`` (or ``--coarser 4`` for coarser levels) to check a small piece.
Submitting again with the same options continues where a run stopped.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import warnings
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Final, Literal, NamedTuple

import dask
import dask.array
import grid_doctor as gd
import netCDF4
import numpy as np
import xarray as xr
import yaml
import zarr
from grid_doctor.io import StoreExistsError
from reflow import Param, Result, Workflow
from scipy.spatial import cKDTree  # type: ignore[import-untyped]

logger = logging.getLogger("screamv1-cess2")

HERE = Path(__file__).resolve().parent
RECIPE: dict[str, Any] = yaml.safe_load((HERE / "recipe.yaml").read_text())

# =======================================================================================
# Settings
# =======================================================================================

METHOD: Final[Literal["conservative"]] = "conservative"
ELLIPSOID: Final[Literal["WGS84"]] = "WGS84"
BackendName = Literal["numba", "cupy"]
OFFLINE_CELLS = 100_000  # grids larger than this: weights with ESMF_RegridWeightGen under MPI


class Stream(NamedTuple):
    """One output stream of the model: its files, grid and finest HEALPix level.

    Examples
    --------
    >>> STREAMS["ne120"].max_level, STREAMS["1hi"].grid
    (8, 'ne1024pg2_scrip_20221011.nc')
    """

    pattern: str
    grid: str  # SCRIP file name in --grids
    max_level: int


STREAMS = {
    "1hi": Stream("1hi.INSTANT.nhours_x1.*.nc", "ne1024pg2_scrip_20221011.nc", 10),
    "3hi": Stream("3hi.INSTANT.nhours_x3.*.nc", "ne1024pg2_scrip_20221011.nc", 10),
    "ne120": Stream("3hi_ne120pg2_dyamond3.INSTANT.nhours_x3.*.nc", "ne120pg2_scrip_20221012.nc", 8),
}


class Group(NamedTuple):
    """One pyramid: its streams (the first sets the time axis), steps per day, ISO step, level type.

    Examples
    --------
    >>> GROUPS["3hr/point"].streams, GROUPS["3hr/point"].resolution
    (('3hi', 'ne120', '1hi'), 'PT3H')
    """

    streams: tuple[str, ...]
    per_day: int
    resolution: str
    level_type: str | list[str]


GROUPS = {
    "1hr/point": Group(("1hi",), 24, "PT1H", "2d"),
    "3hr/point": Group(("3hi", "ne120", "1hi"), 8, "PT3H", ["2d", "pl"]),
}
CELL_METHODS = "time: point area: mean"  # all streams are instantaneous (agreed in the issue)

# Chunks: 16 time steps x 4**8 cells x 1 pressure level in float32 = 4 MiB. Shards grow from
# the chunk along the cells (powers of 2 that divide the level) up to --shard-mib.
CHUNK_TIME = 16
CHUNK_CELL = 4**8
SHARD_MIB = 32
BYTES = 4
LEVEL_NAME = "level_{level:02d}"

VERSION_POLICY = (
    "Tooling version wpN (store name suffix -wpN): any change by the conversion to data "
    "already written (values, compression, layout, metadata) gives wpN+1 under a new store "
    "name; appending time steps keeps it; a published store is never changed in place."
)

# Batch resources per step: adjust them to your machine. The weights step runs ESMF with as
# many MPI processes as it has CPUs; the write step uses its CPUs as dask threads.
RESOURCES: dict[str, dict[str, Any]] = {
    "index": {"cpus": 4, "mem": "16G", "time": "01:00:00"},
    "weights": {"cpus": 32, "mem": "200G", "time": "04:00:00"},
    "plan": {"cpus": 8, "mem": "64G", "time": "01:00:00"},
    "write": {"cpus": 32, "mem": "200G", "time": "01:00:00", "array_parallelism": 32},
    "check": {"cpus": 8, "mem": "64G", "time": "00:30:00"},
}

# =======================================================================================
# Variable names
#
# EAMxx name -> output name, factor, units, CF standard_name and long_name: names of the
# hk27 data request, CMIP6 otherwise; fields without a match keep their EAMxx name. The
# EAMxx name is kept in ``original_name``. Agreed with the producers in the issue: all
# streams are instantaneous; qv and qv_2m are specific humidity; precipitation in
# kg m-2 s-1 (ice as liquid-water equivalent), fractions in %; level 10 for ne1024;
# p_mid and the PBL budgets are dropped.
# =======================================================================================

RHO_WATER = 1000.0  # kg m-3: precipitation in m/s to kg m-2 s-1


class Out(NamedTuple):
    """An output variable: name, factor on the EAMxx values, units, standard_name, long_name.

    Examples
    --------
    >>> RENAME["qv"].name, SPLIT["surf_mom_flux"][1][1].factor
    ('hus', -1)
    """

    name: str
    factor: float
    units: str
    standard_name: str | None
    long_name: str


W = "W m-2"
RENAME: dict[str, Out] = {
    "precip_total_surf_mass_flux": Out("pr", RHO_WATER, "kg m-2 s-1", "precipitation_flux", "Precipitation"),
    "precip_liq_surf_mass_flux": Out("prra", RHO_WATER, "kg m-2 s-1", "rainfall_flux", "Rainfall Flux"),
    "precip_ice_surf_mass_flux": Out("prsn", RHO_WATER, "kg m-2 s-1", "snowfall_flux", "Snowfall Flux"),
    "LW_flux_up_at_model_top": Out(
        "rlut", 1, W, "toa_outgoing_longwave_flux", "TOA Outgoing Longwave Radiation"
    ),
    "LW_clrsky_flux_up_at_model_top": Out(
        "rlutcs",
        1,
        W,
        "toa_outgoing_longwave_flux_assuming_clear_sky",
        "TOA Outgoing Clear-Sky Longwave Radiation",
    ),
    "SW_flux_up_at_model_top": Out(
        "rsut", 1, W, "toa_outgoing_shortwave_flux", "TOA Outgoing Shortwave Radiation"
    ),
    "SW_clrsky_flux_up_at_model_top": Out(
        "rsutcs",
        1,
        W,
        "toa_outgoing_shortwave_flux_assuming_clear_sky",
        "TOA Outgoing Clear-Sky Shortwave Radiation",
    ),
    "SW_flux_dn_at_model_top": Out(
        "rsdt", 1, W, "toa_incoming_shortwave_flux", "TOA Incident Shortwave Radiation"
    ),
    "SW_flux_dn_at_model_bot": Out(
        "rsds", 1, W, "surface_downwelling_shortwave_flux_in_air", "Surface Downwelling Shortwave Radiation"
    ),
    "SW_flux_up_at_model_bot": Out(
        "rsus", 1, W, "surface_upwelling_shortwave_flux_in_air", "Surface Upwelling Shortwave Radiation"
    ),
    "LW_flux_dn_at_model_bot": Out(
        "rlds", 1, W, "surface_downwelling_longwave_flux_in_air", "Surface Downwelling Longwave Radiation"
    ),
    "LW_flux_up_at_model_bot": Out(
        "rlus", 1, W, "surface_upwelling_longwave_flux_in_air", "Surface Upwelling Longwave Radiation"
    ),
    "SW_clrsky_flux_dn_at_model_bot": Out(
        "rsdscs",
        1,
        W,
        "surface_downwelling_shortwave_flux_in_air_assuming_clear_sky",
        "Surface Downwelling Clear-Sky Shortwave Radiation",
    ),
    "SW_clrsky_flux_up_at_model_bot": Out(
        "rsuscs",
        1,
        W,
        "surface_upwelling_shortwave_flux_in_air_assuming_clear_sky",
        "Surface Upwelling Clear-Sky Shortwave Radiation",
    ),
    "LW_clrsky_flux_dn_at_model_bot": Out(
        "rldscs",
        1,
        W,
        "surface_downwelling_longwave_flux_in_air_assuming_clear_sky",
        "Surface Downwelling Clear-Sky Longwave Radiation",
    ),
    "SeaLevelPressure": Out("pres_msl", 1, "Pa", "air_pressure_at_mean_sea_level", "Sea Level Pressure"),
    "ps": Out("ps", 1, "Pa", "surface_air_pressure", "Surface Air Pressure"),
    "p_int_at_model_bot": Out("ps", 1, "Pa", "surface_air_pressure", "Surface Air Pressure"),
    "T_2m": Out("tas", 1, "K", "air_temperature", "Near-Surface Air Temperature"),
    "qv_2m": Out("huss", 1, "1", "specific_humidity", "Near-Surface Specific Humidity"),
    "RelativeHumidity_at_2m_above_surface": Out(
        "hurs", 100, "%", "relative_humidity", "Near-Surface Relative Humidity"
    ),
    "surf_radiative_T": Out("ts", 1, "K", "surface_temperature", "Surface Temperature"),
    "U_at_10m_above_surface": Out("uas", 1, "m s-1", "eastward_wind", "Eastward Near-Surface Wind"),
    "V_at_10m_above_surface": Out("vas", 1, "m s-1", "northward_wind", "Northward Near-Surface Wind"),
    "wind_speed_10m": Out("sfcWind", 1, "m s-1", "wind_speed", "Near-Surface Wind Speed"),
    "U_at_100m_above_surface": Out("ua100m", 1, "m s-1", "eastward_wind", "Eastward Wind at 100 m"),
    "V_at_100m_above_surface": Out("va100m", 1, "m s-1", "northward_wind", "Northward Wind at 100 m"),
    "surf_sens_flux": Out(
        "hfss", 1, W, "surface_upward_sensible_heat_flux", "Surface Upward Sensible Heat Flux"
    ),
    "surface_upward_latent_heat_flux": Out(
        "hfls", 1, W, "surface_upward_latent_heat_flux", "Surface Upward Latent Heat Flux"
    ),
    "surf_evap": Out(
        "evspsbl",
        1,
        "kg m-2 s-1",
        "water_evapotranspiration_flux",
        "Evaporation Including Sublimation and Transpiration",
    ),
    "VapWaterPath": Out("prw", 1, "kg m-2", "atmosphere_mass_content_of_water_vapor", "Water Vapor Path"),
    "LiqWaterPath": Out(
        "cllvi", 1, "kg m-2", "atmosphere_mass_content_of_cloud_liquid_water", "Liquid Water Path"
    ),
    "IceWaterPath": Out("clivi", 1, "kg m-2", "atmosphere_mass_content_of_cloud_ice", "Ice Water Path"),
    "RainWaterPath": Out("qrvi", 1, "kg m-2", None, "Rain Water Path"),
    "ZonalVapFlux": Out("intuaw", 1, "kg m-1 s-1", None, "Vertically Integrated Eastward Moisture Transport"),
    "MeridionalVapFlux": Out(
        "intvaw", 1, "kg m-1 s-1", None, "Vertically Integrated Northward Moisture Transport"
    ),
    "z_mid_at_200hPa": Out("zg200", 1, "m", "geopotential_height", "Geopotential Height at 200 hPa"),
    "z_mid_at_300hPa": Out("zg300", 1, "m", "geopotential_height", "Geopotential Height at 300 hPa"),
    "z_mid_at_500hPa": Out("zg500", 1, "m", "geopotential_height", "Geopotential Height at 500 hPa"),
    "omega_at_500hPa": Out(
        "wap500", 1, "Pa s-1", "lagrangian_tendency_of_air_pressure", "Omega (=dp/dt) at 500 hPa"
    ),
    "omega_at_850hPa": Out(
        "wap850", 1, "Pa s-1", "lagrangian_tendency_of_air_pressure", "Omega (=dp/dt) at 850 hPa"
    ),
    "landfrac": Out("sftlf", 100, "%", "land_area_fraction", "Percentage of the Grid Cell Occupied by Land"),
    "ocnfrac": Out("sftof", 100, "%", "sea_area_fraction", "Sea Area Percentage"),
    # pressure levels (ne120)
    "T_mid": Out("ta", 1, "K", "air_temperature", "Air Temperature"),
    "qv": Out("hus", 1, "1", "specific_humidity", "Specific Humidity"),
    "RelativeHumidity": Out("hur", 100, "%", "relative_humidity", "Relative Humidity"),
    "qc": Out(
        "clw", 1, "1", "mass_fraction_of_cloud_liquid_water_in_air", "Mass Fraction of Cloud Liquid Water"
    ),
    "qi": Out("cli", 1, "1", "mass_fraction_of_cloud_ice_in_air", "Mass Fraction of Cloud Ice"),
    "cldfrac_tot_for_analysis": Out(
        "cl", 100, "%", "cloud_area_fraction_in_atmosphere_layer", "Percentage Cloud Cover"
    ),
    "omega": Out("wap", 1, "Pa s-1", "lagrangian_tendency_of_air_pressure", "Omega (=dp/dt)"),
    "U": Out("ua", 1, "m s-1", "eastward_wind", "Eastward Wind"),
    "V": Out("va", 1, "m s-1", "northward_wind", "Northward Wind"),
    "z_mid": Out("zg", 1, "m", "geopotential_height", "Geopotential Height"),
    # No CMIP name: the EAMxx name stays, units and long_name are made consistent.
    "wind_speed_at_100m_above_surface": Out("sfcWind100m", 1, "m s-1", "wind_speed", "Wind Speed at 100 m"),
    "LongwaveCloudForcing": Out(
        "LongwaveCloudForcing",
        1,
        W,
        "toa_longwave_cloud_radiative_effect",
        "TOA Longwave Cloud Radiative Effect",
    ),
    "ShortwaveCloudForcing": Out(
        "ShortwaveCloudForcing",
        1,
        W,
        "toa_shortwave_cloud_radiative_effect",
        "TOA Shortwave Cloud Radiative Effect",
    ),
    "SW_clrsky_flux_dn_at_model_top": Out(
        "SW_clrsky_flux_dn_at_model_top", 1, W, None, "TOA Incident Clear-Sky Shortwave Radiation"
    ),
    "RimeWaterPath": Out("RimeWaterPath", 1, "kg m-2", None, "Rime Water Path"),
    "qr": Out("qr", 1, "kg kg-1", None, "Rain Mass Mixing Ratio"),
    "qm": Out("qm", 1, "kg kg-1", None, "Rime Ice Mass Mixing Ratio"),
    "omega_at_2500m_above_surface": Out(
        "omega_at_2500m_above_surface",
        1,
        "Pa s-1",
        "lagrangian_tendency_of_air_pressure",
        "Omega (=dp/dt) at 2500 m above Surface",
    ),
    "omega_at_5000m_above_surface": Out(
        "omega_at_5000m_above_surface",
        1,
        "Pa s-1",
        "lagrangian_tendency_of_air_pressure",
        "Omega (=dp/dt) at 5000 m above Surface",
    ),
    "omega_at_7500m_above_surface": Out(
        "omega_at_7500m_above_surface",
        1,
        "Pa s-1",
        "lagrangian_tendency_of_air_pressure",
        "Omega (=dp/dt) at 7500 m above Surface",
    ),
    "T_mid_at_cldtop": Out(
        "T_mid_at_cldtop", 1, "K", "air_temperature_at_cloud_top", "Air Temperature at Cloud Top"
    ),
    "p_mid_at_cldtop": Out(
        "p_mid_at_cldtop", 1, "Pa", "air_pressure_at_cloud_top", "Air Pressure at Cloud Top"
    ),
    "cldfrac_tot_at_cldtop": Out(
        "cldfrac_tot_at_cldtop", 100, "%", "cloud_area_fraction", "Total Cloud Area Percentage at Cloud Top"
    ),
    "cldfrac_ice_at_cldtop": Out(
        "cldfrac_ice_at_cldtop", 100, "%", "ice_cloud_area_fraction", "Ice Cloud Area Percentage at Cloud Top"
    ),
    "cldfrac_liq_at_cldtop": Out(
        "cldfrac_liq_at_cldtop",
        100,
        "%",
        "liquid_water_cloud_area_fraction",
        "Liquid Cloud Area Percentage at Cloud Top",
    ),
    "cdnc_at_cldtop": Out(
        "cdnc_at_cldtop",
        1,
        "m-3",
        "number_concentration_of_cloud_liquid_water_particles_in_air_at_liquid_water_cloud_top",
        "Cloud Droplet Number Concentration at Cloud Top",
    ),
    "eff_radius_qc_at_cldtop": Out(
        "eff_radius_qc_at_cldtop",
        1,
        "um",
        "effective_radius_of_cloud_liquid_water_particles_at_liquid_water_cloud_top",
        "Cloud Droplet Effective Radius at Cloud Top",
    ),
    "eff_radius_qi_at_cldtop": Out(
        "eff_radius_qi_at_cldtop", 1, "um", None, "Ice Effective Radius at Cloud Top"
    ),
    "diag_equiv_reflectivity_vert_max": Out(
        "diag_equiv_reflectivity_vert_max", 1, "dBZ", None, "Column Maximum Equivalent Radar Reflectivity"
    ),
}

# Fields with a component dimension, one variable per component. surf_mom_flux is positive
# upward, first component zonal, second meridional (confirmed by the producers); CMIP's
# tauu/tauv are positive downward, hence the factor -1.
SPLIT: dict[str, tuple[str, tuple[Out, ...]]] = {
    "surf_mom_flux": (
        "dim2",
        (
            Out(
                "tauu",
                -1,
                "N m-2",
                "surface_downward_eastward_stress",
                "Surface Downward Eastward Wind Stress",
            ),
            Out(
                "tauv",
                -1,
                "N m-2",
                "surface_downward_northward_stress",
                "Surface Downward Northward Wind Stress",
            ),
        ),
    ),
}

# Fields in decibels are averaged as linear values (remapping and coarsening take area
# means; a mean of logarithms is not the logarithm of the mean): linear Z before
# remapping, dBZ again on every level. The files say units "1"; the producers confirmed dBZ.
DECIBEL = {"diag_equiv_reflectivity_vert_max"}

# Not converted: p_mid equals the pressure level, the PBL budgets aren't requested.
DROP = re.compile(r"^(p_mid|PBLEntrainmentBudget.*)$")

# =======================================================================================
# Metadata (Waterpark conventions)
# =======================================================================================


def group_facets(group: str) -> dict[str, Any]:
    """Facets of a frequency group (``1hr``) or a pyramid (``1hr/point``), CMIP6 style.

    Examples
    --------
    >>> group_facets("1hr/point")["frequency"], group_facets("3hr/point")["level_type"]
    ('1hrPt', ['2d', 'pl'])
    >>> sorted(group_facets("1hr"))
    ['cmor_table', 'frequency', 'time_frequency', 'time_resolution']
    """
    freq = group.split("/", maxsplit=1)[0]
    cfg = next(g for name, g in GROUPS.items() if name.split("/")[0] == freq)
    cmor = f"{freq}Pt"
    out: dict[str, Any] = {
        "frequency": cmor,
        "time_frequency": cmor,
        "cmor_table": cmor,
        "time_resolution": cfg.resolution,
    }
    if "/" in group:
        out |= {"time_aggregation": "inst", "level_type": cfg.level_type, "cell_methods": CELL_METHODS}
    return out


def store_attrs(group: str | None = None, level: int | None = None) -> dict[str, Any]:
    """Attributes of the root (no *group*), a group or one level, from ``recipe.yaml``.

    Every level carries the whole set (licence, source, facets), so an indexer or a reader
    that opens a single level finds everything it needs.

    Examples
    --------
    >>> root = store_attrs()
    >>> root["license"], root["project"], root["version"], "frequency" in root
    ('CC-BY-4.0', 'global-hackathon-27', 'wp1', False)
    >>> level = store_attrs("1hr/point", 10)
    >>> level["grid_id"], level["time_aggregation"], level["bbox"]
    ('healpix_l10', 'inst', [0.0, 360.0, -90.0, 90.0])
    """
    attrs: dict[str, Any] = dict(RECIPE["attributes"])
    attrs |= dict(RECIPE["facets"])
    attrs["bbox"] = [float(v) for v in attrs["bbox"]]
    attrs |= {"version": RECIPE["store"]["version"], "version_policy": VERSION_POLICY}
    if group is not None:
        attrs |= group_facets(group)
    if level is not None:
        attrs["grid_id"] = f"healpix_l{level}"
    return attrs


# =======================================================================================
# Options shared by the steps
# =======================================================================================

SourceDir = Annotated[str, Param(help="folder of the EAMxx output files")]
GridDir = Annotated[str, Param(help="folder of the SCRIP grid files")]
WorkDir = Annotated[str, Param(help="folder for the file index")]
Target = Annotated[str, Param(help="output store (local path), e.g. .../screamv1-cess2-wp1.zarr")]
WeightsStore = Annotated[
    str, Param(help="weights store; empty: $GRID_DOCTOR_WEIGHTS_STORE or the user cache")
]
Days = Annotated[int, Param(help="convert only the first N days, 0 for all (for tests)")]
Coarser = Annotated[int, Param(help="finest level N below the native one (for tests)")]
Overwrite = Annotated[bool, Param(help="discard existing stores and start from scratch")]
ShardMib = Annotated[int, Param(help="largest shard in MiB (uncompressed)")]
Backend = Annotated[BackendName, Param(help="apply the weights on the CPU (numba) or a GPU (cupy)")]


def max_level(stream: str, coarser: int = 0) -> int:
    """Finest HEALPix level of *stream*, *coarser* levels below the native one.

    Examples
    --------
    >>> max_level("1hi"), max_level("ne120"), max_level("1hi", 8), max_level("ne120", 9)
    (10, 8, 2, 0)
    """
    return max(0, STREAMS[stream].max_level - coarser)


def _setup() -> None:
    gd.setup_logging()
    logger.setLevel(logging.INFO)
    # zarr warns on every write that consolidated metadata isn't part of the v3 spec yet
    warnings.filterwarnings("ignore", message="Consolidated metadata")


# =======================================================================================
# Step 1: file index
#
# The files are CDF5, which kerchunk and VirtualiZarr can't read, so we keep an index of
# the time steps of every file. A file is read again only if its size or modification
# time changed; new files are added.
# =======================================================================================

INDEX_VERSION = 2  # raise when the index layout changes; older indexes are then rebuilt


def decode_times(numbers: Sequence[float] | np.ndarray, units: str, calendar: str) -> np.ndarray:
    """Time values as xarray decodes them when it opens the files.

    Examples
    --------
    >>> [str(t) for t in decode_times([7.0, 7.125], "days since 2019-08-01 00:00:00", "noleap")]
    ['2019-08-08 00:00:00', '2019-08-08 03:00:00']
    """
    variable = xr.Variable("time", np.asarray(numbers), {"units": units, "calendar": calendar})
    return np.asarray(xr.conventions.decode_cf_variable("time", variable).values)


@dataclass(frozen=True)
class StreamIndex:
    """The files of a stream and their time steps.

    Examples
    --------
    >>> index = StreamIndex(("a.nc", "b.nc"), (2, 2), np.arange(4))
    >>> index.files_for(np.array([1, 2]))
    ['a.nc', 'b.nc']
    """

    files: tuple[str, ...]
    counts: tuple[int, ...]
    times: np.ndarray

    @classmethod
    def load(cls, path: str | Path) -> StreamIndex:
        """Read an index written by `index_stream`.

        Examples
        --------
        >>> import tempfile
        >>> with tempfile.TemporaryDirectory() as d:
        ...     source, _ = _demo_sample(Path(d))
        ...     index = StreamIndex.load(index_stream(source, Path(d) / "work", "3hi"))
        >>> len(index.files), len(index.times), str(index.times[1])
        (1, 8, '2019-08-08 03:00:00')
        """
        index = json.loads(Path(path).read_text())
        entries = index["files"]
        numbers = np.concatenate([entry["times"] for entry in entries])
        times = decode_times(numbers, index["units"], index["calendar"])
        return cls(tuple(e["path"] for e in entries), tuple(len(e["times"]) for e in entries), times)

    def files_for(self, times: np.ndarray) -> list[str]:
        """Return the files holding any of *times*.

        Examples
        --------
        >>> StreamIndex(("a.nc", "b.nc"), (2, 2), np.arange(4)).files_for(np.array([3]))
        ['b.nc']
        """
        wanted, start, out = set(times.tolist()), 0, []
        for file, count in zip(self.files, self.counts, strict=True):
            if wanted.intersection(self.times[start : start + count].tolist()):
                out.append(file)
            start += count
        return out


def index_stream(source: Path, work: Path, stream: str) -> Path:
    """Write the index of *stream* to ``<work>/index/<stream>.json``, reading only new or changed files.

    Examples
    --------
    >>> import tempfile
    >>> with tempfile.TemporaryDirectory() as d:
    ...     source, _ = _demo_sample(Path(d))
    ...     path = index_stream(source, Path(d) / "work", "1hi")
    ...     index = json.loads(path.read_text())
    >>> path.name, index["calendar"], len(index["files"][0]["times"])
    ('1hi.json', 'noleap', 24)
    """
    files = sorted(source.glob(STREAMS[stream].pattern))
    if not files:
        raise FileNotFoundError(f"no files for {stream!r} ({STREAMS[stream].pattern}) in {source}")
    path = work / "index" / f"{stream}.json"
    old = json.loads(path.read_text()) if path.exists() else {}
    if old.get("version") != INDEX_VERSION:  # missing or written by an older script: rebuild
        old = {"files": []}
    known = {(e["path"], e["size"], e["mtime"]): e for e in old["files"]}

    entries: list[dict[str, Any]] = []
    units, calendar = old.get("units"), old.get("calendar")
    for file in files:
        stat = file.stat()
        key = (str(file), stat.st_size, stat.st_mtime)
        if key not in known:
            with netCDF4.Dataset(file) as nc:
                time = nc["time"]
                if units not in (None, time.units) or calendar not in (None, time.calendar):
                    raise ValueError(f"{file}: time units or calendar differ from the other files")
                units, calendar = time.units, time.calendar
                known[key] = {"path": key[0], "size": key[1], "mtime": key[2], "times": time[:].tolist()}
        entries.append(known[key])
    logger.info(
        "%s: %d files (%+d), %d time steps",
        stream,
        len(files),
        len(files) - len(old["files"]),
        sum(len(e["times"]) for e in entries),
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    index = {
        "version": INDEX_VERSION,
        "stream": stream,
        "units": units,
        "calendar": calendar,
        "files": entries,
    }
    tmp.write_text(json.dumps(index))
    tmp.rename(path)
    return path


# =======================================================================================
# Step 2: weights
#
# The producer's SCRIP files in the layout grid-doctor recognises: centres lat/lon with CF
# bounds lat_vertices/lon_vertices on (cell, nv). The SCRIP order is checked against the
# columns of the data files by their centres, and reordered if it differs.
# =======================================================================================

MATCH_TOLERANCE = 0.25  # cell widths: neighbouring cells are about one width apart


def _degrees(values: np.ndarray, units: str) -> np.ndarray:
    return np.rad2deg(values) if units.lower().startswith("rad") else values


def _xyz(lat_deg: np.ndarray, lon_deg: np.ndarray) -> np.ndarray:
    lat, lon = np.deg2rad(lat_deg), np.deg2rad(lon_deg)
    return np.stack([np.cos(lat) * np.cos(lon), np.cos(lat) * np.sin(lon), np.sin(lat)], axis=-1)


def open_grid(grid_file: Path, data_file: Path) -> xr.Dataset:
    """Cell centres and corners of a SCRIP file in degrees, in the order of *data_file*'s columns.

    Examples
    --------
    >>> import tempfile
    >>> with tempfile.TemporaryDirectory() as d:
    ...     source, grids = _demo_sample(Path(d))
    ...     grid = open_grid(grids / STREAMS["1hi"].grid, next(source.glob(STREAMS["1hi"].pattern)))
    >>> grid.sizes["cell"], grid.sizes["nv"], grid["lat"].attrs["bounds"]
    (72, 4, 'lat_vertices')
    """
    logger.info("reading %s", grid_file)
    with xr.open_dataset(grid_file) as scrip:
        units = str(scrip["grid_center_lat"].attrs.get("units", "degrees"))
        lat = _degrees(scrip["grid_center_lat"].values.astype("f8"), units)
        lon = _degrees(scrip["grid_center_lon"].values.astype("f8"), units) % 360
        vlat = _degrees(scrip["grid_corner_lat"].values.astype("f8"), units)
        vlon = _degrees(scrip["grid_corner_lon"].values.astype("f8"), units) % 360
    # The data files label lat/lon "rad" but hold degrees (confirmed by the producers).
    with xr.open_dataset(data_file, engine="netcdf4") as ds:
        data_lat, data_lon = ds["lat"].values.astype("f8"), ds["lon"].values.astype("f8")
    if data_lat.size != lat.size:
        raise ValueError(f"{grid_file.name} has {lat.size} cells, {data_file.name} {data_lat.size} columns")

    # Offsets in nominal cell widths. The centres needn't agree exactly (ne120's differ by up
    # to ~0.07 widths): the weights use the corners, the centres only fix the order.
    spacing = np.sqrt(4 * np.pi / lat.size)
    data_xyz, grid_xyz = _xyz(data_lat, data_lon), _xyz(lat, lon)
    offsets = np.linalg.norm(data_xyz - grid_xyz, axis=-1) / spacing
    if offsets.max() > MATCH_TOLERANCE:
        distance, match = cKDTree(grid_xyz).query(data_xyz)
        offsets = distance / spacing
        shared = match.size - np.unique(match).size
        if shared or offsets.max() > MATCH_TOLERANCE:
            raise ValueError(
                f"{grid_file.name} doesn't match the columns of {data_file.name}: {shared} columns share "
                f"a cell, max offset {offsets.max():.3g} cell widths (limit {MATCH_TOLERANCE})"
            )
        lat, lon, vlat, vlon = lat[match], lon[match], vlat[match], vlon[match]
        logger.info("%s: reordered to the data columns", grid_file.name)
    logger.info("%s: %d cells, max centre offset %.1e cell widths", grid_file.name, lat.size, offsets.max())
    north = {"units": "degrees_north"}
    east = {"units": "degrees_east"}
    return xr.Dataset(
        coords={
            "lat": ("cell", lat, {**north, "standard_name": "latitude", "bounds": "lat_vertices"}),
            "lon": ("cell", lon, {**east, "standard_name": "longitude", "bounds": "lon_vertices"}),
            "lat_vertices": (("cell", "nv"), vlat, north),
            "lon_vertices": (("cell", "nv"), vlon, east),
        }
    )


def srun_one_cpu_per_rank() -> None:
    """Let ``srun -n <nproc>`` inside a one-task Slurm job start nproc ranks of one CPU each.

    grid-doctor starts ESMF with ``srun -n <nproc>``. The step inherits the job's
    --cpus-per-task (SLURM_CPUS_PER_TASK, SLURM_TRES_PER_TASK), asks for nproc x cpus CPUs
    and fails. Outside Slurm (mpirun) this changes nothing. srun's MPI plugin must be pmix,
    otherwise set SLURM_MPI_TYPE=pmix before submitting.

    Examples
    --------
    >>> os.environ["SLURM_CPUS_PER_TASK"] = "32"
    >>> srun_one_cpu_per_rank()
    >>> "SLURM_CPUS_PER_TASK" in os.environ, os.environ.pop("SRUN_CPUS_PER_TASK")
    (False, '1')
    """
    for name in ("SLURM_CPUS_PER_TASK", "SLURM_TRES_PER_TASK"):
        os.environ.pop(name, None)
    os.environ["SRUN_CPUS_PER_TASK"] = "1"


# =======================================================================================
# Opening a stream: fields on the grid, renamed, converted, ``cell`` last, ``plev`` in Pa.
# =======================================================================================


def convert_field(da: xr.DataArray, original: str, out: Out | None = None) -> xr.DataArray:
    """One field, renamed and converted by *out*; without one it keeps its EAMxx attributes.

    Examples
    --------
    >>> da = xr.DataArray(np.array([1e-3], "f4"), dims="cell", attrs={"units": "m/s"})
    >>> pr = convert_field(da, "precip_total_surf_mass_flux", RENAME["precip_total_surf_mass_flux"])
    >>> pr.name, float(pr[0]), pr.attrs["units"], pr.attrs["original_name"]
    ('pr', 1.0, 'kg m-2 s-1', 'precip_total_surf_mass_flux')
    >>> dbz = convert_field(da * 0 + 20, "diag_equiv_reflectivity_vert_max")
    >>> float(dbz[0]), dbz.attrs["units"]  # linear Z until after the pyramid
    (100.0, 'dBZ')
    """
    attrs = {k: v for k, v in da.attrs.items() if v != "MISSING" and k not in ("coordinates", "_FillValue")}
    name = original
    if out is not None:
        name = out.name
        if out.factor != 1:
            da = da * np.float32(out.factor)
        attrs.pop("standard_name", None)
        attrs.update(units=out.units, long_name=out.long_name)
        if out.standard_name:
            attrs["standard_name"] = out.standard_name
    if original in DECIBEL:
        attrs["units"] = "dBZ"
        da = 10.0 ** (da / np.float32(10.0))
    attrs["original_name"] = original
    result = da.astype("float32").rename(name)
    result.attrs, result.encoding = attrs, {}
    return result


def open_stream(stream: str, files: list[str]) -> xr.Dataset:
    """Open *files* of *stream*: the fields renamed, converted and in grid-doctor's layout.

    Examples
    --------
    >>> import tempfile
    >>> with tempfile.TemporaryDirectory() as d:
    ...     source, _ = _demo_sample(Path(d))
    ...     ds = open_stream("ne120", [str(f) for f in source.glob(STREAMS["ne120"].pattern)])
    ...     _ = ds.load()
    ...     sorted(ds.data_vars), ds["ta"].dims, float(ds.plev[-1])
    (['ta', 'tas', 'tauu', 'tauv'], ('time', 'plev', 'cell'), 100000.0)
    """
    raw = xr.open_mfdataset(
        files,
        engine="netcdf4",
        combine="nested",
        concat_dim="time",
        data_vars="minimal",
        coords="minimal",
        compat="override",
        chunks={"time": 1},
    )
    fields: dict[str, xr.DataArray] = {}
    for key, da in raw.data_vars.items():
        name = str(key)
        if "ncol" not in da.dims or "time" not in da.dims or DROP.match(name):
            continue
        if name in SPLIT:
            dim, outs = SPLIT[name]
            for i, out in enumerate(outs):
                fields[out.name] = convert_field(da.isel({dim: i}, drop=True), f"{name}[{i}]", out)
        elif set(da.dims) <= {"time", "ncol", "lev"}:
            field = convert_field(da, name, RENAME.get(name))
            fields[str(field.name)] = field
        else:
            logger.warning("%s: skipped %s%s: unexpected dimensions", stream, name, da.dims)
    source_grid = STREAMS[stream].grid.split("_")[0]  # e.g. ne1024pg2
    for field in fields.values():
        field.attrs["source_grid"] = source_grid

    ds = xr.Dataset(fields).drop_vars(["lat", "lon"], errors="ignore").rename_dims(ncol="cell")
    if "lev" in ds.dims:
        plev = raw["p_levs"].values.astype("f8")
        attrs = {"units": "Pa", "standard_name": "air_pressure", "positive": "down", "axis": "Z"}
        ds = ds.assign_coords(plev=("lev", plev, attrs)).swap_dims(lev="plev")
    ds.attrs = {
        f"source_{k}": raw.attrs[k] for k in ("case", "eamxx_version", "git_version") if raw.attrs.get(k)
    }
    return ds.transpose("time", ..., "cell")


def open_times(group: str, indexes: dict[str, str], times: np.ndarray) -> dict[str, xr.Dataset]:
    """Open the streams of *group* at *times*, only the files that hold them.

    Examples
    --------
    >>> import tempfile
    >>> with tempfile.TemporaryDirectory() as d:
    ...     source, _ = _demo_sample(Path(d))
    ...     indexes = index(str(source), d)
    ...     times = StreamIndex.load(indexes["3hi"]).times[:2]
    ...     sorted(open_times("3hr/point", indexes, times))
    ['1hi', '3hi', 'ne120']
    """
    sources = {}
    for stream in GROUPS[group].streams:
        stream_index = StreamIndex.load(indexes[stream])
        sources[stream] = open_stream(stream, stream_index.files_for(times)).sel(time=times)
    return sources


def check_masked(sources: dict[str, xr.Dataset]) -> None:
    """Stop unless the pressure-level fields are masked with NaN below the surface.

    The remapping averages valid (non-NaN) source cells only, so the mask must arrive as
    NaN: a fill value that xarray didn't decode would be averaged in as data.

    Examples
    --------
    >>> ok = xr.Dataset(
    ...     {"ta": (("time", "plev", "cell"), [[[1.0, 2.0], [np.nan, 3.0]]])},
    ...     coords={"plev": [50000.0, 100000.0]},
    ... )
    >>> check_masked({"ne120": ok})
    >>> check_masked({"ne120": ok.fillna(1e20)})
    Traceback (most recent call last):
    ValueError: ne120: ta has values up to 1e+20: a fill value not decoded as NaN
    """
    for stream, ds in sources.items():
        for name in [str(v) for v in ds.data_vars if "plev" in ds[v].dims]:
            first = ds[name].isel(time=0)
            top = float(np.abs(first).max())
            if top > 1e15:
                raise ValueError(
                    f"{stream}: {name} has values up to {top:.3g}: a fill value not decoded as NaN"
                )
            if not bool(first.sel(plev=first.plev.max()).isnull().any()):
                raise ValueError(f"{stream}: {name} has no masked columns on the lowest level")


# =======================================================================================
# Building a pyramid: the finest level with the weights, the coarser ones from it. Fields in
# both 3-hourly streams come from ne1024; ne120 adds the rest; the hourly fields also go
# into 3hr/point, every 3 h.
# =======================================================================================


def remap(
    stream: str, ds: xr.Dataset, weight_files: dict[str, str], backend: BackendName, coarser: int = 0
) -> dict[int, xr.Dataset]:
    """Return the lazy HEALPix pyramid of *ds* (of *stream*), decibel fields back in dBZ.

    Examples
    --------
    >>> import tempfile
    >>> with tempfile.TemporaryDirectory() as d:
    ...     source, grids = _demo_sample(Path(d))
    ...     files = weights(str(source), str(grids), d, coarser=8)
    ...     ds = open_stream("1hi", [str(f) for f in source.glob(STREAMS["1hi"].pattern)])
    ...     pyramid = remap("1hi", ds.isel(time=[0]), files, "numba", coarser=8)
    ...     dbz = pyramid[2]["diag_equiv_reflectivity_vert_max"].values
    >>> sorted(pyramid), bool(np.allclose(dbz, 20.0, atol=1e-3))
    ([0, 1, 2], True)
    """
    weights_path = weight_files[STREAMS[stream].grid]
    if not Path(weights_path).exists():  # grid-doctor would try to compute it, without the grid
        raise FileNotFoundError(f"weight file {weights_path} is gone; submit again to recreate it")
    pyramid: dict[int, xr.Dataset] = gd.create_healpix_pyramid(
        ds,
        max_level=max_level(stream, coarser),
        weights_path=weights_path,
        method=METHOD,
        ellipsoid=ELLIPSOID,
        backend=backend,
    )
    for level, level_ds in pyramid.items():
        for name in [v for v in level_ds.data_vars if level_ds[v].attrs.get("original_name") in DECIBEL]:
            linear = level_ds[name]
            level_ds[name] = (10 * xr.ufuncs.log10(linear)).astype("float32").assign_attrs(linear.attrs)
        pyramid[level] = level_ds
    return pyramid


def merge_levels(*pyramids: dict[int, xr.Dataset]) -> dict[int, xr.Dataset]:
    """One pyramid from several: per level, all fields of the pyramids that have it.

    Examples
    --------
    >>> a = {1: xr.Dataset({"x": ("cell", np.zeros(48))}), 0: xr.Dataset({"x": ("cell", np.zeros(12))})}
    >>> b = {0: xr.Dataset({"y": ("cell", np.ones(12))})}
    >>> {level: sorted(ds.data_vars) for level, ds in merge_levels(a, b).items()}
    {1: ['x'], 0: ['x', 'y']}
    """
    levels = sorted({level for pyramid in pyramids for level in pyramid}, reverse=True)
    return {
        level: xr.merge(
            [p[level] for p in pyramids if level in p],
            join="exact",
            compat="override",
            combine_attrs="drop_conflicts",
        )
        for level in levels
    }


def build(
    group: str,
    sources: dict[str, xr.Dataset],
    weight_files: dict[str, str],
    backend: BackendName,
    coarser: int = 0,
) -> dict[int, xr.Dataset]:
    """Return the lazy pyramid of *group* from its *sources*.

    Examples
    --------
    >>> import tempfile
    >>> with tempfile.TemporaryDirectory() as d:
    ...     source, grids = _demo_sample(Path(d))
    ...     indexes, files = index(str(source), d), weights(str(source), str(grids), d, coarser=8)
    ...     times = StreamIndex.load(indexes["3hi"]).times[:1]
    ...     pyramid = build("3hr/point", open_times("3hr/point", indexes, times), files, "numba", 8)
    >>> sorted(pyramid[2].data_vars), sorted(pyramid[0].data_vars)[-4:]
    (['diag_equiv_reflectivity_vert_max', 'pr', 'rlut', 'tas'], ['ta', 'tas', 'tauu', 'tauv'])
    """
    if group == "1hr/point":
        return remap("1hi", sources["1hi"], weight_files, backend, coarser)
    main = sources["3hi"]
    ne120 = sources["ne120"].drop_vars([v for v in sources["ne120"].data_vars if v in main.data_vars])
    hourly = sources["1hi"].drop_vars([v for v in sources["1hi"].data_vars if v in main.data_vars])
    xr.align(main.time, ne120.time, hourly.time, join="exact")
    parts = {"3hi": main, "ne120": ne120, "1hi": hourly}
    return merge_levels(
        *(remap(stream, ds, weight_files, backend, coarser) for stream, ds in parts.items() if ds.data_vars)
    )


def shard_cells(chunk_cells: int, ncell: int, shard_mib: int) -> int:
    """Return the cells per shard.

    The chunk's cells times the largest power of 2 within *shard_mib* that divides the
    level; the whole level if it fits.

    Examples
    --------
    >>> shard_cells(4**8, 12 * 4**10, 32)  # level 10: 32 MiB, 24 shards
    524288
    >>> shard_cells(4**8, 12 * 4**8, 32)  # level 8: 16 MiB, 3 shards
    262144
    >>> shard_cells(4**8, 12 * 4**7, 32)  # level 7: the whole level, 12 MiB
    196608
    """
    limit = shard_mib * 2**20
    cells = chunk_cells
    while ncell % (cells * 2) == 0 and CHUNK_TIME * cells * 2 * BYTES <= limit:
        cells *= 2
    if CHUNK_TIME * ncell * BYTES <= limit:
        cells = ncell
    return cells


def time_encoding(units: str, calendar: str) -> dict[str, Any]:
    """Return the time encoding: int64 hours since the source's reference date, its calendar.

    Examples
    --------
    >>> time_encoding("days since 2019-08-01 00:00:00", "noleap")
    {'units': 'hours since 2019-08-01 00:00:00', 'calendar': 'noleap', 'dtype': 'int64'}
    """
    reference = units.split(" since ", 1)[1]
    return {"units": f"hours since {reference}", "calendar": calendar, "dtype": "int64"}


def layout(
    group: str, pyramid: dict[int, xr.Dataset], shard_mib: int, dask_chunks: Literal["chunk", "shard"]
) -> tuple[dict[int, xr.Dataset], dict[int, dict[str, dict[str, Any]]]]:
    """Every level in float32 with its attributes, dask chunks and zarr encoding.

    grid-doctor's init takes the zarr chunks from the dask chunks ("chunk"); the writers hand
    over whole shards ("shard"), the unit a task writes.

    Examples
    --------
    >>> ds = xr.Dataset({"pr": (("time", "cell"), np.zeros((2, 48)), {"units": "kg m-2 s-1"})})
    >>> levels, encoding = layout("1hr/point", {1: ds}, 32, "chunk")
    >>> levels[1]["pr"].dtype, encoding[1]["pr"]["chunks"], levels[1].attrs["grid_id"]
    (dtype('float32'), (2, 48), 'healpix_l1')
    """
    out, encoding = {}, {}
    for level, remapped in pyramid.items():
        ncell = 12 * 4**level
        chunk = {"time": CHUNK_TIME, "cell": min(CHUNK_CELL, ncell), "plev": 1}
        shard = {"time": CHUNK_TIME, "cell": shard_cells(chunk["cell"], ncell, shard_mib), "plev": 1}
        # remapped values are float64 (the weights are); float32 halves their memory
        ds = remapped.map(lambda v: v.astype("float32"), keep_attrs=True)
        sizes = chunk if dask_chunks == "chunk" else shard
        ds = ds.chunk({dim: size for dim, size in sizes.items() if dim in ds.dims})
        provenance = {k: v for k, v in ds.attrs.items() if str(k).startswith("source_")}
        ds.attrs = {**store_attrs(group, level), **provenance}
        for var in ds.data_vars.values():
            var.attrs["cell_methods"] = CELL_METHODS
        encoding[level] = {
            str(name): {
                "chunks": tuple(min(chunk[str(d)], ds.sizes[d]) for d in var.dims),
                "shards": tuple(min(shard[str(d)], ds.sizes[d]) for d in var.dims),
                "dtype": "float32",
            }
            for name, var in ds.data_vars.items()
        }
        out[level] = ds
    return out, encoding


def write_datatree_groups(target: str, groups: list[str]) -> None:
    """Make *target* one zarr datatree, after all levels are written.

    Writes the multiscales group of every pyramid, the frequency groups above them and the
    root, all with their attributes, then consolidates the metadata of the whole tree.

    Examples
    --------
    >>> import tempfile
    >>> with tempfile.TemporaryDirectory() as d:
    ...     source, grids = _demo_sample(Path(d))
    ...     indexes, files = index(str(source), d), weights(str(source), str(grids), d, coarser=8)
    ...     for task in plan(indexes, files, f"{d}/s.zarr", coarser=8):
    ...         _ = write(task, indexes, files, coarser=8)
    ...     write_datatree_groups(f"{d}/s.zarr", list(GROUPS))
    ...     tree = xr.open_datatree(f"{d}/s.zarr", engine="zarr", chunks=None)
    ...     tree["1hr"].attrs["frequency"], tree["1hr/point"].attrs["time_aggregation"], tree.attrs["title"]
    ('1hrPt', 'inst', 'SCREAMv1 Cess2 on HEALPix')
    """
    for group in groups:
        gd.write_pyramid_group(f"{target}/{group}", attributes=store_attrs(group), consolidate=False)
        freq = group.split("/")[0]
        zarr.open_group(f"{target}/{freq}", mode="a", zarr_format=3).attrs.update(store_attrs(freq))
    zarr.open_group(target, mode="a", zarr_format=3).attrs.update(store_attrs())
    zarr.consolidate_metadata(target, zarr_format=3)


def stretch(
    pyramid: dict[int, xr.Dataset], times: np.ndarray, encoding: dict[str, Any]
) -> dict[int, xr.Dataset]:
    """Return *pyramid* (the first time steps) with the full time axis and no data.

    Same fields, attributes and chunks: the init only needs shapes, chunks and metadata.

    Examples
    --------
    >>> ds = xr.Dataset(
    ...     {"pr": (("time", "cell"), dask.array.zeros((2, 12), chunks=(2, 12)))}, coords={"time": [0, 1]}
    ... )
    >>> full = stretch({0: ds}, np.arange(5), {"units": "hours since 2000-01-01"})
    >>> full[0].sizes["time"], full[0]["time"].encoding["units"]
    (5, 'hours since 2000-01-01')
    """
    out = {}
    for level, ds in pyramid.items():
        fields = {}
        for name, var in ds.data_vars.items():
            shape = (len(times), *var.shape[1:])
            fields[name] = (
                var.dims,
                dask.array.empty(shape, chunks=var.data.chunksize, dtype=var.dtype),
                var.attrs,
            )
        coords = {k: c for k, c in ds.coords.items() if "time" not in c.dims}
        template = xr.Dataset(fields, coords=coords, attrs=ds.attrs).assign_coords(
            time=("time", times, ds["time"].attrs)
        )
        template["time"].encoding = dict(encoding)
        out[level] = template
    return out


# =======================================================================================
# The workflow
# =======================================================================================

wf = Workflow("screamv1-cess2-healpix")


@wf.job(cache=False, **RESOURCES["index"])
def index(source: SourceDir, work: WorkDir) -> dict[str, str]:
    """Step 1: index the time steps of every source file; returns the index file per stream.

    Examples
    --------
    >>> import tempfile
    >>> with tempfile.TemporaryDirectory() as d:
    ...     source, _ = _demo_sample(Path(d))
    ...     sorted(index(str(source), d))
    ['1hi', '3hi', 'ne120']
    """
    _setup()
    return {stream: str(index_stream(Path(source), Path(work), stream)) for stream in STREAMS}


@wf.job(cache=False, **RESOURCES["weights"])
def weights(
    source: SourceDir, grids: GridDir, weights_store: WeightsStore = "", coarser: Coarser = 0
) -> dict[str, str]:
    """Step 2: weights for every grid, computed once and kept in the weights store.

    Returns the weight file per SCRIP file name. Not cached by reflow: the weights store is
    the cache.

    Examples
    --------
    >>> import tempfile
    >>> with tempfile.TemporaryDirectory() as d:
    ...     source, grids = _demo_sample(Path(d))
    ...     files = weights(str(source), str(grids), d, coarser=8)
    ...     sorted(files), all(Path(p).exists() for p in files.values())
    (['ne1024pg2_scrip_20221011.nc', 'ne120pg2_scrip_20221012.nc'], True)
    """
    _setup()
    srun_one_cpu_per_rank()
    out: dict[str, str] = {}
    for stream, cfg in STREAMS.items():
        if cfg.grid in out:
            continue  # 1hi and 3hi share the ne1024 grid
        data_file = next(iter(sorted(Path(source).glob(cfg.pattern))), None)
        if data_file is None:
            raise FileNotFoundError(f"no files for {stream!r} in {source}")
        grid = open_grid(Path(grids) / cfg.grid, data_file)
        level = max_level(stream, coarser)
        logger.info("%s: weights to level %d, %s, %s", cfg.grid, level, METHOD, ELLIPSOID)
        path = gd.cached_weights(
            grid,
            level=level,
            method=METHOD,
            store=weights_store or None,
            ellipsoid=ELLIPSOID,
            prefer_offline=grid.sizes["cell"] > OFFLINE_CELLS,
            nproc=RESOURCES["weights"]["cpus"],
        )
        out[cfg.grid] = str(path)
        logger.info("%s: %s", cfg.grid, path)
    return out


@wf.job(cache=False, **RESOURCES["plan"])
def plan(  # noqa: PLR0913, PLR0917 - reflow: one parameter per option
    indexes: Annotated[dict[str, str], Result(step="index")],
    weight_files: Annotated[dict[str, str], Result(step="weights")],
    target: Target,
    days: Days = 0,
    overwrite: Overwrite = False,
    shard_mib: ShardMib = SHARD_MIB,
    coarser: Coarser = 0,
) -> list[gd.WriteTask]:
    """Step 3: create the empty stores and split the work into tasks of CHUNK_TIME time steps.

    Submitting again with the same options resumes: only missing tasks are written.

    Examples
    --------
    >>> import tempfile
    >>> with tempfile.TemporaryDirectory() as d:
    ...     source, grids = _demo_sample(Path(d))
    ...     indexes, files = index(str(source), d), weights(str(source), str(grids), d, coarser=8)
    ...     tasks = plan(indexes, files, f"{d}/s.zarr", coarser=8)
    ...     levels = sorted(p.name for p in Path(f"{d}/s.zarr/3hr/point").glob("level_*"))
    ...     time = json.loads(Path(f"{d}/s.zarr/3hr/point/level_00/time/zarr.json").read_text())
    >>> levels
    ['level_00', 'level_01', 'level_02']
    >>> time["attributes"]["units"], time["data_type"]  # the source's reference date, not the first step
    ('hours since 2019-08-01', 'int64')
    >>> len(tasks)  # 1hr: 24 steps in 2 tasks of 16 steps; 3hr: 2 tasks
    4
    """
    _setup()
    tasks: list[gd.WriteTask] = []
    for group, cfg in GROUPS.items():
        first_index = StreamIndex.load(indexes[cfg.streams[0]])
        times = first_index.times[: days * cfg.per_day] if days else first_index.times
        for stream in cfg.streams[1:]:  # the other streams must have every time step
            missing = set(times.tolist()) - set(StreamIndex.load(indexes[stream]).times.tolist())
            if missing:
                raise ValueError(f"{group}: {stream} lacks {len(missing)} time steps, e.g. {min(missing)}")
        raw_time = json.loads(Path(indexes[cfg.streams[0]]).read_text())

        # One full chunk in time is enough to learn the fields, shapes and metadata.
        first = open_times(group, indexes, times[:CHUNK_TIME])
        check_masked(first)
        pyramid, encoding = layout(
            group, build(group, first, weight_files, "numba", coarser), shard_mib, "chunk"
        )
        time = time_encoding(raw_time["units"], raw_time["calendar"])
        template = stretch(pyramid, times, time)
        # grid-doctor hands its encoding to to_zarr, which replaces the time variable's own
        for level_encoding in encoding.values():
            level_encoding["time"] = dict(time)
        try:
            manifest = gd.init_pyramid_store(
                template,
                f"{target}/{group}",
                zarr_format=3,
                encoding=encoding,
                split={"time": CHUNK_TIME},
                if_exists="overwrite" if overwrite else "resume",
                level_name=LEVEL_NAME,
            )
        except StoreExistsError as error:
            raise StoreExistsError(
                f"{target}/{group} was planned for other data than there is now (e.g. another number of "
                f"days: the sources have {len(times) // cfg.per_day}). Submit with --overwrite true to "
                f"convert everything again, or with the --days of the first run.\n\nDetails: {error}"
            ) from None
        finest = encoding[max(encoding)]
        logger.info(
            "%s: %d time steps, %d tasks, chunks %s, shards %s (finest level)",
            group,
            len(times),
            len(manifest.tasks),
            next(iter(finest.values()))["chunks"],
            next(iter(finest.values()))["shards"],
        )
        tasks.extend(manifest.tasks)
    return tasks


@wf.job(array=True, verify=gd.is_task_done, **RESOURCES["write"])
def write(  # noqa: PLR0913, PLR0917 - reflow: one parameter per option
    task: Annotated[gd.WriteTask, Result(step="plan")],
    indexes: Annotated[dict[str, str], Result(step="index", broadcast=True)],
    weight_files: Annotated[dict[str, str], Result(step="weights", broadcast=True)],
    backend: Backend = "numba",
    shard_mib: ShardMib = SHARD_MIB,
    coarser: Coarser = 0,
) -> gd.WriteTask:
    """Step 4: convert one task, CHUNK_TIME time steps of one group (one array element per task).

    Examples
    --------
    >>> import tempfile
    >>> with tempfile.TemporaryDirectory() as d:
    ...     source, grids = _demo_sample(Path(d))
    ...     indexes, files = index(str(source), d), weights(str(source), str(grids), d, coarser=8)
    ...     task = plan(indexes, files, f"{d}/s.zarr", coarser=8)[-1]
    ...     _ = write(task, indexes, files, coarser=8)
    ...     gd.is_task_done(task)
    True
    """
    _setup()
    group = next(g for g in GROUPS if task.path.rstrip("/").endswith(g))
    # With CuPy every dask thread holds its block on the GPU, so one at a time.
    threads = 1 if backend == "cupy" else int(os.environ.get("SLURM_CPUS_ON_NODE", os.cpu_count() or 1))
    dask.config.set(scheduler="threads", num_workers=threads)
    times = StreamIndex.load(indexes[GROUPS[group].streams[0]]).times[task.isel()["time"]]
    logger.info("%s %s: %s to %s", group, task.task_id, times[0], times[-1])
    sources = open_times(group, indexes, times)
    pyramid, _ = layout(group, build(group, sources, weight_files, backend, coarser), shard_mib, "shard")
    done: gd.WriteTask = gd.write_pyramid_task(pyramid, task)
    return done


CHECKS = (("1hr/point", "1hi", ("pr", "rlut")), ("3hr/point", "3hi", ("tas",)))


@wf.job(cache=False, **RESOURCES["check"])
def check(
    done: Annotated[list[gd.WriteTask], Result(step="write")],
    indexes: Annotated[dict[str, str], Result(step="index")],
    target: Target,
    coarser: Coarser = 0,
) -> str:
    """Step 5: check that all tasks are written and the global means match the source.

    Source means are area-weighted with the files' ``area``, HEALPix means plain (equal-area
    cells on the WGS 84 ellipsoid); they must agree within 1 % of the spatial standard
    deviation. Then the groups and the root are written and the metadata consolidated.

    Examples
    --------
    >>> import tempfile
    >>> with tempfile.TemporaryDirectory() as d:
    ...     source, grids = _demo_sample(Path(d))
    ...     indexes, files = index(str(source), d), weights(str(source), str(grids), d, coarser=8)
    ...     tasks = plan(indexes, files, f"{d}/s.zarr", coarser=8)
    ...     done = [write(task, indexes, files, coarser=8) for task in tasks]
    ...     lines = check(done, indexes, f"{d}/s.zarr", coarser=8).splitlines()
    >>> lines[0], lines[3].split(",")[0]
    ('4 tasks written', '1hr/point pr: source mean 7.76457e-05')
    """
    _setup()
    lines = [f"{len(done)} tasks written"]
    for group in GROUPS:
        report = gd.check_pyramid_store(f"{target}/{group}")
        report.raise_if_incomplete()
        lines.append(f"{group}: {report.summary()}")

    for group, stream, names in CHECKS:
        first_file = StreamIndex.load(indexes[stream]).files[0]
        source = open_stream(stream, [first_file]).isel(time=0)
        with xr.open_dataset(first_file, engine="netcdf4") as raw:
            area = raw["area"].rename(ncol="cell").drop_vars(["lat", "lon"], errors="ignore").load()
        for name in names:
            expected = float((source[name] * area).sum("cell") / area.sum())
            spread = float(source[name].std())
            worst = 0.0
            for level in range(max_level(stream, coarser) + 1):
                path = f"{target}/{group}/{LEVEL_NAME.format(level=level)}"
                stored = xr.open_zarr(path, zarr_format=3, consolidated=False)[name].sel(time=source.time)
                worst = max(worst, abs(float(stored.mean()) - expected) / spread)
            lines.append(
                f"{group} {name}: source mean {expected:.6g}, largest difference {worst:.2%} of the std"
            )
            if worst > 0.01:
                raise ValueError(lines[-1])

    write_datatree_groups(target, list(GROUPS))
    lines.append(f"{target}: groups and root written, metadata consolidated")
    summary = "\n".join(lines)
    logger.info("\n%s", summary)
    return summary


def convert(  # noqa: PLR0913, PLR0917 - reflow: one parameter per option
    source: str,
    grids: str,
    target: str,
    work: str,
    weights_store: str = "",
    days: int = 0,
    coarser: int = 0,
    overwrite: bool = False,
) -> str:
    """Run all steps in this process (the sample); returns the check's summary.

    Examples
    --------
    >>> import tempfile
    >>> with tempfile.TemporaryDirectory() as d:
    ...     source, grids = _demo_sample(Path(d))
    ...     summary = convert(str(source), str(grids), f"{d}/s.zarr", f"{d}/work", d, coarser=8)
    ...     tree = xr.open_datatree(f"{d}/s.zarr", engine="zarr", chunks=None)
    ...     level = tree["3hr/point/level_00"]
    ...     print(summary.splitlines()[-1].split(": ")[1])
    ...     sorted(tree["1hr/point"].children), level.attrs["frequency"], level.attrs["license"]
    ...     level["ta"].dims, str(level["time"].values[1]), tree.attrs["institute"]
    groups and root written, metadata consolidated
    (['level_00', 'level_01', 'level_02'], '3hrPt', 'CC-BY-4.0')
    (('time', 'plev', 'cell'), '2019-08-08 03:00:00', 'e3sm-project')
    """
    indexes = index(source, work)
    weight_files = weights(source, grids, weights_store, coarser)
    tasks = plan(indexes, weight_files, target, days, overwrite, SHARD_MIB, coarser)
    for i, task in enumerate(tasks, 1):
        if not gd.is_task_done(task):
            logger.info("task %d of %d", i, len(tasks))
            write(task, indexes, weight_files, "numba", SHARD_MIB, coarser)
    summary: str = check(tasks, indexes, target, coarser)
    return summary


# =======================================================================================
# Demo sample for the examples: three streams on small lat/lon "grids", one day
# =======================================================================================


def _demo_grid(nlat: int, nlon: int) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    lat_b, lon_b = np.linspace(-90, 90, nlat + 1), np.linspace(0, 360, nlon + 1)
    lat = np.repeat((lat_b[:-1] + lat_b[1:]) / 2, nlon)
    lon = np.tile((lon_b[:-1] + lon_b[1:]) / 2, nlat)
    s, n = np.repeat(lat_b[:-1], nlon), np.repeat(lat_b[1:], nlon)
    w, e = np.tile(lon_b[:-1], nlat), np.tile(lon_b[1:], nlat)
    vlat, vlon = np.stack([s, s, n, n], -1), np.stack([w, e, e, w], -1)
    area = (np.sin(np.deg2rad(n)) - np.sin(np.deg2rad(s))) * np.deg2rad(e - w)
    return lat, lon, vlat, vlon, area


def _demo_sample(folder: Path) -> tuple[Path, Path]:
    """Write one day of made-up EAMxx files and their SCRIP grids; return both folders."""
    source, grids = folder / "source", folder / "grids"
    source.mkdir(parents=True, exist_ok=True)
    grids.mkdir(parents=True, exist_ok=True)
    shapes = {"ne1024pg2_scrip_20221011.nc": (6, 12), "ne120pg2_scrip_20221012.nc": (3, 6)}
    for name, (nlat, nlon) in shapes.items():
        lat, lon, vlat, vlon, _ = _demo_grid(nlat, nlon)
        xr.Dataset(
            {
                "grid_center_lat": ("grid_size", lat, {"units": "degrees"}),
                "grid_center_lon": ("grid_size", lon, {"units": "degrees"}),
                "grid_corner_lat": (("grid_size", "grid_corners"), vlat, {"units": "degrees"}),
                "grid_corner_lon": (("grid_size", "grid_corners"), vlon, {"units": "degrees"}),
            }
        ).to_netcdf(grids / name)
    time_attrs = {"units": "days since 2019-08-01 00:00:00", "calendar": "noleap"}
    for stream, cfg in STREAMS.items():
        lat, lon, _, _, area = _demo_grid(*shapes[cfg.grid])
        steps = 24 if stream == "1hi" else 8
        nt, nc = steps, lat.size
        smooth = np.cos(np.deg2rad(lat))[None, :] * np.ones((nt, 1))
        fields: dict[str, Any] = {"area": ("ncol", area), "lat": ("ncol", lat, {"units": "rad"})}
        fields["lon"] = ("ncol", lon, {"units": "rad"})
        if stream == "1hi":
            fields["precip_total_surf_mass_flux"] = (("time", "ncol"), 1e-7 * smooth, {"units": "m/s"})
            fields["LW_flux_up_at_model_top"] = (("time", "ncol"), 200 + 40 * smooth, {"units": "W/m2"})
            fields["diag_equiv_reflectivity_vert_max"] = (
                ("time", "ncol"),
                np.full((nt, nc), 20.0),
                {"units": "1"},
            )
        if stream in ("3hi", "ne120"):
            fields["T_2m"] = (("time", "ncol"), 250 + 40 * smooth, {"units": "K"})
            fields["PBLEntrainmentBudget"] = (("time", "ncol", "dim14"), np.zeros((nt, nc, 2)))
        if stream == "ne120":
            ta = 220 + 60 * smooth[:, None, :] * np.ones((1, 2, 1))
            ta[:, 1, 0] = np.nan  # below the surface
            fields["T_mid"] = (("time", "ncol", "lev"), ta.transpose(0, 2, 1), {"units": "K"})
            fields["p_mid"] = (("time", "ncol", "lev"), np.ones((nt, nc, 2)))
            fields["surf_mom_flux"] = (("time", "ncol", "dim2"), np.ones((nt, nc, 2)), {"units": "N/m2"})
            fields["p_levs"] = ("lev", [50000.0, 100000.0])
        ds = xr.Dataset(
            dict(fields),
            coords={"time": ("time", 7 + np.arange(nt) / steps, time_attrs)},
            attrs={"case": "demo", "eamxx_version": "1.0.0"},
        )
        for v in ds.data_vars.values():
            v.encoding["dtype"] = "f4"
        ds["time"].encoding = {"dtype": "f8"}
        ds.to_netcdf(source / cfg.pattern.replace("*", "2019-08-08-00000"), engine="netcdf4")
    return source, grids


# =======================================================================================
# Command line
# =======================================================================================

# reflow commands; dispatch and worker are the ones its jobs run
REFLOW_COMMANDS = {"submit", "status", "retry", "cancel", "runs", "describe", "dag", "dispatch", "worker"}


def main(argv: list[str] | None = None) -> None:
    """Run the command line: convert options for the sample, or a reflow command (submit, ...)."""
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] in REFLOW_COMMANDS:
        wf.cli(args)
        return
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    p.add_argument(
        "--recipe", type=Path, default=HERE / "recipe.yaml", help="must be the recipe.yaml next to this file"
    )
    p.add_argument("--input", required=True, help="folder of the EAMxx output files")
    p.add_argument("--grids", required=True, help="folder of the SCRIP grid files")
    p.add_argument("--output", required=True, help="output store, e.g. screamv1-cess2-wp1.zarr")
    p.add_argument("--work", help="folder for the file index (default: <output>.work)")
    p.add_argument("--weights-store", default="", help="weights store (default: $GRID_DOCTOR_WEIGHTS_STORE)")
    p.add_argument("--days", type=int, default=0, help="only the first N days")
    p.add_argument("--coarser", type=int, default=0, help="finest level N below the native one")
    p.add_argument("--overwrite", action="store_true", help="discard an existing store")
    opts = p.parse_args(args)
    if opts.recipe.resolve() != HERE / "recipe.yaml":
        p.error(f"the metadata comes from {HERE / 'recipe.yaml'}; edit that file instead")
    _setup()
    # the check step logs its summary
    convert(
        opts.input,
        opts.grids,
        opts.output,
        opts.work or f"{opts.output}.work",
        opts.weights_store,
        opts.days,
        opts.coarser,
        opts.overwrite,
    )


if __name__ == "__main__":
    main()
