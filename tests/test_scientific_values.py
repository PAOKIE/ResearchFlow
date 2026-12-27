"""Unit tests for P3 scientific values, units and comparability."""

import unittest

from workbench.services.unit_normalizer import (
    FAMILY_DIMENSIONLESS,
    FAMILY_FREQUENCY,
    FAMILY_MEMORY,
    FAMILY_PCT_FS,
    FAMILY_PCT_READING,
    FAMILY_PERCENT,
    FAMILY_POWER,
    FAMILY_PRESSURE,
    FAMILY_TEMPERATURE,
    FAMILY_TEMPERATURE_DELTA,
    FAMILY_TIME,
    FAMILY_UNKNOWN,
    canonicalize_unit,
    convert_value,
    default_target_unit,
    unit_family,
)
from workbench.services.scientific_values import (
    build_value_record,
    extract_all_measurements,
    format_preserving_precision,
    parse_scientific_value,
)
from workbench.services.comparability import (
    COMPARABLE,
    INSUFFICIENT_INFO,
    NOT_COMPARABLE,
    PARTIALLY_COMPARABLE,
    assert_no_invalid_meta_inference,
    assess_comparability,
    assess_group_comparability,
)


def make_record(**overrides):
    """A fully disclosed, human-verified base record for comparability tests."""
    record = {
        "studyId": "study-a",
        "metric": "MAE",
        "unit": "kPa",
        "errorBasis": "absolute",
        "split": "test",
        "environment": "bench",
        "deviceScope": "single",
        "condition": "fixed",
        "pressureType": "gauge",
        "temperatureRange": "15 to 35 °C",
        "referenceSampleBudget": 120,
        "verified": True,
        "sei": 0.02,
        "sampleIds": ["a-1", "a-2"],
    }
    record.update(overrides)
    return record


