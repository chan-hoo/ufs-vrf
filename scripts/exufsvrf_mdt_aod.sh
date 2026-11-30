#!/usr/bin/env bash

set -xue

ulimit -s unlimited; ulimit -a;

# Load the shared YAML utility.
source "${USHufsvrf}/yaml_utils.sh"
config_common="${exp_case_path}/configs/config_common.yaml"

# Read common configuration values.
external_data=$(read_yaml "${config_common}" "external_data_vx_grid2grid")
external_data=$(printf '%s' "${external_data}" | tr '[:upper:]' '[:lower:]')
platform=$(read_yaml "${config_common}" "platform")
run_type=$(read_yaml "${config_common}" "run_type")
truth_grid_model=$(read_yaml "${config_common}" "truth_grid_model")
forecast_type=$(read_yaml "${config_common}" "forecast_type")

# Copy pre-downloaded data files for c-test to temporary working directory.
if [[ "${run_type}" == "ctest" ]]; then
  # Truth data
  if [[ "${external_data}" == "false" ]]; then
#    mkdir -p ${DATA}/grids
#    cp -rp "${FIXufsvrf}/data_${platform}/ctest/${forecast_type}/truth_grids/${truth_grid_model}/truth" ${DATA}/grids/.
     echo "test"
  fi
fi

# Copy forecast data


# Update configuration file with temporary working directory.
config_fn="config_mdt_aod.yaml"
config_content=$(<"${exp_case_path}/configs/${config_fn}")
printf '%s\n' "${config_content//'{{ DATA }}'/${DATA}}" > "${DATA}/${config_fn}"

# Validate configuration.
mdt validate ${config_fn}

# Run MDT.
export pgm="mdt run"

. prep_step
time ${pgm} ${config_fn}
export err=$?; err_chk
if [[ $err != 0 ]]; then
  err_exit "MDT: AOD failed"
fi

# Copy result files/directories to COMOUT.
#cp -rp ${DATA}/plots ${COMOUT}/grid2grid_plots
#cp -rp ${DATA}/stats grid2grid_stats
#find grid2grid_stats -type f ! \( -name "*.stat" -o -name "*_pairs.nc" -o -name "*.txt" \) -delete
#cp -rp grid2grid_stats ${COMOUT}/
