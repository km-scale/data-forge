# SCREAMv1 Cess2

Data offer: km-scale/data-forge#15

## Input

- What: SCREAMv1 (E3SM Atmosphere Model EAMxx), simulation SCREAMv1.CESS2,
  2019-08-01 to 2021-03-05. All streams instantaneous.
- Streams, one file per day:
  - `1hi.INSTANT.nhours_x1.*.nc`: hourly, ne1024pg2 (~3.25 km)
  - `3hi.INSTANT.nhours_x3.*.nc`: 3-hourly, ne1024pg2
  - `3hi_ne120pg2_dyamond3.INSTANT.nhours_x3.*.nc`: 3-hourly, ne120pg2 (~25 km), with
    37 pressure levels
- Grids: the producers' SCRIP files `ne1024pg2_scrip_20221011.nc` and
  `ne120pg2_scrip_20221012.nc`, in one folder.
- Format: netCDF CDF5. Calendar `noleap`.

## Output

One Zarr v3 store, `screamv1-cess2-wp1.zarr`, that opens as one datatree:

```
screamv1-cess2-wp1.zarr/
  1hr/point/level_10 ... level_00    1hi
  3hr/point/level_10 ... level_00    3hi, the hourly fields every 3 h, ne120 fields not in
                                     3hi (pressure levels: levels 08 ... 00 only)
```

```python
import xarray as xr

tree = xr.open_datatree("screamv1-cess2-wp1.zarr", engine="zarr", chunks=None)
ds = tree["3hr/point/level_08"].ds
```

- Nested HEALPix on WGS 84, conservative remapping with grid-doctor, coarser levels as the
  mean of 4 children. Level 10 (~6 km) for ne1024 (agreed in the issue), 8 for ne120.
- float32, NaN as fill value. Chunks of 16 time steps x 4**8 cells (x 1 level) = 4 MiB,
  shards up to 32 MiB.
- Time: int64 hours since 2019-08-01, calendar `noleap` as in the source.
- Attributes on the root, every group and every level, from `recipe.yaml`: title,
  source, institution, licence (CC-BY-4.0, name, URL, conditions), citation, source_doi,
  derived_data, version (`wp1`) and the search facets (project `global-hackathon-27`,
  institute, model, experiment, realm, frequency `1hrPt`/`3hrPt`, time_aggregation
  `inst`, level_type, bbox, grid_id `healpix_l<level>`). Every variable has `units`,
  `long_name`, `standard_name` where CF has one, `cell_methods` and `original_name`.

## Running

The environment needs pixi; `pixi.lock` pins every package (ESMF with MPI from conda-forge,
grid-doctor, reflow).

Sample or a few days, in one process:

```console
pixi run convert <folder of EAMxx files> <folder of SCRIP files> screamv1-cess2-wp1.zarr
pixi run validate screamv1-cess2-wp1.zarr
```

`python convert.py --help` lists the options: `--days N` (only the first N days),
`--coarser N` (finest level N below the native one, for quick tests), `--work` (file
index), `--weights-store`.

Full simulation, as a Slurm workflow with reflow. Set the partition and account in
`~/.config/reflow/config.toml` or with `REFLOW_PARTITION` / `REFLOW_ACCOUNT`, and check
the resources of each step in `RESOURCES` in `convert.py`:

```console
pixi run submit --run-dir RUNS --source DIR --grids DIR --work DIR \
    --target /path/to/screamv1-cess2-wp1.zarr [--days 2]
pixi run python convert.py status <run-id> --run-dir RUNS
pixi run python convert.py retry <run-id> --run-dir RUNS --task write
```

Steps: index (time steps of every file; new or changed files only), weights (once per
grid, kept in the weights store), plan (empty stores, tasks of 16 time steps), write
(one array element per task), check (all tasks written, global means within 1 % of the
spatial std of the source, then the datatree groups and consolidated metadata).
Submitting again with the same options continues where a run stopped.

Resources:

| Run | Input | Wall time | Memory |
|---|---|---|---|
| Sample, 2 days, one process (DKRZ Levante, 1 node, 128 cores; weights cached) | 112 GB, 6 files | 7 min 50 s | 34 GB (MaxRSS) |
| Full, 2019-08-01 to 2021-03-05 (not run) | 10-100 TB (issue) | ~40 node-hours (extrapolated from the sample: 580 days x 4 min per day), spread over parallel write tasks with reflow | 200 GB per write task (RESOURCES) |

The 2-day sample store has 54 GB on disk. Estimated output for the full period (uncompressed, with the pyramid): ~1.4 TB for
1hr/point and ~11.5 TB for 3hr/point (from the earlier sample run).

## Notes

Agreed with the producers in the issue:

- All streams are instantaneous: `cell_methods = "time: point area: mean"`.
- `qv`, `qv_2m` are specific humidity: `hus`, `huss`.
- `surf_mom_flux` is positive upward, first component zonal: `tauu`, `tauv` times -1.
- Pressure levels are masked outside the model's lowest and highest midpoint pressure;
  all 37 levels are kept. The recipe stops if the mask does not arrive as NaN.
- Precipitation m/s to kg m-2 s-1 (x 1000, ice as liquid-water equivalent); fractions to %.
- The files label `lat`/`lon` as `rad`; they are degrees.
- `diag_equiv_reflectivity_vert_max` is dBZ (files say `1`): averaged as linear Z,
  back to dBZ on every level.
- `p_mid` and the `PBLEntrainmentBudget*` fields are dropped.

Open:

- `citation` and `source_doi` are empty in `recipe.yaml`: to be given by the producers.
- CDF5 files cannot be read by kerchunk or VirtualiZarr, hence the file index.
