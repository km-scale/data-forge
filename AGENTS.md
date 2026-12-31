# Instructions for coding agents

This repository coordinates datasets for the km-scale hackathons and collects the
conversion recipes that turn model output into HEALPix Zarr v3. A recipe is one folder
in `recipes/`. People write and run recipes, often with an agent; producers run them on
their own machines, close to the data.

Read before you start:

- [README.md](README.md): how a dataset gets here, the repository layout
- [docs/data-provision.md](docs/data-provision.md): the target format and the workflow
- `recipes/_template/`: the files a recipe needs, with comments

If this file and those disagree, they are right. Say so, so it gets fixed.

## Commands

```console
pixi run new-recipe <name>              # copy the template to recipes/<name>
cd recipes/<name>
pixi run convert <input> <output>       # convert the sample (see the recipe's README)
pixi run validate <output>              # check a store against the conventions
cd ../.. && pixi run ci                 # everything CI runs
```

Each recipe is its own pixi workspace with its own `pixi.lock`. Add packages with
`pixi add` in the recipe folder and commit the lock file.

`pixi run validate` checks the form of a store: grid mapping, cells, time axis, units
attribute, chunk sizes. It does not check values. A store that passes can still be
wrong.

## Writing a recipe

1. Read the data-offer issue and look at the sample files: variables, units, time axis,
   calendar, missing values, grid, instantaneous or mean. Do not guess them from names.
2. Write down what is unclear and ask the producers in the issue: units, signs of
   fluxes, what the cell methods are, which fields to drop. Record their answers in the
   recipe (comments in `convert.py`, notes in its `README.md`).
3. `pixi run new-recipe <name>`, fill in `recipe.yaml`, adapt `convert.py`.
4. Convert a few time steps of the sample, validate the store, and compare values with
   the source (global means, a map). Write in the recipe's `README.md` what you
   compared and the result, with numbers.
5. `pixi run ci` before you open the pull request.

Rules of the checks:

- Every public function, method and class in `scripts/` and `recipes/` needs a
  docstring with at least one `>>>` example (`pixi run doctest-coverage`). Examples
  must run on CI without the real data: build a small made-up input in the example.
- `convert.py` passes `mypy --strict` in the recipe's own environment.

Easy to get wrong:

- File attributes can be wrong: check units against the values (latitudes labelled
  `rad` that are in degrees, reflectivity in dBZ labelled `1`).
- Precipitation is `kg m-2 s-1`. A flux in m/s times 1000 kg m-3.
- Signs: CMIP stresses (`tauu`, `tauv`) are positive downward; many models write the
  upward flux.
- Logarithmic fields (dBZ) must be averaged as linear values.
- Fill values must become NaN before remapping, or they are averaged in as data.
- Model calendars (`noleap`, `360_day`) need cftime; keep the source calendar.

## Never

- **Never make up facts.** Licence, citation, DOI, units and contact come from the
  producers or their files. If you cannot find one, leave it empty and ask.
- Never write that something was checked if you did not check it.
- Never post credentials, internal paths, quotas or embargoed details on GitHub. They go
  to `waterpark@support.dkrz.de` with `[data-forge #<issue>]` in the subject.
- Never change or delete a published store, and never write to a bucket or folder you were
  not asked to write to.
- Never loosen a check of the validator or of CI to make a recipe pass. If a check is
  wrong, change it in its own pull request and say why.
