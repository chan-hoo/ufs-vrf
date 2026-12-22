# Unified Forecast System Verification Framework (UFS-VRF): Quick Start

UFS-VRF provides a framework for configuring and running weather verification
for Unified Forecast System (UFS) applications, including Global Workflow,
EAGLE, and RRFS, on NOAA RDHPCS platforms.

## 1. Build and Installation

### Step 1. Clone the repository

Choose one of the following methods to clone the repository.

- SSH (if you have configured an SSH key for GitHub):

  ```bash
  git clone --recurse-submodules git@github.com:chan-hoo/ufs-vrf.git
  ```

- HTTPS:

  ```bash
  git clone --recurse-submodules https://github.com/chan-hoo/ufs-vrf.git
  ```

If you already cloned the repository without submodules, initialize them with:

```bash
git submodule update --init --recursive
```

### Step 2. Run the installation script

```bash
cd ufs-vrf/sorc
./build_ufsvrf.sh
```

By default, the script builds the `wxvx`, `plot`, and `mdt` environments. To
build only one environment, pass `wxvx`, `plot`, or `mdt` as an argument.
Activation scripts are generated only for the selected environments; existing
scripts for unselected environments are left unchanged.

The script asks before removing and rebuilding any selected existing
environments, including when one is named. Answer `N` to cancel. To rebuild without prompting, run
`./build_ufsvrf.sh --rebuild` for all environments or, for example,
`./build_ufsvrf.sh wxvx --rebuild` for one. Rebuilding removes packages added
to the selected environments; deactivate an active environment first. Miniforge
and its cache are retained. Use `--refresh` instead to refresh source packages
without recreating existing environments or reapplying their YAML.

wxvx is built from the pinned `sorc/wxvx` submodule using its Conda recipe.
Rerun `./build_ufsvrf.sh wxvx --refresh` after updating the submodule to rebuild and
install it into the wxvx environment. The build installs `conda-build` into
the local Miniforge installation and requires access to the Conda channels.

eagle-tools is installed with pip from the pinned `sorc/eagle-tools` submodule
into both the wxvx and plot environments. Rerun `./build_ufsvrf.sh wxvx --refresh`
and `./build_ufsvrf.sh plot --refresh` after updating it to refresh both installations.

## 2. Activate the wxvx Environment

After installation, activate the environment by sourcing the activation script:

```bash
source activate_wxvx.sh
```

### Deactivate the Environment

If the environment is active and Conda is initialized in your current shell:

```bash
conda deactivate
```

### Activate the MDT Environment

```bash
cd ufs-vrf/sorc
source activate_mdt.sh
mdt --help
```

MDT is installed from the pinned `sorc/mdt` submodule using its committed
`uv.lock` with the upstream-recommended `prefect` and `examples` extras,
including Dask and MONETIO's cloud/S3 and VirtualiZarr/Icechunk reader dependencies.
Its environment is separate from the existing wxvx and plotting
environments. If an earlier MDT installation failed, rerun
`./build_ufsvrf.sh mdt --refresh` from `sorc` to synchronize the existing environment.
This also adds the reader dependencies to an existing installation. Restart any
running Dask workers after refreshing before rerunning MDT.
On Derecho, builds including MDT must run in a PBS compute job, for example
`qinteractive -A <project_code> -l walltime=00:30:00`. MDT synchronization
purges modules in a subshell, uses the MDT Conda compilers and MPI wrapper,
and limits CMake builds to four parallel jobs by default. Set
`CMAKE_BUILD_PARALLEL_LEVEL` to a positive integer to override the limit,
without exceeding the job's allocated resources. Other build steps and the
calling shell retain their module environment.

The Conda YAML follows upstream's `environment.yml` and retains local `esmpy`
and `grib2io` dependencies. To apply YAML changes, deactivate the MDT
environment and run `./build_ufsvrf.sh mdt --rebuild` from `sorc`; this recreates
only MDT and removes packages added to that environment. `--refresh` does not
reapply the YAML or upgrade Python.

GRIB2 virtual ingestion requires Python 3.12+ and MDT's updated lockfile with
Icechunk 2.4.1+. If MDT already uses Python 3.12 or newer, run
`./build_ufsvrf.sh mdt --refresh` to update Icechunk. Rebuild only if Python
is still 3.11, and restart Dask workers after either update.
The updated lockfile also keeps Bokeh below 3.10 for compatibility with the
locked Distributed dashboard shutdown API.

## 3. Configuration

The configuration YAML files and setup script are located in the `parm` directory:

```bash
cd ufs-vrf/parm
```

The main configuration files are:

- `config_base.yaml`: Define the basic configuration parameters.
- `config_platform.yaml`: Define the platform-specific configuration parameters.
- `config_mdt.yaml`: Define the sections and named entries used by MDT tasks.
- `config_mdt_var.yaml`: Map variable names to their model and observation names.

