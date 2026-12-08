#!/usr/bin/env bash

set -xue

ulimit -s unlimited; ulimit -a;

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