class UnitNormalizerTests(unittest.TestCase):
    def test_canonicalize_pressure_and_families(self):
        for raw, expected in (
            ("Pa", "Pa"),
            ("kpa", "kPa"),
            ("MPa", "MPa"),
            ("hPa", "hPa"),
            ("mbar", "mbar"),
            ("bar", "bar"),
            ("psi", "psi"),
        ):
            self.assertEqual(canonicalize_unit(raw), expected)
            self.assertEqual(unit_family(raw), FAMILY_PRESSURE)

    def test_canonicalize_temperature_aliases(self):
        for alias in ("°C", "℃", "degC", "deg C", "celsius"):
            self.assertEqual(canonicalize_unit(alias), "°C", alias)
            self.assertEqual(unit_family(alias), FAMILY_TEMPERATURE, alias)
        self.assertEqual(canonicalize_unit("K"), "K")
        self.assertEqual(unit_family("kelvin"), FAMILY_TEMPERATURE)
        self.assertEqual(unit_family("Δ°C"), FAMILY_TEMPERATURE_DELTA)
        self.assertEqual(unit_family("ΔK"), FAMILY_TEMPERATURE_DELTA)

    def test_canonicalize_time_power_memory_frequency(self):
        self.assertEqual(unit_family("μs"), FAMILY_TIME)
        self.assertEqual(unit_family("µs"), FAMILY_TIME)
        self.assertEqual(unit_family("us"), FAMILY_TIME)
        self.assertEqual(canonicalize_unit("us"), "μs")
        self.assertEqual(unit_family("ms"), FAMILY_TIME)
        self.assertEqual(unit_family("s"), FAMILY_TIME)

        self.assertEqual(unit_family("W"), FAMILY_POWER)
        self.assertEqual(unit_family("mW"), FAMILY_POWER)
        self.assertEqual(unit_family("μW"), FAMILY_POWER)
        self.assertEqual(unit_family("µW"), FAMILY_POWER)
        self.assertEqual(unit_family("uW"), FAMILY_POWER)

        self.assertEqual(unit_family("B"), FAMILY_MEMORY)
        self.assertEqual(unit_family("KB"), FAMILY_MEMORY)
        self.assertEqual(unit_family("MB"), FAMILY_MEMORY)

        self.assertEqual(unit_family("Hz"), FAMILY_FREQUENCY)
        self.assertEqual(unit_family("kHz"), FAMILY_FREQUENCY)
        self.assertEqual(unit_family("MHz"), FAMILY_FREQUENCY)

    def test_canonicalize_relative_percent_units(self):
        self.assertEqual(canonicalize_unit("% FS"), "%FS")
        self.assertEqual(unit_family("%FS"), FAMILY_PCT_FS)
        self.assertEqual(unit_family("%Reading"), FAMILY_PCT_READING)
        self.assertEqual(unit_family("%"), FAMILY_PERCENT)
        self.assertEqual(unit_family(""), FAMILY_DIMENSIONLESS)
        self.assertEqual(unit_family("furlong"), FAMILY_UNKNOWN)

    def test_default_target_units(self):
        self.assertEqual(default_target_unit(FAMILY_PRESSURE), "kPa")
        self.assertEqual(default_target_unit(FAMILY_TEMPERATURE), "°C")
        self.assertEqual(default_target_unit(FAMILY_TEMPERATURE_DELTA), "K")
        self.assertEqual(default_target_unit(FAMILY_TIME), "ms")
        self.assertEqual(default_target_unit(FAMILY_POWER), "mW")
        self.assertEqual(default_target_unit(FAMILY_MEMORY), "KB")
        self.assertEqual(default_target_unit(FAMILY_FREQUENCY), "Hz")
        self.assertEqual(default_target_unit(FAMILY_PCT_FS), "%FS")
        self.assertEqual(default_target_unit(FAMILY_PCT_READING), "%Reading")
        self.assertEqual(default_target_unit(FAMILY_PERCENT), "%")
        self.assertEqual(default_target_unit(FAMILY_DIMENSIONLESS), "")
        self.assertIsNone(default_target_unit(FAMILY_UNKNOWN))
        self.assertIsNone(default_target_unit("not_a_family"))

    def test_pressure_conversions_use_pint(self):
        r = convert_value(100, "kPa", "Pa")
        self.assertTrue(r["ok"])
        self.assertAlmostEqual(r["value"], 100000.0)
        self.assertEqual(r["unit"], "Pa")
        self.assertEqual(r["engine"], "pint")
        self.assertIn("pint", r["conversionNote"])

        r = convert_value(1, "bar", "kPa")
        self.assertAlmostEqual(r["value"], 100.0)
        r = convert_value(1, "mbar", "hPa")
        self.assertAlmostEqual(r["value"], 1.0)
        r = convert_value(1, "psi", "kPa")
        self.assertAlmostEqual(r["value"], 6.894757293168363, places=9)
        r = convert_value(1, "MPa", "kPa")
        self.assertAlmostEqual(r["value"], 1000.0)
        # identity keeps unit and succeeds
        r = convert_value(5, "kPa", "kPa")
        self.assertTrue(r["ok"])
        self.assertEqual(r["value"], 5.0)
        self.assertEqual(r["engine"], "pint")

    def test_time_power_frequency_conversions(self):
        r = convert_value(1000, "ms", "s")
        self.assertTrue(r["ok"])
        self.assertAlmostEqual(r["value"], 1.0)
        r = convert_value(1, "s", "ms")
        self.assertAlmostEqual(r["value"], 1000.0)
        r = convert_value(1, "ms", "us")
        self.assertAlmostEqual(r["value"], 1000.0)
        self.assertEqual(r["unit"], "μs")

        r = convert_value(2, "W", "mW")
        self.assertAlmostEqual(r["value"], 2000.0)
        r = convert_value(1, "mW", "uW")
        self.assertAlmostEqual(r["value"], 1000.0)
        self.assertEqual(r["unit"], "μW")

        r = convert_value(1, "kHz", "Hz")
        self.assertAlmostEqual(r["value"], 1000.0)
        r = convert_value(2, "MHz", "kHz")
        self.assertAlmostEqual(r["value"], 2000.0)

    def test_memory_binary_conversion_and_note(self):
        r = convert_value(2048, "B", "KB")
        self.assertTrue(r["ok"])
        self.assertAlmostEqual(r["value"], 2.0)
        self.assertIn("1 KB = 1024 B", r["conversionNote"])
        r = convert_value(1, "MB", "KB")
        self.assertAlmostEqual(r["value"], 1024.0)
        r = convert_value(2, "KB", "B")
        self.assertAlmostEqual(r["value"], 2048.0)
        self.assertIn("1 KB = 1024 B", r["conversionNote"])

    def test_absolute_temperature_conversion(self):
        r = convert_value(25, "°C", "K")
        self.assertTrue(r["ok"])
        self.assertAlmostEqual(r["value"], 298.15)
        self.assertEqual(r["unit"], "K")
        r = convert_value(298.15, "K", "℃")
        self.assertAlmostEqual(r["value"], 25.0)
        r = convert_value(25, "degC", "K")
        self.assertAlmostEqual(r["value"], 298.15)

    def test_temperature_delta_vs_absolute(self):
        r = convert_value(10, "°C", "K", is_delta=True)
        self.assertTrue(r["ok"])
        self.assertAlmostEqual(r["value"], 10.0)
        self.assertEqual(r["unit"], "K")
        self.assertNotAlmostEqual(r["value"], 283.15)
        r_abs = convert_value(10, "°C", "K", is_delta=False)
        self.assertAlmostEqual(r_abs["value"], 283.15)
        r_delta = convert_value(10, "Δ°C", "K")
        self.assertAlmostEqual(r_delta["value"], 10.0)

    def test_percent_fs_to_pressure_requires_full_context(self):
        missing_all = convert_value(0.18, "%FS", "kPa")
        self.assertFalse(missing_all["ok"])
        self.assertEqual(missing_all["error"], "MISSING_FS_CONTEXT")
        self.assertIsNone(missing_all["value"])

        missing_value = convert_value(
            0.18, "%FS", "kPa", fs_span_unit="kPa", fs_definition="full scale"
        )
        self.assertFalse(missing_value["ok"])
        self.assertEqual(missing_value["error"], "MISSING_FS_CONTEXT")

        zero_span = convert_value(
            0.18, "%FS", "kPa", fs_span_value=0, fs_span_unit="kPa", fs_definition="FS"
        )
        self.assertEqual(zero_span["error"], "MISSING_FS_CONTEXT")

        wrong_unit = convert_value(
            0.18, "%FS", "kPa", fs_span_value=100, fs_span_unit="°C", fs_definition="FS"
        )
        self.assertEqual(wrong_unit["error"], "MISSING_FS_CONTEXT")

        blank_def = convert_value(
            0.18, "%FS", "kPa", fs_span_value=100, fs_span_unit="kPa", fs_definition="   "
        )
        self.assertEqual(blank_def["error"], "MISSING_FS_CONTEXT")

        # also rejected in the reverse direction without context
        reverse = convert_value(0.18, "kPa", "%FS")
        self.assertFalse(reverse["ok"])
        self.assertEqual(reverse["error"], "MISSING_FS_CONTEXT")

    def test_percent_fs_to_pressure_with_complete_context(self):
        r = convert_value(
            0.18,
            "%FS",
            "kPa",
            fs_span_value=100,
            fs_span_unit="kPa",
            fs_definition="满量程 0-100 kPa",
        )
        self.assertTrue(r["ok"])
        self.assertAlmostEqual(r["value"], 0.18)
        self.assertEqual(r["unit"], "kPa")
        self.assertIn("满量程", r["conversionNote"])
        self.assertEqual(r["engine"], "pint")

        # span in Pa converted to target kPa
        r2 = convert_value(
            10.0,
            "%FS",
            "kPa",
            fs_span_value=100000,
            fs_span_unit="Pa",
            fs_definition="0-100 kPa span",
        )
        self.assertTrue(r2["ok"])
        self.assertAlmostEqual(r2["value"], 10.0)

        # pressure -> %FS with context
        r3 = convert_value(
            0.18,
            "kPa",
            "%FS",
            fs_span_value=100,
            fs_span_unit="kPa",
            fs_definition="FS definition",
        )
        self.assertTrue(r3["ok"])
        self.assertAlmostEqual(r3["value"], 0.18)
        self.assertEqual(r3["unit"], "%FS")

    def test_percent_fs_and_percent_reading_never_interconvert(self):
        for from_unit, to_unit in (
            ("%FS", "%Reading"),
            ("%Reading", "%FS"),
            ("%FS", "%"),
            ("%", "%FS"),
            ("%Reading", "%"),
            ("%", "%Reading"),
        ):
            r = convert_value(0.5, from_unit, to_unit)
            self.assertFalse(r["ok"], f"{from_unit}->{to_unit} must fail")
            self.assertEqual(r["error"], "INCOMPATIBLE_UNITS")
            self.assertEqual(r["engine"], "pint")

    def test_percent_reading_cannot_convert_to_absolute_pressure(self):
        r = convert_value(0.5, "%Reading", "kPa")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "INCOMPATIBLE_UNITS")
        # same-unit identity is allowed
        same = convert_value(0.5, "%Reading", "%Reading")
        self.assertTrue(same["ok"])
        self.assertAlmostEqual(same["value"], 0.5)

    def test_incompatible_and_unknown_units(self):
        r = convert_value(1, "kPa", "s")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "INCOMPATIBLE_UNITS")
        r = convert_value(1, "furlong", "kPa")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "UNKNOWN_UNIT")
        r = convert_value("not-a-number", "kPa", "Pa")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "INVALID_VALUE")


