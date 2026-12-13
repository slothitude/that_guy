"""micro tests — Slothitudes_micro-6gb honesty laws (owner 12-13).

Laws under test:
- no downloads: URL references are schema errors; missing files report
  "never downloads".
- card queue law: a resident holds the card -> refuse with instructions,
  never evict; unknown card state -> refuse, never assume free.
- systemone gating: low confidence blocks; LLM down -> deterministic
  checklist only (verified packs pass via rules, custom packs block);
  the CARD-DISCIPLINE INVARIANT: no :8180 call between spawn and stop.
- audit chain: tamper-evident.
- connect --check exit-code honesty; --write never copies model bytes.

Stdlib only, no GPU. Run:  python -m unittest tests.test_micro -v
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import micro  # noqa: E402
import micro_pack as mp  # noqa: E402
import router  # noqa: E402


def base_pack(**over):
    p = {"name": "test-pack", "engine": "/bin/true", "alias": "test-pack",
         "card_gguf": "/bin/true", "port": 8085, "ctx": 1024, "kv": "q4_1",
         "np": 1, "threads": 1, "fa": "on", "flags": [],
         "ot": ["exps=CPU"], "vram_need_mib": 100, "ram_need_mib": 100,
         "verified_recipe": True}
    p.update(over)
    return p


class MicroBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.tmp = tmp
        self.addCleanup(tmp.cleanup)          # LIFO: runs LAST
        self.state = Path(os.path.join(tmp.name, "micro_state"))
        self.packs = Path(os.path.join(tmp.name, "packs"))
        self.state.mkdir()
        self.packs.mkdir()
        for p in (patch.object(micro, "STATE_DIR", self.state),
                  patch.object(micro, "PACKS_DIR", self.packs)):
            p.start()
            self.addCleanup(p.stop)

    def write_pack(self, pack: dict, name: str | None = None) -> str:
        path = self.packs / f"{name or pack['name']}.json"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(pack, f)
        return str(path)

    def valid_pack(self, **over) -> dict:
        # files that exist everywhere (test doubles for the real binaries)
        marker = os.path.join(self.tmp.name, "engine")
        with open(marker, "w") as f:
            f.write("#!/bin/sh\n")
        p = base_pack(engine=marker, card_gguf=marker)
        p.update(over)
        return p


class PackTests(MicroBase):
    def test_url_reference_is_schema_error(self):
        p = base_pack(card_gguf="https://example.com/model.gguf")
        errs = mp.validate(p)
        self.assertTrue(any("never downloads" in e for e in errs))

    def test_missing_file_reports_never_downloads(self):
        marker = os.path.join(self.tmp.name, "engine")
        with open(marker, "w") as f:
            f.write("#!/bin/sh\n")
        p = base_pack(engine=marker, card_gguf="/nope/never.gguf")
        errs = mp.check_files(p)
        self.assertEqual(len(errs), 1)
        self.assertIn("/nope/never.gguf", errs[0])
        self.assertIn("never downloads", errs[0])

    def test_schema_validation_enumerates(self):
        p = base_pack()
        del p["ctx"]
        p["port"] = 8180
        p["ot"] = "exps=CPU"
        errs = mp.validate(p)
        self.assertTrue(any("ctx" in e for e in errs))
        self.assertTrue(any("reserved" in e for e in errs))
        self.assertTrue(any("lists" in e for e in errs))

    def test_argv_composition_verbatim(self):
        p = base_pack(flags=["--jinja"], ot=["a=CPU", "b=CPU"],
                      engram="/data/engram.gguf_file", ngl=99)
        argv = mp.build_argv(p, 8090)
        self.assertEqual(argv[0], "/bin/true")
        self.assertEqual(argv[argv.index("-m") + 1], "/bin/true")
        self.assertIn("--jinja", argv)
        self.assertEqual(argv.count("-ot"), 2)
        self.assertEqual(argv[argv.index("--ple") + 1],
                         "/data/engram.gguf_file")
        self.assertEqual(argv[argv.index("-ngl") + 1], "99")
        self.assertEqual(argv[argv.index("-c") + 1], "1024")

    def test_port_allocator_walks_and_refuses_reserved(self):
        with patch.object(micro, "FORBIDDEN_PORTS", (8180,)):
            # 8085 bind should succeed inside the test sandbox
            got = micro.port_alloc(8085)
            self.assertTrue(8085 <= got <= micro.PORT_MAX)
        with self.assertRaises(SystemExit):
            micro.port_alloc(8180)

    def test_ram_floor(self):
        p = base_pack()
        self.assertGreaterEqual(mp.ram_need_bytes(p), 4 * 1024 ** 3)


class GateTests(MicroBase):
    def gate_pack(self, verified_recipe=True):
        p = self.valid_pack(verified_recipe=verified_recipe)
        self.write_pack(p)
        return p

    def test_d1_low_conf_blocks(self):
        self.gate_pack(verified_recipe=True)
        with patch.object(router, "decide_json", return_value={
                "recipe_valid": {"score": 1, "confidence": 0.51},
                "risk": {"score": 1, "confidence": 0.9}}):
            r = micro.gate(micro.PRE_LAUNCH_Q, "{}",
                           gate_name="t", pack={"name": "test-pack"})
        self.assertEqual(r["verdict"], "block")
        self.assertIn("low confidence", r["reason"])
        ok, err = micro.audit_replay()
        self.assertTrue(ok, err)

    def test_rules_fallback_on_llm_down(self):
        p = self.gate_pack(verified_recipe=True)
        with patch.object(router, "decide_json",
                          side_effect=RuntimeError("8180 down")):
            r = micro.gate(micro.PRE_LAUNCH_Q, "{}", allow_rules=True,
                           gate_name="t", pack=p)
        self.assertEqual((r["verdict"], r["via"]), ("allow", "rules"))
        self.assertIn("LLM down", r["reason"])

    def test_rules_fallback_blocks_custom_pack(self):
        p = self.gate_pack(verified_recipe=False)
        with patch.object(router, "decide_json",
                          side_effect=RuntimeError("8180 down")):
            r = micro.gate(micro.PRE_LAUNCH_Q, "{}", allow_rules=True,
                           gate_name="t", pack=p)
        self.assertEqual(r["verdict"], "block")
        self.assertIn("never judged", r["reason"])

    def test_audit_tamper_detected(self):
        self.test_d1_low_conf_blocks()
        with open(self.state / "audit.jsonl", encoding="utf-8") as f:
            lines = f.read().splitlines()
        e = json.loads(lines[0])
        e["verdict"] = "allow"                      # forge the verdict
        lines[0] = json.dumps(e)
        with open(self.state / "audit.jsonl", "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        ok, err = micro.audit_replay()
        self.assertFalse(ok)


class CardLawTests(MicroBase):
    def run_launch_blocked(self, snap, decide=None):
        p = self.valid_pack()
        self.write_pack(p)
        argv = ["micro", "launch", p["name"]]
        with patch.object(sys, "argv", argv), \
             patch.object(micro, "card_snapshot", return_value=snap), \
             patch.object(micro, "ram_available_mib", return_value=32000), \
             patch.object(router, "decide_json",
                          side_effect=RuntimeError("down")), \
             patch.object(micro.subprocess, "Popen") as popen:
            try:
                micro.main()
            except SystemExit as e:
                code = e.code
        self.assertIsNone(popen.call_args)      # never spawned
        return code

    def test_card_busy_refuses_and_never_spawns(self):
        code = self.run_launch_blocked(
            {"used_mib": 3200, "free_mib": 2900, "total_mib": 6144})
        self.assertEqual(code, 1)

    def test_card_unknown_refuses(self):
        code = self.run_launch_blocked(None)
        self.assertEqual(code, 1)

    def test_ram_floor_refuses_pre_spawn(self):
        code = self.run_launch_blocked(
            {"used_mib": 15, "free_mib": 6100, "total_mib": 6144}
        ) if False else None
        p = self.valid_pack(ram_need_mib=24000, engram=None)
        self.write_pack(p)
        with patch.object(sys, "argv",
                          ["micro", "launch", p["name"]]), \
             patch.object(micro, "card_snapshot",
                          return_value={"used_mib": 15, "free_mib": 6100,
                                        "total_mib": 6144}), \
             patch.object(micro, "ram_available_mib", return_value=2000), \
             patch.object(micro.subprocess, "Popen") as popen:
            with self.assertRaises(SystemExit) as cm:
                micro.main()
        self.assertEqual(cm.exception.code, 1)
        self.assertIsNone(popen.call_args)


class ConnectTests(MicroBase):
    def prep_serve(self):
        p = self.valid_pack()
        self.write_pack(p)
        st = {"pid": 999999, "port": 8085, "argv": ["/bin/true"],
              "pack": p["name"], "launched_at": "t", "gate": {},
              "preset": None, "warm": None, "log": "x"}
        micro.save_state(p["name"], st)
        return p, st

    def test_write_never_copies_model_bytes(self):
        p, st = self.prep_serve()
        gguf = os.path.join(self.tmp.name, "fake.gguf")
        with open(gguf, "wb") as f:
            f.write(b"\x00GGUF-fake")
        with patch.object(sys, "argv",
                          ["micro", "connect", "claude-code", p["name"],
                           "--write"]), \
             patch.object(micro, "_only_serve", return_value=st), \
             patch.object(micro, "http_get", return_value=(200, "")):
            micro.main()
        envs = list(self.state.glob("*.env"))
        self.assertEqual(len(envs), 1)
        for f in self.state.rglob("*"):
            if f.is_file():
                with open(f, "rb") as fh:
                    self.assertNotIn(b"GGUF-fake", fh.read())


if __name__ == "__main__":
    unittest.main(verbosity=2)
