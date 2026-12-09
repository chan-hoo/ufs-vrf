#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
test_dir="$(mktemp -d "${TMPDIR:-/tmp}/ufs-vrf-mdt-test.XXXXXXXX")"
root="$test_dir/sorc"
bin="$test_dir/bin"
env_dir="$root/conda/envs/mdt"

cleanup() {
    rm -f "$bin/uname" "$bin/uv" "$root/mdt/pyproject.toml" "$root/mdt/uv.lock" \
        "$root/mdt.yaml" "$root/condarc" "$root/activate_wxvx.sh" \
        "$root/activate_plot.sh" "$root/activate_mdt.sh" \
        "$root/conda/bin/conda" "$root/conda/etc/profile.d/conda.sh" \
        "$env_dir/bin/python" "$env_dir/bin/mdt" "$env_dir/bin/mpicxx" \
        "$env_dir/bin/x86_64-conda-linux-gnu-cc" \
        "$env_dir/bin/x86_64-conda-linux-gnu-c++" \
        "$env_dir/bin/x86_64-conda-linux-gnu-gfortran" \
        "$test_dir/purge-marker" "$test_dir/uv-marker" "$test_dir/error.log"
    rmdir "$env_dir/bin" "$env_dir" "$root/conda/envs" "$root/conda/pkgs" \
        "$root/conda/cache" "$root/conda/etc/profile.d" "$root/conda/etc" \
        "$root/conda/bin" "$root/conda" "$root/mdt" "$root" "$bin" "$test_dir" 2>/dev/null || true
}
trap cleanup EXIT

mkdir -p "$bin" "$root/mdt" "$root/conda/bin" "$root/conda/etc/profile.d" "$env_dir/bin"
touch "$root/mdt/pyproject.toml" "$root/mdt/uv.lock" "$root/mdt.yaml" "$root/conda/bin/conda"
chmod +x "$root/conda/bin/conda"

cat > "$bin/uname" <<'EOF'
#!/usr/bin/env bash
case "$1" in -s) echo Linux ;; -m) echo x86_64 ;; esac
EOF
cat > "$bin/uv" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
[[ "$UV_PROJECT_ENVIRONMENT" == "$EXPECTED_MDT_ENV" ]]
if [[ "$*" != "sync --active --frozen --extra prefect --extra examples --inexact" ]]; then
    echo "Unexpected uv command: $*" >&2
    exit 1
fi
[[ "$VIRTUAL_ENV" == "/unrelated/virtualenv" ]]
if [[ "${EXPECT_DERECHO_TOOLCHAIN:-}" == 1 ]]; then
    [[ "${TEST_MODULE_ACTIVE:-}" != true ]]
    [[ "$CC" == "$EXPECTED_MDT_ENV/bin/x86_64-conda-linux-gnu-cc" ]]
    [[ "$CXX" == "$EXPECTED_MDT_ENV/bin/x86_64-conda-linux-gnu-c++" ]]
    [[ "$FC" == "$EXPECTED_MDT_ENV/bin/x86_64-conda-linux-gnu-gfortran" ]]
    [[ "$CMAKE_ARGS" == "-DMPI_CXX_COMPILER=$EXPECTED_MDT_ENV/bin/mpicxx" ]]
    [[ "$CMAKE_BUILD_PARALLEL_LEVEL" == "${EXPECT_PARALLEL_LEVEL:-4}" ]]
    [[ "${CMAKE_PREFIX_PATH:-}" == "" ]]
else
    [[ "$CC" == "external-cc" && "$CMAKE_ARGS" == "external-cmake" ]]
    [[ "$TEST_MODULE_ACTIVE" == true ]]
fi
printf '%s\n' "${CMAKE_BUILD_PARALLEL_LEVEL:-unset}" > "$EXPECTED_UV_MARKER"
printf '#!/usr/bin/env bash\necho "mdt test"\n' > "$EXPECTED_MDT_ENV/bin/mdt"
chmod +x "$EXPECTED_MDT_ENV/bin/mdt"
EOF
chmod +x "$bin/uname" "$bin/uv"

