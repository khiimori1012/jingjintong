import importlib
import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
patch_spec = importlib.util.spec_from_file_location(
    "patch_order_page", ROOT / "scripts/patch_order_page.py"
)
patch_module = importlib.util.module_from_spec(patch_spec)
patch_spec.loader.exec_module(patch_module)


class OrderPageParserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.package_dir = Path(cls.temp_dir.name) / "ticket_app"
        shutil.copytree(ROOT / "vendor/12306FairTicket/ticket_app", cls.package_dir)
        cls.helpers_path = cls.package_dir / "helpers.py"
        patch_module.patch_helpers(cls.helpers_path)
        cls.package_name = "order_parser_test_ticket_app"
        spec = importlib.util.spec_from_file_location(
            cls.package_name, cls.package_dir / "__init__.py",
            submodule_search_locations=[str(cls.package_dir)],
        )
        package = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = package
        spec.loader.exec_module(package)
        cls.helpers = importlib.import_module(cls.package_name + ".helpers")
        cls.parser = importlib.import_module(cls.package_name + ".order_page_parser")

    @classmethod
    def tearDownClass(cls):
        for name in list(sys.modules):
            if name == cls.package_name or name.startswith(cls.package_name + "."):
                del sys.modules[name]
        cls.temp_dir.cleanup()

    def test_valid_json_uses_the_standard_reader(self):
        expected = {"token": "a'b\\c", "nested": {"available": True}}
        with patch.object(self.parser.json5, "loads", side_effect=AssertionError("不应进入备用读取")):
            self.assertEqual(self.helpers._parse_js_object(json.dumps(expected)), expected)

    def test_javascript_strings_escapes_and_nested_objects(self):
        value = r'''{
            'single': 'a\'b', double: "a\"b", slash: '\\path\\name',
            hex: '\x41\x2f', unicode: '\u4e2d\u6587',
            nested: {seats: ['O', 'M'], available: true, empty: null,},
        }'''
        self.assertEqual(self.helpers._parse_js_object(value), {
            "single": "a'b", "double": 'a"b', "slash": "\\path\\name",
            "hex": "A/", "unicode": "中文",
            "nested": {"seats": ["O", "M"], "available": True, "empty": None},
        })

    def test_undefined_only_replaces_bare_values(self):
        value = r'''{
            token: 'prefix_undefined_suffix', quoted: "undefined",
            escaped: 'a\'undefined', missing: undefined,
            nested: [undefined, {value: undefined}],
            undefined: 'key preserved', undefinedToken: 'also preserved',
            $undefined: 'dollar preserved', undefined$tail: 'suffix preserved',
            // "undefined" in a comment must not affect the next value
            commented: /* 'undefined' */ undefined,
        }'''
        self.assertEqual(self.helpers._parse_js_object(value), {
            "token": "prefix_undefined_suffix", "quoted": "undefined",
            "escaped": "a'undefined", "missing": None,
            "nested": [None, {"value": None}], "undefined": "key preserved",
            "undefinedToken": "also preserved", "$undefined": "dollar preserved",
            "undefined$tail": "suffix preserved", "commented": None,
        })

    def test_undefined_key_with_comment_is_preserved(self):
        self.assertEqual(
            self.helpers._parse_js_object("{undefined /* comment */: undefined}"),
            {"undefined": None},
        )

    def test_invalid_or_non_object_input_has_safe_dedicated_error(self):
        for value in ("", "[]", "null", "1", "'token-secret'", None,
                      "{token: 'token-secret', invalid: }", "{unfinished: 'undefined}"):
            with self.subTest(value=value):
                with self.assertRaises(self.parser.OrderPageParseError) as caught:
                    self.helpers._parse_js_object(value)
                self.assertIsInstance(caught.exception, ValueError)
                self.assertEqual(str(caught.exception), "无法读取订单确认页数据")
                self.assertTrue(caught.exception.__suppress_context__)

    def test_executable_expressions_are_rejected(self):
        for value in (
            "{token: alert('token-secret')}",
            "{token: (function () { return 'token-secret'; })()}",
            "{token: new Date()}", "{token: 'a' + 'b'}",
            "{token: undefinedToken}", "{token: undefined$tail}",
            "{token: 'ok'}; alert('token-secret')",
        ):
            with self.subTest(value=value):
                with self.assertRaises(self.parser.OrderPageParseError):
                    self.helpers._parse_js_object(value)

    def test_duplicate_fields_are_rejected_in_both_formats(self):
        for value in ('{"token": "first", "token": "second"}', "{token: 'first', token: 'second'}"):
            with self.subTest(value=value):
                with self.assertRaises(self.parser.OrderPageParseError):
                    self.helpers._parse_js_object(value)

    def test_patch_is_repeatable_and_copies_the_parser(self):
        before = self.helpers_path.read_bytes()
        self.assertFalse(patch_module.patch_helpers(self.helpers_path))
        self.assertEqual(self.helpers_path.read_bytes(), before)
        self.assertEqual(
            (self.package_dir / "order_page_parser.py").read_bytes(),
            (ROOT / "scripts/order_page_parser.py").read_bytes(),
        )

    def test_single_quoted_order_page_uses_fast_json_path_without_json5(self):
        import time

        inner = ",".join(
            f"'field_{i}':'value_{i}_" + ("x" * 60) + r"\x2f\u4e2d'"
            for i in range(280)
        )
        payload = (
            "{"
            + inner
            + r",'leftTicketStr':'left\x2fticket','key_check_isChange':'a\'b',"
            + r"train_location:'L\x41',/* comment */ unused:undefined,}"
        )
        with patch.object(self.parser.json5, "loads", side_effect=AssertionError("单引号常规确认页不应回退慢速 json5")):
            started = time.perf_counter()
            parsed = self.helpers._parse_js_object(payload)
            elapsed_ms = (time.perf_counter() - started) * 1000
        self.assertEqual(parsed["leftTicketStr"], "left/ticket")
        self.assertEqual(parsed["key_check_isChange"], "a'b")
        self.assertEqual(parsed["train_location"], "LA")
        self.assertIsNone(parsed["unused"])
        self.assertLess(elapsed_ms, 25.0)

    def test_adjacent_tokens_and_invalid_commas_are_rejected(self):
        for value in (
            "{a: 1 2}",
            '{, "a": 1}',
            '{"a": 1, , "b": 2}',
            "[,]",
            "[1, ,]",
        ):
            with self.subTest(value=value):
                with self.assertRaises(self.parser.OrderPageParseError):
                    self.helpers._parse_js_object(value)

    def test_patch_refuses_changed_upstream_without_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "helpers.py"
            for source in ("def _parse_js_object(text):\n    return {}\n",
                           patch_module.OLD_PARSER + "\n" + patch_module.OLD_PARSER):
                with self.subTest(source=source):
                    path.write_text(source, encoding="utf-8")
                    with self.assertRaisesRegex(RuntimeError, "无法安全应用"):
                        patch_module.patch_helpers(path)
                    self.assertEqual(path.read_text(encoding="utf-8"), source)
                    self.assertFalse(path.with_name("order_page_parser.py").exists())


if __name__ == "__main__":
    unittest.main()