Before proceeding, review the `account`, `exp_case_name`, and `platform` parameters.

```bash
vim config_base.yaml
```

You can check the list of tasks selected by `task_list` from the available tasks under the `tasks` group.
For tasks named `mdt_*`, specify `groups` as a mapping from MDT section names
to lists of entry names. Setup writes the selected entries, retaining their
sections, to `configs/config_<task>.yaml`. Other tasks continue to use a list
of base configuration groups.

The default MDT prep summary is named `prep_summary_<experiment>.json`, using
the lowercase `app.exp_case_name` from `config_base.yaml`.

For MDT `statistics` and `plots`, select entries by input to set their
`input` in the generated configuration. Inputs must be selected in `pairing`,
`reductions`, or `combine` and have unique names across those sections. For example:

```yaml
groups:
  pairing: [pair_one, pair_two]
  reductions: [pair_one_average]
  combine: [model_comparison]
  statistics:
    pair_one_average: [temperature_2m, dewpoint]
  plots:
    pair_one:
      scatter: [wind_10m]
    model_comparison:
      spatial: [aod_550]
```

Lists of input mappings are also supported, as is the compact form
`pair_one_average:[temperature_2m, dewpoint]` (alone or in a list). Existing lists
of entry names remain supported but require a non-null `input` in each selected
`config_mdt.yaml` entry. Input assignments fill or override that `input`.

An MDT task can use `variable_lookups` in `config_base.yaml` to fill variable
fields from `config_mdt_var.yaml` during setup:

```yaml
tasks:
  mdt_analysis:
    groups:
      pairing: [pair_gcafs_ghcnh]
      statistics:
        pair_gcafs_ghcnh: [temperature_2m, dewpoint]
      plots:
        pair_gcafs_ghcnh:
          spatial: [temperature_2m, dewpoint]
          scatter: [wind_10m]
    variable_lookups:
      inputs:
        pair_gcafs_ghcnh: {observation: ghcnh, model: gcafs}
      plots:
        pair_gcafs_ghcnh:
          kwargs:
            spatial: {lon_coord: longitude, lat_coord: latitude}
```

Setup fills `obs_var`/`mod_var` and null `metrics` for statistics, or `var1`/`var2` and
`col1`/`col2` for plots. The entries must be selected by the task, and each
field pair must exist in the entry's `kwargs`. Entries with null variable fields
require a lookup; setup reports an error if one is missing. Entries with
explicit `var1`/`var2` and `col1`/`col2` values remain unchanged even when a
lookup is provided. Lookups explicitly name the observation
and model; setup does not infer them from the assigned pairing. Update the
lookup when changing an entry to use another pairing, and define the names in
`config_mdt_var.yaml`. Derived wind-component mappings for point observations
require both wind speed and direction.

Statistics variables selected under each input use the shared `stats` entry
and that input's observation and model. They produce entries such as
`pair_gcafs_ghcnh_stats_temperature_2m` and
`pair_gcafs_ghcnh_stats_dewpoint`, with metrics from each variable's `metrics`
list in `config_mdt_var.yaml`. A non-null metrics list in the statistics entry
is preserved. A null statistics `regions` is likewise filled from the selected
variable's `regions` (`all` or a non-empty list); an explicit statistics setting
or lookup `kwargs.regions` takes precedence.

Bias maps and Taylor plots do not request regional filtering by default. For
warm-event performance and radar plots, setup fills null `regions` and
`region_mask` from the selected variable. An explicit plot setting or lookup
`kwargs.regions` takes precedence.
For radar plots, it fills null `kwargs.metrics` from the variable's metrics,
omitting unsupported radar metrics with a warning. A non-null plot setting is
preserved. Regional radar filtering is enabled only when the radar template
defines `region_mask` (at task level or in `kwargs`) or supplies explicit
`regions`; without either, setup removes `{region}` from the output filename.
When `region_mask` is absent, setup does not derive `regions` from the variable
catalog.
Regional plots require their input pairing to carry the chosen mask.

For gridded statistics, set `kwargs` on an input's statistics lookup to apply
options to all its selected variables. For example, reducing only over time
preserves spatial dimensions:

```yaml
variable_lookups:
  statistics:
    pair_era5_grid:
      observation: era5
      model: gcafs
      kwargs: {dim: ["time"]}
      variable_kwargs:
        u_wind_10m: {dim: ["time", "level"]}
```

`variable_kwargs` applies to selected variables only and takes precedence over
the input's `kwargs`.

Scorecard plots selected under an input use the listed statistics variables
rather than the pairing directly. Each variable must also be selected under
`statistics` for that same input. Setup creates one scorecard with the
generated statistics names as its `input` (a scalar for one variable, a list
for multiple variables), preserving the selected order. Scorecard label keys
in `config_mdt.yaml` may use variable names; setup replaces them with the
corresponding generated statistics names. For example:

