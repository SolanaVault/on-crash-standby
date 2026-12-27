"""A test stack next to the live one must not share a single name with it. Needs: npm ci in cdk/"""
import json, os, pathlib, shutil, subprocess, tempfile, unittest
ROOT = pathlib.Path(__file__).parents[1]


def synth(d, name):
    c = json.loads((ROOT / "ocs.config.example.json").read_text())
    c.update(name=name, voteAccount="1" * 32, stakedIdentity="1" * 32, rpc=["http://a", "http://b"], snapshotSources=["1.2.3.4:1"])
    f = pathlib.Path(d) / f"{name}.json"; f.write_text(json.dumps(c))
    p = subprocess.run(["npx", "cdk", "synth", "-q", "--no-notices", "--output", f"{d}/{name}"], cwd=ROOT / "cdk", env={**os.environ, "OCS_CONFIG": str(f), "CDK_DISABLE_CLI_TELEMETRY": "true"}, capture_output=True, text=True)
    return p.returncode, pathlib.Path(d) / name / f"ocs-{name}.template.json"


@unittest.skipUnless(shutil.which("npx") and (ROOT / "cdk/node_modules").exists(), "no node or no npm ci")
class T(unittest.TestCase):
    def test_names(self):
        keys = {"RoleName", "TableName", "TopicName", "LaunchTemplateName", "AlarmName"}
        with tempfile.TemporaryDirectory() as d:
            found = []
            for v in ("live", "trial"):
                code, f = synth(d, v); self.assertEqual(code, 0); r = json.loads(f.read_text())["Resources"].values()
                names = {x["Properties"][k] for x in r for k in keys if k in x["Properties"]}
                names |= {x["Properties"]["Name"] for x in r if x["Type"] in ("AWS::SSM::Parameter", "AWS::SecretsManager::Secret")}
                self.assertEqual(len(names), 14, names);     # a role and its launch template share a name
                self.assertTrue(all(v in n for n in names), names); found.append(names)
            self.assertFalse(found[0] & found[1]); self.assertNotEqual(synth(d, "setup")[0], 0)


if __name__ == "__main__": unittest.main()