class ScientificValueParsingTests(unittest.TestCase):
    def test_preserves_raw_value_exactly(self):
        raw = "MAE = 0.09 kPa"
        parsed = parse_scientific_value(raw)
        self.assertEqual(parsed["rawValue"], raw)
        self.assertEqual(parsed["parseStatus"], "ok")
        self.assertEqual(parsed["numericValue"], 0.09)
        self.assertEqual(parsed["unit"], "kPa")
        self.assertEqual(parsed["unitFamily"], FAMILY_PRESSURE)
        self.assertEqual(parsed["normalizedUnit"], "kPa")
        self.assertAlmostEqual(parsed["normalizedValue"], 0.09)
        self.assertEqual(parsed["precision"], 2)

    def test_missing_and_non_numeric_status(self):
        for raw in ("", "  ", "未报告", "N/A", "not reported", "—"):
            parsed = parse_scientific_value(raw)
            self.assertEqual(parsed["parseStatus"], "missing", raw)
            self.assertIsNone(parsed["numericValue"])
            self.assertIsNone(parsed["normalizedValue"])
            self.assertNotEqual(parsed["numericValue"], 0)
        parsed = parse_scientific_value("several samples")
        self.assertEqual(parsed["parseStatus"], "non_numeric")
        self.assertEqual(parsed["rawValue"], "several samples")

    def test_signs_and_symmetric_tolerance(self):
        plus = parse_scientific_value("+0.5 kPa")
        self.assertEqual(plus["sign"], "+")
        self.assertEqual(plus["numericValue"], 0.5)
        minus = parse_scientific_value("-0.18% FS")
        self.assertEqual(minus["sign"], "-")
        self.assertEqual(minus["numericValue"], -0.18)
        self.assertEqual(minus["unit"], "%FS")
        self.assertEqual(minus["unitFamily"], FAMILY_PCT_FS)

        pm = parse_scientific_value("±0.05 Pa")
        self.assertTrue(pm["isSymmetricTolerance"])
        self.assertEqual(pm["sign"], "±")
        self.assertAlmostEqual(pm["numericValue"], 0.05)
        self.assertAlmostEqual(pm["numericMin"], -0.05)
        self.assertAlmostEqual(pm["numericMax"], 0.05)
        self.assertEqual(pm["precision"], 2)
        self.assertEqual(pm["unit"], "Pa")
        self.assertAlmostEqual(pm["normalizedValue"], 0.00005)
        self.assertEqual(pm["normalizedUnit"], "kPa")

        centered = parse_scientific_value("0.5 ± 0.02 kPa")
        self.assertTrue(centered["isSymmetricTolerance"])
        self.assertEqual(centered["sign"], "±")
        self.assertAlmostEqual(centered["numericValue"], 0.5)
        self.assertAlmostEqual(centered["numericMin"], 0.48)
        self.assertAlmostEqual(centered["numericMax"], 0.52)
        self.assertEqual(centered["precision"], 2)

    def test_range_parsing(self):
        r = parse_scientific_value("0.5–2.5 V")
        self.assertTrue(r["isRange"])
        self.assertAlmostEqual(r["numericMin"], 0.5)
        self.assertAlmostEqual(r["numericMax"], 2.5)
        self.assertAlmostEqual(r["numericValue"], 1.5)
        self.assertEqual(r["unit"], "V")
        self.assertEqual(r["precision"], 1)

        r2 = parse_scientific_value("-20 to 60 °C")
        self.assertTrue(r2["isRange"])
        self.assertAlmostEqual(r2["numericMin"], -20.0)
        self.assertAlmostEqual(r2["numericMax"], 60.0)
        self.assertEqual(r2["unit"], "°C")
        self.assertFalse(r2["isDelta"])
        self.assertEqual(r2["unitFamily"], FAMILY_TEMPERATURE)

        r3 = parse_scientific_value("-40℃ 到 85℃")
        self.assertTrue(r3["isRange"])
        self.assertAlmostEqual(r3["numericMin"], -40.0)
        self.assertAlmostEqual(r3["numericMax"], 85.0)
        self.assertEqual(r3["unit"], "°C")

        between = parse_scientific_value("between 15 and 35 °C")
        self.assertTrue(between["isRange"])
        self.assertAlmostEqual(between["numericMin"], 15.0)
        self.assertAlmostEqual(between["numericMax"], 35.0)

    def test_scientific_notation(self):
        for raw, expected, precision in (
            ("10⁻³", 0.001, 0),
            ("1e-3", 0.001, 0),
            ("1E-3", 0.001, 0),
            ("3.2 × 10⁻³", 0.0032, 1),
            ("3.2e-3", 0.0032, 1),
        ):
            parsed = parse_scientific_value(raw)
            self.assertEqual(parsed["parseStatus"], "ok", raw)
            self.assertAlmostEqual(parsed["numericValue"], expected, places=12, msg=raw)
            self.assertEqual(parsed["precision"], precision, raw)
            self.assertEqual(parsed["rawValue"], raw)

        compound = parse_scientific_value("3.2 × 10⁻³ %FS/℃")
        self.assertEqual(compound["parseStatus"], "ok")
        self.assertAlmostEqual(compound["numericValue"], 0.0032)
        self.assertEqual(compound["unit"], "%FS/℃")
        self.assertEqual(compound["precision"], 1)

    def test_percent_fs_parsing_keeps_relative_unit(self):
        parsed = parse_scientific_value("0.18% FS")
        self.assertEqual(parsed["unit"], "%FS")
        self.assertEqual(parsed["unitFamily"], FAMILY_PCT_FS)
        self.assertEqual(parsed["normalizedUnit"], "%FS")
        self.assertAlmostEqual(parsed["normalizedValue"], 0.18)
        self.assertIn("满量程", parsed["conversionNote"])
        self.assertNotEqual(parsed["normalizedUnit"], "kPa")

        reading = parse_scientific_value("0.25 %Reading")
        self.assertEqual(reading["unit"], "%Reading")
        self.assertEqual(reading["unitFamily"], FAMILY_PCT_READING)
        self.assertEqual(reading["normalizedUnit"], "%Reading")
        self.assertIn("%FS", reading["conversionNote"])

    def test_metric_expressions_and_special_labels(self):
        r2 = parse_scientific_value("R² = 0.996")
        self.assertEqual(r2["parseStatus"], "ok")
        self.assertAlmostEqual(r2["numericValue"], 0.996)
        self.assertEqual(r2["precision"], 3)
        self.assertEqual(r2["unitFamily"], FAMILY_DIMENSIONLESS)

        pval = parse_scientific_value("p < 0.05")
        self.assertEqual(pval["parseStatus"], "ok")
        self.assertAlmostEqual(pval["numericValue"], 0.05)
        self.assertEqual(pval["precision"], 2)

        ci = parse_scientific_value("95% CI")
        self.assertEqual(ci["parseStatus"], "ok")
        self.assertEqual(ci["numericValue"], 95.0)
        self.assertEqual(ci["unit"], "%")
        self.assertEqual(ci["unitFamily"], FAMILY_PERCENT)

    def test_temperature_delta_detection_and_normalization(self):
        delta = parse_scientific_value("ΔT = 10 °C")
        self.assertTrue(delta["isDelta"])
        self.assertEqual(delta["unit"], "°C")
        self.assertEqual(delta["normalizedUnit"], "K")
        self.assertAlmostEqual(delta["normalizedValue"], 10.0)
        self.assertAlmostEqual(delta["numericValue"], 10.0)

        explicit = parse_scientific_value("10 Δ°C")
        self.assertTrue(explicit["isDelta"])
        self.assertEqual(explicit["normalizedUnit"], "K")
        self.assertAlmostEqual(explicit["normalizedValue"], 10.0)

        absolute = parse_scientific_value("25 °C")
        self.assertFalse(absolute["isDelta"])
        self.assertEqual(absolute["normalizedUnit"], "°C")
        self.assertAlmostEqual(absolute["normalizedValue"], 25.0)

        tol = parse_scientific_value("±0.5 °C")
        self.assertTrue(tol["isSymmetricTolerance"])
        self.assertTrue(tol["isDelta"])
        self.assertEqual(tol["normalizedUnit"], "K")
        self.assertAlmostEqual(tol["normalizedValue"], 0.5)

    def test_unknown_unit_preserved(self):
        parsed = parse_scientific_value("0.5 V")
        self.assertEqual(parsed["parseStatus"], "ok")
        self.assertEqual(parsed["unit"], "V")
        self.assertEqual(parsed["unitFamily"], FAMILY_UNKNOWN)
        self.assertEqual(parsed["normalizedUnit"], "V")
        self.assertAlmostEqual(parsed["normalizedValue"], 0.5)

    def test_ambiguous_expression(self):
        ambiguous = parse_scientific_value("0.18 kPa 0.25")
        self.assertEqual(ambiguous["parseStatus"], "ambiguous")
        self.assertEqual(ambiguous["rawValue"], "0.18 kPa 0.25")
        no_unit_range = parse_scientific_value("0.5–2.5")
        self.assertEqual(no_unit_range["parseStatus"], "ambiguous")

    def test_format_preserving_precision(self):
        self.assertEqual(format_preserving_precision(0.18, 2), "0.18")
        self.assertEqual(format_preserving_precision(0.1, 3), "0.100")
        self.assertEqual(format_preserving_precision(12.3456, 4), "12.3456")
        self.assertEqual(format_preserving_precision(1.0, 0), "1")
        self.assertEqual(format_preserving_precision(-0.0001, 2), "0.00")
        self.assertEqual(format_preserving_precision(0.001, None), "0.001")
        self.assertEqual(format_preserving_precision(0.18, None), "0.18")

    def test_build_value_record_keeps_provenance_and_conversion(self):
        record = build_value_record(
            "0.18% FS",
            field="mae",
            page_number=3,
            quote="MAE = 0.18% FS",
            fs_span_value=100,
            fs_span_unit="kPa",
            fs_definition="满量程 0-100 kPa",
        )
        self.assertEqual(record["rawValue"], "0.18% FS")
        self.assertEqual(record["rawUnitText"], "% FS")
        self.assertEqual(record["rawUnit"], "%FS")
        self.assertEqual(record["field"], "mae")
        self.assertEqual(record["pageNumber"], 3)
        self.assertEqual(record["quote"], "MAE = 0.18% FS")
        self.assertEqual(record["normalizedUnit"], "%FS")
        self.assertTrue(record["fsConversion"]["ok"])
        self.assertAlmostEqual(record["fsConversion"]["value"], 0.18)
        self.assertEqual(record["source"]["pageNumber"], 3)
        steps = record["conversionProcess"]
        self.assertGreaterEqual(len(steps), 2)
        self.assertEqual(steps[0]["step"], "canonicalize_and_normalize")
        self.assertEqual(steps[1]["step"], "fs_absolute_conversion")
        self.assertIn("满量程", record["conversionNote"])

        missing_ctx = build_value_record("0.18% FS", field="mae")
        self.assertFalse(missing_ctx["fsConversion"]["ok"])
        self.assertEqual(missing_ctx["fsConversion"]["error"], "MISSING_FS_CONTEXT")

    def test_build_value_record_temperature_delta(self):
        record = build_value_record("ΔT = 10 °C", field="温度变化量", page_number=1, quote="ΔT = 10 °C")
        self.assertTrue(record["isDelta"])
        self.assertEqual(record["normalizedUnit"], "K")
        self.assertAlmostEqual(record["normalizedValue"], 10.0)
        self.assertEqual(record["rawValue"], "ΔT = 10 °C")

    def test_extract_all_measurements_never_truncates(self):
        text = (
            "实验表明 MAE = 0.09 kPa，误差 ±0.05 Pa，相对误差 0.18% FS，"
            "R² = 0.996，95% CI，p < 0.05，系数 10⁻³，温度 25 °C，"
            "输出范围 0.5–2.5 V，工作温度 -40℃ 到 85℃，"
            "RMSE = 0.18% FS，温度漂移 3.2 × 10⁻³ %FS/℃。"
        )
        items = extract_all_measurements(text)
        raws = [item["raw"] for item in items]
        expected = [
            "MAE = 0.09 kPa",
            "±0.05 Pa",
            "0.18% FS",
            "R² = 0.996",
            "95% CI",
            "p < 0.05",
            "10⁻³",
            "25 °C",
            "0.5–2.5 V",
            "-40℃ 到 85℃",
            "RMSE = 0.18% FS",
            "3.2 × 10⁻³ %FS/℃",
        ]
        for token in expected:
            self.assertIn(token, raws, f"missing or truncated: {token}\n{raws}")

        by_raw = {item["raw"]: item for item in items}
        self.assertAlmostEqual(by_raw["±0.05 Pa"]["numericMin"], -0.05)
        self.assertAlmostEqual(by_raw["±0.05 Pa"]["numericMax"], 0.05)
        self.assertEqual(by_raw["0.5–2.5 V"]["numericMin"], 0.5)
        self.assertEqual(by_raw["0.5–2.5 V"]["numericMax"], 2.5)
        self.assertEqual(by_raw["MAE = 0.09 kPa"]["unit"], "kPa")
        self.assertEqual(by_raw["RMSE = 0.18% FS"]["unit"], "%FS")
        self.assertEqual(by_raw["3.2 × 10⁻³ %FS/℃"]["unit"], "%FS/℃")
        for item in items:
            self.assertIn("start", item)
            self.assertIn("end", item)
            self.assertLessEqual(item["start"], item["end"])
            self.assertEqual(item["rawValue"], item["raw"])
            self.assertIn(item["raw"], text)
        self.assertEqual(extract_all_measurements(""), [])