```yaml
groups:
  pairing: [pair_gcafs_ghcnh]
  statistics:
    pair_gcafs_ghcnh: [temperature_2m, dewpoint]
  plots:
    pair_gcafs_ghcnh:
      scorecard_rmse: [temperature_2m, dewpoint]
      scorecard_metrics: [temperature_2m]
```

Scorecards do not need plot variable lookups, although per-plot `kwargs`
overrides remain available. Per-variable plot overrides do not apply to a
scorecard. A scorecard with one selected variable can use `{{ variable }}` in
its title.

Plots of type `statsmap` likewise use statistics for the same input and
selected variables, but generate one map per variable. Select each variable
under `statistics` as well, and use a `dim` reduction that preserves the
spatial dimensions. The shared input lookup supplies its observation and model
names, just as for other per-variable plots.

For multiple inputs, select variables and supply observation/model names for
each input:

```yaml
groups:
  pairing: [pair_gefs_aeronet, pair_gcafs_aeronet]
  statistics:
    pair_gefs_aeronet: [aod_550, aod_551]
    pair_gcafs_aeronet: [aod_550]
  plots:
    pair_gefs_aeronet:
      spatial: [aod_550]
    pair_gcafs_aeronet:
      spatial: [aod_550]
      scatter: [aod_551]
variable_lookups:
  inputs:
    pair_gefs_aeronet: {observation: aeronet, model: gefs}
    pair_gcafs_aeronet: {observation: aeronet, model: gcafs}
```

Define observation and model once per selected input under `inputs`. Optional
`statistics` and `plots` entries can provide section-specific `kwargs`,
`variable_kwargs`, or observation/model overrides; section values take
precedence over the shared values. Existing section-specific lookups remain
supported.

Input-assigned plot entries are named `<plot>_<input>`, omitting an initial
`pair_` from the input. Multiple variables add `_<variable>` to that name.
Plots selected directly without an input assignment retain their selected names.
Other repeated entries are prefixed with the input name. Filenames still use the
input, shared entry name, and lookup variable, such as
`gefs_aeronet_stats_aod_550.md`. Select only variables available for the
corresponding observation and model in `config_mdt_var.yaml`. Flat lookups
remain supported when each entry is assigned to at most one input. The
previous format selecting `stats` and specifying variables in its lookups also
remains supported; do not mix the two statistics formats in one task.

Plots use shared definitions such as `spatial` and `scatter`. Their titles can
include `{{ variable }}`, the selected variable key. The `kwargs` under an
input's plot lookup are keyed by plot type and apply to all variables selected
for that type. For example, set `timeseries_bias: {freq: "3h"}` or
`timeseries_rmse: {freq: "3h"}` under that input's `kwargs` to override the
default `1D` frequency; select the corresponding plot under `groups.plots`
first. For per-variable overrides, the earlier lookup-list format is
also supported; do not mix the two plot selection formats in one task:

```yaml
variable_lookups:
  plots:
    spatial:
      - {variable: temperature_2m, observation: ghcnh, model: gcafs}
      - variable: wind_10m
        observation: ghcnh
        model: gcafs
        kwargs: {vmin: -1, vmax: 1}
```

For an assignment to `pair_gcafs_ghcnh`, setup names these plots
`spatial_gcafs_ghcnh_temperature_2m` and `spatial_gcafs_ghcnh_wind_10m`.
A single mapping instead produces `spatial_gcafs_ghcnh`.
The shared statistics and plot filenames use
`{{ pair_name }}_{{ group_key }}{{ variable_suffix }}` with `.md` or `.png`;
`variable_suffix` adds the lookup variable when it is not already part of an
expanded entry name. Without a lookup, it is empty.
Optional `kwargs` override the shared plot settings for that lookup. Update
older configurations to use shared names such as `spatial` and `scatter`.
If paired data contains both `longitude`/`latitude` and `lon`/`lat`, set
`kwargs: {lon_coord: longitude, lat_coord: latitude}` on the spatial lookup,
using the coordinate names appropriate for that input.

In a statistics or plot `kwargs.savename`, use `{{ pair_name }}` for the
selected input name without its leading `pair_` (if present), and
`{{ group_key }}` for the statistics or plot entry name. For example, the
shared statistics filename produces `gcafs_ghcnh_stats_temperature_2m.md`
for `pair_gcafs_ghcnh`, `stats`, and the `temperature_2m` lookup.
Other filenames remain unchanged.

