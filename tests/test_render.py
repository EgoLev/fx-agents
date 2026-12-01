"""Backed-report renderer: framex-results-1 references, locales, allowlist, provenance, failure atomicity."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
from framex_agents.analysis import render
from framex_agents.analysis.render import RenderError

CHURN = "data/churn.csv"


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)
        (self.root / "data").mkdir()
        (self.root / "results").mkdir()
        (self.root / "figures").mkdir()
        self.csv = b"a,b\n1,2\n"
        (self.root / CHURN).write_bytes(self.csv)
        self.write_results("results/eda.json", [
            {"id": "churn_rate", "value": 0.2654, "unit": "proportion", "ci": [0.251, 0.28], "ci_level": 0.95,
             "n": 7043, "p": 0.003, "inputs_sha256": {CHURN: sha(self.csv)}},
            {"id": "share_pct", "value": 12.34, "unit": "percent"},
            {"id": "customers", "value": 15476, "unit": "count"},
            {"id": "tiny", "value": 1, "unit": "count", "p": 0.0004},
            {"id": "segment", "value": "a <b> & c", "unit": "none"},
            {"id": "fee", "value": 1234.5, "unit": "currency:CHF"},
            {"id": "odds", "value": 1.5, "unit": "ratio"},
            {"id": "avg", "value": 2.25, "unit": "none"},
        ])

    def write_results(self, name, values, version="framex-results-1"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"version": version, "values": values}), encoding="utf-8")

    def figure(self, name="churn_by_tenure", text="Churn by tenure.\nSecond line."):
        (self.root / "figures" / f"{name}.png").write_bytes(b"\x89PNG fake")
        (self.root / "figures" / f"{name}.txt").write_text(text + "\n", encoding="utf-8")

    def render(self, source, locale="de-CH", raw=False):
        src = self.root / "report.src.md"
        if raw:
            src.write_bytes(source)
        else:
            src.write_text(source, encoding="utf-8")
        out = self.root / "report.report.md"
        prov = render.render(src, out, locale, self.root)
        return out.read_text(encoding="utf-8"), prov

    def text(self, source, locale="de-CH"):
        return self.render(source, locale)[0].rstrip("\n")

    def fails(self, source, *needles, locale="de-CH"):
        with self.assertRaises(RenderError) as ctx:
            self.render(source, locale)
        for needle in needles:
            self.assertIn(needle, str(ctx.exception))
        return str(ctx.exception)


class References(Case):
    def test_forms_in_each_locale(self):
        cases = [
            ("{{r:churn_rate}}", "26.5 %", "26,5 %", "26.5%"),
            ("{{r:churn_rate|pct:1}}", "26.5 %", "26,5 %", "26.5%"),
            ("{{r:churn_rate|pct:0}}", "27 %", "27 %", "27%"),
            ("{{r:churn_rate|num:3}}", "0.265", "0,265", "0.265"),
            ("{{r:churn_rate.ci|pct:1}}", "25.1–28.0 % (95 %-KI)", "25,1–28,0 % (95 %-KI)", "25.1–28.0% (95% CI)"),
            ("{{r:churn_rate.n|int}}", "7'043", "7.043", "7,043"),
            ("{{r:churn_rate.n|int|sep:none}}", "7043", "7043", "7043"),
            ("{{r:churn_rate.p|p}}", "p = 0.003", "p = 0,003", "p = 0.003"),
            ("{{r:tiny.p|p}}", "p < 0.001", "p < 0,001", "p < 0.001"),
            ("{{r:customers}}", "15'476", "15.476", "15,476"),
            ("{{r:fee}}", "CHF 1'234.50", "CHF 1.234,50", "CHF 1,234.50"),
            ("{{r:odds}}", "1.50", "1,50", "1.50"),
            ("{{r:avg}}", "2.25", "2,25", "2.25"),
        ]
        for source, de_ch, de_de, en in cases:
            for locale, want in (("de-CH", de_ch), ("de-DE", de_de), ("en", en)):
                self.assertEqual(self.text(source, locale), want, (source, locale))

    def test_unit_semantics(self):
        self.assertEqual(self.text("{{r:share_pct|pct:1}}"), "12.3 %")  # percent: no x100
        self.assertEqual(self.text("{{r:share_pct}}"), "12.3 %")
        self.fails("{{r:customers|pct:1}}", "pct")
        self.fails("{{r:fee|pct:1}}", "pct")
        self.fails("{{r:segment|pct:1}}", "pct")
        self.fails("{{r:segment|num:1}}")
        self.fails("{{r:churn_rate.p|int}}", "int")  # p is not a count format

    def test_malformed_references(self):
        self.fails("{{r:churn_rate|zzz}}", "zzz")
        self.fails("{{r:churn_rate|pct}}", "pct")
        self.fails("{{r:churn_rate.nope}}")
        self.fails("{{r:Bad-Id}}")
        self.fails("text {{ unclosed", "1:6")
        self.fails("{{r:avg.ci}}", "ci")

    def test_strings_escaped(self):
        self.assertEqual(self.text("{{r:segment}}"), "a &lt;b&gt; &amp; c")

    def test_markdown_and_units_escaped(self):
        self.write_results("results/more.json", [
            {"id": "md", "value": "a\n# 99 head *x* _y_ [l](u) `c`", "unit": "none"},
            {"id": "weight", "value": 3.5, "unit": "kg <b>"}])
        self.assertEqual(self.text("{{r:md}}"), "a \\# 99 head \\*x\\* \\_y\\_ \\[l\\](u) \\`c\\`")
        self.assertEqual(self.text("{{r:weight}}"), "3.5 kg &lt;b&gt;")

    def test_huge_values_fail_cleanly(self):
        self.write_results("results/big.json", [{"id": "big", "value": 1e300, "unit": "none"}])
        self.assertTrue(self.text("{{r:big|num:10}}").startswith("1'000"))
        (self.root / "report.report.md").unlink()
        self.write_results("results/big.json", [{"id": "big", "value": 1e300, "unit": "proportion"}])
        self.fails("{{r:big|pct:400}}")
        self.write_results("results/big.json", [{"id": "big", "value": 10 ** 450, "unit": "count"}])
        self.fails("{{r:big}}")
        self.assertFalse((self.root / "report.report.md").exists())

    def test_unknown_id(self):
        message = self.fails("x\n{{r:missing_id}}", "missing_id")
        self.assertIn("2:1", message)

    def test_duplicate_id_across_files(self):
        self.write_results("results/other.json", [{"id": "avg", "value": 3, "unit": "none"}])
        self.fails("{{r:customers}}", "avg", "results/eda.json", "results/other.json")

    def test_invalid_results_file(self):
        self.write_results("results/bad.json", [{"id": "BAD", "value": 1, "unit": "none"}])
        self.fails("{{r:avg}}", "results/bad.json")
        (self.root / "results" / "bad.json").write_text("{not json")
        self.fails("{{r:avg}}", "results/bad.json")

    def test_references_in_code_stay_verbatim(self):
        self.assertEqual(self.text("Use `{{r:nothing}}` here."), "Use `{{r:nothing}}` here.")


class Literals(Case):
    def test_lit_requires_reason(self):
        for bad in ("{{lit:0.05}}", "{{lit:0.05|}}", "{{lit:0.05|ab}}", "{{lit:0.05|" + "x" * 81 + "}}",
                    "{{lit:|alpha level}}"):
            self.fails(bad)
        text, prov = self.render("The {{lit:0.05|alpha level}} applies.")
        self.assertEqual(text.rstrip("\n"), "The 0.05 applies.")
        self.assertEqual(prov["literals"], [{"value": "0.05", "reason": "alpha level"}])


class Allowlist(Case):
    def test_allowed(self):
        allowed = ["# 1. Intro", "## 2.1 Methods", "1. First", "2) Second", "- bullet", "Phase H1 and Q3 use GPT-6 and x2.",
                   "Dates 9.10.2026 and 2026-10-09 and the year 2025.", "Code `0.05` span and ``0.1 ` 2``.",
                   "```\nvalue = 0.05\n80/20 15'476\n```", "~~~\n7\n~~~", "Seven and three are words.",
                   "Footnote[^1] and `[docs](https://example.org/a/2)`.\n\n[^1]: Note.", "> 1. quoted item", "## 2.1.3 Methods",
                   "1) First", "Run H1, Q3, x2 and GPT-6."]
        for line in allowed:
            self.render(line)

    def test_bare_numbers_fail_with_position(self):
        self.assertIn("2:10", self.fails("ok\nalpha is 0.05 here", "0.05"))
        self.assertIn("1:1", self.fails("80/20 split", "80/20"))
        self.assertIn("3:11", self.fails("a\nb\nsold only 15'476 units", "15'476"))
        self.fails("It is 42.")
        self.fails("Fence closed:\n```\n1\n```\nnow 5")

    BYPASSES = ["## 26.5 % churned", "# 7043 customers", "15476. customers left", "1. 26.5 % churned",
                "42k users", "26.5pct", "5x", "3rd", "_26.5_ %", "__26.5__ %", "v1.2", "run_2", "H1.5", "p-0.003",
                "rate-26.5", "rate-26", "\\`26.5 %\\`", "``` `\n26.5 %", "Churn ](was 26.5 %)", "http://26.5%",
                "[docs](https://example.org/a/2)", "&#x32;&#x36;.&#x35; %", "&#50;6", "\u3164" + "26.5 % churned",
                "\u00bd", "\u00b2", "\u216b", "\u2460", "&frac12;", "\uff12\uff16 %", "\u0662\u0666",
                "x\u200b26.5", "[^123]", "## 26 $ churned", "12. \u20ac churned", "## 2.5 \u2030 churned",
                "## 26 \u00b0C", "Note[^1] undefined", "```\n[^26]: x\n```\nChurn [^26]", "`\n[^26]: x\n`\nChurn [^26]", "31.2.2026", "9.13.2026", "2026-02-30", "1. \u00b1 2", "1.234 customers", "- 7 items", "Table 1", "## 100. Done"]

    def test_bypasses_fail(self):
        for source in self.BYPASSES:
            with self.subTest(source=source):
                with self.assertRaises(RenderError):
                    self.render(source)

    def test_exempt_numbers_are_recorded(self):
        _, prov = self.render("Year 2043 on 9.10.2026 and `0.05`.\n```\nx = 7\n```\n")
        self.assertEqual(prov["exempt"], [{"text": "0.05", "line": 1, "reason": "code"},
                                          {"text": "9.10.2026", "line": 1, "reason": "date"},
                                          {"text": "2043", "line": 1, "reason": "year"},
                                          {"text": "7", "line": 3, "reason": "code"}])

    def test_numbering_footnote_and_name_are_recorded(self):
        source = "## 2.1 Methods\n\n1. First[^1] with GPT-6.\n\n[^1]: A note.\n"
        _, prov = self.render(source)
        self.assertEqual(prov["exempt"], [{"text": "2.1", "line": 1, "reason": "numbering"},
                                          {"text": "1.", "line": 3, "reason": "numbering"},
                                          {"text": "[^1]", "line": 3, "reason": "footnote"},
                                          {"text": "GPT-6", "line": 3, "reason": "name"},
                                          {"text": "[^1]", "line": 5, "reason": "footnote"}])

    def test_outputs_numbers_not_rescanned(self):
        self.text("{{r:customers}} and {{lit:0.05|alpha level}}")


class Figures(Case):
    def test_figure(self):
        self.figure()
        text, prov = self.render("{{fig:churn_by_tenure}}")
        self.assertEqual(text.rstrip("\n"), "![Churn by tenure.](figures/churn_by_tenure.png)\n\n*Churn by tenure. Second line.*")
        fig = prov["figures"][0]
        self.assertEqual(fig, {"id": "churn_by_tenure", "png": "figures/churn_by_tenure.png",
                               "png_sha256": sha(b"\x89PNG fake"), "txt": "figures/churn_by_tenure.txt",
                               "txt_sha256": sha(b"Churn by tenure.\nSecond line.\n")})

    def test_figure_text_escaped(self):
        self.figure(text="Line with trailing backslash \\\nand_underscores [x] `code`")
        text = self.text("{{fig:churn_by_tenure}}")
        self.assertEqual(text, "![Line with trailing backslash \\\\](figures/churn_by_tenure.png)\n\n"
                               "*Line with trailing backslash \\\\ and\\_underscores \\[x\\] \\`code\\`*")

    def test_figure_missing_sidecar(self):
        self.figure()
        (self.root / "figures" / "churn_by_tenure.txt").unlink()
        self.fails("{{fig:churn_by_tenure}}", "churn_by_tenure")

    def test_figure_missing_png(self):
        self.figure()
        (self.root / "figures" / "churn_by_tenure.png").unlink()
        self.fails("{{fig:churn_by_tenure}}", "churn_by_tenure")


class Staleness(Case):
    def test_stale_input(self):
        (self.root / CHURN).write_bytes(b"changed")
        self.fails("{{r:avg}}", "results/eda.json is stale", CHURN)

    def test_missing_input_is_stale(self):
        (self.root / CHURN).unlink()
        self.fails("{{r:avg}}", "results/eda.json is stale", CHURN)

    def test_input_outside_workspace_is_stale(self):
        outside = self.root.parent / "outside.csv"
        outside.write_bytes(b"x")
        self.addCleanup(outside.unlink)
        (self.root / "data" / "link.csv").symlink_to(outside)
        self.write_results("results/eda.json", [{"id": "avg", "value": 1, "unit": "none",
                                                 "inputs_sha256": {"data/link.csv": sha(b"x")}}])
        self.fails("{{r:avg}}", "stale")


    def test_unreferenced_stale_file_does_not_block(self):
        """Ruling R21: only referenced results files are checked for staleness; all are still validated."""
        self.write_results("results/old.json", [{"id": "old_rate", "value": 1, "unit": "none",
                                                 "inputs_sha256": {"data/gone.csv": sha(b"x")}}])
        _, prov = self.render("{{r:avg}}")
        self.assertEqual(prov["unchecked_inputs"], [])
        self.fails("{{r:old_rate}}", "results/old.json is stale", "data/gone.csv is missing")

    def test_unreadable_input_is_listed_not_missing(self):
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root reads a mode-000 file")
        (self.root / CHURN).chmod(0)
        self.addCleanup((self.root / CHURN).chmod, 0o644)
        _, prov = self.render("{{r:churn_rate}}")
        self.assertEqual(prov["unchecked_inputs"], [{"file": "results/eda.json", "input": CHURN, "reason": "unreadable"}])

    def test_permission_errors_never_read_as_missing(self):
        """EPERM is how a sandbox denial (a locked path) looks to render: listed as locked, never as missing, also
        for a name that does not exist below a denied folder."""
        import errno
        self.write_results("results/confirm.json", [{"id": "hold", "value": 1, "unit": "none", "inputs_sha256": {
            "data/holdout/h.csv": sha(b"x"), "data/holdout/absent.csv": sha(b"y")}}])
        (self.root / "data" / "holdout").mkdir()
        (self.root / "data" / "holdout" / "h.csv").write_bytes(b"x")
        denied = str(self.root / "data" / "holdout")
        real_read, real_stat = Path.read_bytes, os.stat

        def read_bytes(path):
            if str(path).startswith(denied):
                raise PermissionError(errno.EPERM, "Operation not permitted") if path.exists() else \
                    FileNotFoundError(errno.ENOENT, "No such file")
            return real_read(path)

        def stat(path, *args, **kwargs):
            if str(path).startswith(denied):
                raise PermissionError(errno.EPERM, "Operation not permitted")
            return real_stat(path, *args, **kwargs)
        with unittest.mock.patch.object(Path, "read_bytes", read_bytes), \
                unittest.mock.patch.object(render.os, "stat", stat):
            _, prov = self.render("{{r:hold}}")
        self.assertEqual(prov["unchecked_inputs"], [
            {"file": "results/confirm.json", "input": "data/holdout/absent.csv", "reason": "locked"},
            {"file": "results/confirm.json", "input": "data/holdout/h.csv", "reason": "locked"}])


    @unittest.skipUnless(__import__("shutil").which("sandbox-exec"), "needs sandbox-exec (macOS)")
    def test_locked_folder_under_sandbox_gives_no_existence_oracle(self):
        """Under a real sandbox denial, an existing and a nonexistent holdout name render alike (both locked)."""
        holdout = self.root / "data" / "holdout"
        holdout.mkdir()
        (holdout / "h.csv").write_bytes(b"x")
        profile = self.root.parent / (self.root.name + ".sb")
        profile.write_text(f'(version 1)\n(allow default)\n(deny file-read* (subpath "{holdout}"))\n')
        self.addCleanup(profile.unlink)
        outputs = []
        for name in ("h.csv", "absent.csv"):
            self.write_results("results/confirm.json", [{"id": "hold", "value": 1, "unit": "none",
                                                         "inputs_sha256": {f"data/holdout/{name}": sha(b"other")}}])
            (self.root / "report.src.md").write_text("Held {{r:hold}}.\n", encoding="utf-8")
            run = subprocess.run(["sandbox-exec", "-f", str(profile), sys.executable, "-I", render.__file__,
                                  "report.src.md", "report.report.md", "--locale", "en"],
                                 cwd=self.root, capture_output=True, text=True, timeout=60)
            self.assertEqual(run.returncode, 0, run.stderr)
            prov = json.loads((self.root / "report.report.md.provenance.json").read_text(encoding="utf-8"))
            outputs.append(prov["unchecked_inputs"][0]["reason"])
        self.assertEqual(outputs, ["locked", "locked"])


class Sources(Case):
    def test_crlf_and_bom_sources(self):
        text, _ = self.render(b"\xef\xbb\xbf# Title\r\n\r\nRate {{r:churn_rate}}.\r\n", raw=True)
        self.assertEqual(text, "# Title\n\nRate 26.5 %.\n")

    def test_file_bounds(self):
        self.fails("x" * ((1 << 20) + 1), "1 MiB")
        self.write_results("results/eda.json", [{"id": f"v{i}", "value": 0, "unit": "none"} for i in range(5001)])
        self.fails("text", "5000")
        self.write_results("results/eda.json", [{"id": "avg", "value": 1, "unit": "none"}])
        path = self.root / "results" / "eda.json"
        path.write_text(path.read_text() + " " * (1 << 20))
        self.fails("{{r:avg}}", "results/eda.json", "1 MiB")

    def test_output_not_written_on_failure(self):
        out = self.root / "report.report.md"
        prov = Path(str(out) + ".provenance.json")
        with self.assertRaises(RenderError):
            self.render("fine {{r:avg}} but 0.05 bare")
        self.assertFalse(out.exists())
        self.assertFalse(prov.exists())
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.startswith(".")], [])
        out.write_text("old")
        with self.assertRaises(RenderError):
            self.render("bad {{r:nope}}")
        self.assertEqual(out.read_text(), "old")

    def test_unknown_locale_and_same_path(self):
        with self.assertRaises(RenderError):
            self.render("x", locale="fr")
        src = self.root / "a.src.md"
        src.write_text("x")
        with self.assertRaises(RenderError):
            render.render(src, src, "en", self.root)

    def test_suffixes(self):
        src = self.root / "a.src.md"
        src.write_text("x")
        plain = self.root / "a.md"
        plain.write_text("x")
        for bad_src, bad_out in ((plain, "a.report.md"), (src, "a.md"), (src, "data/churn.csv")):
            with self.assertRaises(RenderError):
                render.render(bad_src, self.root / bad_out, "en", self.root)

    def test_modes(self):
        import os
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        self.render("x")
        out = self.root / "report.report.md"
        prov = Path(str(out) + ".provenance.json")
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)
        os.chmod(prov, 0o640)
        os.chmod(out, 0o664)
        self.render("y")
        self.assertEqual(prov.stat().st_mode & 0o777, 0o640)
        self.assertEqual(out.stat().st_mode & 0o777, 0o664)

    def test_failed_restore_keeps_original_error_and_drops_new_provenance(self):
        out = self.root / "report.report.md"
        prov = Path(str(out) + ".provenance.json")
        self.render("one")
        real = render.os.replace

        def failing(src, dst):
            if Path(dst) == out or (Path(dst) == prov and calls):
                calls.append(dst)
                raise OSError("boom " + Path(dst).name)
            calls.append(dst)
            return real(src, dst)
        calls = []
        with unittest.mock.patch.object(render.os, "replace", failing):
            with self.assertRaises(RenderError) as ctx:
                self.render("two")
        self.assertIn("report.report.md", str(ctx.exception))
        self.assertIsInstance(ctx.exception.__cause__, OSError)
        self.assertIn("also failed", "\n".join(ctx.exception.__cause__.__notes__))
        self.assertIn("boom", "\n".join(ctx.exception.__cause__.__notes__))
        self.assertFalse(prov.exists())
        self.assertEqual(out.read_text(), "one")
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.startswith(".")], [])

    def test_symlink_output_refused(self):
        outside = self.root.parent / "target.txt"
        outside.write_text("keep")
        self.addCleanup(outside.unlink)
        (self.root / "report.report.md").symlink_to(outside)
        with self.assertRaises(RenderError):
            self.render("x")
        self.assertEqual(outside.read_text(), "keep")
        self.assertFalse((self.root / "report.report.md.provenance.json").exists())

    def test_failed_second_replace_restores_provenance(self):
        out = self.root / "report.report.md"
        prov = Path(str(out) + ".provenance.json")
        self.render("one")
        before = prov.read_bytes()
        real = render.os.replace
        calls = []

        def flaky(src, dst):
            calls.append(dst)
            if Path(dst) == out:
                raise OSError("disk full")
            return real(src, dst)
        with unittest.mock.patch.object(render.os, "replace", flaky):
            with self.assertRaises(RenderError):
                self.render("two {{r:avg}}")
        self.assertEqual(prov.read_bytes(), before)
        self.assertEqual(out.read_text(), "one")
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.startswith(".")], [])
        out.unlink()
        prov.unlink()
        with unittest.mock.patch.object(render.os, "replace", flaky):
            with self.assertRaises(RenderError):
                self.render("three")
        self.assertFalse(prov.exists())

    def test_source_outside_root(self):
        outside = self.root.parent / "o.src.md"
        outside.write_text("x")
        self.addCleanup(outside.unlink)
        with self.assertRaises(RenderError):
            render.render(outside, self.root / "o.report.md", "en", self.root)


class Provenance(Case):
    def test_provenance_file(self):
        self.figure()
        source = "Rate {{r:churn_rate|pct:1}}, n {{r:churn_rate.n|int}}, {{lit:0.05|alpha level}}.\n{{fig:churn_by_tenure}}\n"
        _, prov = self.render(source)
        out = self.root / "report.report.md"
        on_disk = json.loads(Path(str(out) + ".provenance.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk, prov)
        eda = sha((self.root / "results/eda.json").read_bytes())
        self.assertEqual(prov["version"], "framex-report-provenance-1")
        self.assertEqual(prov["source"], {"path": "report.src.md", "sha256": sha(source.encode())})
        self.assertEqual(prov["results"], [{"path": "results/eda.json", "sha256": eda}])
        self.assertEqual(prov["references"], [
            {"ref": "{{r:churn_rate|pct:1}}", "id": "churn_rate", "file": "results/eda.json", "text": "26.5 %"},
            {"ref": "{{r:churn_rate.n|int}}", "id": "churn_rate", "file": "results/eda.json", "text": "7'043"}])
        self.assertEqual(prov["locale"], "de-CH")
        self.assertEqual(prov["unchecked_inputs"], [])

    def test_cli(self):
        (self.root / "r.src.md").write_text("Rate {{r:churn_rate}}\n")
        script = ROOT / "src/framex_agents/analysis/render.py"
        done = subprocess.run([sys.executable, "-I", str(script), "r.src.md", "r.report.md", "--locale", "en"],
                              cwd=self.root, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((self.root / "r.report.md").read_text(), "Rate 26.5%\n")
        (self.root / "r.src.md").write_text("Rate {{r:zz}}\n")
        done = subprocess.run([sys.executable, "-I", str(script), "r.src.md", "r.report.md"],
                              cwd=self.root, capture_output=True, text=True)
        self.assertEqual(done.returncode, 1)
        self.assertIn("zz", done.stderr)


if __name__ == "__main__":
    unittest.main()