class ComparabilityTests(unittest.TestCase):
    def test_comparable_pair_with_full_metadata(self):
        a = make_record(studyId="s1", sampleIds=["a"])
        b = make_record(studyId="s2", sampleIds=["b"])
        result = assess_comparability(a, b)
        self.assertEqual(result["status"], COMPARABLE)
        self.assertTrue(result["comparable"])
        self.assertTrue(result["metaEligible"])
        self.assertEqual(result["sharedUnit"], "kPa")
        self.assertEqual(result["blockedReasons"], [])
        self.assertEqual(result["reasons"], [])

    def test_sole_unspecified_metadata_is_only_warning(self):
        a = make_record(studyId="s1", sampleIds=["a"])
        b = make_record(studyId="s2", sampleIds=["b"])
        for key in ("split", "environment", "deviceScope", "condition", "pressureType",
                    "temperatureRange", "referenceSampleBudget", "sampleIds"):
            a.pop(key, None)
            b.pop(key, None)
        result = assess_comparability(a, b)
        self.assertEqual(result["status"], COMPARABLE)
        self.assertTrue(result["comparable"])
        self.assertTrue(any("SPLIT_UNDISCLOSED" in w for w in result["warnings"]))
        self.assertTrue(any("MISSING_REFERENCE_SAMPLE_BUDGET" in w for w in result["warnings"]))

    def test_unit_conversion_between_pressure_units(self):
        a = make_record(studyId="s1", unit="Pa", sampleIds=["a"])
        b = make_record(studyId="s2", unit="kPa", sampleIds=["b"])
        result = assess_comparability(a, b)
        self.assertEqual(result["status"], COMPARABLE)
        self.assertEqual(result["sharedUnit"], "kPa")

    def test_metric_mismatch_including_error_metrics(self):
        metric_pairs = (
            ("MAE", "RMSE"),
            ("RMSE", "MSE"),
            ("Max", "P95"),
            ("R²", "RMSE"),
            ("MAE", "最大误差"),
        )
        for ma, mb in metric_pairs:
            a = make_record(studyId="s1", metric=ma, sampleIds=["a"])
            b = make_record(studyId="s2", metric=mb, sampleIds=["b"])
            result = assess_comparability(a, b)
            self.assertEqual(result["status"], NOT_COMPARABLE, (ma, mb))
            self.assertFalse(result["comparable"])
            self.assertFalse(result["metaEligible"])
            self.assertTrue(any("METRIC_MISMATCH" in r for r in result["reasons"]))
            self.assertTrue(any("METRIC_MISMATCH" in r for r in result["blockedReasons"]))

    def test_metric_aliases_considered_same(self):
        a = make_record(studyId="s1", metric="MAE", sampleIds=["a"])
        b = make_record(studyId="s2", metric="mean absolute error", sampleIds=["b"])
        self.assertEqual(assess_comparability(a, b)["status"], COMPARABLE)
        a = make_record(studyId="s1", metric="R2", sampleIds=["a"])
        b = make_record(studyId="s2", metric="R²", sampleIds=["b"])
        self.assertEqual(assess_comparability(a, b)["status"], COMPARABLE)

    def test_missing_metric_or_unit_is_insufficient(self):
        a = make_record(studyId="s1", metric="", sampleIds=["a"])
        b = make_record(studyId="s2", sampleIds=["b"])
        result = assess_comparability(a, b)
        self.assertEqual(result["status"], INSUFFICIENT_INFO)
        self.assertFalse(result["comparable"])
        self.assertTrue(any("MISSING_METRIC" in r for r in result["reasons"]))

        a = make_record(studyId="s1", unit=None, sampleIds=["a"])
        b = make_record(studyId="s2", sampleIds=["b"])
        result = assess_comparability(a, b)
        self.assertEqual(result["status"], INSUFFICIENT_INFO)
        self.assertFalse(result["comparable"])
        self.assertTrue(any("MISSING_UNIT" in r for r in result["reasons"]))

    def test_error_basis_percent_fs_vs_percent_reading(self):
        a = make_record(
            studyId="s1", metric="RMSE", unit="%FS", errorBasis="%FS", sampleIds=["a"]
        )
        b = make_record(
            studyId="s2", metric="RMSE", unit="%Reading", errorBasis="%Reading", sampleIds=["b"]
        )
        result = assess_comparability(a, b)
        self.assertEqual(result["status"], NOT_COMPARABLE)
        codes = [r.split(":")[0] for r in result["reasons"]]
        self.assertIn("ERROR_BASIS_INCOMPATIBLE", codes)
        self.assertIsNone(result["sharedUnit"])
        self.assertFalse(result["metaEligible"])

    def test_error_basis_percent_fs_vs_absolute_without_context(self):
        a = make_record(
            studyId="s1", metric="RMSE", unit="%FS", errorBasis="%FS", sampleIds=["a"]
        )
        b = make_record(
            studyId="s2", metric="RMSE", unit="kPa", errorBasis="absolute", sampleIds=["b"]
        )
        result = assess_comparability(a, b)
        self.assertEqual(result["status"], INSUFFICIENT_INFO)
        self.assertFalse(result["comparable"])
        self.assertFalse(result["metaEligible"])
        self.assertTrue(any("MISSING_FULL_SCALE_CONTEXT" in r for r in result["reasons"]))
        self.assertIsNone(result["sharedUnit"])

        # incomplete context variants also fail
        for ctx in (
            {"fsSpanValue": 100, "fsSpanUnit": "kPa", "fsDefinition": ""},
            {"fsSpanValue": 0, "fsSpanUnit": "kPa", "fsDefinition": "FS"},
            {"fsSpanValue": 100, "fsSpanUnit": "°C", "fsDefinition": "FS"},
            {"fsSpanValue": 100, "fsDefinition": "FS"},
        ):
            a_ctx = make_record(
                studyId="s1", metric="RMSE", unit="%FS", errorBasis="%FS",
                sampleIds=["a"], **ctx,
            )
            result2 = assess_comparability(a_ctx, b)
            self.assertEqual(result2["status"], INSUFFICIENT_INFO, ctx)

    def test_error_basis_percent_fs_vs_absolute_with_context(self):
        a = make_record(
            studyId="s1", metric="RMSE", unit="%FS", errorBasis="%FS",
            sampleIds=["a"], fsSpanValue=100, fsSpanUnit="kPa",
            fsDefinition="满量程 0-100 kPa",
        )
        b = make_record(
            studyId="s2", metric="RMSE", unit="kPa", errorBasis="absolute", sampleIds=["b"]
        )
        result = assess_comparability(a, b)
        self.assertEqual(result["status"], COMPARABLE)
        self.assertTrue(result["comparable"])
        self.assertTrue(result["metaEligible"])
        self.assertEqual(result["sharedUnit"], "kPa")
        self.assertTrue(any("PCT_FS_CONVERTED_WITH_FULL_SCALE_CONTEXT" in w for w in result["warnings"]))

    def test_two_percent_fs_records_need_spans(self):
        a = make_record(
            studyId="s1", metric="RMSE", unit="%FS", errorBasis="%FS", sampleIds=["a"]
        )
        b = make_record(
            studyId="s2", metric="RMSE", unit="%FS", errorBasis="%FS", sampleIds=["b"]
        )
        result = assess_comparability(a, b)
        self.assertEqual(result["status"], INSUFFICIENT_INFO)
        self.assertTrue(any("MISSING_FULL_SCALE_CONTEXT" in r for r in result["reasons"]))

        a_ctx = dict(a, fsSpanValue=100, fsSpanUnit="kPa", fsDefinition="FS 100")
        b_ctx = dict(b, fsSpanValue=100, fsSpanUnit="kPa", fsDefinition="FS 100")
        same = assess_comparability(a_ctx, b_ctx)
        self.assertEqual(same["status"], COMPARABLE)
        self.assertEqual(same["sharedUnit"], "%FS")

        b_diff = dict(b, fsSpanValue=10, fsSpanUnit="kPa", fsDefinition="FS 10")
        diff = assess_comparability(a_ctx, b_diff)
        self.assertEqual(diff["status"], PARTIALLY_COMPARABLE)
        self.assertTrue(any("FULL_SCALE_SPAN_MISMATCH" in r for r in diff["reasons"]))

    def test_train_vs_independent_test(self):
        a = make_record(studyId="s1", split="train", sampleIds=["a"])
        b = make_record(studyId="s2", split="test", sampleIds=["b"])
        result = assess_comparability(a, b)
        self.assertEqual(result["status"], NOT_COMPARABLE)
        self.assertFalse(result["comparable"])
        self.assertTrue(any("TRAIN_VS_INDEPENDENT_TEST" in r for r in result["blockedReasons"]))
        # both test is fine
        b2 = dict(b, split="independent_test")
        self.assertEqual(assess_comparability(make_record(studyId="s3", sampleIds=["c"]), b2)["status"], COMPARABLE)

    def test_simulation_vs_real_bench(self):
        a = make_record(studyId="s1", environment="simulation", sampleIds=["a"])
        b = make_record(studyId="s2", environment="real_bench", sampleIds=["b"])
        result = assess_comparability(a, b)
        self.assertEqual(result["status"], PARTIALLY_COMPARABLE)
        self.assertFalse(result["comparable"])
        self.assertFalse(result["metaEligible"])
        self.assertTrue(any("SIMULATION_VS_REAL_BENCH" in r for r in result["reasons"]))

    def test_single_vs_cross_device(self):
        a = make_record(studyId="s1", deviceScope="single_device", sampleIds=["a"])
        b = make_record(studyId="s2", deviceScope="跨设备", sampleIds=["b"])
        result = assess_comparability(a, b)
        self.assertEqual(result["status"], PARTIALLY_COMPARABLE)
        self.assertTrue(any("SINGLE_VS_CROSS_DEVICE" in r for r in result["reasons"]))

        # structured device count / boolean forms
        b2 = make_record(studyId="s3", sampleIds=["c"], deviceCount=3)
        self.assertEqual(assess_comparability(a, b2)["status"], PARTIALLY_COMPARABLE)
        b3 = make_record(studyId="s4", sampleIds=["d"], crossDevice=True)
        self.assertEqual(assess_comparability(a, b3)["status"], PARTIALLY_COMPARABLE)

    def test_fixed_vs_dynamic_condition(self):
        a = make_record(studyId="s1", condition="fixed", sampleIds=["a"])
        b = make_record(studyId="s2", condition="dynamic", sampleIds=["b"])
        result = assess_comparability(a, b)
        self.assertEqual(result["status"], PARTIALLY_COMPARABLE)
        self.assertTrue(any("FIXED_VS_DYNAMIC_CONDITION" in r for r in result["reasons"]))

    def test_pressure_reference_type_mismatch(self):
        for pt_a, pt_b in (
            ("absolute", "gauge"),
            ("absolute", "differential"),
            ("gauge", "differential"),
            ("绝压", "表压"),
            ("差压", "绝压"),
        ):
            a = make_record(studyId="s1", pressureType=pt_a, sampleIds=["a"])
            b = make_record(studyId="s2", pressureType=pt_b, sampleIds=["b"])
            result = assess_comparability(a, b)
            self.assertEqual(result["status"], NOT_COMPARABLE, (pt_a, pt_b))
            self.assertTrue(any("PRESSURE_TYPE_MISMATCH" in r for r in result["reasons"]))

        same = assess_comparability(
            make_record(studyId="s1", pressureType="gauge", sampleIds=["a"]),
            make_record(studyId="s2", pressureType="gauge", sampleIds=["b"]),
        )
        self.assertEqual(same["status"], COMPARABLE)

    def test_temperature_range_overlap(self):
        base = dict(studyId="s1", sampleIds=["a"])
        other = dict(studyId="s2", sampleIds=["b"])
        disjoint = assess_comparability(
            make_record(**base, temperatureRange="0 to 20 °C"),
            make_record(**other, temperatureRange="40 to 60 °C"),
        )
        self.assertEqual(disjoint["status"], NOT_COMPARABLE)
        self.assertTrue(any("TEMPERATURE_RANGE_NO_OVERLAP" in r for r in disjoint["reasons"]))

        partial = assess_comparability(
            make_record(**base, temperatureRange="0 to 30 °C"),
            make_record(**other, temperatureRange="20 to 60 °C"),
        )
        self.assertEqual(partial["status"], PARTIALLY_COMPARABLE)
        self.assertTrue(any("PARTIAL_OVERLAP" in r for r in partial["reasons"]))

        containment = assess_comparability(
            make_record(**base, temperatureRange="0 to 60 °C"),
            make_record(**other, temperatureRange="20 to 40 °C"),
        )
        self.assertEqual(containment["status"], PARTIALLY_COMPARABLE)
        self.assertTrue(any("TEMPERATURE_RANGE_DIFFERS" in r for r in containment["reasons"]))

        same = assess_comparability(
            make_record(**base, temperatureRange="-20~60℃"),
            make_record(**other, temperatureRange={"min": -20, "max": 60}),
        )
        self.assertEqual(same["status"], COMPARABLE)

        missing = assess_comparability(
            make_record(**base, temperatureRange="15 to 35 °C"),
            make_record(**{k: v for k, v in other.items()}),
        )
        # remove the default range from the second record
        b_missing = make_record(**{k: v for k, v in other.items()})
        b_missing.pop("temperatureRange")
        missing = assess_comparability(make_record(**base), b_missing)
        self.assertEqual(missing["status"], COMPARABLE)
        self.assertTrue(any("TEMPERATURE_RANGE_MISSING" in w for w in missing["warnings"]))

    def test_temperature_absolute_vs_delta(self):
        a = make_record(
            studyId="s1", metric="MAE", unit="°C", errorBasis=None, sampleIds=["a"]
        )
        b = make_record(
            studyId="s2", metric="MAE", unit="°C", errorBasis=None, sampleIds=["b"],
            isDelta=True,
        )
        result = assess_comparability(a, b)
        self.assertEqual(result["status"], NOT_COMPARABLE)
        self.assertTrue(any("TEMPERATURE_ABSOLUTE_VS_DELTA" in r for r in result["reasons"]))

    def test_reference_sampling_budget_and_shared_points(self):
        a = make_record(studyId="s1", referenceSampleBudget=10, sampleIds=["a"])
        b = make_record(studyId="s2", referenceSampleBudget=1000, sampleIds=["b"])
        result = assess_comparability(a, b)
        self.assertEqual(result["status"], COMPARABLE)
        self.assertTrue(any("REFERENCE_SAMPLE_BUDGET_IMBALANCE" in w for w in result["warnings"]))

        a_missing = make_record(studyId="s1", sampleIds=["a"])
        a_missing.pop("referenceSampleBudget")
        b_missing = make_record(studyId="s2", sampleIds=["b"])
        b_missing.pop("referenceSampleBudget")
        missing = assess_comparability(a_missing, b_missing)
        self.assertTrue(any("MISSING_REFERENCE_SAMPLE_BUDGET" in w for w in missing["warnings"]))

        shared = assess_comparability(
            make_record(studyId="s1", sampleIds=["x", "y"]),
            make_record(studyId="s2", sampleIds=["y", "z"]),
        )
        self.assertEqual(shared["status"], NOT_COMPARABLE)
        self.assertTrue(any("SHARED_REFERENCE_SAMPLES" in r for r in shared["reasons"]))

    def test_duplicate_study_id_not_independent(self):
        a = make_record(studyId="same", sampleIds=["a"])
        b = make_record(studyId="same", sampleIds=["b"])
        result = assess_comparability(a, b)
        self.assertEqual(result["status"], PARTIALLY_COMPARABLE)
        self.assertTrue(any("SAME_STUDY_SOURCE" in r for r in result["reasons"]))

    def test_unverified_record_blocks_meta_eligibility(self):
        a = make_record(studyId="s1", sampleIds=["a"], verificationStatus="pending")
        b = make_record(studyId="s2", sampleIds=["b"])
        result = assess_comparability(a, b)
        self.assertEqual(result["status"], COMPARABLE)
        self.assertFalse(result["metaEligible"])
        self.assertTrue(any("UNVERIFIED_RECORD" in r for r in result["blockedReasons"]))

    def test_group_comparability_all_comparable(self):
        records = [
            make_record(studyId="s1", sampleIds=["a"]),
            make_record(studyId="s2", sampleIds=["b"]),
            make_record(studyId="s3", sampleIds=["c"]),
        ]
        result = assess_group_comparability(records)
        self.assertEqual(result["status"], COMPARABLE)
        self.assertTrue(result["comparable"])
        self.assertTrue(result["rankingAllowed"])
        self.assertTrue(result["metaEligible"])
        self.assertEqual(len(result["pairwise"]), 3)
        self.assertEqual(len(result["matrix"]), 3)
        for i in range(3):
            self.assertIsNone(result["matrix"][i][i])
            for j in range(3):
                if i != j:
                    self.assertEqual(result["matrix"][i][j], COMPARABLE)
        self.assertEqual(result["statusCounts"][COMPARABLE], 3)

    def test_group_comparability_mixed_blocks_ranking(self):
        records = [
            make_record(studyId="s1", metric="MAE", sampleIds=["a"]),
            make_record(studyId="s2", metric="RMSE", sampleIds=["b"]),
            make_record(studyId="s3", metric="MAE", sampleIds=["c"]),
        ]
        result = assess_group_comparability(records)
        self.assertFalse(result["rankingAllowed"])
        self.assertFalse(result["comparable"])
        self.assertFalse(result["metaEligible"])
        self.assertEqual(result["status"], NOT_COMPARABLE)
        self.assertIn("METRIC_MISMATCH", result["reasonSummary"])
        self.assertIn(NOT_COMPARABLE, result["statusCounts"])

    def test_error_metrics_cannot_be_ranked_across_definitions(self):
        records = [
            make_record(studyId="s1", metric="MAE", unit="%FS", errorBasis="%FS", sampleIds=["a"]),
            make_record(studyId="s2", metric="MAE", unit="kPa", errorBasis="absolute", sampleIds=["b"]),
        ]
        result = assess_group_comparability(records)
        self.assertFalse(result["rankingAllowed"])
        self.assertNotEqual(result["status"], COMPARABLE)
        self.assertFalse(result["metaEligible"])

    def test_group_with_train_test_pair_blocks_ranking(self):
        records = [
            make_record(studyId="s1", split="train", sampleIds=["a"]),
            make_record(studyId="s2", split="test", sampleIds=["b"]),
        ]
        result = assess_group_comparability(records)
        self.assertFalse(result["rankingAllowed"])
        self.assertEqual(result["status"], NOT_COMPARABLE)

    def test_group_with_partial_pair_blocks_ranking(self):
        records = [
            make_record(studyId="s1", environment="simulation", sampleIds=["a"]),
            make_record(studyId="s2", environment="bench", sampleIds=["b"]),
            make_record(studyId="s3", environment="bench", sampleIds=["c"]),
        ]
        result = assess_group_comparability(records)
        self.assertFalse(result["rankingAllowed"])
        self.assertEqual(result["status"], PARTIALLY_COMPARABLE)
        self.assertEqual(result["statusCounts"][PARTIALLY_COMPARABLE], 2)
        self.assertEqual(result["statusCounts"][COMPARABLE], 1)

    def test_group_insufficient_records(self):
        for records in ([], [make_record(studyId="s1", sampleIds=["a"])]):
            result = assess_group_comparability(records)
            self.assertEqual(result["status"], INSUFFICIENT_INFO)
            self.assertFalse(result["rankingAllowed"])
            self.assertFalse(result["comparable"])
            self.assertTrue(any("INSUFFICIENT_RECORDS" in r for r in result["reasons"]))