Many catalogue plot titles and labels use `{{ app.forecast_type }}` and
`{{ app.truth_obs_model }}` for forecast and observation names. When
`app.truth_obs_model` is omitted, the catalogue uses the selected plot lookup's
observation name, falling back to `OBS` when no lookup observation is available.
Plot `kwargs` templates, including nested column labels, can also use `{{ pair_first }}` and
`{{ pair_second }}` for the first two underscore-separated parts of the input
name, after removing the optional `pair_` prefix. For reductions and combined
inputs, these names come from the selected input name, not its upstream sources. Any remaining
`pair_info` is excluded from these names: `pair_gfs_ishlite_t10m` gives `gfs`
and `ishlite`. The info suffix may be omitted. Use the Jinja `upper` filter
to capitalize the names; keep the variable and plot description in the title
template. A plot field using these variables requires two nonempty parts.

MDT templates can reference resolved `nco_vars` directly, such as
`{{ COMINgcafs }}`, along with `{{ HOMEufsvrf }}` and `{{ app.platform }}`.
For `forecast_type: gefs`, job cards export `COMINgefs`. For `gcafs`,
job cards export `COMINgcafs`; for
`gcafs_gefs`, they export both `COMINgcafs` and `COMINgefs`. Define the
relevant paths in `nco_vars`, or use `null` for a remote input, which omits
that export.
For MDT tasks containing a `data` section, `{{ hh }}` is the two-digit hour
from `common.cycles.start`.
In data `kwargs.files`, `{{ lead_time }}` expands to one three-digit filename
per hour in that entry's `kwargs.sel.lead_time`. The selection must be a
nonempty list of unique integer hours from 0 to 999. It can be combined with
`{{ yyyymmdd }}`, which expands to cycle-date globs; other file patterns are
preserved.
Setup fills null or empty `dates` and `years` in data `options` or `kwargs`
with the cycle dates and their unique years, respectively. It fills null
`start_date` and `end_date` with the configured cycle bounds. Explicit values
are preserved; automatically filled fields require both cycle bounds.

Setup also writes the selected platform's `run_cmd` to `config_common.yaml`.
For `mdt_analysis`, it writes `nprocs_mdt_analysis` from that task's
`hpc.nprocs` (default: 1), which is also used to size the job allocation. Specify
launcher commands and options as whitespace-separated words, without shell
quoting or substitutions.

Setup sets `task_mdt_prep` in `config_common.yaml` according to whether
`mdt_prep` is selected in `task_list`. Analysis copies prep output from
`COMIN/zarr_stores` when it is selected; the alternative prestaged-data branch
is currently a placeholder.

MDT analysis exports `CARTOPY_DATA_DIR` pointing to
`${FIXufsvrf}/data_${platform}/NaturalEarth`, so plotting workers use the
shared Natural Earth files. This directory must exist and contain the features
and resolutions requested by the plots in Cartopy's standard directory layout.
Missing features can still trigger Cartopy downloads.
Set a spatial plot's `kwargs.resolution` in `config_mdt.yaml` to `"110m"`,
`"50m"`, or `"10m"` to choose the Natural Earth scale. The sample
`spatial` plot uses `"10m"`; its matching shapefiles must be staged.
State borders use the `admin_1_states_provinces_lines` dataset to avoid
redrawing coastal edges. Stage that dataset at the selected resolution too;
the existing `states` color and line-width settings still apply.

Run the setup script to generate the experimental-case configuration and supporting directories:

```bash
./setup.py
```

By default, the script generates the `exp_cases` and `PTMP` directories under the `parm` directory.

## 4. Job Submission

### ecFlow option (`app.workflow_manager: ecflow`)

Load the module(s) for ecFlow.

- On Ursa / Derecho:

  ```bash
  module load ecflow/5.11.4
  ```

- On Hercules / Orion / Gaea-C6:

  ```bash
  cd ..
  module use modulefiles
  module load modules_[hercules/orion/gaea-c6]
  ```

Start the ecFlow server if necessary:

```bash
cd parm/exp_cases/[app.exp_case_name]/ecf
./start_server.sh
```

Begin the case-specific ecFlow suite:

```bash
./begin_suite.sh
```

Open the ecFlow GUI:

```bash
ecflow_ui &
```

Note that the ecFlow GUI does not work correctly on Gaea-C6.

Stop the ecFlow server once all workflow tasks are complete:

```bash
./stop_server.sh
```

### Manual submission of job cards (`app.workflow_manager: None`)

Navigate to the job cards directory for your experimental case:

```bash
cd exp_cases/[app.exp_case_name]/job_cards
```

Submit the desired task.

- Slurm (Ursa / Hercules / Orion / Gaea-C6):

  ```bash
  sbatch jufsvrf_[task_name]
  ```

- PBS Pro (Derecho):

  ```bash
  qsub jufsvrf_[task_name]
  ```

## 5. Results and Log Files

After the job completes, check the following directories for output files and execution logs:

- `com_dir`: Symlink to the directory containing the result files.
- `log_dir`: Symlink to the directory containing the log files.
- `tmp_dir`: Symlink to the directory containing the working directories.
