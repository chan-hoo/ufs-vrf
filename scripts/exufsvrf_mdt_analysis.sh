#!/usr/bin/env bash

set -xue

ulimit -s unlimited; ulimit -a;

# Load the shared YAML utility.
source "${USHufsvrf}/yaml_utils.sh"
config_common="${exp_case_path}/configs/config_common.yaml"

# Read common configuration values.
platform=$(read_yaml "${config_common}" "platform")
run_type=$(read_yaml "${config_common}" "run_type")
forecast_type=$(read_yaml "${config_common}" "forecast_type")
task_mdt_prep=$(read_yaml "${config_common}" "task_mdt_prep")
task_mdt_prep=$(printf '%s' "${task_mdt_prep}" | tr '[:upper:]' '[:lower:]')
run_cmd=$(read_yaml "${config_common}" "run_cmd")
nprocs_mdt_analysis=$(read_yaml "${config_common}" "nprocs_mdt_analysis")
read -r -a run_cmd_args <<< "${run_cmd}"
if [[ ${#run_cmd_args[@]} -eq 0 ]] || [[ ! "${nprocs_mdt_analysis}" =~ ^[1-9][0-9]*$ ]]; then
  err_exit "Invalid run_cmd or nprocs_mdt_analysis in ${config_common}"
fi

# Copy zarr dataset.
if [[ "${task_mdt_prep}" == "false" ]]; then
  cp -rp "${FIXufsvrf}/data_${platform}/ctest/${forecast_type}/mdt_zarr/zarr_stores" ${DATA}/.
elif [[ "${task_mdt_prep}" == "true" ]]; then
  cp -rp "${COMIN}/zarr_stores" "${DATA}/."
else
  err_exit "Invalid task_mdt_prep in ${config_common}"
fi

# Copy configuration file to temporary working directory.
config_fn="config_mdt_analysis.yaml"
cpreq "${exp_case_path}/configs/${config_fn}" ${DATA}/.

# Validate configuration.
mdt validate ${config_fn}

# Use the shared Natural Earth files on every plotting worker.
export CARTOPY_DATA_DIR="${FIXufsvrf}/data_${platform}/NaturalEarth"
if [[ ! -d "${CARTOPY_DATA_DIR}" ]]; then
  err_exit "Natural Earth directory not found: ${CARTOPY_DATA_DIR}"
fi

# Run MDT.
export pgm="${CONDA_PREFIX}/bin/python"

. prep_step
"${run_cmd_args[@]}" -n "${nprocs_mdt_analysis}" "${pgm}" -m mdt.allocation "${config_fn}"
export err=$?; err_chk
if [[ $err != 0 ]]; then
  err_exit "MDT: Data Analysis Stage failed"
fi

# Copy result files/directories to COMOUT.
if [[ -n $(compgen -G "${DATA}/*.md") ]]; then
  cpreq "${DATA}"/*.md "${COMOUT}/."
fi
if [[ -n $(compgen -G "${DATA}/*.png") ]]; then
  cpreq "${DATA}"/*.png "${COMOUT}/."
fi