class MetaSafetyTests(unittest.TestCase):
    def test_valid_records_allow_meta_inference(self):
        a = make_record(studyId="s1", sampleIds=["a"], verified=True, sei=0.02)
        b = make_record(studyId="s2", sampleIds=["b"], verified=True, sei=0.03)
        result = assert_no_invalid_meta_inference([a, b])
        self.assertTrue(result["ok"])
        self.assertTrue(result["metaInferenceAllowed"])
        self.assertTrue(result["metaAnalysisAllowed"])
        self.assertTrue(result["allowed"])
        self.assertEqual(result["violations"], [])
        self.assertFalse(result["prohibitions"]["deriveSEFromRMSE"])
        self.assertFalse(result["prohibitions"]["constructCIWithoutBasis"])
        self.assertFalse(result["prohibitions"]["sendIncomparableToMeta"])

    def test_empty_or_single_record_forbidden(self):
        empty = assert_no_invalid_meta_inference([])
        self.assertFalse(empty["ok"])
        self.assertFalse(empty["metaInferenceAllowed"])
        single = assert_no_invalid_meta_inference([make_record(studyId="s1")])
        self.assertFalse(single["ok"])
        self.assertFalse(single["metaInferenceAllowed"])
        self.assertTrue(any("INSUFFICIENT_STUDIES" in v for v in single["violations"]))

    def test_cannot_derive_se_from_rmse(self):
        a = make_record(studyId="s1", metric="RMSE", sampleIds=["a"])
        a.pop("sei")
        b = make_record(studyId="s2", metric="RMSE", sampleIds=["b"], sei=0.03)
        result = assert_no_invalid_meta_inference([a, b])
        self.assertFalse(result["metaInferenceAllowed"])
        self.assertTrue(any("CANNOT_DERIVE_SE_FROM_RMSE" in v for v in result["violations"]))
        # explicit derivation flag is also rejected even if a number is present
        c = make_record(
            studyId="s3", metric="RMSE", sampleIds=["c"], sei=0.02,
            seSource="rmse",
        )
        result2 = assert_no_invalid_meta_inference([c, b])
        self.assertFalse(result2["metaInferenceAllowed"])
        self.assertTrue(any("SE_DERIVED_FROM_RMSE" in v for v in result2["violations"]))
        d = make_record(
            studyId="s4", metric="RMSE", sampleIds=["d"], sei=0.02,
            seiDerivedFromRmse=True,
        )
        result3 = assert_no_invalid_meta_inference([d, b])
        self.assertTrue(any("SE_DERIVED_FROM_RMSE" in v for v in result3["violations"]))

    def test_missing_sei_rejected(self):
        a = make_record(studyId="s1", metric="MAE", sampleIds=["a"])
        a.pop("sei")
        b = make_record(studyId="s2", metric="MAE", sampleIds=["b"])
        result = assert_no_invalid_meta_inference([a, b])
        self.assertFalse(result["metaInferenceAllowed"])
        self.assertTrue(any("MISSING_SEI" in v for v in result["violations"]))

    def test_duplicate_study_and_sample_points_rejected(self):
        a = make_record(studyId="dup", sampleIds=["x", "y"], sei=0.02)
        b = make_record(studyId="dup", sampleIds=["z"], sei=0.03)
        result = assert_no_invalid_meta_inference([a, b])
        self.assertFalse(result["metaInferenceAllowed"])
        self.assertTrue(any("DUPLICATE_STUDY_AS_INDEPENDENT" in v for v in result["violations"]))

        c = make_record(studyId="s1", sampleIds=["x", "y"], sei=0.02)
        d = make_record(studyId="s2", sampleIds=["y", "z"], sei=0.03)
        result2 = assert_no_invalid_meta_inference([c, d])
        self.assertFalse(result2["metaInferenceAllowed"])
        self.assertTrue(any("SHARED_SAMPLE_POINTS_NOT_INDEPENDENT" in v for v in result2["violations"]))

        # repeated sample ID inside a single record
        e = make_record(studyId="s3", sampleIds=["q", "q"], sei=0.02)
        f = make_record(studyId="s4", sampleIds=["r"], sei=0.03)
        result3 = assert_no_invalid_meta_inference([e, f])
        self.assertTrue(any("DUPLICATE_SAMPLE_POINTS_WITHIN_RECORD" in v for v in result3["violations"]))

    def test_unfounded_ci_rejected(self):
        a = make_record(
            studyId="s1", sampleIds=["a"], ciLow=0.10, ciHigh=0.20
        )
        b = make_record(studyId="s2", sampleIds=["b"], sei=0.03)
        result = assert_no_invalid_meta_inference([a, b])
        self.assertFalse(result["metaInferenceAllowed"])
        self.assertTrue(any("UNFOUNDED_CI" in v for v in result["violations"]))

        constructed = make_record(
            studyId="s1", sampleIds=["a"], ciLow=0.10, ciHigh=0.20,
            ciConstructed=True, source="generated",
        )
        result2 = assert_no_invalid_meta_inference([constructed, b])
        self.assertFalse(result2["metaInferenceAllowed"])
        self.assertTrue(any("UNFOUNDED_CI_CONSTRUCTION" in v for v in result2["violations"]))

        flag_only = make_record(
            studyId="s1", sampleIds=["a"], constructCI=True
        )
        result3 = assert_no_invalid_meta_inference([flag_only, b])
        self.assertTrue(any("UNFOUNDED_CI_CONSTRUCTION" in v for v in result3["violations"]))

    def test_reported_ci_with_provenance_allowed(self):
        a = make_record(
            studyId="s1", sampleIds=["a"], ciLow=0.10, ciHigh=0.20,
            ciSource="reported", source="paper p3",
        )
        b = make_record(studyId="s2", sampleIds=["b"], sei=0.03)
        result = assert_no_invalid_meta_inference([a, b])
        self.assertTrue(result["metaInferenceAllowed"], result["violations"])

        c = make_record(
            studyId="s3", sampleIds=["c"], ciLow=0.10, ciHigh=0.20,
            ciConstructed=True, ciBasis="reported mean ± 1.96 SE from paper",
            ciSource="paper",
        )
        result2 = assert_no_invalid_meta_inference([c, b])
        self.assertTrue(result2["metaInferenceAllowed"], result2["violations"])

        bad_bounds = make_record(
            studyId="s4", sampleIds=["d"], ciLow=0.30, ciHigh=0.10, ciSource="reported"
        )
        result3 = assert_no_invalid_meta_inference([bad_bounds, b])
        self.assertTrue(any("INVALID_CI_BOUNDS" in v for v in result3["violations"]))

    def test_incomparable_records_forbidden_from_meta(self):
        a = make_record(studyId="s1", metric="MAE", sampleIds=["a"], sei=0.02)
        b = make_record(studyId="s2", metric="RMSE", sampleIds=["b"], sei=0.03)
        result = assert_no_invalid_meta_inference([a, b])
        self.assertFalse(result["ok"])
        self.assertFalse(result["metaInferenceAllowed"])
        self.assertTrue(any("INCOMPARABLE_RECORDS_IN_META" in v for v in result["violations"]))

        c = make_record(studyId="s3", split="train", sampleIds=["c"], sei=0.02)
        d = make_record(studyId="s4", split="test", sampleIds=["d"], sei=0.03)
        result2 = assert_no_invalid_meta_inference([c, d])
        self.assertFalse(result2["metaInferenceAllowed"])
        self.assertTrue(any("INCOMPARABLE_RECORDS_IN_META" in v for v in result2["violations"]))

    def test_unverified_records_block_meta(self):
        a = make_record(studyId="s1", sampleIds=["a"], verificationStatus="pending")
        b = make_record(studyId="s2", sampleIds=["b"], sei=0.03)
        result = assert_no_invalid_meta_inference([a, b])
        self.assertFalse(result["metaInferenceAllowed"])
        self.assertTrue(any("UNVERIFIED_RECORD" in v for v in result["violations"]))

        # missing verification only warns
        c = make_record(studyId="s3", sampleIds=["c"], sei=0.02)
        c.pop("verified")
        d = make_record(studyId="s4", sampleIds=["d"], sei=0.03)
        d.pop("verified")
        result2 = assert_no_invalid_meta_inference([c, d])
        self.assertTrue(result2["metaInferenceAllowed"], result2["violations"])
        self.assertTrue(any("MISSING_VERIFICATION_STATUS" in w for w in result2["warnings"]))

    def test_rmse_only_without_ci_cannot_construct_ci(self):
        a = make_record(studyId="s1", metric="RMSE", sampleIds=["a"])
        a.pop("sei")
        b = make_record(studyId="s2", metric="RMSE", sampleIds=["b"], sei=0.03)
        result = assert_no_invalid_meta_inference([a, b])
        self.assertFalse(result["metaInferenceAllowed"])
        self.assertTrue(any("CANNOT_CONSTRUCT_CI_WITHOUT_BASIS" in v for v in result["violations"]))

    def test_group_meta_eligibility_requires_meta_safety(self):
        # Comparable records without explicit SE cannot enter Meta analysis.
        records = [
            make_record(studyId="s1", sampleIds=["a"], sei=0.02),
            make_record(studyId="s2", sampleIds=["b"]),
        ]
        records[1].pop("sei")
        group = assess_group_comparability(records)
        self.assertTrue(group["rankingAllowed"])
        self.assertFalse(group["metaEligible"])
        self.assertFalse(group["metaCheck"]["metaInferenceAllowed"])

        records2 = [
            make_record(studyId="s1", sampleIds=["a"], sei=0.02),
            make_record(studyId="s2", sampleIds=["b"], sei=0.03),
        ]
        group2 = assess_group_comparability(records2)
        self.assertTrue(group2["rankingAllowed"])
        self.assertTrue(group2["metaEligible"])


if __name__ == "__main__":
    unittest.main()
