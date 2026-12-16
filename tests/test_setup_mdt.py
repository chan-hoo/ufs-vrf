import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from datetime import date, datetime, timedelta
from fnmatch import fnmatchcase
from pathlib import Path
from unittest.mock import patch

import yaml


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("ufsvrf_setup", ROOT / "parm" / "setup.py")
setup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(setup)


class MDTSetupTests(unittest.TestCase):
    def test_jobcard_activates_task_environment(self):
        env = setup.Environment(loader=setup.FileSystemLoader(ROOT / "parm" / "templates"))
        template = env.get_template("template.jobcard_task")
        for task, environment in (
            ("mdt_prep", "mdt"),
            ("mdt_analysis", "mdt"),
            ("postwxvx_grid", "plot"),
            ("postwxvx_obs", "plot"),
            ("vx_grid2grid", "wxvx"),
        ):
            with self.subTest(task=task):
                jobcard = template.render(task_name=task)
                activation_lines = [
                    line for line in jobcard.splitlines()
                    if line.startswith("source ${HOMEufsvrf}/sorc/activate_")
                ]
                self.assertEqual(
                    activation_lines,
                    [f"source ${{HOMEufsvrf}}/sorc/activate_{environment}.sh"],
                )

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        with (ROOT / "parm" / "config_base.yaml").open() as stream:
            self.base = yaml.safe_load(stream)
        with (ROOT / "parm" / "config_mdt.yaml").open() as stream:
            self.mdt = yaml.safe_load(stream)
        (self.directory / "config_mdt_var.yaml").write_text(
            (ROOT / "parm" / "config_mdt_var.yaml").read_text()
        )

    def generate(self, base, script_dir=None):
        config_path = self.directory / "base.yaml"
        config_path.write_text(yaml.safe_dump(base))
        generator = setup.ConfigGenerator(config_path)
        with (ROOT / "parm" / "config_platform.yaml").open() as stream:
            generator.platform_config = yaml.safe_load(stream)
        generator.platform_params = generator.platform_config["platforms"][
            base["app"]["platform"].strip().lower()
        ]
        if script_dir is not None:
            generator.script_dir = script_dir
        with (
            patch.object(generator, "load_config_platform"),
            patch.object(generator, "get_output_dir", return_value=self.directory),
            patch.object(generator, "generate_job_cards", return_value=[]),
            patch.object(generator, "generate_ecflow_files", return_value=[]),
        ):
            generator.generate()
        return generator

    def test_gefs_job_cards_set_comins_by_task_and_allow_remote_input(self):
        base = deepcopy(self.base)
        base["nco_vars"]["OPS_PATH"] = str(self.directory / "ops")
        base["nco_vars"]["COMINgefs"] = "/forecast/gefs"
        base["nco_vars"]["COMINgcafs"] = "/forecast/gcafs"
        base["tasks"]["vx_grid2grid"] = {"hpc": {"nprocs": 1}}
        base["tasks"]["postwxvx_grid"] = {"hpc": {"nprocs": 1}}
        base["task_list"] = ["mdt_prep", "mdt_analysis", "vx_grid2grid", "postwxvx_grid"]
        generator = setup.ConfigGenerator(self.directory / "base.yaml")
        generator.config = base
        generator.exp_cases_dir = self.directory / "cases"
        generator.platform_config = yaml.safe_load((ROOT / "parm" / "config_platform.yaml").read_text())

        for path in generator.generate_job_cards():
            contents = path.read_text()
            self.assertIn('export COMINgefs="${COMINgefs:-/forecast/gefs}"', contents)
            self.assertEqual(
                'export COMINgcafs="${COMINgcafs:-/forecast/gcafs}"' in contents,
                path.name in ("jufsvrf_mdt_prep", "jufsvrf_mdt_analysis"),
            )
            subprocess.run(["bash", "-n", str(path)], check=True)

        base["nco_vars"]["COMINgefs"] = None
        base["task_list"] = ["mdt_prep"]
        contents = generator.generate_job_cards()[0].read_text()
        self.assertNotIn("export COMINgefs=", contents)
        self.assertIn('export COMINgcafs="${COMINgcafs:-/forecast/gcafs}"', contents)

        del base["nco_vars"]["COMINgcafs"]
        with self.assertRaisesRegex(ValueError, "Missing nco_vars.COMINgcafs"):
            generator.generate_job_cards()

    def test_gefs_remote_config_generates_mdt_job_cards(self):
        base = deepcopy(self.base)
        base["nco_vars"]["OPS_PATH"] = str(self.directory / "ops")
        generator = self.generate(base)
        generator.exp_cases_dir = self.directory / "cases"
        for path in generator.generate_job_cards():
            contents = path.read_text()
            self.assertNotIn("export COMINgefs=", contents)
            self.assertIn(
                f'export COMINgcafs="${{COMINgcafs:-{ROOT}/fix/data_gaea-c6/ctest/gcafs/forecast}}"',
                contents,
            )

    def test_mdt_paths_resolve_nco_variables_and_cycle_hour(self):
        for start, hour in (
            ("2026-05-01T00:00:00", "00"),
            ("2026-05-01T06:00:00", "06"),
            (datetime(2026, 5, 1, 12), "12"),
        ):
            with self.subTest(start=start):
                base = deepcopy(self.base)
                base["task_list"] = ["mdt_prep", "mdt_analysis"]
                base["common"]["cycles"]["start"] = start
                base["nco_vars"]["COMINgcafs"] = (
                    "{{ HOMEufsvrf }}/forecast data/{{ app.platform }}"
                )
                self.generate(base)
                expected = (
                    f"{ROOT}/forecast data/{base['app']['platform']}"
                    f"/gcafs.2026050[1-7]/{hour}/products/atmos/grib2/1p00"
                    f"/gcafs.t{hour}z.flux.1p00.f0[012]*.grib2"
                )
                for task in base["task_list"]:
                    output = yaml.safe_load(
                        (self.directory / f"config_{task}.yaml").read_text()
                    )
                    self.assertEqual(
                        output["data"]["gcafs_met"]["kwargs"]["files"], [expected],
                    )

    def test_mdt_dates_follow_cycles(self):
        names = [
            "gefs_aer", "gefs_ctrl", "gfs_temp", "gfs_t2m", "gfs_wind10m",
            "icap_mme_model", "igra2_obs", "ish_lite_obs",
            "era5_obs", "ghcnh_obs", "ghrsst_obs", "ish_obs", "openaq_pm25", "surfrad_obs",
            "gefs_aod", "aeronet_obs",
        ]
        for start, stop, step, expected in (
            ("2026-05-01T12:00:00", "2026-05-07T12:00:00", 1,
             [f"2026-05-0{day}" for day in range(1, 8)]),
            (datetime(2026, 5, 1, 12), datetime(2026, 5, 6, 12), 2,
             ["2026-05-01", "2026-05-03", "2026-05-05"]),
            ("2026-05-01T12:00:00", "2026-05-01T12:00:00", 0,
             ["2026-05-01"]),
        ):
            with self.subTest(start=start, stop=stop, step=step):
                base = deepcopy(self.base)
                base["task_list"] = ["mdt_prep", "mdt_analysis"]
                for task in base["task_list"]:
                    base["tasks"][task]["groups"] = {"data": names}
                    base["tasks"][task].pop("variable_lookups", None)
                base["common"]["cycles"] = {"start": start, "stop": stop, "step": step}
                self.generate(base)
                for task in base["task_list"]:
                    output = yaml.safe_load(
                        (self.directory / f"config_{task}.yaml").read_text()
                    )
                    for name in names:
                        item = output["data"][name]
                        fields = item.get("options", item.get("kwargs"))
                        with self.subTest(task=task, name=name):
                            if "dates" in fields:
                                self.assertEqual(fields["dates"], expected)
                            else:
                                self.assertEqual(fields["start_date"], str(start)[:10])
                                self.assertEqual(fields["end_date"], str(stop)[:10])

    def test_surfrad_dates_are_filled_by_setup(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_prep"]
        base["tasks"]["mdt_prep"]["groups"] = {"data": ["surfrad_obs"]}
        base["common"]["cycles"] = {
            "start": "2026-10-15T12:00:00",
            "stop": "2026-10-17T12:00:00",
            "step": 1,
        }
        self.generate(base)
        output = yaml.safe_load(
            (self.directory / "config_mdt_prep.yaml").read_text()
        )
        self.assertEqual(
            output["data"]["surfrad_obs"]["options"]["dates"],
            ["2026-10-15", "2026-10-16", "2026-10-17"],
        )

    def test_prep_summary_resolves_pair_second(self):
        mdt = deepcopy(self.mdt)
        mdt["prep"]["summary_file"] = "prep_summary_{{ pair_second | lower }}.json"
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))
        for data, expected in (
            (["gcafs_met", "era5_obs"], "prep_summary_era5.json"),
            (["gcafs_sflux", "surfrad_obs"], "prep_summary_surfrad.json"),
        ):
            with self.subTest(data=data):
                base = deepcopy(self.base)
                base["task_list"] = ["mdt_prep"]
                base["tasks"]["mdt_prep"]["groups"] = {
                    "data": data,
                    "prep": ["store_dir", "summary_file"],
                }
                self.generate(base, script_dir=self.directory)
                output = yaml.safe_load(
                    (self.directory / "config_mdt_prep.yaml").read_text()
                )
                self.assertEqual(output["prep"]["summary_file"], expected)

    def test_prep_summary_uses_truth_obs_model_without_pairing(self):
        base = deepcopy(self.base)
        base["app"]["truth_obs_model"] = "OpenAQ"
        base["task_list"] = ["mdt_prep", "mdt_analysis"]
        for task in base["task_list"]:
            base["tasks"][task]["groups"] = {
                "data": ["gcafs_pm25", "openaq_pm25"],
                "prep": ["store_dir", "summary_file"],
            }
            base["tasks"][task].pop("variable_lookups", None)
        self.generate(base)
        for task in base["task_list"]:
            output = yaml.safe_load(
                (self.directory / f"config_{task}.yaml").read_text()
            )
            self.assertEqual(output["prep"]["summary_file"], "prep_summary_openaq.json")

    def test_mdt_file_patterns_follow_cycles(self):
        cases = (
            ("2026-10-15", "2026-10-31", 1,
             ["2026101[5-9]", "2026102[0-9]", "2026103[01]"]),
            ("2026-05-28", "2026-06-03", 2,
             ["20260528", "20260530", "2026060[13]"]),
            ("2026-12-31", "2027-01-01", 1, ["20261231", "20270101"]),
        )
        for start, stop, step, patterns in cases:
            with self.subTest(start=start, stop=stop, step=step):
                base = deepcopy(self.base)
                base["task_list"] = ["mdt_prep", "mdt_analysis"]
                base["common"]["cycles"] = {
                    "start": f"{start}T12:00:00",
                    "stop": f"{stop}T12:00:00",
                    "step": step,
                }
                self.generate(base)
                for task in base["task_list"]:
                    output = yaml.safe_load(
                        (self.directory / f"config_{task}.yaml").read_text()
                    )
                    files = output["data"]["gcafs_met"]["kwargs"]["files"]
                    self.assertEqual(
                        files,
                        [
                            f"{ROOT}/fix/data_{base['app']['platform']}/ctest/gcafs/forecast"
                            f"/gcafs.{pattern}/12/products/atmos/grib2/1p00"
                            f"/gcafs.t12z.flux.1p00.f0[012]*.grib2"
                            for pattern in patterns
                        ],
                    )
                    first = date.fromisoformat(start)
                    last = date.fromisoformat(stop)
                    generated_patterns = [
                        path.split("/gcafs.", 1)[1].split("/", 1)[0] for path in files
                    ]
                    for offset in range(-2, (last - first).days + 3):
                        day = first + timedelta(days=offset)
                        actual = any(fnmatchcase(day.strftime("%Y%m%d"), p) for p in generated_patterns)
                        self.assertEqual(actual, 0 <= offset <= (last - first).days and offset % step == 0)

    def test_mdt_file_templates_preserve_other_patterns(self):
        mdt = deepcopy(self.mdt)
        mdt["data"]["gcafs_met"]["kwargs"]["files"] = [
            "static/*.grib2",
            "archive/{{ yyyymmdd }}/copy.{{yyyymmdd}}/*.grib2",
        ]
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_prep"]
        base["tasks"]["mdt_prep"]["groups"] = {"data": ["gcafs_met"]}
        base["common"]["cycles"] = {
            "start": "2026-05-01T12:00:00",
            "stop": "2026-05-02T12:00:00",
            "step": 1,
        }
        self.generate(base, script_dir=self.directory)
        output = yaml.safe_load((self.directory / "config_mdt_prep.yaml").read_text())
        self.assertEqual(output["data"]["gcafs_met"]["kwargs"]["files"], [
            "static/*.grib2",
            "archive/20260501/copy.20260501/*.grib2",
            "archive/20260502/copy.20260502/*.grib2",
        ])

        del base["common"]["cycles"]["stop"]
        with self.assertRaisesRegex(ValueError, "common.cycles.stop"):
            self.generate(base, script_dir=self.directory)

    def test_all_gcafs_file_paths_follow_cycle_dates_and_hour(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_prep"]
        names = ["gcafs_aod", "gcafs_aer", "gcafs_met", "gcafs_pm25", "gcafs_sflux", "gcafs_sst"]
        base["tasks"]["mdt_prep"]["groups"] = {"data": names}
        base["nco_vars"]["COMINgcafs"] = "{{ HOMEufsvrf }}/forecast data"
        base["common"]["cycles"] = {
            "start": "2026-05-28T06:00:00",
            "stop": "2026-06-03T06:00:00",
            "step": 2,
        }
        self.generate(base)
        output = yaml.safe_load((self.directory / "config_mdt_prep.yaml").read_text())
        dates = ["20260528", "20260530", "2026060[13]"]
        root = f"{ROOT}/forecast data"
        suffixes = {
            "gcafs_aod": ("gefs", ["chem/pgrb2ap25/*.grib2"]),
            "gcafs_aer": ("gcafs", ["model/atmos/master/gcafs.t06z.master.f00[06].grib2"]),
            "gcafs_met": ("gcafs", ["products/atmos/grib2/1p00/gcafs.t06z.flux.1p00.f0[012]*.grib2"]),
            "gcafs_pm25": ("gcafs", ["model/atmos/master/gcafs.t06z.master.f*.grib2"]),
            "gcafs_sflux": ("gcafs", ["model/atmos/master/gcafs.t06z.sflux.f0[012]*.grib2"]),
            "gcafs_sst": ("gcafs", ["model/atmos/grib2/master/gcafs.t06z.sflux.f0[012]*.grib2"]),
        }
        for name, (directory, patterns) in suffixes.items():
            with self.subTest(name=name):
                self.assertEqual(
                    output["data"][name]["kwargs"]["files"],
                    [f"{root}/{directory}.{day}/06/{pattern}" for pattern in patterns for day in dates],
                )

    def test_default_and_sample_analysis_inputs_follow_pairing(self):
        sample_path = ROOT / "parm" / "config_samples" / "config_base_mdt_gcafs_ctest.yaml"
        for base in (self.base, yaml.safe_load(sample_path.read_text())):
            with self.subTest(workflow_manager=base["app"]["workflow_manager"]):
                base = deepcopy(base)
                base["task_list"] = ["mdt_analysis"]
                self.generate(base)
                output = yaml.safe_load(
                    (self.directory / "config_mdt_analysis.yaml").read_text()
                )
                for section in ("statistics", "plots"):
                    self.assertTrue(output[section])
                    self.assertTrue(all(
                        entry["input"] == "pair_gcafs_ghcnh"
                        for entry in output[section].values()
                    ))
                    extension = "md" if section == "statistics" else "png"
                    for name, entry in output[section].items():
                        self.assertEqual(
                            entry["kwargs"]["savename"],
                            f"gcafs_ghcnh_{name}.{extension}",
                        )
                self.assertEqual(
                    output["plots"]["temp_spatial"]["kwargs"]["title"],
                    f"{base['app']['forecast_type'].upper()} vs. "
                    f"{base['app']['truth_obs_model'].upper()} 2m Temperature Bias",
                )
                self.assertEqual(
                    output["plots"]["wind_scatter"]["kwargs"]["title"],
                    f"{base['app']['forecast_type'].upper()} vs. "
                    f"{base['app']['truth_obs_model'].upper()} 10m Wind Speed",
                )

    def test_variable_lookups_use_mapping_and_preserve_unmapped_fields(self):
        variables = yaml.safe_load(
            (self.directory / "config_mdt_var.yaml").read_text()
        )
        variables["temperature_2m"]["ghcnh"] = "obs_changed"
        variables["temperature_2m"]["gcafs"] = "model_changed"
        variables["temperature_2m"]["ndbc"] = "other_obs"
        variables["temperature_2m"]["gfs"] = "other_model"
        variables["wind_10m"]["ghcnh"] = "wind_obs_changed"
        variables["wind_10m"]["gcafs"] = "wind_model_changed"
        (self.directory / "config_mdt_var.yaml").write_text(yaml.safe_dump(variables))
        mdt = deepcopy(self.mdt)
        mdt["plots"]["temp_spatial"]["kwargs"]["col1"] = "preset_obs"
        mdt["plots"]["wind_scatter"]["kwargs"]["var1"] = "preset_obs"
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt, sort_keys=False))
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        groups = base["tasks"]["mdt_analysis"]["groups"]
        groups["pairing"] = ["pair_gcafs_ghcnh"]
        groups["data"] = ["gcafs_met", "ghcnh_obs"]
        groups["statistics"] = {"pair_gcafs_ghcnh": ["temp_stats"]}
        groups["plots"] = {
            "pair_gcafs_ghcnh": ["temp_spatial", "wind_scatter",
                                  "temp_vertical_profile", "temp_timeseries",
                                  "temp_conditional_quantile", "temp_radar",
                                  "temp_scatter"]
        }
        base["tasks"]["mdt_analysis"]["variable_lookups"] = {
            "statistics": {
                "temp_stats": {
                    "variable": "temperature_2m",
                    "observation": "ndbc",
                    "model": "gfs",
                },
            },
            "plots": {
                "temp_spatial": {
                    "variable": "temperature_2m",
                    "observation": "ghcnh",
                    "model": "gcafs",
                },
                "wind_scatter": {
                    "variable": "wind_10m",
                    "observation": "ghcnh",
                    "model": "gcafs",
                },
            },
        }
        for name in ("temp_vertical_profile", "temp_timeseries"):
            base["tasks"]["mdt_analysis"]["variable_lookups"]["plots"][name] = {
                "variable": "temperature_2m",
                "observation": "ghcnh",
                "model": "gcafs",
            }
        for name in ("temp_conditional_quantile", "temp_radar", "temp_scatter"):
            base["tasks"]["mdt_analysis"]["variable_lookups"]["plots"][name] = {
                "variable": "temperature_2m",
                "observation": "ghcnh",
                "model": "gcafs",
            }
        self.generate(base, script_dir=self.directory)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())

        for section, name, fields, expected in (
            ("statistics", "temp_stats", ("obs_var", "mod_var"), ("other_obs", "other_model")),
            ("plots", "temp_spatial", ("col1", "col2"), ("preset_obs", "model_changed")),
            ("plots", "wind_scatter", ("var1", "var2"), ("preset_obs", "wind_model_changed")),
        ):
            entry = output[section][name]
            self.assertNotIn("variable_lookup", entry)
            self.assertEqual(tuple(entry["kwargs"][field] for field in fields), expected)
        self.assertEqual(output["plots"]["temp_vertical_profile"]["kwargs"]["var2"], "press")
        for name in ("temp_vertical_profile", "temp_timeseries"):
            columns = output["plots"][name]["kwargs"]["columns"]
            self.assertEqual(list(columns), ["obs_changed", "model_changed"])
            self.assertEqual(columns["obs_changed"]["label"], base["app"]["truth_obs_model"].upper())
            self.assertEqual(columns["model_changed"]["label"], base["app"]["forecast_type"].upper())
        conditional = output["plots"]["temp_conditional_quantile"]["kwargs"]
        radar = output["plots"]["temp_radar"]["kwargs"]
        self.assertEqual((conditional["obs_col"], conditional["mod_col"]),
                         ("obs_changed", "model_changed"))
        self.assertEqual(radar["obs_col"], "obs_changed")
        self.assertEqual(radar["mod_cols"], ["model_changed"])
        scatter = output["plots"]["temp_scatter"]["kwargs"]
        self.assertEqual((scatter["x"], scatter["y"]),
                         ("obs_changed", "model_changed"))

    def test_variable_lookup_rejects_missing_or_invalid_mappings(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        groups = base["tasks"]["mdt_analysis"]["groups"]
        groups["statistics"] = {"pair_gcafs_ghcnh": ["temp_stats"]}
        groups["plots"] = {}
        base["tasks"]["mdt_analysis"]["variable_lookups"] = {
            "statistics": {"temp_stats": {}},
        }
        path = self.directory / "config_mdt.yaml"
        path.write_text(yaml.safe_dump(self.mdt))
        for lookup, error in (
            ({"variable": "missing", "observation": "ghcnh", "model": "gcafs"},
             "unknown variable mapping 'missing'"),
            ({"variable": "temperature_2m", "observation": "missing", "model": "gcafs"},
             "no valid observation mapping for 'missing'"),
            ({"variable": "temperature_2m", "observation": "ghcnh", "model": "missing"},
             "no valid model mapping for 'missing'"),
            ({"variable": "temperature_2m", "observation": "ghcnh"},
             "variable_lookup requires variable, observation, and model names"),
        ):
            with self.subTest(lookup=lookup):
                base["tasks"]["mdt_analysis"]["variable_lookups"]["statistics"]["temp_stats"] = lookup
                with self.assertRaisesRegex(ValueError, error):
                    self.generate(base, script_dir=self.directory)

        base["tasks"]["mdt_analysis"]["variable_lookups"]["statistics"]["temp_stats"] = {
            "variable": "temperature_2m", "observation": "ghcnh", "model": "gcafs",
        }
        mdt = deepcopy(self.mdt)
        del mdt["statistics"]["temp_stats"]["kwargs"]["mod_var"]
        path.write_text(yaml.safe_dump(mdt))
        with self.assertRaisesRegex(ValueError, "requires complete variable field pairs"):
            self.generate(base, script_dir=self.directory)

        base["tasks"]["mdt_analysis"]["variable_lookups"] = {
            "plots": {"missing": {"variable": "wind_10m", "observation": "ghcnh", "model": "gcafs"}},
        }
        with self.assertRaisesRegex(ValueError, "variable lookup refers to an unselected entry"):
            self.generate(base, script_dir=self.directory)

    def test_analysis_without_lookups_does_not_require_variable_file(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        del base["tasks"]["mdt_analysis"]["variable_lookups"]
        groups = base["tasks"]["mdt_analysis"]["groups"]
        groups["statistics"] = {}
        groups["plots"] = {"pair_gcafs_ghcnh": ["wind_scatter"]}
        mdt = deepcopy(self.mdt)
        mdt["plots"]["wind_scatter"]["kwargs"].update(
            var1="wind_speed", var2="WSPD_10maboveground",
        )
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))
        (self.directory / "config_mdt_var.yaml").unlink()
        self.generate(base, script_dir=self.directory)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        self.assertEqual(output["plots"]["wind_scatter"]["kwargs"]["var2"], "WSPD_10maboveground")

    def test_selected_placeholder_requires_variable_lookup(self):
        for section, entry in (("statistics", "temp_stats"), ("plots", "wind_scatter")):
            with self.subTest(section=section):
                base = deepcopy(self.base)
                base["task_list"] = ["mdt_analysis"]
                task = base["tasks"]["mdt_analysis"]
                task["groups"]["statistics"] = {}
                task["groups"]["plots"] = {}
                task["groups"][section] = {"pair_gcafs_ghcnh": [entry]}
                del task["variable_lookups"]
                with self.assertRaisesRegex(ValueError, "unresolved variable fields.*variable_lookups"):
                    self.generate(base)

    def test_added_catalogue_entries_resolve_for_selected_plots_and_statistics(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"]["statistics"] = {
            "pair_gcafs_ghcnh": ["dewpoint_stats", "pressure_stats", "uwind_stats", "vwind_stats"],
        }
        task["groups"]["plots"] = {"pair_gcafs_ghcnh": ["temp_taylor"]}
        task["variable_lookups"] = {
            "statistics": {
                name: {"variable": variable, "observation": "era5", "model": "gcafs"}
                for name, variable in (
                    ("dewpoint_stats", "dewpoint"),
                    ("pressure_stats", "pressure"),
                    ("uwind_stats", "u_wind_10m"),
                    ("vwind_stats", "v_wind_10m"),
                )
            },
            "plots": {
                "temp_taylor": {"variable": "temperature_2m", "observation": "ish", "model": "gfs"},
            },
        }
        self.generate(base)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        for name, expected in (
            ("dewpoint_stats", ("dewpoint_temperature_2m", "DPT")),
            ("pressure_stats", ("surface_pressure", "PRES")),
            ("uwind_stats", ("u_wind_10m", "UGRD")),
            ("vwind_stats", ("v_wind_10m", "VGRD")),
        ):
            kwargs = output["statistics"][name]["kwargs"]
            self.assertEqual((kwargs["obs_var"], kwargs["mod_var"]), expected)
        kwargs = output["plots"]["temp_taylor"]["kwargs"]
        self.assertEqual((kwargs["col1"], kwargs["col2"]), ("t2m", "TMP_2maboveground"))

    def test_pairing_assignments_fill_statistics_and_plot_inputs(self):
        first = "pair_gcafs_ghcnh"
        second = "pair_gcafs_ghcnh_2"
        mdt = deepcopy(self.mdt)
        mdt["pairing"][second] = deepcopy(mdt["pairing"][first])
        mdt["statistics"]["temp_stats"]["input"] = "old_pairing"
        mdt["plots"]["wind_scatter"]["kwargs"]["savename"] = "custom.png"
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        groups = base["tasks"]["mdt_analysis"]["groups"]
        groups["pairing"] = [first, second]
        lookup = {"variable": "temperature_2m", "observation": "ghcnh", "model": "gcafs"}
        base["tasks"]["mdt_analysis"]["variable_lookups"] = {
            "statistics": {name: lookup for name in ("temp_stats", "dewpoint_stats", "wind_stats")},
            "plots": {name: lookup for name in ("wind_scatter", "temp_spatial")},
        }
        cases = (
            (
                {first: ["temp_stats", "dewpoint_stats"], second: ["wind_stats"]},
                [{first: ["wind_scatter"]}, {second: ["temp_spatial"]}],
            ),
            (
                yaml.safe_load(
                    "value:\n  - pair_gcafs_ghcnh:[temp_stats, dewpoint_stats]\n"
                    "  - pair_gcafs_ghcnh_2:[wind_stats]\n"
                )["value"],
                yaml.safe_load(
                    "value:\n  - pair_gcafs_ghcnh:[wind_scatter]\n"
                    "  - pair_gcafs_ghcnh_2:[temp_spatial]\n"
                )["value"],
            ),
        )
        for statistics, plots in cases:
            with self.subTest(statistics=statistics):
                groups["statistics"] = statistics
                groups["plots"] = plots
                self.generate(base, script_dir=self.directory)
                output = yaml.safe_load(
                    (self.directory / "config_mdt_analysis.yaml").read_text()
                )
                self.assertEqual(
                    {name: config["input"] for name, config in output["statistics"].items()},
                    {"temp_stats": first, "dewpoint_stats": first, "wind_stats": second},
                )
                self.assertEqual(
                    {name: config["input"] for name, config in output["plots"].items()},
                    {"wind_scatter": first, "temp_spatial": second},
                )
                self.assertEqual(
                    {name: config["kwargs"]["savename"] for name, config
                     in output["statistics"].items()},
                    {
                        "temp_stats": "gcafs_ghcnh_temp_stats.md",
                        "dewpoint_stats": "gcafs_ghcnh_dewpoint_stats.md",
                        "wind_stats": "gcafs_ghcnh_2_wind_stats.md",
                    },
                )
                self.assertEqual(
                    {name: config["kwargs"]["savename"] for name, config
                     in output["plots"].items()},
                    {"wind_scatter": "custom.png",
                     "temp_spatial": "gcafs_ghcnh_2_temp_spatial.png"},
                )
                self.assertEqual(
                    output["plots"]["temp_spatial"]["kwargs"]["title"],
                    f"{base['app']['forecast_type'].upper()} vs. "
                    f"{base['app']['truth_obs_model'].upper()} 2m Temperature Bias",
                )
        self.assertEqual(
            yaml.safe_load((self.directory / "config_mdt.yaml").read_text()), mdt
        )

        groups["statistics"] = "pair_gcafs_ghcnh:[temp_stats, dewpoint_stats, wind_stats]"
        groups["plots"] = {first: ["temp_spatial", "wind_scatter"]}
        self.generate(base, script_dir=self.directory)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        self.assertTrue(all(item["input"] == first for item in output["statistics"].values()))

        groups["statistics"] = ["temp_stats"]
        groups["plots"] = []
        lookups = base["tasks"]["mdt_analysis"]["variable_lookups"]
        original_lookups = deepcopy(lookups)
        base["tasks"]["mdt_analysis"]["variable_lookups"] = {
            "statistics": {"temp_stats": original_lookups["statistics"]["temp_stats"]},
        }
        self.generate(base, script_dir=self.directory)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        self.assertEqual(output["statistics"]["temp_stats"]["input"], "old_pairing")
        self.assertEqual(
            output["statistics"]["temp_stats"]["kwargs"]["savename"],
            "old_pairing_temp_stats.md",
        )

        groups["statistics"] = ["dewpoint_stats"]
        base["tasks"]["mdt_analysis"]["variable_lookups"] = {
            "statistics": {"dewpoint_stats": original_lookups["statistics"]["dewpoint_stats"]},
        }
        with self.assertRaisesRegex(ValueError, "requires a pairing input for its savename"):
            self.generate(base, script_dir=self.directory)

    def test_plot_title_pair_names_require_two_parts(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        base["tasks"]["mdt_analysis"]["variable_lookups"] = {
            "plots": {"temp_spatial": {
                "variable": "temperature", "observation": "igra", "model": "gfs",
            }},
        }
        base["tasks"]["mdt_analysis"]["groups"] = {"plots": ["temp_spatial"]}
        mdt = deepcopy(self.mdt)
        plot = mdt["plots"]["temp_spatial"]
        plot["kwargs"]["savename"] = "fixed.png"
        plot["kwargs"]["title"] = "{{ pair_first | upper }} vs. {{ pair_second | upper }}"
        path = self.directory / "config_mdt.yaml"
        for pairing, error in (
            (None, "requires a pairing input for its title"),
            ("pair_single", "requires a pairing name with two parts for its title"),
            ("pair_first_", "requires a pairing name with two parts for its title"),
            ("pair_first__info", "requires a pairing name with two parts for its title"),
        ):
            with self.subTest(pairing=pairing):
                plot["input"] = pairing
                path.write_text(yaml.safe_dump(mdt))
                with self.assertRaisesRegex(ValueError, error):
                    self.generate(base, script_dir=self.directory)

        plot["kwargs"]["title"] = "Custom title"
        path.write_text(yaml.safe_dump(mdt))
        self.generate(base, script_dir=self.directory)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        self.assertEqual(output["plots"]["temp_spatial"]["kwargs"]["title"], "Custom title")

    def test_plot_title_ignores_full_pair_info(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        base["tasks"]["mdt_analysis"]["variable_lookups"] = {
            "plots": {"temp_spatial": {
                "variable": "temperature", "observation": "igra", "model": "gfs",
            }},
        }
        base["tasks"]["mdt_analysis"]["groups"] = {"plots": ["temp_spatial"]}
        mdt = deepcopy(self.mdt)
        mdt["plots"]["temp_spatial"]["input"] = "pair_gfs_ishlite_t10m_extra"
        mdt["plots"]["temp_spatial"]["kwargs"]["title"] = (
            "{{ pair_first | upper }} vs. {{ pair_second | upper }} 2m Temperature Bias"
        )
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))
        self.generate(base, script_dir=self.directory)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        kwargs = output["plots"]["temp_spatial"]["kwargs"]
        self.assertEqual(kwargs["title"], "GFS vs. ISHLITE 2m Temperature Bias")
        self.assertEqual(kwargs["savename"], "gfs_ishlite_t10m_extra_temp_spatial.png")

    def test_plot_titles_use_app_names_instead_of_pair_names(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        base["app"]["forecast_type"] = "custom_model"
        base["app"]["truth_obs_model"] = "custom_obs"
        task = base["tasks"]["mdt_analysis"]
        task["groups"] = {
            "pairing": ["pair_gfs_igra"],
            "plots": {"pair_gfs_igra": ["wind_scatter", "aod_scatter"]},
        }
        lookup = {"variable": "temperature", "observation": "igra", "model": "gfs"}
        task["variable_lookups"] = {"plots": {"wind_scatter": lookup, "aod_scatter": lookup}}
        self.generate(base)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        wind = output["plots"]["wind_scatter"]["kwargs"]
        self.assertEqual(wind["title"], "CUSTOM_MODEL vs. CUSTOM_OBS 10m Wind Speed")
        self.assertEqual(wind["savename"], "gfs_igra_wind_scatter.png")
        self.assertEqual(
            output["plots"]["aod_scatter"]["kwargs"]["title"],
            "CUSTOM_MODEL vs CUSTOM_OBS AOD",
        )

    def test_pairing_assignments_reject_invalid_references(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        groups = base["tasks"]["mdt_analysis"]["groups"]
        groups["pairing"] = ["pair_gcafs_ghcnh"]
        groups["statistics"] = {}
        groups["plots"] = {}
        for section, entry in (("statistics", "temp_stats"), ("plots", "temp_spatial")):
            for assignment in (
                {"missing_pair": [entry]},
                f"missing_pair:[{entry}]",
            ):
                with self.subTest(section=section, assignment=assignment):
                    invalid = deepcopy(base)
                    invalid["tasks"]["mdt_analysis"]["groups"][section] = assignment
                    with self.assertRaisesRegex(
                        ValueError,
                        f"Task 'mdt_analysis': {section} input 'missing_pair' "
                        "is not selected in pairing, reductions, or combine",
                    ):
                        self.generate(invalid)
        for assignments, error in (
            ({"pair_gcafs_ghcnh": ["missing"]}, "unknown statistics entries"),
            ([{"pair_gcafs_ghcnh": ["temp_stats"]},
              {"pair_gcafs_ghcnh": ["temp_stats"]}], "duplicate statistics entry"),
            ({"pair_gcafs_ghcnh": "temp_stats"}, "invalid statistics assignment"),
            (["pair_gcafs_ghcnh:[temp_stats"], "invalid statistics assignment"),
        ):
            with self.subTest(assignments=assignments):
                groups["statistics"] = assignments
                with self.assertRaisesRegex(ValueError, error):
                    self.generate(base)

    def test_mdt_options_dates_reject_invalid_cycles(self):
        for cycles, error in (
            ({"start": "2026-05-01", "step": 1}, "common.cycles.stop"),
            ({"start": "2026-05-02", "stop": "2026-05-01", "step": 1},
             "common.cycles.stop"),
            ({"start": "2026-05-01", "stop": "2026-05-02", "step": -1},
             "common.cycles.step"),
            ({"start": "2026-05-01", "stop": "2026-05-02", "step": True},
             "common.cycles.step"),
        ):
            with self.subTest(cycles=cycles):
                base = deepcopy(self.base)
                base["task_list"] = ["mdt_prep"]
                base["common"]["cycles"] = cycles
                with self.assertRaisesRegex((ValueError, TypeError), error):
                    self.generate(base)

    def test_mdt_kwargs_dates_reject_missing_cycle_stop(self):
        for name in ("gefs_aer", "aeronet_obs"):
            with self.subTest(name=name):
                base = deepcopy(self.base)
                base["task_list"] = ["mdt_prep"]
                base["tasks"]["mdt_prep"]["groups"] = {"data": [name]}
                base["common"]["cycles"] = {"start": "2026-05-01", "step": 1}
                with self.assertRaisesRegex(ValueError, "common.cycles.stop"):
                    self.generate(base)

    def test_common_contains_selected_launcher_and_analysis_processes(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        base["app"]["platform"] = "ursa"
        base["tasks"]["mdt_analysis"]["hpc"]["nprocs"] = 7
        self.generate(base)
        common = yaml.safe_load((self.directory / "config_common.yaml").read_text())
        self.assertEqual(common["run_cmd"], "srun --label --distribution=block:block")
        self.assertEqual(common["nprocs_mdt_analysis"], 7)
        self.assertIs(common["task_mdt_prep"], False)

        del base["tasks"]["mdt_analysis"]["hpc"]["nprocs"]
        self.generate(base)
        common = yaml.safe_load((self.directory / "config_common.yaml").read_text())
        self.assertEqual(common["nprocs_mdt_analysis"], 1)

        base["tasks"]["mdt_analysis"]["hpc"]["nprocs"] = 0
        with self.assertRaisesRegex(ValueError, "nprocs.*positive"):
            self.generate(base)

    def test_platform_loader_selects_launcher(self):
        config_path = self.directory / "base.yaml"
        config_path.write_text(yaml.safe_dump(self.base))
        generator = setup.ConfigGenerator(config_path)
        generator.load_config()
        generator.load_config_platform()
        common = generator.build_task_config("common", ["config_common"])
        self.assertEqual(common["run_cmd"], "srun")
        self.assertEqual(common["nprocs_mdt_analysis"], 4)
        self.assertIs(common["task_mdt_prep"], True)

    def test_analysis_uses_common_launcher_and_processes(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        base["app"]["platform"] = "ursa"
        base["tasks"]["mdt_analysis"]["hpc"]["nprocs"] = 7
        self.generate(base)

        case = self.directory / "case"
        (case / "configs").mkdir(parents=True)
        for name in ("config_common.yaml", "config_mdt_analysis.yaml"):
            (case / "configs" / name).write_text((self.directory / name).read_text())
        bindir = self.directory / "bin"
        bindir.mkdir()
        for name, body in {
            "mdt": "exit 0",
            "cpreq": 'cp "$@"',
            "srun": (
                'printf "%s\\n" "$@" > "$LAUNCH_ARGS"\n'
                'printf "%s\\n" "$CARTOPY_DATA_DIR" > "$CARTOPY_PATH"\n'
                'printf "statistics\\n" > "$DATA/results.md"\n'
                'printf "plot\\n" > "$DATA/results.png"'
            ),
            "err_chk": "exit 0",
            "err_exit": 'echo "$@" >&2; exit 1',
            "prep_step": ":",
        }.items():
            path = bindir / name
            path.write_text(f"#!/usr/bin/env bash\n{body}\n")
            path.chmod(0o755)
        env = {
            **os.environ,
            "PATH": f"{bindir}:{Path(sys.executable).parent}:{os.environ['PATH']}",
            "USHufsvrf": str(ROOT / "ush"),
            "exp_case_path": str(case),
            "DATA": str(self.directory),
            "LAUNCH_ARGS": str(self.directory / "launch_args"),
            "CONDA_PREFIX": str(self.directory / "mdt environment"),
            "COMIN": str(self.directory / "com in"),
            "COMOUT": str(self.directory / "com out"),
            "FIXufsvrf": str(self.directory / "fix"),
            "CARTOPY_PATH": str(self.directory / "cartopy_path"),
        }
        natural_earth = self.directory / "fix" / "data_ursa" / "NaturalEarth"
        natural_earth.mkdir(parents=True)
        Path(env["COMOUT"]).mkdir()
        prestaged = (
            self.directory / "fix" / "data_ursa" / "ctest"
            / base["app"]["forecast_type"] / "mdt_zarr" / "zarr_stores"
        )
        prestaged.mkdir(parents=True)
        common_path = case / "configs" / "config_common.yaml"
        common = yaml.safe_load(common_path.read_text())
        common["run_type"] = "production"
        common_path.write_text(yaml.safe_dump(common))
        # macOS may not permit raising the stack limit to unlimited.
        command = [
            "bash", "-c", 'ulimit() { :; }; export -f ulimit; exec bash "$1"',
            "--", str(ROOT / "scripts" / "exufsvrf_mdt_analysis.sh"),
        ]
        result = subprocess.run(
            command, cwd=self.directory, env=env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            (self.directory / "launch_args").read_text().splitlines(),
            ["--label", "--distribution=block:block", "-n", "7",
             str(self.directory / "mdt environment" / "bin" / "python"),
             "-m", "mdt.allocation", "config_mdt_analysis.yaml"],
        )
        self.assertEqual(
            (self.directory / "cartopy_path").read_text().strip(), str(natural_earth),
        )
        self.assertEqual((Path(env["COMOUT"]) / "results.md").read_text(), "statistics\n")
        self.assertEqual((Path(env["COMOUT"]) / "results.png").read_text(), "plot\n")

        (self.directory / "launch_args").unlink()
        for field, value, error in (
            ("nprocs_mdt_analysis", 0, "Invalid run_cmd or nprocs_mdt_analysis"),
            ("run_cmd", "   ", "Invalid run_cmd or nprocs_mdt_analysis"),
            ("task_mdt_prep", "invalid", "Invalid task_mdt_prep"),
        ):
            with self.subTest(field=field):
                invalid = {**common, field: value}
                common_path.write_text(yaml.safe_dump(invalid))
                result = subprocess.run(
                    command, cwd=self.directory, env=env, capture_output=True, text=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
                self.assertFalse((self.directory / "launch_args").exists())

        common_path.write_text(yaml.safe_dump({
            **common, "task_mdt_prep": True, "run_type": "ctest",
        }))
        result = subprocess.run(
            command, cwd=self.directory, env=env, capture_output=True, text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.directory / "launch_args").exists())

        source = self.directory / "com in" / "zarr_stores"
        source.mkdir(parents=True)
        (source / "store").write_text("prepared data")
        result = subprocess.run(
            command, cwd=self.directory, env=env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            (self.directory / "zarr_stores" / "store").read_text(), "prepared data",
        )
        (self.directory / "launch_args").unlink()
        natural_earth.rmdir()
        result = subprocess.run(
            command, cwd=self.directory, env=env, capture_output=True, text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Natural Earth directory not found", result.stderr)
        self.assertFalse((self.directory / "launch_args").exists())

    def test_common_leadtimes_are_rejected(self):
        base = deepcopy(self.base)
        base["common"]["leadtimes"] = {"start": 0, "step": 1, "stop": 6}
        with self.assertRaisesRegex(ValueError, "common.leadtimes.*not supported"):
            self.generate(base)

    def test_mdt_file_path_templates(self):
        template = "{{ HOMEufsvrf }}/fix/data_{{ app.platform }}/ctest/gefs*/{{ hh }}/chem/pgrb2ap25/*.grib2"
        mdt = deepcopy(self.mdt)
        mdt["data"]["gcafs_aod"]["kwargs"]["files"] = template
        mdt_path = self.directory / "config_mdt.yaml"
        mdt_path.write_text(yaml.safe_dump(mdt))

        for start, hour, platform in (
            ("2023-01-01T00:00:00", "00", "ursa"),
            ("2023-01-01T06:00:00", "06", "hercules"),
            (datetime(2023, 1, 1, 12), "12", "orion"),
        ):
            with self.subTest(start=start, platform=platform):
                base = deepcopy(self.base)
                base["app"]["platform"] = platform
                base["task_list"] = ["mdt_prep"]
                base["tasks"]["mdt_prep"]["groups"] = {"data": ["gcafs_aod", "gefs_aod"]}
                base["common"]["cycles"]["start"] = start
                base["common"]["cycles"]["stop"] = "2023-01-02T18:00:00"
                generator = self.generate(base, script_dir=self.directory)
                output = yaml.safe_load(
                    (self.directory / "config_mdt_prep.yaml").read_text()
                )
                kwargs = output["data"]["gcafs_aod"]["kwargs"]
                self.assertEqual(
                    kwargs["files"],
                    f"{generator.repo_dir}/fix/data_{platform}/ctest/gefs*/{hour}/chem/pgrb2ap25/*.grib2",
                )
                self.assertEqual(kwargs["filters"], mdt["data"]["gcafs_aod"]["kwargs"]["filters"])
                self.assertEqual(output["data"]["gefs_aod"]["kwargs"]["start_date"], "2023-01-01")
                self.assertEqual(output["data"]["gefs_aod"]["kwargs"]["end_date"], "2023-01-02")

        self.assertEqual(
            yaml.safe_load(mdt_path.read_text())["data"]["gcafs_aod"]["kwargs"]["files"],
            template,
        )

    def test_sample_task_leadtimes_and_postprocessing(self):
        cases = (
            ("config_base_hrrrcast_hrrr_ctest.yaml", {"start": 0, "end": 6, "step": 3}),
            ("config_base_eagle_gfs_ctest.yaml", {"start": 6, "end": 24, "step": 6}),
        )
        for filename, expected in cases:
            with self.subTest(sample=filename):
                with (ROOT / "parm" / "config_samples" / filename).open() as stream:
                    base = yaml.safe_load(stream)
                self.generate(base)
                grid = yaml.safe_load((self.directory / "config_vx_grid2grid.yaml").read_text())
                post = yaml.safe_load((self.directory / "config_postwxvx_grid.yaml").read_text())
                self.assertEqual(grid["leadtimes"], base["vx_grid2grid"]["leadtimes"])
                self.assertEqual(post["leadtimes"], expected)

        with (ROOT / "parm" / "config_samples" / "config_base_eagle_gfs_ctest.yaml").open() as stream:
            base = yaml.safe_load(stream)
        base["vx_grid2obs"]["leadtimes"] = {"start": 0, "step": 3, "stop": 18}
        base["prewxvx"]["leadtimes"] = {"step": 3, "stop": 12}
        self.generate(base)
        obs = yaml.safe_load((self.directory / "config_postwxvx_obs.yaml").read_text())
        pre = yaml.safe_load((self.directory / "config_prewxvx.yaml").read_text())
        grid = yaml.safe_load((self.directory / "config_postwxvx_grid.yaml").read_text())
        self.assertEqual(obs["leadtimes"], {"start": 0, "end": 18, "step": 3})
        self.assertEqual((pre["lead_time"], pre["freq"]), (12, "3h"))
        self.assertEqual(grid["leadtimes"], {"start": 6, "end": 24, "step": 6})

    def test_profile_labels_resolve_from_app_names(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        base["app"]["forecast_type"] = "custom_model"
        base["app"]["truth_obs_model"] = "custom_obs"
        task = base["tasks"]["mdt_analysis"]
        task["groups"] = {
            "pairing": ["pair_gfs_igra", "pair_gcafs_ghcnh"],
            "plots": {
                "pair_gfs_igra": ["temp_vertical_profile"],
                "pair_gcafs_ghcnh": ["temp_timeseries"],
            },
        }
        task["variable_lookups"] = {
            "plots": {
                "temp_vertical_profile": {
                    "variable": "temperature", "observation": "igra", "model": "gfs",
                },
                "temp_timeseries": {
                    "variable": "temperature_2m", "observation": "ghcnh", "model": "gcafs",
                },
            },
        }
        mdt = deepcopy(self.mdt)
        mdt["plots"]["temp_vertical_profile"]["kwargs"]["extra"] = [
            "{{ pair_first | upper }}", "{{ runtime_only }}"
        ]
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt, sort_keys=False))
        self.generate(base, script_dir=self.directory)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        kwargs = output["plots"]["temp_vertical_profile"]["kwargs"]
        columns = kwargs["columns"]
        self.assertEqual(columns["temp"]["label"], "CUSTOM_OBS")
        self.assertEqual(columns["temperature"]["label"], "CUSTOM_MODEL")
        self.assertEqual(kwargs["extra"], ["GFS", "{{ runtime_only }}"])
        columns = output["plots"]["temp_timeseries"]["kwargs"]["columns"]
        self.assertEqual([entry["label"] for entry in columns.values()], ["CUSTOM_OBS", "CUSTOM_MODEL"])

    def test_nested_plot_pair_labels_require_valid_pairing(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"] = {"plots": ["temp_vertical_profile"]}
        task["variable_lookups"] = {
            "plots": {"temp_vertical_profile": {
                "variable": "temperature", "observation": "igra", "model": "gfs",
            }},
        }
        mdt = deepcopy(self.mdt)
        plot = mdt["plots"]["temp_vertical_profile"]
        plot["kwargs"]["savename"] = "fixed.png"
        plot["kwargs"]["columns"]["obs_col"]["label"] = "{{ pair_second | upper }}"
        for pairing, error in (
            (None, "requires a pairing input for its columns"),
            ("pair_single", "requires a pairing name with two parts for its columns"),
        ):
            with self.subTest(pairing=pairing):
                plot["input"] = pairing
                (self.directory / "config_mdt.yaml").write_text(
                    yaml.safe_dump(mdt, sort_keys=False)
                )
                with self.assertRaisesRegex(ValueError, error):
                    self.generate(base, script_dir=self.directory)

    def test_analysis_selects_reductions(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        self.generate(base)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        self.assertEqual(
            output["reductions"]["gfs_igra_profile_average"],
            self.mdt["reductions"]["gfs_igra_profile_average"],
        )
        self.assertEqual(output["statistics"]["temp_stats"]["input"], "gfs_igra_profile_average")
        self.assertEqual(output["plots"]["temp_vertical_profile"]["input"], "gfs_igra_profile_average")

    def test_statistics_and_plots_select_pairing_reduction_and_combine(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"] = {
            "statistics": {
                "pair_gfs_igra": ["dewpoint_stats"],
                "gfs_igra_profile_average": ["temp_stats"],
                "model_comparison": ["aod_stats"],
            },
            "plots": [
                "pair_gfs_igra:[wind_scatter]",
                {"gfs_igra_profile_average": ["temp_vertical_profile"]},
                {"model_comparison": ["temp_taylor"]},
            ],
            "combine": ["model_comparison"],
            "reductions": ["gfs_igra_profile_average"],
            "pairing": ["pair_gfs_igra"],
        }
        lookup = {"variable": "temperature", "observation": "igra", "model": "gfs"}
        task["variable_lookups"] = {
            "statistics": {name: lookup for name in ("dewpoint_stats", "temp_stats", "aod_stats")},
            "plots": {name: lookup for name in ("wind_scatter", "temp_vertical_profile", "temp_taylor")},
        }
        self.generate(base)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        self.assertEqual(
            {name: entry["input"] for name, entry in output["statistics"].items()},
            {"dewpoint_stats": "pair_gfs_igra", "temp_stats": "gfs_igra_profile_average",
             "aod_stats": "model_comparison"},
        )
        self.assertEqual(
            {name: entry["input"] for name, entry in output["plots"].items()},
            {"wind_scatter": "pair_gfs_igra", "temp_vertical_profile": "gfs_igra_profile_average",
             "temp_taylor": "model_comparison"},
        )
        self.assertEqual(
            output["plots"]["temp_taylor"]["kwargs"]["label1"],
            f"{base['app']['forecast_type'].upper()} vs {base['app']['truth_obs_model'].upper()}",
        )

    def test_statistics_and_plots_reject_unselected_or_ambiguous_inputs(self):
        for section in ("statistics", "plots"):
            for input_name in ("gfs_igra_profile_average", "model_comparison"):
                with self.subTest(section=section, input_name=input_name):
                    base = deepcopy(self.base)
                    base["task_list"] = ["mdt_analysis"]
                    task = base["tasks"]["mdt_analysis"]
                    task["groups"] = {section: {input_name: []}}
                    task["variable_lookups"] = {}
                    with self.assertRaisesRegex(ValueError, "is not selected in pairing, reductions, or combine"):
                        self.generate(base)
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"] = {
            "pairing": ["pair_gfs_igra"],
            "reductions": ["pair_gfs_igra"],
            "statistics": {"pair_gfs_igra": ["temp_stats"]},
        }
        mdt = deepcopy(self.mdt)
        mdt["reductions"]["pair_gfs_igra"] = deepcopy(
            mdt["reductions"]["gfs_igra_profile_average"]
        )
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))
        with self.assertRaisesRegex(ValueError, "input 'pair_gfs_igra' is ambiguous"):
            self.generate(base, script_dir=self.directory)

    def test_selected_mdt_sections_and_existing_task(self):
        sample = ROOT / "parm" / "config_samples" / "config_base_hrrrcast_hrrr_ctest.yaml"
        base = yaml.safe_load(sample.read_text())
        base["tasks"]["mdt_prep"] = deepcopy(self.base["tasks"]["mdt_prep"])
        base["nco_vars"]["COMINgcafs"] = self.base["nco_vars"]["COMINgcafs"]
        base["task_list"] = ["vx_grid2grid", "mdt_prep"]
        self.generate(base)

        existing = yaml.safe_load((self.directory / "config_vx_grid2grid.yaml").read_text())
        self.assertEqual(existing["ncdiffs"], base["vx_grid2grid"]["ncdiffs"])
        self.assertIn("variables", existing)

        output = yaml.safe_load((self.directory / "config_mdt_prep.yaml").read_text())
        self.assertEqual(set(output), {"data", "prep"})
        self.assertEqual(set(output["data"]), {"gcafs_met", "ghcnh_obs"})
        self.assertEqual(output["prep"], self.mdt["prep"])
        self.assertEqual(
            output["data"]["gcafs_met"]["kwargs"]["filters"],
            self.mdt["data"]["gcafs_met"]["kwargs"]["filters"],
        )
        self.assertEqual(output["data"]["ghcnh_obs"]["options"]["dates"], ["2026-11-04"])

    def test_new_mdt_task_and_invalid_references(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_new"]
        base["tasks"]["mdt_new"] = {"groups": {"data": ["gcafs_aod"]}}
        self.generate(base)
        output = yaml.safe_load((self.directory / "config_mdt_new.yaml").read_text())
        expected = deepcopy(self.mdt["data"]["gcafs_aod"])
        expected["kwargs"]["files"] = [
            f"{ROOT}/fix/data_{base['app']['platform']}/ctest/gcafs/forecast"
            "/gefs.2026050[1-7]/12/chem/pgrb2ap25/*.grib2",
        ]
        self.assertEqual(output, {"data": {"gcafs_aod": expected}})

        for groups, error in (
            (["data"], "'groups' must be a mapping"),
            ({"unknown": ["x"]}, "unknown MDT section"),
            ({"data": ["missing"]}, "unknown data entries"),
            ({"data": "gcafs_aod"}, "invalid names"),
        ):
            with self.subTest(groups=groups):
                base["tasks"]["mdt_new"]["groups"] = groups
                with self.assertRaisesRegex(ValueError, error):
                    self.generate(base)

    def test_mdt_file_is_required_only_for_mdt_tasks(self):
        sample = ROOT / "parm" / "config_samples" / "config_base_hrrrcast_hrrr_ctest.yaml"
        base = yaml.safe_load(sample.read_text())
        base["tasks"]["mdt_prep"] = deepcopy(self.base["tasks"]["mdt_prep"])
        base["task_list"] = ["vx_grid2grid"]
        self.generate(base, script_dir=self.directory)

        base["task_list"] = ["mdt_prep"]
        with self.assertRaises(FileNotFoundError):
            self.generate(base, script_dir=self.directory)


if __name__ == "__main__":
    unittest.main()