cat > "$root/conda/etc/profile.d/conda.sh" <<'EOF'
conda() {
    case "$1" in
        --version|info|list) ;;
        activate)
            if [[ "${EXPECT_DERECHO_TOOLCHAIN:-}" == 1 ]]; then
                [[ "${TEST_MODULE_ACTIVE:-}" != true ]]
                [[ -z "${CC:-}" && -z "${CMAKE_PREFIX_PATH:-}" ]]
            fi
            export CONDA_PREFIX="$2"
            ;;
        env)
            [[ "$2" == create && "$3" == --prefix ]]
            mkdir -p "$4/bin"
            printf '#!/usr/bin/env bash\necho "python test"\n' > "$4/bin/python"
            chmod +x "$4/bin/python"
            ;;
        run)
            [[ "$2" == --prefix && "$3" == "$EXPECTED_MDT_ENV" ]]
            local prefix="$3"
            shift 3
            "$prefix/bin/$@"
            ;;
        *) echo "Unexpected conda command: $*" >&2; return 1 ;;
    esac
}
EOF
printf '#!/usr/bin/env bash\necho "python test"\n' > "$env_dir/bin/python"
chmod +x "$env_dir/bin/python"

export PATH="$bin:$PATH"
export EXPECTED_MDT_ENV="$env_dir"
export EXPECTED_UV_MARKER="$test_dir/uv-marker"
export VIRTUAL_ENV="/unrelated/virtualenv"
export UV_PROJECT_ENVIRONMENT="/unrelated/project"
export NCAR_HOST=other HOSTNAME=other
export CC=external-cc CMAKE_ARGS=external-cmake CMAKE_PREFIX_PATH=external-prefix
export TEST_MODULE_ACTIVE=true
unset PBS_JOBID CMAKE_BUILD_PARALLEL_LEVEL

cd "$root"
bash "$repo_root/sorc/build_ufsvrf.sh" mdt --refresh
[[ "$(cat "$test_dir/uv-marker")" == unset ]]
[[ -x "$root/activate_mdt.sh" ]]
[[ ! -e "$root/activate_wxvx.sh" && ! -e "$root/activate_plot.sh" ]]
rm "$env_dir/bin/python" "$env_dir/bin/mdt" "$root/activate_mdt.sh"
rmdir "$env_dir/bin" "$env_dir"
bash "$repo_root/sorc/build_ufsvrf.sh" mdt
[[ -x "$root/activate_mdt.sh" ]]
[[ ! -e "$root/activate_wxvx.sh" && ! -e "$root/activate_plot.sh" ]]

for tool in mpicxx x86_64-conda-linux-gnu-cc x86_64-conda-linux-gnu-c++ x86_64-conda-linux-gnu-gfortran; do
    touch "$env_dir/bin/$tool"
    chmod +x "$env_dir/bin/$tool"
done
module() {
    [[ "$1" == purge ]]
    unset TEST_MODULE_ACTIVE NCAR_HOST
    touch "$EXPECTED_PURGE_MARKER"
}
export -f module
export EXPECTED_PURGE_MARKER="$test_dir/purge-marker"
export NCAR_HOST=derecho EXPECT_DERECHO_TOOLCHAIN=1
if bash "$repo_root/sorc/build_ufsvrf.sh" mdt --rebuild > "$test_dir/error.log" 2>&1; then
    echo "Expected a Derecho login-node build to fail" >&2
    exit 1
fi
grep -q "Build MDT on a Derecho compute node" "$test_dir/error.log"
[[ -x "$env_dir/bin/python" && ! -e "$test_dir/purge-marker" ]]

export PBS_JOBID=123.derecho
bash "$repo_root/sorc/build_ufsvrf.sh" mdt --refresh
[[ -f "$test_dir/purge-marker" ]]
[[ "$(cat "$test_dir/uv-marker")" == 4 ]]
[[ "$TEST_MODULE_ACTIVE" == true && "$NCAR_HOST" == derecho && "$CC" == external-cc ]]

rm "$test_dir/purge-marker"
export NCAR_HOST=other HOSTNAME=derecho1
export CMAKE_BUILD_PARALLEL_LEVEL=2 EXPECT_PARALLEL_LEVEL=2
bash "$repo_root/sorc/build_ufsvrf.sh" mdt --refresh
[[ -f "$test_dir/purge-marker" ]]
[[ "$(cat "$test_dir/uv-marker")" == 2 ]]

export CMAKE_BUILD_PARALLEL_LEVEL=0
if bash "$repo_root/sorc/build_ufsvrf.sh" mdt --refresh > "$test_dir/error.log" 2>&1; then
    echo "Expected an invalid parallel level to fail" >&2
    exit 1
fi
grep -q "CMAKE_BUILD_PARALLEL_LEVEL must be a positive integer" "$test_dir/error.log"
export CMAKE_BUILD_PARALLEL_LEVEL=2

rm "$env_dir/bin/mpicxx"
if bash "$repo_root/sorc/build_ufsvrf.sh" mdt --refresh > "$test_dir/error.log" 2>&1; then
    echo "Expected a missing MDT toolchain to fail" >&2
    exit 1
fi
grep -q "MDT Conda build tool not found or not executable: .*bin/mpicxx" "$test_dir/error.log"
