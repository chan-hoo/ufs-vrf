#!/usr/bin/env bash

set -xue

ulimit -s unlimited; ulimit -a;

# Load the shared YAML utility.
source "${USHufsvrf}/yaml_utils.sh"
config_common="${exp_case_path}/configs/config_common.yaml"

# Read common configuration values.
external_data=$(read_yaml "${config_common}" "external_data_mdt_prep")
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


# Copy configuration file to temporary working directory.
config_fn="config_mdt_prep.yaml"
cpreq "${exp_case_path}/configs/${config_fn}" ${DATA}/.

# Validate configuration.
mdt validate ${config_fn}

# Run MDT.
export pgm="mdt"

. prep_step
time "${pgm}" prep "${config_fn}"
export err=$?; err_chk
if [[ $err != 0 ]]; then
  err_exit "MDT: Data Preparation Stage failed"
fi

# Copy result files/directories to COMOUT.
cp -rp ${DATA}/zarr_stores ${COMOUT}/.

