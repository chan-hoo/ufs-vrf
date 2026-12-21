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
            self.experiment_base = yaml.safe_load(stream)
        self.base = deepcopy(self.experiment_base)
        self.base["app"].update(forecast_type="gcafs", truth_obs_model="aeronet", platform="gaea-c6")
        data = ["gefs_aod", "gcafs_aod", "aeronet_obs"]
        self.base["tasks"]["mdt_prep"]["groups"] = {"data": data}
        self.base["tasks"]["mdt_analysis"]["groups"] = {
            "data": data,
            "pairing": ["pair_gefs_aeronet", "pair_gcafs_aeronet"],
            "combine": ["model_comparison"],
            "statistics": {"model_comparison": ["aod_550"]},
            "plots": {"model_comparison": {
                name: ["aod_550"] for name in ("scatter", "spatial", "taylor", "timeseries_bias")
            }},
            "save": ["save_aeronet_obs", "save_paired_gefs", "save_paired_gcafs", "save_model_comparison"],
        }
        roles = {"observation": "{{ app.truth_obs_model | lower }}", "model": "{{ app.forecast_type }}"}
        self.base["tasks"]["mdt_analysis"]["variable_lookups"] = {
            "statistics": {"model_comparison": roles},
            "plots": {"model_comparison": roles.copy()},
        }
        with (ROOT / "parm" / "config_samples" / "config_base_mdt_gcafs_ghcnh_ctest.yaml").open() as stream:
            self.gcafs_base = yaml.safe_load(stream)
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

    def test_gefs_job_cards_export_gefs_comin_and_allow_remote_input(self):
        base = deepcopy(self.base)
        base["app"]["forecast_type"] = "gefs"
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
            self.assertNotIn("export COMINgcafs=", contents)
            subprocess.run(["bash", "-n", str(path)], check=True)

        base["nco_vars"]["COMINgefs"] = None
        base["task_list"] = ["mdt_prep"]
        contents = generator.generate_job_cards()[0].read_text()
        self.assertNotIn("export COMINgefs=", contents)
        self.assertNotIn("export COMINgcafs=", contents)

        del base["nco_vars"]["COMINgcafs"]
        contents = generator.generate_job_cards()[0].read_text()
        self.assertNotIn("export COMINgcafs=", contents)

        base["nco_vars"]["COMINgcafs"] = " "
        contents = generator.generate_job_cards()[0].read_text()
        self.assertNotIn("export COMINgcafs=", contents)
        base["nco_vars"]["COMINgefs"] = " "
        with self.assertRaisesRegex(ValueError, "nco_vars.COMINgefs must be"):
            generator.generate_job_cards()

    def test_gcafs_forecast_job_cards_export_configured_comins(self):
        base = deepcopy(self.base)
        base["nco_vars"].update(
            OPS_PATH=str(self.directory / "ops"),
            COMINgcafs="/forecast/gcafs",
            COMINgefs="/forecast/gefs",
        )
        base["task_list"] = ["mdt_prep", "mdt_analysis"]
        generator = setup.ConfigGenerator(self.directory / "base.yaml")
        generator.config = base
        generator.exp_cases_dir = self.directory / "cases"
        generator.platform_config = yaml.safe_load((ROOT / "parm" / "config_platform.yaml").read_text())

        for forecast, expected in (
            ("gcafs", {"COMINgcafs"}),
            ("gcafs_gefs", {"COMINgcafs", "COMINgefs"}),
        ):
            with self.subTest(forecast=forecast):
                base["app"]["forecast_type"] = forecast
                for path in generator.generate_job_cards():
                    contents = path.read_text()
                    for name in ("COMINgcafs", "COMINgefs"):
                        export = f'export {name}="${{{name}:-{base["nco_vars"][name]}}}"'
                        self.assertEqual(export in contents, name in expected)
                    subprocess.run(["bash", "-n", str(path)], check=True)

        base["nco_vars"]["COMINgefs"] = None
        contents = generator.generate_job_cards()[0].read_text()
        self.assertIn('export COMINgcafs="${COMINgcafs:-/forecast/gcafs}"', contents)
        self.assertNotIn("export COMINgefs=", contents)
        base["nco_vars"]["COMINgcafs"] = None
        contents = generator.generate_job_cards()[0].read_text()
        self.assertNotIn("export COMINgcafs=", contents)

        for name in ("COMINgcafs", "COMINgefs"):
            with self.subTest(invalid=name):
                base["nco_vars"][name] = " "
                with self.assertRaisesRegex(ValueError, f"nco_vars.{name} must be"):
                    generator.generate_job_cards()
                base["nco_vars"][name] = None

    def test_job_cards_default_missing_comins_to_null(self):
        base = deepcopy(self.base)
        base["nco_vars"]["OPS_PATH"] = str(self.directory / "ops")
        base["tasks"]["vx_grid2grid"] = {"hpc": {"nprocs": 1}}
        base["tasks"]["prewxvx"] = {"hpc": {"nprocs": 1}}
        generator = setup.ConfigGenerator(self.directory / "base.yaml")
        generator.config = base
        generator.exp_cases_dir = self.directory / "cases"
        generator.platform_config = yaml.safe_load((ROOT / "parm" / "config_platform.yaml").read_text())

        for forecast, task in (
            ("hrrrcast", "vx_grid2grid"),
            ("eagle", "prewxvx"),
            ("gfs", "vx_grid2grid"),
            ("global_workflow", "vx_grid2grid"),
        ):
            name = f"COMIN{forecast}"
            with self.subTest(forecast=forecast):
                base["app"]["forecast_type"] = forecast
                base["task_list"] = [task]
                base["nco_vars"].pop(name, None)
                contents = generator.generate_job_cards()[0].read_text()
                self.assertNotIn(f"export {name}=", contents)

                base["nco_vars"][name] = f"/forecast/{forecast}"
                contents = generator.generate_job_cards()[0].read_text()
                self.assertIn(
                    f'export {name}="${{{name}:-/forecast/{forecast}}}"', contents
                )

        base["nco_vars"].pop("COMINgcafs")
        env = setup.make_env(ROOT / "parm" / "templates", keep_trailing_newline=True)
        template = env.get_template("template.jobcard_task")
        with (
            patch.object(setup, "make_env", return_value=env),
            patch.object(env, "get_template", return_value=template),
            patch.object(template, "render", wraps=template.render) as render,
        ):
            generator.generate_job_cards()
        context = render.call_args.kwargs
        for forecast in ("hrrrcast", "eagle", "gcafs", "gefs", "gfs", "global_workflow"):
            name = f"COMIN{forecast}"
            self.assertIn(name, context)
            self.assertEqual(context[name], base["nco_vars"].get(name))

    def test_gefs_remote_config_generates_mdt_job_cards(self):
        base = deepcopy(self.base)
        base["app"]["forecast_type"] = "gefs"
        base["nco_vars"]["COMINgefs"] = None
        base["nco_vars"]["OPS_PATH"] = str(self.directory / "ops")
        generator = self.generate(base)
        generator.exp_cases_dir = self.directory / "cases"
        prep = yaml.safe_load((self.directory / "config_mdt_prep.yaml").read_text())
        files = prep["data"]["gcafs_aod"]["kwargs"]["files"]
        self.assertTrue(files)
        self.assertTrue(all(
            path.startswith(f'{ROOT}/fix/data_{base["app"]["platform"]}/ctest/gcafs/forecast/')
            and "{{" not in path for path in files
        ))
        for path in generator.generate_job_cards():
            contents = path.read_text()
            self.assertNotIn("export COMINgefs=", contents)
            self.assertNotIn("export COMINgcafs=", contents)
            subprocess.run(["bash", "-n", str(path)], check=True)

    def test_shared_plot_uses_lookup_variable_in_title(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        self.generate(base)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        forecast = base["app"]["forecast_type"].upper()
        observation = base["app"]["truth_obs_model"].upper()
        self.assertEqual(
            output["plots"]["spatial_model_comparison"]["kwargs"]["title"],
            f"{forecast} vs {observation} Bias aod_550",
        )
        self.assertEqual(output["plots"]["spatial_model_comparison"]["kwargs"]["col2"], "totAOD550")
        self.assertEqual(
            output["plots"]["scatter_model_comparison"]["kwargs"]["title"], f"{forecast} vs {observation} aod_550"
        )
        for name, fields in (
            ("spatial", ("col1", "col2")),
            ("scatter", ("var1", "var2")),
            ("taylor", ("var1", "var2")),
            ("timeseries_bias", ("var1", "var2")),
        ):
            kwargs = output["plots"][f"{name}_model_comparison"]["kwargs"]
            self.assertEqual(tuple(kwargs[field] for field in fields), ("aod_550nm", "totAOD550"))

    def test_shared_plot_expands_multiple_variable_lookups(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"]["plots"] = {"model_comparison": ["spatial"]}
        task["variable_lookups"]["plots"] = {
            "spatial": [
                {"variable": "aod_550", "observation": "aeronet", "model": "gefs",
                 "kwargs": {"vmin": -0.5, "title": "{{ variable | upper }} custom"}},
                {"variable": "aod_551", "observation": "aeronet", "model": "gefs"},
            ],
        }
        self.generate(base)
        plots = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["plots"]
        self.assertEqual(set(plots), {"spatial_model_comparison_aod_550", "spatial_model_comparison_aod_551"})
        first = plots["spatial_model_comparison_aod_550"]["kwargs"]
        second = plots["spatial_model_comparison_aod_551"]["kwargs"]
        self.assertEqual((first["col1"], first["col2"]), ("aod_550nm", "totAOD550"))
        self.assertEqual((second["col1"], second["col2"]), ("aod_551nm", "totAOD550"))
        self.assertEqual(first["title"], "AOD_550 custom")
        self.assertEqual(
            second["title"],
            f"{base['app']['forecast_type'].upper()} vs {base['app']['truth_obs_model'].upper()} Bias aod_551",
        )
        self.assertEqual(first["vmin"], -0.5)
        self.assertNotIn("vmin", second)
        self.assertEqual(first["savename"], "model_comparison_spatial_aod_550.png")
        self.assertEqual(second["savename"], "model_comparison_spatial_aod_551.png")

    def test_shared_plot_rejects_invalid_lookup_lists(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"]["plots"] = {"model_comparison": ["spatial"]}
        lookup = {"variable": "aod_550", "observation": "aeronet", "model": "gefs"}
        for value, error in (
            ([], "at least one variable lookup"),
            ([lookup, lookup], "duplicate generated plot name"),
            ([{**lookup, "variable": "../bad"}], "valid plot-name component"),
            ({**lookup, "kwargs": []}, "kwargs must be a mapping"),
        ):
            with self.subTest(value=value):
                task["variable_lookups"]["plots"] = {"spatial": value}
                with self.assertRaisesRegex(ValueError, error):
                    self.generate(base)
        task["groups"]["plots"] = {"model_comparison": ["unknown_spatial"]}
        task["variable_lookups"]["plots"] = {"unknown_spatial": lookup}
        with self.assertRaisesRegex(ValueError, "unknown plots entries"):
            self.generate(base)

    def test_flat_plot_lookups_reject_duplicate_generated_names(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"]["plots"] = {"model_comparison": ["spatial"]}
        lookup = {"variable": "aod_550", "observation": "aeronet", "model": "gefs"}
        task["variable_lookups"]["plots"] = {"spatial": lookup, "spatial_model_comparison": lookup}
        with self.assertRaisesRegex(ValueError, "duplicate plots lookup for 'spatial_model_comparison'"):
            self.generate(base)

    def test_shared_spatial_plot_handles_temperature_and_wind(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"]["pairing"].append("pair_gcafs_ghcnh")
        task["groups"]["plots"] = {"pair_gcafs_ghcnh": ["spatial"]}
        task["variable_lookups"]["plots"] = {
            "spatial": [
                {"variable": "temperature_2m", "observation": "ghcnh", "model": "gcafs"},
                {"variable": "wind_10m", "observation": "ghcnh", "model": "gcafs"},
            ],
        }
        self.generate(base)
        plots = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["plots"]
        temp = plots["spatial_gcafs_ghcnh_temperature_2m"]["kwargs"]
        wind = plots["spatial_gcafs_ghcnh_wind_10m"]["kwargs"]
        self.assertEqual((temp["col1"], temp["col2"]), ("temperature", "TMP"))
        self.assertEqual((wind["col1"], wind["col2"]), ("wind_speed", "WSPD_10maboveground"))
        self.assertTrue(temp["title"].endswith("temperature_2m"))
        self.assertTrue(wind["title"].endswith("wind_10m"))
        self.assertEqual(temp["cbar_kwargs"]["label"], "Bias (Model - Obs)")
        self.assertEqual(wind["cbar_kwargs"]["label"], "Bias (Model - Obs)")
        self.assertNotIn("cbar_label", temp)
        self.assertNotIn("cbar_label", wind)
        temp_plot = plots["spatial_gcafs_ghcnh_temperature_2m"]
        wind_plot = plots["spatial_gcafs_ghcnh_wind_10m"]
        for plot in (temp_plot, wind_plot):
            self.assertEqual(plot["region_mask"], "ipcc_ar6")
            self.assertEqual((plot["kwargs"]["lon_coord"], plot["kwargs"]["lat_coord"]), ("longitude", "latitude"))

    def test_legacy_plot_name_is_rejected(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"]["plots"] = {"model_comparison": ["aod_spatial"]}
        task["variable_lookups"]["plots"] = {
            "aod_spatial": {"variable": "aod_550", "observation": "aeronet", "model": "gefs"},
        }
        with self.assertRaisesRegex(ValueError, "unknown plots entries.*aod_spatial"):
            self.generate(base)

    def test_mdt_paths_resolve_nco_variables_and_cycle_hour(self):
        for start, hour in (
            ("2026-05-01T00:00:00", "00"),
            ("2026-05-01T06:00:00", "06"),
            (datetime(2026, 5, 1, 12), "12"),
        ):
            with self.subTest(start=start):
                base = deepcopy(self.gcafs_base)
                base["task_list"] = ["mdt_prep", "mdt_analysis"]
                base["common"]["cycles"]["start"] = start
                base["nco_vars"]["COMINgcafs"] = (
                    "{{ HOMEufsvrf }}/forecast data/{{ app.platform }}"
                )
                self.generate(base)
                expected = [
                    f"{ROOT}/forecast data/{base['app']['platform']}"
                    f"/gcafs.2026050[1-7]/{hour}/model/atmos/master"
                    f"/gcafs.t{hour}z.sflux.f{lead:03d}.grib2"
                    for lead in self.mdt["data"]["gcafs_met"]["kwargs"]["sel"]["lead_time"]
                ]
                for task in base["task_list"]:
                    output = yaml.safe_load(
                        (self.directory / f"config_{task}.yaml").read_text()
                    )
                    self.assertEqual(
                        output["data"]["gcafs_met"]["kwargs"]["files"], expected,
                    )

    def test_gefs_aerosol_uses_surface_level_in_generated_configs(self):
        base = deepcopy(self.experiment_base)
        base["task_list"] = ["mdt_prep", "mdt_analysis"]
        self.generate(base)
        for task in base["task_list"]:
            with self.subTest(task=task):
                output = yaml.safe_load((self.directory / f"config_{task}.yaml").read_text())
                self.assertEqual(
                    output["data"]["gefs_aer"]["kwargs"]["filters"],
                    {"typeOfFirstFixedSurface": 1},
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

    def test_explicit_mdt_dates_are_preserved_per_field(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_prep"]
        base["tasks"]["mdt_prep"]["groups"] = {
            "data": ["gefs_aod", "aeronet_obs", "gefs_aer", "surfrad_obs", "gfs_t2m", "ghcnh_obs"],
        }
        base["common"]["cycles"] = {"start": "2026-05-01", "stop": "2026-05-03", "step": 1}
        mdt = deepcopy(self.mdt)
        mdt["data"]["gefs_aod"]["kwargs"]["start_date"] = "2026-04-02"
        mdt["data"]["aeronet_obs"]["kwargs"]["end_date"] = "2026-06-05"
        mdt["data"]["gefs_aer"]["kwargs"]["dates"] = ["2024-03-01", "2024-03-04"]
        mdt["data"]["surfrad_obs"]["options"]["dates"] = ["2024-04-03"]
        mdt["data"]["gfs_t2m"]["kwargs"]["dates"] = None
        mdt["data"]["ghcnh_obs"]["options"]["start_date"] = "2026-04-02"
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))

        self.generate(base, script_dir=self.directory)
        data = yaml.safe_load((self.directory / "config_mdt_prep.yaml").read_text())["data"]
        self.assertEqual(
            (data["gefs_aod"]["kwargs"]["start_date"], data["gefs_aod"]["kwargs"]["end_date"]),
            ("2026-04-02", "2026-05-03"),
        )
        self.assertEqual(
            (data["aeronet_obs"]["kwargs"]["start_date"], data["aeronet_obs"]["kwargs"]["end_date"]),
            ("2026-05-01", "2026-06-05"),
        )
        self.assertEqual(data["gefs_aer"]["kwargs"]["dates"], ["2024-03-01", "2024-03-04"])
        self.assertEqual(data["surfrad_obs"]["options"]["dates"], ["2024-04-03"])
        self.assertEqual(data["gfs_t2m"]["kwargs"]["dates"], ["2026-05-01", "2026-05-02", "2026-05-03"])
        self.assertEqual(
            (data["ghcnh_obs"]["options"]["start_date"], data["ghcnh_obs"]["options"]["end_date"]),
            ("2026-04-02", "2026-05-03"),
        )

    def test_explicit_mdt_dates_do_not_require_cycles(self):
        config = {"data": {
            "one": {"kwargs": {"dates": ["2024-03-01"], "start_date": "2024-03-01", "end_date": "2024-03-02"}},
            "two": {"options": {"dates": ["2024-04-01"], "start_date": "2024-04-01", "end_date": "2024-04-02"}},
        }}
        original = deepcopy(config)
        setup.populate_mdt_date_fields(config, {})
        self.assertEqual(config, original)

    def test_mdt_options_preserve_explicit_end_date(self):
        config = {"data": {
            "one": {"options": {"start_date": None, "end_date": "2026-06-05"}},
            "two": {"options": {"start_date": None}},
        }}
        setup.populate_mdt_date_fields(
            config, {"start": "2026-05-01", "stop": "2026-05-03", "step": 1},
        )
        self.assertEqual(
            config["data"]["one"]["options"],
            {"start_date": "2026-05-01", "end_date": "2026-06-05"},
        )
        self.assertEqual(config["data"]["two"]["options"], {"start_date": "2026-05-01"})

    def test_prep_summary_resolves_pair_second(self):
        mdt = deepcopy(self.mdt)
        mdt["prep"]["summary_file"] = "prep_summary_{{ pair_second | lower }}.json"
        mdt["pairing"].pop("pair_era5_grid", None)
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

    def test_prep_summary_uses_exp_case_name_without_pairing(self):
        base = deepcopy(self.base)
        base["app"]["truth_obs_model"] = "OpenAQ"
        base["app"]["exp_case_name"] = "Experiment_One"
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
            self.assertEqual(output["prep"]["summary_file"], "prep_summary_experiment_one.json")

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
                base = deepcopy(self.gcafs_base)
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
                            f"/gcafs.{pattern}/12/model/atmos/master"
                            f"/gcafs.t12z.sflux.f{lead:03d}.grib2"
                            for lead in self.mdt["data"]["gcafs_met"]["kwargs"]["sel"]["lead_time"]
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

    def test_mdt_file_leads_follow_selected_lead_times(self):
        mdt = deepcopy(self.mdt)
        kwargs = mdt["data"]["gcafs_met"]["kwargs"]
        kwargs["files"] = [
            "static/*.grib2",
            "archive/{{ yyyymmdd }}/f{{ lead_time }}/copy.f{{lead_time}}.grib2",
        ]
        kwargs["sel"]["lead_time"] = [3, 15, 120]
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_prep"]
        base["tasks"]["mdt_prep"]["groups"] = {"data": ["gcafs_met"]}
        base["common"]["cycles"] = {
            "start": "2026-05-01T12:00:00", "stop": "2026-05-03T12:00:00", "step": 1,
        }
        self.generate(base, script_dir=self.directory)
        output = yaml.safe_load((self.directory / "config_mdt_prep.yaml").read_text())
        self.assertEqual(output["data"]["gcafs_met"]["kwargs"]["files"], [
            "static/*.grib2",
            "archive/2026050[1-3]/f003/copy.f003.grib2",
            "archive/2026050[1-3]/f015/copy.f015.grib2",
            "archive/2026050[1-3]/f120/copy.f120.grib2",
        ])

        for leads in (None, [], [True], [-1], [1.5], [1000], [3, 3]):
            with self.subTest(leads=leads):
                kwargs["sel"]["lead_time"] = leads
                (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))
                with self.assertRaisesRegex(ValueError, r"gcafs_met.*sel\.lead_time"):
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
            "gcafs_aer": ("gcafs", [
                f"model/atmos/master/gcafs.t06z.master.f{lead:03d}.grib2"
                for lead in self.mdt["data"]["gcafs_aer"]["kwargs"]["sel"]["lead_time"]
            ]),
            "gcafs_met": ("gcafs", [
                f"model/atmos/master/gcafs.t06z.sflux.f{lead:03d}.grib2"
                for lead in self.mdt["data"]["gcafs_met"]["kwargs"]["sel"]["lead_time"]
            ]),
            "gcafs_pm25": ("gcafs", [
                f"model/atmos/master/gcafs.t06z.master.f{lead:03d}.grib2"
                for lead in self.mdt["data"]["gcafs_pm25"]["kwargs"]["sel"]["lead_time"]
            ]),
            "gcafs_sflux": ("gcafs", [
                f"model/atmos/master/gcafs.t06z.sflux.f{lead:03d}.grib2"
                for lead in self.mdt["data"]["gcafs_sflux"]["kwargs"]["sel"]["lead_time"]
            ]),
            "gcafs_sst": ("gcafs", [
                f"model/atmos/master/gcafs.t06z.sflux.f{lead:03d}.grib2"
                for lead in self.mdt["data"]["gcafs_sst"]["kwargs"]["sel"]["lead_time"]
            ]),
        }
        for name, (directory, patterns) in suffixes.items():
            with self.subTest(name=name):
                self.assertEqual(
                    output["data"][name]["kwargs"]["files"],
                    [f"{root}/{directory}.{day}/06/{pattern}" for pattern in patterns for day in dates],
                )

    def test_aeronet_and_sample_analysis_inputs_follow_pairing(self):
        for base, input_name, titles in (
            (self.base, "model_comparison", {
                "scatter": f"{self.base['app']['forecast_type'].upper()} vs {self.base['app']['truth_obs_model'].upper()} aod_550",
                "spatial": f"{self.base['app']['forecast_type'].upper()} vs {self.base['app']['truth_obs_model'].upper()} Bias aod_550",
            }),
            (self.gcafs_base, "pair_gcafs_ghcnh", {
                "spatial": "GCAFS vs GHCNH Bias temperature_2m",
                "scatter": "GCAFS vs GHCNH wind_10m",
            }),
        ):
            with self.subTest(input_name=input_name):
                base = deepcopy(base)
                base["task_list"] = ["mdt_analysis"]
                self.generate(base)
                output = yaml.safe_load(
                    (self.directory / "config_mdt_analysis.yaml").read_text()
                )
                for section in ("statistics", "plots"):
                    self.assertTrue(output[section])
                    self.assertTrue(all(
                        entry["input"] == input_name
                        for entry in output[section].values()
                    ))
                    extension = "md" if section == "statistics" else "png"
                    for name, entry in output[section].items():
                        if section == "statistics":
                            self.assertEqual(
                                entry["kwargs"]["savename"],
                                f"{input_name.removeprefix('pair_')}_"
                                f"{name.removeprefix(input_name + '_')}_{{region}}.md",
                            )
                            continue
                        shared_name = name.removesuffix(f"_{input_name.removeprefix('pair_')}")
                        suffix = ""
                        lookup = base["tasks"]["mdt_analysis"]["variable_lookups"][section].get(shared_name)
                        if isinstance(lookup, dict):
                            suffix = f"_{lookup['variable']}"
                        elif section == "plots":
                            selected = base["tasks"]["mdt_analysis"]["groups"]["plots"][input_name]
                            if isinstance(selected, dict) and shared_name in selected and len(selected[shared_name]) == 1:
                                suffix = f"_{selected[shared_name][0]}"
                        self.assertEqual(
                            entry["kwargs"]["savename"],
                            f"{input_name.removeprefix('pair_')}_{shared_name}{suffix}"
                            f".{extension}",
                        )
                for name, title in titles.items():
                    self.assertEqual(output["plots"][f"{name}_{input_name.removeprefix('pair_')}"]["kwargs"]["title"], title)

    def test_migrated_sample_plots_use_shared_names(self):
        samples = {
            "ghcnh": {
                "spatial": ("temperature_2m", "temperature", "TMP"),
                "scatter": ("wind_10m", "wind_speed", "WSPD_10maboveground"),
            },
            "ndbc": {
                "spatial": ("temperature_2m", "air_temperature", "TMP"),
                "scatter": ("wind_10m", "wind_speed", "WSPD_10maboveground"),
            },
            "openaq": {
                name: ("pm25", "pm25_ugm3", "tot_pm25_param193")
                for name in ("spatial", "scatter", "timeseries_bias")
            },
            "surfrad": {
                name: ("swdown", "ghi", "DSWRF") for name in ("spatial", "scatter")
            },
        }
        for observation, expected in samples.items():
            with self.subTest(observation=observation):
                path = ROOT / "parm" / "config_samples" / f"config_base_mdt_gcafs_{observation}_ctest.yaml"
                base = yaml.safe_load(path.read_text())
                base["task_list"] = ["mdt_analysis"]
                self.generate(base)
                output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
                pair = f"pair_gcafs_{observation}"
                self.assertEqual(
                    set(output["statistics"]),
                    {f"{pair}_stats_{variable}" for variable in
                     base["tasks"]["mdt_analysis"]["groups"]["statistics"][pair]},
                )
                plots = output["plots"]
                self.assertEqual(set(plots), {f"{name}_gcafs_{observation}" for name in expected})
                self.assertTrue(all(plot["input"] == f"pair_gcafs_{observation}" for plot in plots.values()))
                for name, (variable, obs_field, model_field) in expected.items():
                    kwargs = plots[f"{name}_gcafs_{observation}"]["kwargs"]
                    fields = ("col1", "col2") if name.startswith("spatial") else ("var1", "var2")
                    self.assertEqual(tuple(kwargs[field] for field in fields), (obs_field, model_field))
                    suffix = "" if name.endswith(f"_{variable}") else f"_{variable}"
                    self.assertEqual(
                        kwargs["savename"], f"gcafs_{observation}_{name}{suffix}.png",
                    )
                    if name.startswith("spatial"):
                        self.assertEqual(
                            (kwargs["lon_coord"], kwargs["lat_coord"]),
                            ("longitude", "latitude"),
                        )

    def test_ghcnh_sample_spatial_map_options(self):
        base = deepcopy(self.gcafs_base)
        base["task_list"] = ["mdt_analysis"]
        options = base["tasks"]["mdt_analysis"]["variable_lookups"]["plots"][
            "pair_gcafs_ghcnh"
        ]["kwargs"]["spatial"]
        self.assertEqual(options["resolution"], "50m")
        self.assertIs(options["states"], False)
        for resolution, states in (
            ("10m", {"edgecolor": "gray", "linewidth": 0.5, "linestyle": ":"}),
            ("50m", False),
            ("110m", True),
        ):
            with self.subTest(resolution=resolution, states=states):
                options.update(resolution=resolution, states=states)
                self.generate(base)
                output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
                kwargs = output["plots"]["spatial_gcafs_ghcnh"]["kwargs"]
                self.assertEqual(kwargs["resolution"], resolution)
                self.assertEqual(kwargs["states"], states)

    def test_shared_statistics_expand_variables_and_use_catalog_metrics(self):
        base = deepcopy(self.gcafs_base)
        base["task_list"] = ["mdt_analysis"]
        self.generate(base)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        stats = output["statistics"]
        variables = yaml.safe_load((ROOT / "parm" / "config_mdt_var.yaml").read_text())
        self.assertEqual(set(stats), {
            "pair_gcafs_ghcnh_stats_temperature_2m",
            "pair_gcafs_ghcnh_stats_dewpoint",
            "pair_gcafs_ghcnh_stats_wind_10m",
        })
        self.assertEqual(
            output["pairing"]["pair_gcafs_ghcnh"]["mask"],
            variables["temperature_2m"]["region_mask"],
        )
        for variable, expected_metrics in (
            ("temperature_2m", ["rmse", "mb", "mae", "mse", "mape", "ioa_m", "fac2", "r2", "d1", "e1", "ac"]),
            ("dewpoint", ["rmse", "mb", "mae", "r2", "ioa_m"]),
        ):
            entry = stats[f"pair_gcafs_ghcnh_stats_{variable}"]
            self.assertEqual(entry["metrics"], expected_metrics)
            self.assertEqual(entry["input"], "pair_gcafs_ghcnh")
            self.assertEqual(entry["region_mask"], variables[variable]["region_mask"])
            self.assertEqual(entry["regions"], variables[variable]["regions"])
            self.assertEqual(entry["kwargs"]["savename"], f"gcafs_ghcnh_stats_{variable}_{{region}}.md")
        self.assertEqual(
            (stats["pair_gcafs_ghcnh_stats_dewpoint"]["kwargs"]["obs_var"],
             stats["pair_gcafs_ghcnh_stats_dewpoint"]["kwargs"]["mod_var"]),
            ("dew_point_temperature", "DPT"),
        )

    def test_statistics_region_masks_cover_combined_pairings(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        self.generate(base)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        variables = yaml.safe_load((ROOT / "parm" / "config_mdt_var.yaml").read_text())
        mask = variables["aod_550"]["region_mask"]
        stats = output["statistics"]["model_comparison_stats_aod_550"]
        self.assertEqual(stats["region_mask"], mask)
        for name in ("pair_gefs_aeronet", "pair_gcafs_aeronet"):
            self.assertEqual(output["pairing"][name]["mask"], mask)
        self.assertIn("{region}", stats["kwargs"]["savename"])

    def test_statistics_reject_conflicting_region_masks(self):
        base = deepcopy(self.gcafs_base)
        base["task_list"] = ["mdt_analysis"]
        variables_path = self.directory / "config_mdt_var.yaml"
        variables = yaml.safe_load(variables_path.read_text())
        variables["temperature_2m"]["region_mask"] = "giorgi"
        variables["dewpoint"]["region_mask"] = "ipcc_ar6"
        variables_path.write_text(yaml.safe_dump(variables))
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(self.mdt))
        with self.assertRaisesRegex(ValueError, "conflicting.*mask"):
            self.generate(base, script_dir=self.directory)

    def test_statistics_region_override_and_subset(self):
        base = deepcopy(self.gcafs_base)
        base["task_list"] = ["mdt_analysis"]
        base["tasks"]["mdt_analysis"]["groups"]["statistics"]["pair_gcafs_ghcnh"] = ["temperature_2m"]
        variables_path = self.directory / "config_mdt_var.yaml"
        variables = yaml.safe_load(variables_path.read_text())
        variables["temperature_2m"]["region_mask"] = "ipcc_ar6"
        variables_path.write_text(yaml.safe_dump(variables))
        mdt = deepcopy(self.mdt)
        mdt["statistics"]["stats"]["region_mask"] = "giorgi"
        mdt["statistics"]["stats"]["regions"] = ["WNA"]
        mdt["statistics"]["stats"]["kwargs"]["savename"] = "stats_{region}.md"
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))
        self.generate(base, script_dir=self.directory)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        stats = output["statistics"]["pair_gcafs_ghcnh_stats_temperature_2m"]
        self.assertEqual(stats["region_mask"], "giorgi")
        self.assertEqual(stats["regions"], ["WNA"])
        self.assertEqual(stats["kwargs"]["savename"], "stats_{region}.md")
        self.assertEqual(output["pairing"]["pair_gcafs_ghcnh"]["mask"], "giorgi")

    def test_statistics_regions_follow_each_variable_and_lookup_overrides(self):
        base = deepcopy(self.gcafs_base)
        base["task_list"] = ["mdt_analysis"]
        path = self.directory / "config_mdt_var.yaml"
        variables = yaml.safe_load(path.read_text())
        variables["temperature_2m"]["regions"] = ["WNA", "ENA"]
        variables["dewpoint"]["regions"] = "all"
        path.write_text(yaml.safe_dump(variables))
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(self.mdt))
        self.generate(base, script_dir=self.directory)
        stats = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["statistics"]
        self.assertEqual(stats["pair_gcafs_ghcnh_stats_temperature_2m"]["regions"], ["WNA", "ENA"])
        self.assertEqual(stats["pair_gcafs_ghcnh_stats_dewpoint"]["regions"], "all")

        del variables["temperature_2m"]["regions"]
        path.write_text(yaml.safe_dump(variables))
        base["tasks"]["mdt_analysis"]["variable_lookups"]["statistics"]["pair_gcafs_ghcnh"]["variable_kwargs"] = {
            "temperature_2m": {"regions": ["MED"]},
        }
        self.generate(base, script_dir=self.directory)
        stats = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["statistics"]
        temp = stats["pair_gcafs_ghcnh_stats_temperature_2m"]
        self.assertEqual(temp["regions"], ["MED"])
        self.assertEqual(temp["kwargs"]["regions"], ["MED"])
        self.assertEqual(stats["pair_gcafs_ghcnh_stats_dewpoint"]["regions"], "all")

    def test_statistics_reject_missing_or_invalid_catalog_regions(self):
        base = deepcopy(self.gcafs_base)
        base["task_list"] = ["mdt_analysis"]
        path = self.directory / "config_mdt_var.yaml"
        variables = yaml.safe_load(path.read_text())
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(self.mdt))
        for regions in (None, [], ["WNA", ""], ["WNA", 1], "WNA", 1):
            with self.subTest(regions=regions):
                variables["temperature_2m"]["regions"] = regions
                path.write_text(yaml.safe_dump(variables))
                with self.assertRaisesRegex(ValueError, "invalid or missing regions.*temperature_2m"):
                    self.generate(base, script_dir=self.directory)
        del variables["temperature_2m"]["regions"]
        path.write_text(yaml.safe_dump(variables))
        with self.assertRaisesRegex(ValueError, "invalid or missing regions.*temperature_2m"):
            self.generate(base, script_dir=self.directory)

    def test_statistics_reject_missing_or_invalid_catalog_mask(self):
        base = deepcopy(self.gcafs_base)
        base["task_list"] = ["mdt_analysis"]
        base["tasks"]["mdt_analysis"]["groups"].pop("plots")
        base["tasks"]["mdt_analysis"]["variable_lookups"].pop("plots")
        variables_path = self.directory / "config_mdt_var.yaml"
        variables = yaml.safe_load(variables_path.read_text())
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(self.mdt))
        variables["temperature_2m"]["regions"] = "all"
        for mask, error in ((None, "requires a region_mask"), (" ", "invalid region_mask")):
            with self.subTest(mask=mask):
                variables["temperature_2m"]["region_mask"] = mask
                variables_path.write_text(yaml.safe_dump(variables))
                with self.assertRaisesRegex(ValueError, error):
                    self.generate(base, script_dir=self.directory)

    def test_statistics_reject_reduced_regional_input(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"] = {
            "pairing": ["pair_gfs_igra"],
            "reductions": ["gfs_igra_profile_average"],
            "statistics": {"gfs_igra_profile_average": ["temperature"]},
        }
        task["variable_lookups"] = {
            "statistics": {"gfs_igra_profile_average": {"observation": "igra", "model": "gfs"}},
        }
        with self.assertRaisesRegex(ValueError, "regional statistics cannot use reduction"):
            self.generate(base)

    def test_statistics_metrics_require_valid_catalog_entry(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"]["plots"] = {}
        task["variable_lookups"].pop("plots")
        path = self.directory / "config_mdt_var.yaml"
        variables = yaml.safe_load(path.read_text())
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(self.mdt))
        for metrics in (None, [], ["rmse", ""], "rmse"):
            with self.subTest(metrics=metrics):
                variables["aod_550"]["metrics"] = metrics
                path.write_text(yaml.safe_dump(variables))
                with self.assertRaisesRegex(ValueError, "aod_550.*no valid metrics list"):
                    self.generate(base, script_dir=self.directory)

        mdt = deepcopy(self.mdt)
        mdt["statistics"]["stats"]["metrics"] = ["mae"]
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))
        self.generate(base, script_dir=self.directory)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        self.assertEqual(output["statistics"]["model_comparison_stats_aod_550"]["metrics"], ["mae"])

    def test_statistics_lookup_list_rejects_duplicate_and_invalid_names(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"]["plots"] = {}
        task["variable_lookups"].pop("plots")
        task["groups"]["statistics"] = {"model_comparison": ["stats"]}
        task["variable_lookups"]["statistics"] = {}
        lookup = {"variable": "aod_550", "observation": "aeronet", "model": "gefs"}
        for entries, error in (
            ([], "at least one variable lookup"),
            ([lookup, lookup], "duplicate generated statistics name"),
            ([{**lookup, "variable": "../bad"}], "valid statistics-name component"),
        ):
            with self.subTest(entries=entries):
                task["variable_lookups"]["statistics"]["stats"] = entries
                with self.assertRaisesRegex(ValueError, error):
                    self.generate(base)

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
        mdt["plots"]["spatial"]["kwargs"]["col1"] = "preset_obs"
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt, sort_keys=False))
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        groups = base["tasks"]["mdt_analysis"]["groups"]
        groups["pairing"] = ["pair_gcafs_ghcnh"]
        groups["data"] = ["gcafs_met", "ghcnh_obs"]
        groups["statistics"] = {"pair_gcafs_ghcnh": ["stats"]}
        groups["plots"] = {
            "pair_gcafs_ghcnh": ["spatial", "scatter", "vertical_profile", "timeseries",
                                  "conditional_quantile", "radar"]
        }
        base["tasks"]["mdt_analysis"]["variable_lookups"] = {
            "statistics": {
                "stats": {
                    "variable": "temperature_2m",
                    "observation": "ndbc",
                    "model": "gfs",
                },
            },
            "plots": {
                "spatial": {
                    "variable": "temperature_2m",
                    "observation": "ghcnh",
                    "model": "gcafs",
                },
                "scatter": [
                    {
                        "variable": "wind_10m",
                        "observation": "ghcnh",
                        "model": "gcafs",
                        "kwargs": {"var1": "preset_obs"},
                    },
                    {
                        "variable": "temperature_2m",
                        "observation": "ghcnh",
                        "model": "gcafs",
                    },
                ],
            },
        }
        for name in ("vertical_profile", "timeseries"):
            base["tasks"]["mdt_analysis"]["variable_lookups"]["plots"][name] = {
                "variable": "temperature_2m",
                "observation": "ghcnh",
                "model": "gcafs",
            }
        for name in ("conditional_quantile", "radar"):
            base["tasks"]["mdt_analysis"]["variable_lookups"]["plots"][name] = {
                "variable": "temperature_2m",
                "observation": "ghcnh",
                "model": "gcafs",
            }
        self.generate(base, script_dir=self.directory)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())

        for section, name, fields, expected in (
            ("statistics", "pair_gcafs_ghcnh_stats_temperature_2m", ("obs_var", "mod_var"), ("other_obs", "other_model")),
            ("plots", "spatial_gcafs_ghcnh", ("col1", "col2"), ("preset_obs", "model_changed")),
            ("plots", "scatter_gcafs_ghcnh_wind_10m", ("var1", "var2"), ("preset_obs", "wind_model_changed")),
        ):
            entry = output[section][name]
            self.assertNotIn("variable_lookup", entry)
            self.assertEqual(tuple(entry["kwargs"][field] for field in fields), expected)
        self.assertEqual(output["plots"]["vertical_profile_gcafs_ghcnh"]["kwargs"]["var2"], "press")
        for name in ("vertical_profile", "timeseries"):
            columns = output["plots"][f"{name}_gcafs_ghcnh"]["kwargs"]["columns"]
            self.assertEqual(list(columns), ["obs_changed", "model_changed"])
            self.assertEqual(columns["obs_changed"]["label"], base["app"]["truth_obs_model"].upper())
            self.assertEqual(columns["model_changed"]["label"], base["app"]["forecast_type"].upper())
        conditional = output["plots"]["conditional_quantile_gcafs_ghcnh"]["kwargs"]
        radar = output["plots"]["radar_gcafs_ghcnh"]["kwargs"]
        self.assertEqual((conditional["obs_col"], conditional["mod_col"]),
                         ("obs_changed", "model_changed"))
        self.assertEqual((radar["obs_var"], radar["mod_var"]), ("obs_changed", "model_changed"))
        scatter = output["plots"]["scatter_gcafs_ghcnh_temperature_2m"]["kwargs"]
        self.assertEqual((scatter["var1"], scatter["var2"]),
                         ("obs_changed", "model_changed"))

    def test_variable_lookup_rejects_missing_or_invalid_mappings(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        groups = base["tasks"]["mdt_analysis"]["groups"]
        groups["pairing"] = ["pair_gcafs_ghcnh"]
        groups["statistics"] = {"pair_gcafs_ghcnh": ["stats"]}
        groups["plots"] = {}
        base["tasks"]["mdt_analysis"]["variable_lookups"] = {
            "statistics": {"stats": {}},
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
                base["tasks"]["mdt_analysis"]["variable_lookups"]["statistics"]["stats"] = lookup
                with self.assertRaisesRegex(ValueError, error):
                    self.generate(base, script_dir=self.directory)

        base["tasks"]["mdt_analysis"]["variable_lookups"]["statistics"]["stats"] = {
            "variable": "temperature_2m", "observation": "ghcnh", "model": "gcafs",
        }
        mdt = deepcopy(self.mdt)
        del mdt["statistics"]["stats"]["kwargs"]["mod_var"]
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
        groups["plots"] = {"pair_gcafs_ghcnh": ["scatter"]}
        mdt = deepcopy(self.mdt)
        mdt["plots"]["scatter"]["kwargs"].update(
            var1="wind_speed", var2="WSPD_10maboveground", title="Wind speed",
        )
        groups["pairing"] = ["pair_gcafs_ghcnh"]
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))
        (self.directory / "config_mdt_var.yaml").unlink()
        self.generate(base, script_dir=self.directory)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        self.assertEqual(output["plots"]["scatter_gcafs_ghcnh"]["kwargs"]["var2"], "WSPD_10maboveground")
        self.assertEqual(output["plots"]["scatter_gcafs_ghcnh"]["kwargs"]["savename"], "gcafs_ghcnh_scatter.png")

    def test_selected_placeholder_requires_variable_lookup(self):
        for section, entry in (("statistics", "stats"), ("plots", "scatter")):
            with self.subTest(section=section):
                base = deepcopy(self.base)
                base["task_list"] = ["mdt_analysis"]
                task = base["tasks"]["mdt_analysis"]
                task["groups"]["statistics"] = {}
                task["groups"]["plots"] = {}
                task["groups"]["pairing"] = ["pair_gcafs_ghcnh"]
                task["groups"][section] = {"pair_gcafs_ghcnh": [entry]}
                del task["variable_lookups"]
                with self.assertRaisesRegex(ValueError, "unresolved variable fields.*variable_lookups"):
                    self.generate(base)

    def test_added_catalogue_entries_resolve_for_selected_plots_and_statistics(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"]["pairing"] = ["pair_gcafs_ghcnh"]
        task["groups"]["statistics"] = {
            "pair_gcafs_ghcnh": ["stats"],
        }
        task["groups"]["plots"] = {"pair_gcafs_ghcnh": ["taylor"]}
        task["variable_lookups"] = {
            "statistics": {
                "stats": [
                    {"variable": variable, "observation": "era5", "model": "gcafs"}
                    for variable in ("dewpoint", "pressure", "u_wind_10m", "v_wind_10m")
                ],
            },
            "plots": {
                "taylor": {"variable": "temperature_2m", "observation": "ish-lite", "model": "gfs"},
            },
        }
        self.generate(base)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        for name, expected in (
            ("pair_gcafs_ghcnh_stats_dewpoint", ("dewpoint_temperature_2m", "DPT")),
            ("pair_gcafs_ghcnh_stats_pressure", ("surface_pressure", "PRES")),
            ("pair_gcafs_ghcnh_stats_u_wind_10m", ("u_wind_10m", "UGRD")),
            ("pair_gcafs_ghcnh_stats_v_wind_10m", ("v_wind_10m", "VGRD")),
        ):
            kwargs = output["statistics"][name]["kwargs"]
            self.assertEqual((kwargs["obs_var"], kwargs["mod_var"]), expected)
        kwargs = output["plots"]["taylor_gcafs_ghcnh"]["kwargs"]
        self.assertEqual((kwargs["var1"], kwargs["var2"]), ("t2m", "TMP_2maboveground"))

    def test_pairing_assignments_fill_statistics_and_plot_inputs(self):
        first = "pair_gcafs_ghcnh"
        second = "pair_gcafs_ghcnh_2"
        mdt = deepcopy(self.mdt)
        mdt["statistics"]["dewpoint_stats"] = deepcopy(mdt["statistics"]["stats"])
        mdt["statistics"]["wind_stats"] = deepcopy(mdt["statistics"]["stats"])
        mdt["pairing"][second] = deepcopy(mdt["pairing"][first])
        mdt["statistics"]["stats"]["input"] = "old_pairing"
        mdt["plots"]["scatter"]["kwargs"]["savename"] = "custom.png"
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        groups = base["tasks"]["mdt_analysis"]["groups"]
        groups["pairing"] = [first, second]
        lookup = {"variable": "temperature_2m", "observation": "ghcnh", "model": "gcafs"}
        base["tasks"]["mdt_analysis"]["variable_lookups"] = {
            "statistics": {name: lookup for name in ("stats", "dewpoint_stats", "wind_stats")},
            "plots": {name: lookup for name in ("scatter", "spatial")},
        }
        cases = (
            (
                {first: ["stats", "dewpoint_stats"], second: ["wind_stats"]},
                [{first: ["scatter"]}, {second: ["spatial"]}],
            ),
            (
                yaml.safe_load(
                    "value:\n  - pair_gcafs_ghcnh:[stats, dewpoint_stats]\n"
                    "  - pair_gcafs_ghcnh_2:[wind_stats]\n"
                )["value"],
                yaml.safe_load(
                    "value:\n  - pair_gcafs_ghcnh:[scatter]\n"
                    "  - pair_gcafs_ghcnh_2:[spatial]\n"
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
                    {f"{first}_stats_temperature_2m": first, "dewpoint_stats": first, "wind_stats": second},
                )
                self.assertEqual(
                    {name: config["input"] for name, config in output["plots"].items()},
                    {"scatter_gcafs_ghcnh": first, "spatial_gcafs_ghcnh_2": second},
                )
                self.assertEqual(
                    {name: config["kwargs"]["savename"] for name, config
                     in output["statistics"].items()},
                    {
                        f"{first}_stats_temperature_2m": "gcafs_ghcnh_stats_temperature_2m_{region}.md",
                        "dewpoint_stats": "gcafs_ghcnh_dewpoint_stats_temperature_2m_{region}.md",
                        "wind_stats": "gcafs_ghcnh_2_wind_stats_temperature_2m_{region}.md",
                    },
                )
                self.assertEqual(
                    {name: config["kwargs"]["savename"] for name, config
                     in output["plots"].items()},
                    {"scatter_gcafs_ghcnh": "custom.png",
                     "spatial_gcafs_ghcnh_2": "gcafs_ghcnh_2_spatial_temperature_2m.png"},
                )
                self.assertEqual(
                    output["plots"]["spatial_gcafs_ghcnh_2"]["kwargs"]["title"],
                    f"{base['app']['forecast_type'].upper()} vs "
                    f"{base['app']['truth_obs_model'].upper()} Bias temperature_2m",
                )
        self.assertEqual(
            yaml.safe_load((self.directory / "config_mdt.yaml").read_text()), mdt
        )

        groups["statistics"] = "pair_gcafs_ghcnh:[stats, dewpoint_stats, wind_stats]"
        groups["plots"] = {first: ["spatial", "scatter"]}
        self.generate(base, script_dir=self.directory)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        self.assertTrue(all(item["input"] == first for item in output["statistics"].values()))

        groups["statistics"] = ["stats"]
        groups["plots"] = []
        lookups = base["tasks"]["mdt_analysis"]["variable_lookups"]
        original_lookups = deepcopy(lookups)
        base["tasks"]["mdt_analysis"]["variable_lookups"] = {
            "statistics": {"stats": original_lookups["statistics"]["stats"]},
        }
        with self.assertRaisesRegex(ValueError, "old_pairing.*no upstream pairing"):
            self.generate(base, script_dir=self.directory)

        groups["statistics"] = ["dewpoint_stats"]
        base["tasks"]["mdt_analysis"]["variable_lookups"] = {
            "statistics": {"dewpoint_stats": original_lookups["statistics"]["dewpoint_stats"]},
        }
        with self.assertRaisesRegex(ValueError, "statistics entry 'dewpoint_stats' requires an input"):
            self.generate(base, script_dir=self.directory)

    def test_plot_title_pair_names_require_two_parts(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        base["tasks"]["mdt_analysis"]["variable_lookups"] = {
            "plots": {"spatial": {
                "variable": "temperature", "observation": "igra", "model": "gfs",
            }},
        }
        base["tasks"]["mdt_analysis"]["groups"] = {"plots": ["spatial"]}
        mdt = deepcopy(self.mdt)
        plot = mdt["plots"]["spatial"]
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
        self.assertEqual(output["plots"]["spatial"]["kwargs"]["title"], "Custom title")

    def test_plot_title_ignores_full_pair_info(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        base["tasks"]["mdt_analysis"]["variable_lookups"] = {
            "plots": {"spatial": {
                "variable": "temperature", "observation": "igra", "model": "gfs",
            }},
        }
        base["tasks"]["mdt_analysis"]["groups"] = {"plots": ["spatial"]}
        mdt = deepcopy(self.mdt)
        mdt["plots"]["spatial"]["input"] = "pair_gfs_ishlite_t10m_extra"
        mdt["plots"]["spatial"]["kwargs"]["title"] = (
            "{{ pair_first | upper }} vs. {{ pair_second | upper }} 2m Temperature Bias"
        )
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))
        self.generate(base, script_dir=self.directory)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        kwargs = output["plots"]["spatial"]["kwargs"]
        self.assertEqual(kwargs["title"], "GFS vs. ISHLITE 2m Temperature Bias")
        self.assertEqual(kwargs["savename"], "gfs_ishlite_t10m_extra_spatial_temperature.png")

    def test_plot_titles_use_app_names_instead_of_pair_names(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        base["app"]["forecast_type"] = "custom_model"
        base["app"]["truth_obs_model"] = "custom_obs"
        task = base["tasks"]["mdt_analysis"]
        task["groups"] = {
            "pairing": ["pair_gfs_igra"],
            "plots": {"pair_gfs_igra": ["scatter", "spatial"]},
        }
        lookup = {"variable": "temperature", "observation": "igra", "model": "gfs"}
        task["variable_lookups"] = {"plots": {"scatter": lookup, "spatial": lookup}}
        self.generate(base)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        wind = output["plots"]["scatter_gfs_igra"]["kwargs"]
        self.assertEqual(wind["title"], "CUSTOM_MODEL vs CUSTOM_OBS temperature")
        self.assertEqual(wind["savename"], "gfs_igra_scatter_temperature.png")
        self.assertEqual(
            output["plots"]["spatial_gfs_igra"]["kwargs"]["title"],
            "CUSTOM_MODEL vs CUSTOM_OBS Bias temperature",
        )

    def test_multiple_observation_models_do_not_require_truth_obs_model(self):
        base = deepcopy(self.experiment_base)
        base["task_list"] = ["mdt_analysis"]
        self.assertNotIn("truth_obs_model", base["app"])
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(self.mdt))

        self.generate(base, script_dir=self.directory)

        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        met_plots = [
            item for item in output["plots"].values()
            if item.get("input") == "pair_met_multi"
        ]
        spatial = next(item for item in met_plots if item["type"] == "spatial_bias_scatter")
        taylor = next(item for item in met_plots if item["type"] == "taylor")
        self.assertIn("vs GHCNH Bias", spatial["kwargs"]["title"])
        self.assertEqual(taylor["kwargs"]["label1"], "GHCNH")
        radar = next(item for item in met_plots if item["type"] == "radar")
        self.assertEqual(radar["regions"], self.mdt["plots"]["radar"]["regions"])
        self.assertEqual(radar["kwargs"]["metrics"], self.mdt["plots"]["radar"]["kwargs"]["metrics"])

    def test_shared_input_roles_match_section_specific_lookups(self):
        base = deepcopy(self.experiment_base)
        base["task_list"] = ["mdt_analysis"]
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(self.mdt))
        self.generate(base, script_dir=self.directory)
        shared = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())

        task = base["tasks"]["mdt_analysis"]
        lookups = task["variable_lookups"]
        inputs = lookups.pop("inputs")
        for section in ("statistics", "plots"):
            for input_name in task["groups"][section]:
                overrides = lookups.setdefault(section, {}).get(input_name, {})
                lookups[section][input_name] = {**inputs[input_name], **overrides}
        self.generate(base, script_dir=self.directory)
        legacy = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        self.assertEqual(shared, legacy)

    def test_shared_input_roles_support_section_overrides_and_omitted_sections(self):
        base = deepcopy(self.experiment_base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        pair = "pair_era5_grid"
        task["groups"] = {
            "pairing": [pair],
            "statistics": {pair: ["temperature_2m"]},
            "plots": {pair: {"scatter": ["temperature_2m"]}},
        }
        task["variable_lookups"] = {
            "inputs": {pair: {"observation": "era5", "model": "{{ app.forecast_type }}"}},
        }
        self.generate(base)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        self.assertEqual(output["statistics"][f"{pair}_stats_temperature_2m"]["kwargs"]["obs_var"], "temperature_2m")
        self.assertEqual(output["plots"]["scatter_era5_grid"]["kwargs"]["var1"], "temperature_2m")

        task["variable_lookups"]["plots"] = {
            pair: {"observation": "ghcnh", "kwargs": {"scatter": {"alpha": 0.4}}},
        }
        self.generate(base)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        self.assertEqual(output["statistics"][f"{pair}_stats_temperature_2m"]["kwargs"]["obs_var"], "temperature_2m")
        self.assertEqual(output["plots"]["scatter_era5_grid"]["kwargs"]["var1"], "temperature")
        self.assertEqual(output["plots"]["scatter_era5_grid"]["kwargs"]["alpha"], 0.4)

    def test_shared_input_roles_reject_invalid_entries(self):
        for inputs, error in (
            ([], "inputs must be a mapping"),
            ({"missing": {"observation": "ghcnh", "model": "gcafs"}}, "input 'missing' is not selected"),
            ({"pair_met_multi": {"observation": "ghcnh"}}, "requires observation and model names"),
        ):
            with self.subTest(inputs=inputs):
                base = deepcopy(self.experiment_base)
                base["task_list"] = ["mdt_analysis"]
                base["tasks"]["mdt_analysis"]["variable_lookups"]["inputs"] = inputs
                with self.assertRaisesRegex(ValueError, error):
                    self.generate(base)

    def test_shared_input_roles_support_entry_lookups(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"]["statistics"] = {"model_comparison": ["stats"]}
        task["groups"]["plots"] = {"model_comparison": ["scatter"]}
        task["variable_lookups"] = {
            "inputs": {
                "model_comparison": {"observation": "aeronet", "model": "{{ app.forecast_type }}"},
            },
            "statistics": {"model_comparison": {"stats": {"variable": "aod_550"}}},
            "plots": {"model_comparison": {"scatter": {"variable": "aod_550"}}},
        }
        self.generate(base)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        stats = output["statistics"]["model_comparison_stats_aod_550"]["kwargs"]
        plot = output["plots"]["scatter_model_comparison"]["kwargs"]
        self.assertEqual((stats["obs_var"], stats["mod_var"]), ("aod_550nm", "totAOD550"))
        self.assertEqual((plot["var1"], plot["var2"]), ("aod_550nm", "totAOD550"))

    def test_pairing_assignments_reject_invalid_references(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        groups = base["tasks"]["mdt_analysis"]["groups"]
        groups["pairing"] = ["pair_gcafs_ghcnh"]
        groups["statistics"] = {}
        groups["plots"] = {}
        for section, entry in (("statistics", "stats"), ("plots", "spatial")):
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
            ([{"pair_gcafs_ghcnh": ["stats"]},
              {"pair_gcafs_ghcnh": ["stats"]}], "duplicate statistics entry"),
            ({"pair_gcafs_ghcnh": "stats"}, "invalid statistics assignment"),
            (["pair_gcafs_ghcnh:[stats"], "invalid statistics assignment"),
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
                "pair_gfs_igra": ["vertical_profile"],
                "pair_gcafs_ghcnh": ["timeseries"],
            },
        }
        task["variable_lookups"] = {
            "plots": {
                "vertical_profile": {
                    "variable": "temperature", "observation": "igra", "model": "gfs",
                },
                "timeseries": {
                    "variable": "temperature_2m", "observation": "ghcnh", "model": "gcafs",
                },
            },
        }
        mdt = deepcopy(self.mdt)
        mdt["plots"]["vertical_profile"]["kwargs"]["extra"] = [
            "{{ pair_first | upper }}", "{{ runtime_only }}"
        ]
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt, sort_keys=False))
        self.generate(base, script_dir=self.directory)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        kwargs = output["plots"]["vertical_profile_gfs_igra"]["kwargs"]
        columns = kwargs["columns"]
        self.assertEqual(columns["temp"]["label"], "CUSTOM_OBS")
        self.assertEqual(columns["temperature"]["label"], "CUSTOM_MODEL")
        self.assertEqual(kwargs["extra"], ["GFS", "{{ runtime_only }}"])
        columns = output["plots"]["timeseries_gcafs_ghcnh"]["kwargs"]["columns"]
        self.assertEqual([entry["label"] for entry in columns.values()], ["CUSTOM_OBS", "CUSTOM_MODEL"])

    def test_nested_plot_pair_labels_require_valid_pairing(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"] = {"plots": ["vertical_profile"]}
        task["variable_lookups"] = {
            "plots": {"vertical_profile": {
                "variable": "temperature", "observation": "igra", "model": "gfs",
            }},
        }
        mdt = deepcopy(self.mdt)
        plot = mdt["plots"]["vertical_profile"]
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
        task = base["tasks"]["mdt_analysis"]
        task["groups"] = {
            "pairing": ["pair_gfs_igra"],
            "reductions": ["gfs_igra_profile_average"],
            "statistics": {"gfs_igra_profile_average": ["stats"]},
            "plots": {"gfs_igra_profile_average": ["vertical_profile"]},
        }
        lookup = {"variable": "temperature", "observation": "igra", "model": "gfs"}
        task["variable_lookups"] = {
            "statistics": {"stats": lookup},
            "plots": {"vertical_profile": lookup},
        }
        mdt = deepcopy(self.mdt)
        mdt["statistics"]["stats"].pop("region_mask")
        mdt["statistics"]["stats"].pop("regions")
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))
        self.generate(base, script_dir=self.directory)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        self.assertEqual(
            output["reductions"]["gfs_igra_profile_average"],
            self.mdt["reductions"]["gfs_igra_profile_average"],
        )
        self.assertEqual(output["statistics"]["gfs_igra_profile_average_stats_temperature"]["input"], "gfs_igra_profile_average")
        self.assertEqual(output["plots"]["vertical_profile_gfs_igra_profile_average"]["input"], "gfs_igra_profile_average")

    def test_statistics_and_plots_select_pairing_reduction_and_combine(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        mdt = deepcopy(self.mdt)
        mdt["statistics"]["dewpoint_stats"] = deepcopy(mdt["statistics"]["stats"])
        mdt["statistics"]["aod_stats"] = deepcopy(mdt["statistics"]["stats"])
        for stats in mdt["statistics"].values():
            stats.pop("region_mask")
            stats.pop("regions")
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))
        task = base["tasks"]["mdt_analysis"]
        task["groups"] = {
            "statistics": {
                "pair_gfs_igra": ["dewpoint_stats"],
                "gfs_igra_profile_average": ["stats"],
                "model_comparison": ["aod_stats"],
            },
            "plots": [
                "pair_gfs_igra:[scatter]",
                {"gfs_igra_profile_average": ["vertical_profile"]},
                {"model_comparison": ["taylor"]},
            ],
            "combine": ["model_comparison"],
            "reductions": ["gfs_igra_profile_average"],
            "pairing": ["pair_gfs_igra"],
        }
        lookup = {"variable": "temperature", "observation": "igra", "model": "gfs"}
        task["variable_lookups"] = {
            "statistics": {name: lookup for name in ("dewpoint_stats", "stats", "aod_stats")},
            "plots": {name: lookup for name in ("scatter", "vertical_profile", "taylor")},
        }
        self.generate(base, script_dir=self.directory)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        self.assertEqual(
            {name: entry["input"] for name, entry in output["statistics"].items()},
            {"dewpoint_stats": "pair_gfs_igra", "gfs_igra_profile_average_stats_temperature": "gfs_igra_profile_average",
             "aod_stats": "model_comparison"},
        )
        self.assertEqual(
            {name: entry["input"] for name, entry in output["plots"].items()},
            {"scatter_gfs_igra": "pair_gfs_igra", "vertical_profile_gfs_igra_profile_average": "gfs_igra_profile_average",
             "taylor_model_comparison": "model_comparison"},
        )
        self.assertEqual(
            output["plots"]["taylor_model_comparison"]["kwargs"]["label1"],
            base["app"]["truth_obs_model"].upper(),
        )

    def test_shared_entries_support_different_lookups_for_each_input(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        gefs, gcafs = "pair_gefs_aeronet", "pair_gcafs_aeronet"
        task["groups"] = {
            "pairing": [gefs, gcafs],
            "statistics": {gefs: ["stats"], gcafs: ["stats"]},
            "plots": {gefs: ["spatial"], gcafs: ["spatial", "scatter"]},
        }
        aod = {"variable": "aod_550", "observation": "aeronet", "model": "gefs"}
        temperature = {"variable": "temperature_2m", "observation": "aeronet", "model": "gefs"}
        gcafs_temperature = {**temperature, "model": "gcafs"}
        wind = {"variable": "wind_10m", "observation": "aeronet", "model": "gcafs"}
        task["variable_lookups"] = {
            "statistics": {gefs: {"stats": [aod, temperature]}, gcafs: {"stats": wind}},
            "plots": {gefs: {"spatial": temperature},
                      gcafs: {"spatial": gcafs_temperature, "scatter": wind}},
        }
        variables = yaml.safe_load((self.directory / "config_mdt_var.yaml").read_text())
        variables["temperature_2m"]["aeronet"] = "temperature_obs"
        variables["wind_10m"]["aeronet"] = "wind_obs"
        (self.directory / "config_mdt_var.yaml").write_text(yaml.safe_dump(variables))
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(self.mdt))
        self.generate(base, script_dir=self.directory)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        for section, key, pair, variable, fields in (
            ("statistics", f"{gefs}_stats_aod_550", gefs, "aod_550", ("aod_550nm", "totAOD550")),
            ("statistics", f"{gefs}_stats_temperature_2m", gefs, "temperature_2m", ("temperature_obs", "TMP")),
            ("statistics", f"{gcafs}_stats_wind_10m", gcafs, "wind_10m", ("wind_obs", "WSPD_10maboveground")),
            ("plots", "spatial_gefs_aeronet", gefs, "temperature_2m", ("temperature_obs", "TMP")),
            ("plots", "spatial_gcafs_aeronet", gcafs, "temperature_2m", ("temperature_obs", "TMP")),
            ("plots", "scatter_gcafs_aeronet", gcafs, "wind_10m", ("wind_obs", "WSPD_10maboveground")),
        ):
            with self.subTest(section=section, key=key):
                entry = output[section][key]
                self.assertEqual(entry["input"], pair)
                kwargs = entry["kwargs"]
                field_names = ("obs_var", "mod_var") if section == "statistics" else (
                    ("var1", "var2") if key.startswith("scatter_") else ("col1", "col2")
                )
                self.assertEqual(tuple(kwargs[name] for name in field_names), fields)
                group = "stats" if section == "statistics" else ("scatter" if key.startswith("scatter_") else "spatial")
                extension = "md" if section == "statistics" else "png"
                region_suffix = "_{region}" if section == "statistics" else ""
                self.assertEqual(kwargs["savename"], f"{pair.removeprefix('pair_')}_{group}_{variable}{region_suffix}.{extension}")
                if section == "statistics":
                    self.assertEqual(entry["metrics"], variables[variable]["metrics"])

    def test_statistics_variables_selected_by_input(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        first, second = "pair_gfs_igra", "pair_gcafs_ghcnh"
        task["groups"] = {
            "pairing": [first, second],
            "statistics": {first: ["temperature"], second: ["wind_10m", "temperature_2m"]},
        }
        task["variable_lookups"] = {
            "statistics": {
                first: {"observation": "igra", "model": "gfs"},
                second: {"observation": "ghcnh", "model": "gcafs"},
            },
        }
        self.generate(base)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["statistics"]
        for key, input_name, variable, expected_fields in (
            (f"{first}_stats_temperature", first, "temperature", ("temp", "temperature")),
            (f"{second}_stats_wind_10m", second, "wind_10m", ("wind_speed", "WSPD_10maboveground")),
            (f"{second}_stats_temperature_2m", second, "temperature_2m", ("temperature", "TMP")),
        ):
            with self.subTest(key=key):
                entry = output[key]
                self.assertEqual(entry["input"], input_name)
                self.assertEqual((entry["kwargs"]["obs_var"], entry["kwargs"]["mod_var"]), expected_fields)
                self.assertEqual(
                    entry["kwargs"]["savename"],
                    f"{input_name.removeprefix('pair_')}_stats_{variable}_{{region}}.md",
                )
                self.assertTrue(entry["metrics"])

    def test_multi_observation_inputs_resolve_statistics_and_bias_map(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"] = {
            "pairing": ["pair_met_multi", "pair_aer_multi", "pair_era5_grid"],
            "statistics": {
                "pair_met_multi": ["humidity", "temperature_2m"],
                "pair_aer_multi": ["pm25"],
                "pair_era5_grid": ["pressure"],
            },
            "plots": {
                "pair_met_multi": {"bias_maps": ["temperature_2m"]},
                "pair_aer_multi": {"scatter": ["pm25"]},
            },
        }
        task["variable_lookups"] = {
            "statistics": {
                pair: {"observation": observation, "model": "gcafs"}
                for pair, observation in (
                    ("pair_met_multi", "ghcnh"), ("pair_aer_multi", "openaq"),
                    ("pair_era5_grid", "era5"),
                )
            },
            "plots": {
                "pair_met_multi": {"observation": "ghcnh", "model": "gcafs"},
                "pair_aer_multi": {"observation": "openaq", "model": "gcafs"},
            },
        }
        mdt = deepcopy(self.mdt)
        mdt["pairing"]["pair_met_multi"]["mask"] = "ipcc_ar6"
        mdt["pairing"]["pair_era5_grid"]["mask"] = "ipcc_ar6"
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))
        self.generate(base, script_dir=self.directory)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        self.assertEqual(set(output["statistics"]), {
            "pair_met_multi_stats_humidity",
            "pair_met_multi_stats_temperature_2m",
            "pair_aer_multi_stats_pm25",
            "pair_era5_grid_stats_pressure",
        })
        self.assertEqual(
            {name: (item["kwargs"]["obs_var"], item["kwargs"]["mod_var"])
             for name, item in output["statistics"].items()},
            {
                "pair_met_multi_stats_humidity": ("relative_humidity", "RH"),
                "pair_met_multi_stats_temperature_2m": ("temperature", "TMP"),
                "pair_aer_multi_stats_pm25": ("pm25_ugm3", "tot_pm25_param193"),
                "pair_era5_grid_stats_pressure": ("surface_pressure", "PRES"),
            },
        )
        self.assertEqual(output["plots"]["bias_maps_met_multi"]["type"], "statsmap")
        self.assertEqual(output["plots"]["bias_maps_met_multi"]["input"], "pair_met_multi_stats_temperature_2m")
        for pair in output["pairing"].values():
            self.assertEqual(pair["mask"], "ipcc_ar6")

    def test_statistics_kwargs_can_target_input_and_variable(self):
        base = deepcopy(self.experiment_base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        stats_lookups = task["variable_lookups"]["statistics"]
        self.generate(base)
        stats = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["statistics"]
        for variable in ("temperature_2m", "u_wind_10m"):
            self.assertEqual(stats[f"pair_era5_grid_stats_{variable}"]["kwargs"]["dim"], ["time"])
        self.assertNotIn("dim", stats["pair_met_multi_stats_temperature_2m"]["kwargs"])
        self.assertNotIn("dim", stats["pair_aer_multi_stats_pm25"]["kwargs"])

        stats_lookups["pair_era5_grid"]["variable_kwargs"] = {
            "u_wind_10m": {"dim": ["time", "level"]},
        }
        self.generate(base)
        stats = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["statistics"]
        self.assertEqual(stats["pair_era5_grid_stats_temperature_2m"]["kwargs"]["dim"], ["time"])
        self.assertEqual(stats["pair_era5_grid_stats_u_wind_10m"]["kwargs"]["dim"], ["time", "level"])

    def test_statistics_kwargs_reject_invalid_overrides(self):
        pair = "pair_era5_grid"
        for extra, error in (
            ({"kwargs": []}, "kwargs must be a mapping"),
            ({"variable_kwargs": []}, "variable_kwargs must be a mapping"),
            ({"variable_kwargs": {"missing": {}}}, "variable 'missing' is not selected"),
            ({"variable_kwargs": {"temperature_2m": []}}, "kwargs must be a mapping"),
        ):
            with self.subTest(extra=extra):
                base = deepcopy(self.experiment_base)
                base["task_list"] = ["mdt_analysis"]
                base["tasks"]["mdt_analysis"]["variable_lookups"]["statistics"][pair].update(extra)
                with self.assertRaisesRegex(ValueError, error):
                    self.generate(base)

    def test_plot_variables_selected_by_input_and_plot_type(self):
        base = deepcopy(self.gcafs_base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        pair = "pair_gcafs_ghcnh"
        task["groups"]["plots"] = {
            pair: {"spatial": ["temperature_2m", "dewpoint"], "scatter": ["wind_10m"]},
        }
        task["variable_lookups"]["plots"] = {
            pair: {
                "observation": "ghcnh", "model": "gcafs",
                "kwargs": {"spatial": {"lon_coord": "longitude", "lat_coord": "latitude"}},
            },
        }
        self.generate(base)
        plots = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["plots"]
        for key, fields in (
            ("spatial_gcafs_ghcnh_temperature_2m", ("temperature", "TMP")),
            ("spatial_gcafs_ghcnh_dewpoint", ("dew_point_temperature", "DPT")),
        ):
            with self.subTest(key=key):
                entry = plots[key]
                self.assertEqual(entry["input"], pair)
                self.assertEqual((entry["kwargs"]["col1"], entry["kwargs"]["col2"]), fields)
                self.assertEqual(entry["kwargs"]["lon_coord"], "longitude")
                self.assertEqual(entry["kwargs"]["lat_coord"], "latitude")
                variable = key.removeprefix("spatial_gcafs_ghcnh_")
                self.assertEqual(entry["kwargs"]["savename"], f"gcafs_ghcnh_spatial_{variable}.png")
        self.assertEqual((plots["scatter_gcafs_ghcnh"]["kwargs"]["var1"], plots["scatter_gcafs_ghcnh"]["kwargs"]["var2"]),
                         ("wind_speed", "WSPD_10maboveground"))
        self.assertNotIn("lon_coord", plots["scatter_gcafs_ghcnh"]["kwargs"])
        self.assertEqual(plots["scatter_gcafs_ghcnh"]["kwargs"]["savename"], "gcafs_ghcnh_scatter_wind_10m.png")

    def test_timeseries_frequency_is_configurable_per_plot(self):
        base = deepcopy(self.experiment_base)
        base["app"]["truth_obs_model"] = "ghcnh"
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        pair = "pair_met_multi"
        roles = task["variable_lookups"]["plots"][pair]
        roles["kwargs"] = {"timeseries_bias": roles["kwargs"]["timeseries_bias"]}
        roles["kwargs"]["timeseries_bias"].pop("freq")
        roles.pop("variable_kwargs")
        task["groups"] = {
            "pairing": [pair],
            "plots": {pair: {
                "timeseries_bias": ["temperature_2m", "wind_10m"],
                "timeseries_rmse": ["temperature_2m"],
            }},
        }
        task["variable_lookups"] = {
            "inputs": {pair: task["variable_lookups"]["inputs"][pair]},
            "plots": {pair: roles},
        }

        self.generate(base)
        plots = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["plots"]
        for variable in ("temperature_2m", "wind_10m"):
            self.assertEqual(plots[f"timeseries_bias_met_multi_{variable}"]["kwargs"]["freq"], "1D")
        self.assertEqual(plots["timeseries_rmse_met_multi"]["kwargs"]["freq"], "1D")
        self.assertEqual(plots["timeseries_rmse_met_multi"]["kwargs"]["stat"], "rmse")

        roles["kwargs"]["timeseries_rmse"] = {"freq": "3h"}
        self.generate(base)
        plots = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["plots"]
        self.assertEqual(plots["timeseries_rmse_met_multi"]["kwargs"]["freq"], "3h")
        self.assertEqual(plots["timeseries_rmse_met_multi"]["kwargs"]["stat"], "rmse")

    def test_openaq_sample_uses_three_hour_timeseries(self):
        path = ROOT / "parm" / "config_samples" / "config_base_mdt_gcafs_openaq_ctest.yaml"
        base = yaml.safe_load(path.read_text())
        base["task_list"] = ["mdt_analysis"]
        self.generate(base)
        plots = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["plots"]
        self.assertEqual(plots["timeseries_bias_gcafs_openaq"]["kwargs"]["freq"], "3h")

    def test_scorecards_reference_selected_statistics(self):
        base = deepcopy(self.experiment_base)
        base["task_list"] = ["mdt_analysis"]
        self.generate(base)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        plots = output["plots"]
        variables = ["temperature_2m", "dewpoint", "wind_10m", "pressure", "humidity"]
        names = [f"pair_met_multi_stats_{variable}" for variable in variables]
        for scorecard in ("scorecard_bias", "scorecard_rmse"):
            with self.subTest(scorecard=scorecard):
                self.assertEqual(plots[f"{scorecard}_met_multi"]["input"], names)
                self.assertTrue(all(name in output["statistics"] for name in names))
                self.assertEqual(
                    plots[f"{scorecard}_met_multi"]["kwargs"]["labels"],
                    dict(zip(names, ["T2m (K)", "Td2m (K)", "WSPD (m/s)", "Psta (Pa)", "RH (%)"])),
                )
                self.assertEqual(plots[f"{scorecard}_met_multi"]["kwargs"]["savename"], f"met_multi_{scorecard}.png")
        self.assertEqual(plots["scorecard_metrics_met_multi"]["input"], names[0])
        self.assertEqual(plots["scorecard_metrics_met_multi"]["kwargs"]["x"], "metric")
        self.assertIn("temperature_2m", plots["scorecard_metrics_met_multi"]["kwargs"]["title"])
        self.assertNotIn("scorecard_bias_temperature_2m", plots)

    def test_statsmaps_reference_gridded_statistics(self):
        base = deepcopy(self.experiment_base)
        base["task_list"] = ["mdt_analysis"]
        self.generate(base)
        output = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())
        plots = output["plots"]
        for variable in ("temperature_2m", "u_wind_10m"):
            with self.subTest(variable=variable):
                stats_name = f"pair_era5_grid_stats_{variable}"
                plot = plots[f"rmse_map_era5_grid_{variable}"]
                self.assertEqual(plot["input"], stats_name)
                self.assertEqual(output["statistics"][stats_name]["kwargs"]["dim"], ["time"])
                expected_value = "mb" if variable == "temperature_2m" else "rmse"
                self.assertEqual(plot["kwargs"]["value"], expected_value)
                expected_cmap = "RdBu_r" if variable == "temperature_2m" else "YlOrRd"
                self.assertEqual(plot["kwargs"]["cmap"], expected_cmap)
                self.assertIn(variable, plot["kwargs"]["title"])
                self.assertEqual(plot["kwargs"]["savename"], f"era5_grid_rmse_map_{variable}_{{region}}.png")
        self.assertIn("ERA5", plots["bias_maps_era5_grid"]["kwargs"]["title"])

    def test_selected_verification_plots_keep_explicit_types(self):
        base = deepcopy(self.experiment_base)
        base["task_list"] = ["mdt_analysis"]
        self.generate(base)
        plots = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["plots"]
        self.assertEqual(plots["perf_warm_met_multi"]["type"], "performance")
        self.assertEqual(plots["taylor_met_multi"]["type"], "taylor")

    def test_regional_plots_follow_each_variable_regions_and_mask(self):
        base = deepcopy(self.experiment_base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"]["plots"]["pair_met_multi"]["bias_maps"] = ["temperature_2m"]
        for plot in ("bias_maps", "perf_warm", "radar", "taylor"):
            task["groups"]["plots"]["pair_met_multi"][plot].append("dewpoint")
        variables_path = self.directory / "config_mdt_var.yaml"
        variables = yaml.safe_load(variables_path.read_text())
        variables["temperature_2m"]["regions"] = ["WNA", "MED"]
        variables["dewpoint"]["regions"] = "all"
        variables_path.write_text(yaml.safe_dump(variables))
        mdt = deepcopy(self.mdt)
        mdt["plots"]["radar"]["region_mask"] = None
        mdt["plots"]["radar"]["regions"] = None
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))

        self.generate(base, script_dir=self.directory)
        plots = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["plots"]
        for plot in ("bias_maps", "perf_warm", "radar", "taylor"):
            for variable in ("temperature_2m", "dewpoint"):
                with self.subTest(plot=plot, variable=variable):
                    entry = plots[f"{plot}_met_multi_{variable}"]
                    if plot in ("bias_maps", "taylor"):
                        self.assertNotIn("regions", entry)
                    else:
                        self.assertEqual(entry["regions"], variables[variable]["regions"])
                    if plot in ("bias_maps", "taylor"):
                        self.assertNotIn("region_mask", entry)
                    else:
                        self.assertEqual(entry["region_mask"], variables[variable]["region_mask"])
                    if plot == "taylor":
                        self.assertEqual(entry["kwargs"]["savename"], f"met_multi_taylor_{variable}.png")

    def test_regional_plot_overrides_and_invalid_catalog_regions(self):
        variables_path = self.directory / "config_mdt_var.yaml"
        variables = yaml.safe_load(variables_path.read_text())
        del variables["temperature_2m"]["regions"]
        variables_path.write_text(yaml.safe_dump(variables))
        lookup = {"plots": {"example": {
            "variable": "temperature_2m", "observation": "ghcnh", "model": "gcafs",
        }}}

        def config(regions, kwargs=None):
            return {"plots": {"example": {
                "region_mask": None, "regions": regions,
                "kwargs": {"var1": None, "var2": None, **(kwargs or {})},
            }}}

        for regions, kwargs, expected in (
            (["WNA"], {}, ["WNA"]),
            (None, {"regions": ["MED"]}, ["MED"]),
            (None, {"regions": "all"}, "all"),
        ):
            with self.subTest(regions=regions, kwargs=kwargs):
                task_config = config(regions, kwargs)
                setup.resolve_mdt_variables(task_config, lookup, variables_path, "analysis")
                entry = task_config["plots"]["example"]
                self.assertEqual(entry["regions"], expected)
                self.assertNotIn("regions", entry["kwargs"])
                self.assertEqual(entry["region_mask"], variables["temperature_2m"]["region_mask"])

        for invalid in (None, [], "WNA", ["WNA", 1]):
            with self.subTest(invalid=invalid):
                variables["temperature_2m"]["regions"] = invalid
                variables_path.write_text(yaml.safe_dump(variables))
                with self.assertRaisesRegex(ValueError, "invalid or missing regions"):
                    setup.resolve_mdt_variables(config(None), lookup, variables_path, "analysis")
        with self.assertRaisesRegex(ValueError, "plots entry 'example' has unresolved regions"):
            setup.resolve_mdt_variables(
                {"plots": {"example": {"regions": None, "kwargs": {}}}}, {}, variables_path, "analysis",
            )

    def test_bias_map_without_regions_and_radar_metrics_follow_variable(self):
        base = deepcopy(self.experiment_base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"]["plots"]["pair_met_multi"]["bias_maps"] = ["temperature_2m"]
        task["groups"]["plots"]["pair_met_multi"]["radar"].append("dewpoint")
        mdt = deepcopy(self.mdt)
        mdt["plots"]["radar"]["kwargs"]["metrics"] = None
        mdt["plots"]["radar"]["region_mask"] = None
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))
        with self.assertLogs(setup.logger, level="WARNING") as logs:
            self.generate(base, script_dir=self.directory)
        plots = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["plots"]
        for pair in ("met_multi", "era5_grid"):
            plot = plots[f"bias_maps_{pair}"]
            self.assertNotIn("region_mask", plot)
            self.assertNotIn("regions", plot)
            self.assertEqual(plot["kwargs"]["savename"], f"{pair}_bias_maps_temperature_2m.png")
        self.assertEqual(plots["radar_met_multi_temperature_2m"]["type"], "radar")
        self.assertEqual(
            plots["radar_met_multi_temperature_2m"]["kwargs"]["metrics"],
            ["rmse", "mae", "d1", "e1"],
        )
        self.assertEqual(plots["radar_met_multi_dewpoint"]["kwargs"]["metrics"], ["rmse", "mae"])
        self.assertEqual(
            plots["radar_met_multi_dewpoint"]["kwargs"]["savename"],
            "met_multi_radar_dewpoint_{region}.png",
        )
        self.assertTrue(any("skipping unsupported radar metrics" in message for message in logs.output))

    def test_radar_metric_override_and_missing_supported_metrics(self):
        base = deepcopy(self.experiment_base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["variable_lookups"]["plots"]["pair_met_multi"]["kwargs"]["radar"] = {"metrics": ["R", "KGE"]}
        self.generate(base)
        plots = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["plots"]
        self.assertEqual(plots["radar_met_multi"]["kwargs"]["metrics"], ["R", "KGE"])

        del task["variable_lookups"]["plots"]["pair_met_multi"]["kwargs"]["radar"]
        variables_path = self.directory / "config_mdt_var.yaml"
        variables = yaml.safe_load(variables_path.read_text())
        variables["temperature_2m"]["metrics"] = ["mb", "mse"]
        variables_path.write_text(yaml.safe_dump(variables))
        mdt = deepcopy(self.mdt)
        mdt["plots"]["radar"]["kwargs"]["metrics"] = None
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))
        with self.assertRaisesRegex(ValueError, "no supported radar metrics"):
            self.generate(base, script_dir=self.directory)

    def test_radar_without_template_region_mask_preserves_explicit_regions(self):
        variables_path = self.directory / "config_mdt_var.yaml"
        radar = {
            "type": "radar",
            "regions": ["WNA"],
            "kwargs": {
                "obs_var": None,
                "mod_var": None,
                "metrics": ["R", "RMSE"],
                "savename": "radar_{region}.png",
            },
        }
        masked_radar = deepcopy(radar)
        masked_radar["region_mask"] = None
        task_config = {"plots": {"radar": radar}}
        lookups = {"plots": {"radar": {
            "variable": "temperature_2m",
            "observation": "ghcnh",
            "model": "gcafs",
        }}}

        setup.resolve_mdt_variables(task_config, lookups, variables_path, "analysis")

        resolved = task_config["plots"]["radar"]
        self.assertEqual(resolved["regions"], ["WNA"])
        self.assertEqual(resolved["kwargs"]["metrics"], ["R", "RMSE"])
        self.assertEqual(resolved["kwargs"]["obs_var"], "temperature")
        self.assertEqual(resolved["kwargs"]["mod_var"], "TMP")
        self.assertEqual(resolved["kwargs"]["savename"], "radar_{region}.png")

        no_regions = deepcopy(radar)
        no_regions["regions"] = None
        no_regions_task = {"plots": {"radar": no_regions}}
        setup.resolve_mdt_variables(no_regions_task, lookups, variables_path, "analysis")
        no_regions_resolved = no_regions_task["plots"]["radar"]
        self.assertNotIn("regions", no_regions_resolved)
        self.assertEqual(no_regions_resolved["kwargs"]["savename"], "radar.png")

        masked_task = {"plots": {"radar": masked_radar}}
        setup.resolve_mdt_variables(masked_task, lookups, variables_path, "analysis")
        masked = masked_task["plots"]["radar"]
        self.assertEqual(masked["region_mask"], "ipcc_ar6")
        self.assertEqual(masked["regions"], ["WNA"])
        self.assertEqual(masked["kwargs"]["metrics"], ["R", "RMSE"])
        self.assertEqual(masked["kwargs"]["savename"], "radar_{region}.png")

    def test_bias_map_mask_override_does_not_require_variable_mapping(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"] = {"pairing": ["pair_gefs_aeronet"], "plots": {"pair_gefs_aeronet": ["bias_maps"]}}
        task["variable_lookups"] = {
            "plots": {"bias_maps": {"variable": "aod_550", "observation": "aeronet", "model": "gefs"}}
        }
        mdt = deepcopy(self.mdt)
        mdt["plots"]["bias_maps"]["region_mask"] = "giorgi"
        mdt["plots"]["bias_maps"]["kwargs"]["savename"] = "bias_{region}.png"
        mdt_path = self.directory / "config_mdt.yaml"
        mdt_path.write_text(yaml.safe_dump(mdt))
        self.generate(base, script_dir=self.directory)
        plots = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["plots"]
        self.assertEqual(plots["bias_maps_gefs_aeronet"]["region_mask"], "giorgi")

        mdt["plots"]["bias_maps"]["region_mask"] = None
        mdt_path.write_text(yaml.safe_dump(mdt))
        variables_path = self.directory / "config_mdt_var.yaml"
        variables = yaml.safe_load(variables_path.read_text())
        del variables["aod_550"]["region_mask"]
        variables_path.write_text(yaml.safe_dump(variables))
        self.generate(base, script_dir=self.directory)
        plots = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["plots"]
        self.assertIsNone(plots["bias_maps_gefs_aeronet"]["region_mask"])

    def test_repeated_bias_maps_are_named_by_plot_then_pair(self):
        base = deepcopy(self.experiment_base)
        base["task_list"] = ["mdt_analysis"]
        base["tasks"]["mdt_analysis"]["groups"]["plots"]["pair_met_multi"]["bias_maps"] = ["temperature_2m"]
        self.generate(base)
        plots = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["plots"]
        for pair in ("era5_grid", "met_multi"):
            with self.subTest(pair=pair):
                plot = plots[f"bias_maps_{pair}"]
                self.assertEqual(plot["input"], f"pair_{pair}_stats_temperature_2m")
                self.assertEqual(plot["kwargs"]["savename"], f"{pair}_bias_maps_temperature_2m.png")
                self.assertNotIn(f"pair_{pair}_bias_maps", plots)

        base["tasks"]["mdt_analysis"]["groups"]["plots"]["pair_era5_grid"]["bias_maps"].append("pressure")
        base["tasks"]["mdt_analysis"]["groups"]["statistics"]["pair_era5_grid"].append("pressure")
        self.generate(base)
        plots = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["plots"]
        for variable in ("temperature_2m", "pressure"):
            self.assertEqual(plots[f"bias_maps_era5_grid_{variable}"]["input"], f"pair_era5_grid_stats_{variable}")
        self.assertIn("bias_maps_met_multi", plots)

    def test_repeated_bias_maps_reject_ambiguous_pair_names(self):
        first, second = "pair_gefs_aeronet", "gefs_aeronet"
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"] = {
            "pairing": [first, second],
            "plots": {first: {"bias_maps": ["aod_550"]}, second: {"bias_maps": ["aod_550"]}},
        }
        roles = {"observation": "aeronet", "model": "gefs"}
        task["variable_lookups"] = {"plots": {first: roles, second: roles}}
        mdt = deepcopy(self.mdt)
        mdt["pairing"][second] = deepcopy(mdt["pairing"][first])
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))
        with self.assertRaisesRegex(ValueError, "duplicate generated plots entry 'bias_maps_gefs_aeronet'"):
            self.generate(base, script_dir=self.directory)

    def test_statsmap_rejects_unselected_statistics(self):
        base = deepcopy(self.experiment_base)
        base["task_list"] = ["mdt_analysis"]
        base["tasks"]["mdt_analysis"]["groups"]["plots"]["pair_era5_grid"]["rmse_map"].append("pressure")
        with self.assertRaisesRegex(ValueError, "rmse_map.*pressure.*statistics"):
            self.generate(base)

    def test_statsmaps_support_repeated_plot_types_and_single_variables(self):
        base = deepcopy(self.experiment_base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        first, second = "pair_era5_grid", "pair_met_multi"
        task["groups"] = {
            "pairing": [first, second],
            "statistics": {first: ["temperature_2m"], second: ["temperature_2m", "dewpoint"]},
            "plots": {
                first: {"rmse_map": ["temperature_2m"]},
                second: {"rmse_map": ["dewpoint", "temperature_2m"]},
            },
        }
        task["variable_lookups"]["inputs"] = {
            name: task["variable_lookups"]["inputs"][name] for name in (first, second)
        }
        task["variable_lookups"]["plots"] = {
            first: {"observation": "era5", "model": "gcafs_gefs"},
            second: {
                "observation": "ghcnh", "model": "gcafs_gefs",
                "variable_kwargs": {"rmse_map": {"dewpoint": {"cmap": "plasma"}}},
            },
        }
        self.generate(base)
        plots = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["plots"]
        self.assertEqual(plots["rmse_map_era5_grid"]["input"], f"{first}_stats_temperature_2m")
        for variable in ("temperature_2m", "dewpoint"):
            self.assertEqual(
                plots[f"rmse_map_met_multi_{variable}"]["input"], f"{second}_stats_{variable}"
            )
        self.assertEqual(plots["rmse_map_met_multi_dewpoint"]["kwargs"]["cmap"], "plasma")

    def test_scorecard_rejects_unselected_statistics(self):
        base = deepcopy(self.experiment_base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"]["plots"]["pair_met_multi"]["scorecard_rmse"].append("pm25")
        with self.assertRaisesRegex(ValueError, "scorecard_rmse.*pm25.*statistics"):
            self.generate(base)

    def test_scorecard_only_uses_statistics_for_each_pairing(self):
        base = deepcopy(self.gcafs_base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        first, second = "pair_gcafs_ghcnh", "pair_met_multi"
        task["groups"] = {
            "pairing": [first, second],
            "statistics": {first: ["temperature_2m"], second: ["temperature_2m", "dewpoint"]},
            "plots": {
                first: {"scorecard_rmse": ["temperature_2m"]},
                second: {"scorecard_rmse": ["dewpoint", "temperature_2m"]},
            },
        }
        task["variable_lookups"] = {
            "statistics": {
                first: {"observation": "ghcnh", "model": "gcafs"},
                second: {"observation": "ghcnh", "model": "gcafs"},
            },
            "plots": {second: {"kwargs": {"scorecard_rmse": {"title": "Custom"}}}},
        }
        self.generate(base)
        plots = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["plots"]
        self.assertEqual(plots["scorecard_rmse_gcafs_ghcnh"]["input"], f"{first}_stats_temperature_2m")
        scorecard = plots["scorecard_rmse_met_multi"]
        self.assertEqual(scorecard["input"], [f"{second}_stats_dewpoint", f"{second}_stats_temperature_2m"])
        self.assertEqual(scorecard["kwargs"]["title"], "Custom")
        self.assertEqual(scorecard["kwargs"]["labels"], {
            f"{second}_stats_dewpoint": "Td2m (K)",
            f"{second}_stats_temperature_2m": "T2m (K)",
        })

    def test_ridge_error_resolves_per_variable_fields_and_styles(self):
        base = deepcopy(self.gcafs_base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        pair = "pair_gcafs_ghcnh"
        task["groups"] = {
            "pairing": [pair],
            "plots": {pair: {"ridge_error": ["temperature_2m", "wind_10m"]}},
        }
        task["variable_lookups"] = {
            "plots": {pair: {
                "observation": "ghcnh",
                "model": "gcafs",
                "kwargs": {"ridge_error": {"overlap": 0.6, "cmap": "gray"}},
                "variable_kwargs": {"ridge_error": {
                    "temperature_2m": {"x_range": [-12.0, 12.0], "cmap": "coolwarm"},
                    "wind_10m": {"x_range": [-8.0, 8.0], "cmap": "viridis"},
                }},
            }},
        }
        self.generate(base)
        plots = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["plots"]
        self.assertEqual(set(plots), {"ridge_error_gcafs_ghcnh_temperature_2m", "ridge_error_gcafs_ghcnh_wind_10m"})
        for variable, obs, model, x_range, cmap in (
            ("temperature_2m", "temperature", "TMP", [-12.0, 12.0], "coolwarm"),
            ("wind_10m", "wind_speed", "WSPD_10maboveground", [-8.0, 8.0], "viridis"),
        ):
            with self.subTest(variable=variable):
                plot = plots[f"ridge_error_gcafs_ghcnh_{variable}"]
                self.assertEqual(plot["type"], "ridgeline")
                self.assertEqual(plot["input"], pair)
                kwargs = plot["kwargs"]
                self.assertEqual((kwargs["obs_var"], kwargs["mod_var"]), (obs, model))
                self.assertEqual(kwargs["x_range"], x_range)
                self.assertEqual(kwargs["cmap"], cmap)
                self.assertEqual(kwargs["overlap"], 0.6)
                self.assertEqual(kwargs["savename"], f"gcafs_ghcnh_ridge_error_{variable}.png")

    def test_base_ridge_error_styles_generate_both_plots(self):
        base = deepcopy(self.experiment_base)
        base["app"]["truth_obs_model"] = "ghcnh"
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        pair = "pair_met_multi"
        selected = task["groups"]["plots"][pair]["ridge_error"]
        roles = task["variable_lookups"]["plots"][pair]
        roles.update(observation="ghcnh", model="gcafs")
        roles.pop("kwargs", None)
        task["groups"] = {"pairing": [pair], "plots": {pair: {"ridge_error": selected}}}
        task["variable_lookups"] = {"plots": {pair: roles}}
        self.generate(base)
        plots = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["plots"]
        for variable, expected_range, expected_cmap in (
            ("temperature_2m", [-12.0, 12.0], "coolwarm"),
            ("wind_10m", [-8.0, 8.0], "viridis"),
        ):
            kwargs = plots[f"ridge_error_met_multi_{variable}"]["kwargs"]
            self.assertEqual((kwargs["x_range"], kwargs["cmap"]), (expected_range, expected_cmap))

    def test_plot_lookup_preserves_explicit_obs_var(self):
        config = {"plots": {"ridge_error": {"kwargs": {"obs_var": "custom_obs", "mod_var": None}}}}
        lookups = {"plots": {"ridge_error": {
            "variable": "temperature_2m", "observation": "ghcnh", "model": "gcafs",
        }}}
        setup.resolve_mdt_variables(config, lookups, self.directory / "config_mdt_var.yaml", "mdt_analysis")
        self.assertEqual(config["plots"]["ridge_error"]["kwargs"], {"obs_var": "custom_obs", "mod_var": "TMP"})

    def test_ridge_error_uses_template_styles_without_overrides(self):
        base = deepcopy(self.gcafs_base)
        base["task_list"] = ["mdt_analysis"]
        pair = "pair_gcafs_ghcnh"
        task = base["tasks"]["mdt_analysis"]
        task["groups"] = {
            "pairing": [pair],
            "plots": {pair: {"ridge_error": ["temperature_2m"]}},
        }
        task["variable_lookups"] = {
            "plots": {pair: {"observation": "ghcnh", "model": "gcafs"}},
        }
        self.generate(base)
        kwargs = yaml.safe_load(
            (self.directory / "config_mdt_analysis.yaml").read_text()
        )["plots"]["ridge_error_gcafs_ghcnh"]["kwargs"]
        self.assertEqual(kwargs["x_range"], [-12.0, 12.0])
        self.assertEqual(kwargs["cmap"], "coolwarm")

    def test_plot_variable_selections_support_multiple_inputs(self):
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        first, second = "pair_gfs_igra", "pair_gcafs_ghcnh"
        task["groups"] = {
            "pairing": [first, second],
            "plots": {first: {"spatial": ["temperature"]},
                      second: {"spatial": ["temperature_2m", "dewpoint"]}},
        }
        task["variable_lookups"] = {
            "plots": {
                first: {"observation": "igra", "model": "gfs"},
                second: {"observation": "ghcnh", "model": "gcafs",
                         "kwargs": {"spatial": {"lon_coord": "lon", "lat_coord": "lat"}}},
            },
        }
        self.generate(base)
        plots = yaml.safe_load((self.directory / "config_mdt_analysis.yaml").read_text())["plots"]
        for key, input_name, variable, fields in (
            ("spatial_gfs_igra", first, "temperature", ("temp", "temperature")),
            ("spatial_gcafs_ghcnh_temperature_2m", second, "temperature_2m", ("temperature", "TMP")),
            ("spatial_gcafs_ghcnh_dewpoint", second, "dewpoint", ("dew_point_temperature", "DPT")),
        ):
            with self.subTest(key=key):
                entry = plots[key]
                self.assertEqual(entry["input"], input_name)
                self.assertEqual((entry["kwargs"]["col1"], entry["kwargs"]["col2"]), fields)
                self.assertEqual(
                    entry["kwargs"]["savename"],
                    f"{input_name.removeprefix('pair_')}_spatial_{variable}.png",
                )
                expected_coords = ("lon", "lat") if input_name == second else ("longitude", "latitude")
                self.assertEqual((entry["kwargs"]["lon_coord"], entry["kwargs"]["lat_coord"]), expected_coords)

    def test_plot_variable_selections_reject_invalid_configuration(self):
        pair = "pair_gcafs_ghcnh"
        roles = {"observation": "ghcnh", "model": "gcafs"}
        cases = (
            ({"spatial": ["temperature_2m"]}, {}, "requires observation and model"),
            ({"spatial": ["temperature_2m"]}, {pair: {"observation": "ghcnh"}}, "requires observation and model"),
            ({"spatial": ["temperature_2m"]}, {pair: roles, "unused": roles}, "lookup input 'unused' is not selected"),
            ({"spatial": ["temperature_2m"]}, {pair: {**roles, "kwargs": []}}, "kwargs must be a mapping"),
            ({"spatial": ["temperature_2m"]}, {pair: {**roles, "kwargs": {"scatter": {}}}}, "plot 'scatter' is not selected"),
            ({"spatial": ["temperature_2m"]}, {pair: {**roles, "kwargs": {"spatial": []}}}, "kwargs must be a mapping"),
            ({"spatial": ["temperature_2m"]}, {pair: {**roles, "variable_kwargs": []}}, "variable_kwargs must be a mapping"),
            ({"spatial": ["temperature_2m"]}, {pair: {**roles, "variable_kwargs": {"scatter": {}}}}, "plot 'scatter' is not selected"),
            ({"spatial": ["temperature_2m"]}, {pair: {**roles, "variable_kwargs": {"spatial": []}}}, "variable_kwargs must be a mapping"),
            ({"spatial": ["temperature_2m"]}, {pair: {**roles, "variable_kwargs": {"spatial": {"dewpoint": {}}}}}, "variable 'dewpoint' is not selected"),
            ({"spatial": ["temperature_2m"]}, {pair: {**roles, "variable_kwargs": {"spatial": {"temperature_2m": []}}}}, "kwargs must be a mapping"),
            ({"spatial": ["unknown_variable"]}, {pair: roles}, "unknown variable mapping 'unknown_variable'"),
            ({"spatial": ["../bad"]}, {pair: roles}, "variables must be valid name components"),
            ({"spatial": ["dewpoint", "dewpoint"]}, {pair: roles}, "duplicate variables"),
            ({"spatial": []}, {pair: roles}, "invalid plots assignment"),
            ({"unknown_plot": ["temperature_2m"]}, {pair: roles}, "unknown plots entries"),
        )
        for plots, lookups, error in cases:
            with self.subTest(plots=plots, lookups=lookups):
                base = deepcopy(self.base)
                base["task_list"] = ["mdt_analysis"]
                task = base["tasks"]["mdt_analysis"]
                task["groups"] = {"pairing": [pair], "plots": {pair: plots}}
                task["variable_lookups"] = {"plots": lookups}
                with self.assertRaisesRegex(ValueError, error):
                    self.generate(base)

    def test_plot_variable_selections_cannot_mix_assignment_formats(self):
        first, second = "pair_gfs_igra", "pair_gcafs_ghcnh"
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"] = {
            "pairing": [first, second],
            "plots": {first: ["spatial"], second: {"scatter": ["wind_10m"]}},
        }
        with self.assertRaisesRegex(ValueError, "cannot mix plot entries and variable selections"):
            self.generate(base)

    def test_statistics_variable_selection_rejects_invalid_configuration(self):
        pair = "pair_gefs_aeronet"
        roles = {"observation": "aeronet", "model": "gefs"}
        cases = (
            (["aod_550"], {}, "per-input observation and model"),
            (["aod_550"], {pair: {"observation": "aeronet"}}, "requires observation and model"),
            (["aod_550"], {pair: roles, "unused": roles}, "lookup input 'unused' is not selected"),
            (["unknown_variable"], {pair: roles}, "unknown variable mapping 'unknown_variable'"),
            (["../bad"], {pair: roles}, "valid name component"),
            (["aod_550", "aod_550"], {pair: roles}, "duplicate statistics entry"),
            (["stats", "aod_550"], {pair: roles}, "cannot mix statistics entries and variable selections"),
        )
        for variables, lookups, error in cases:
            with self.subTest(variables=variables, lookups=lookups):
                base = deepcopy(self.base)
                base["task_list"] = ["mdt_analysis"]
                task = base["tasks"]["mdt_analysis"]
                task["groups"] = {"pairing": [pair], "statistics": {pair: variables}}
                task["variable_lookups"] = {"statistics": lookups}
                with self.assertRaisesRegex(ValueError, error):
                    self.generate(base)

    def test_input_nested_lookups_reject_invalid_assignments(self):
        first, second = "pair_gefs_aeronet", "pair_gcafs_aeronet"
        lookup = {"variable": "aod_550", "observation": "aeronet", "model": "gefs"}
        for section, entry in (("statistics", "stats"), ("plots", "spatial")):
            for entries, error in (
                ({entry: lookup}, "use input-nested variable_lookups"),
                ({first: {entry: lookup}, "missing_pair": {entry: lookup}}, "lookup input 'missing_pair' is not selected"),
                ({first: {entry: lookup}, second: {"missing": lookup}}, "entry 'missing' is not selected"),
                ({first: "invalid"}, "must be a mapping"),
                ({first: {entry: lookup}}, "unresolved variable fields"),
            ):
                with self.subTest(section=section, entries=entries):
                    base = deepcopy(self.base)
                    base["task_list"] = ["mdt_analysis"]
                    task = base["tasks"]["mdt_analysis"]
                    task["groups"] = {
                        "pairing": [first, second],
                        section: {first: [entry], second: [entry]},
                    }
                    task["variable_lookups"] = {section: entries}
                    with self.assertRaisesRegex(ValueError, error):
                        self.generate(base)

    def test_repeated_shared_entries_reject_duplicate_filenames(self):
        first, second = "pair_gefs_aeronet", "gefs_aeronet"
        base = deepcopy(self.base)
        base["task_list"] = ["mdt_analysis"]
        task = base["tasks"]["mdt_analysis"]
        task["groups"] = {
            "pairing": [first, second],
            "statistics": {first: ["stats"], second: ["stats"]},
        }
        lookup = {"variable": "aod_550", "observation": "aeronet", "model": "gefs"}
        task["variable_lookups"] = {
            "statistics": {first: {"stats": lookup}, second: {"stats": lookup}},
        }
        mdt = deepcopy(self.mdt)
        mdt["pairing"][second] = deepcopy(mdt["pairing"][first])
        (self.directory / "config_mdt.yaml").write_text(yaml.safe_dump(mdt))
        with self.assertRaisesRegex(ValueError, "same savename"):
            self.generate(base, script_dir=self.directory)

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
            "statistics": {"pair_gfs_igra": ["stats"]},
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
        base["tasks"]["mdt_prep"] = deepcopy(self.gcafs_base["tasks"]["mdt_prep"])
        base["nco_vars"]["COMINgcafs"] = self.base["nco_vars"]["COMINgcafs"]
        base["task_list"] = ["vx_grid2grid", "mdt_prep"]
        self.generate(base)

        existing = yaml.safe_load((self.directory / "config_vx_grid2grid.yaml").read_text())
        self.assertEqual(existing["ncdiffs"], base["vx_grid2grid"]["ncdiffs"])
        self.assertIn("variables", existing)

        output = yaml.safe_load((self.directory / "config_mdt_prep.yaml").read_text())
        self.assertEqual(set(output), {"data", "prep"})
        self.assertEqual(set(output["data"]), {"gcafs_met", "ghcnh_obs"})
        self.assertEqual(output["prep"], {
            "store_dir": "./zarr_stores",
            "summary_file": f"prep_summary_{base['app']['exp_case_name'].lower()}.json",
        })
        self.assertEqual(
            output["data"]["gcafs_met"]["kwargs"]["filters"],
            self.mdt["data"]["gcafs_met"]["kwargs"]["filters"],
        )
        self.assertEqual(
            (output["data"]["ghcnh_obs"]["options"]["start_date"],
             output["data"]["ghcnh_obs"]["options"]["end_date"]),
            ("2026-11-04", "2026-11-04"),
        )

    def test_new_mdt_task_and_invalid_references(self):
        base = deepcopy(self.gcafs_base)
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
