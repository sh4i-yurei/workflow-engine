"""The tools that README.md links into ~/.local/bin can be run from there."""

from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
if ROOT.name == "mutants":
    ROOT = ROOT.parent


def test_every_tool_the_readme_links_has_its_executable_bit_in_git():
    linked = re.findall(r'^ln -s\S* "\$PWD/(tools/[^"]+)" ', (ROOT / "README.md").read_text(), re.MULTILINE)
    assert {"tools/ask.py", "tools/helper.py"} <= set(linked)
    # The mode in the index, which is what a checkout gets; a bit set only on the disk isn't in it.
    listed = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--stage", "--", *linked], capture_output=True, text=True, check=True
    ).stdout.splitlines()
    assert {line.split("\t")[1]: line.split()[0] for line in listed} == {name: "100755" for name in linked}
