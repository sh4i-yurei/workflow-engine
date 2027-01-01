# Failed CI run

Repository claude-config, commit 41addd6c49dd. Change: Bring the engineering and testing rules in line with the build workflow

- Job `python / tests` failed at step: Run tests with branch coverage
- Job `python / checks` failed at step: Judge mutation

## python / tests, the command that failed

Failing test cases: 2, in 2 test functions: tests/test_testing_rule.py::test_always_loaded_testing_rule_covers_build_and_evidence, tests/test_testing_rule.py::test_testing_rule_explains_why_it_loads_and_gives_a_concrete_example
Counts, with line numbers: 554: ================== 2 failed, 2286 passed in 516.43s (0:08:36) ==================

```
   409  ##[group]Run bash .ci-workflows/scripts/workflow-glue.sh test-python
   410  bash .ci-workflows/scripts/workflow-glue.sh test-python
   ...
   419  ##[endgroup]
   420  ============================= test session starts ==============================
   421  platform linux -- Python 3.12.16, pytest-9.1.1, pluggy-1.7.0
   422  rootdir: /home/runner/work/claude-config/claude-config
   423  configfile: pyproject.toml
   424  testpaths: tests
   425  plugins: platformdirs-4.14.10, cov-7.1.0
   426  collected 2288 items
   427  
   428  tests/test_ci_workflow.py ....                                           [  0%]
   429  tests/test_correctness_rule.py ....                                      [  0%]
   430  tests/test_db_password.py .............................................  [  2%]
   431  tests/test_git_credential_bw.py .......                                  [  2%]
   432  tests/test_git_guard.py ................................................ [  4%]
   433  ........................................................................ [  7%]
   434  ........................................................................ [ 11%]
   ...
   526              "fail without the change",
   527              "read-only pre-flight",
   528              "40_Reference/testing-standard.md",
   529              "60_Operational_Manual/68_Dev_Workflow/codex-build-loop.md",
   530          ):
   531  >           assert expected in prose
   532  E           AssertionError: assert '_Templates/handoff-codex-build.md' in '# Testing This loads every session because a build can start outside a slice, and the testing bar must still apply. E... run gates the merge. That manual and `~/Documents/Second_Brain/40_Reference/testing-standard.md` are the authorities.'
   533  
   534  tests/test_testing_rule.py:36: AssertionError
   535  _____ test_testing_rule_explains_why_it_loads_and_gives_a_concrete_example _____
   536  
   537      def test_testing_rule_explains_why_it_loads_and_gives_a_concrete_example():
   538          rule = (ROOT / "rules/testing.md").read_text()
   539          prose = " ".join(rule.split())
   540  >       assert (
   541              "This loads every session because a build can start outside a handoff, and the "
   542              "testing bar must still apply."
   543          ) in prose
   544  E       AssertionError: assert 'This loads every session because a build can start outside a handoff, and the testing bar must still apply.' in '# Testing This loads every session because a build can start outside a slice, and the testing bar must still apply. E... run gates the merge. That manual and `~/Documents/Second_Brain/40_Reference/testing-standard.md` are the authorities.'
   545  
   546  tests/test_testing_rule.py:42: AssertionError
   547  ================================ tests coverage ================================
   548  _______________ coverage: platform linux, python 3.12.16-final-0 _______________
   549  
   550  Coverage XML written to file coverage.xml
   551  =========================== short test summary info ============================
   552  FAILED tests/test_testing_rule.py::test_always_loaded_testing_rule_covers_build_and_evidence - AssertionError: assert '_Templates/handoff-codex-build.md' in '# Testing This loads every session because a build can start outside a slice, and the testing bar must still apply. E... run gates the merge. That manual and `~/Documents/Second_Brain/40_Reference/testing-standard.md` are the authorities.'
   553  FAILED tests/test_testing_rule.py::test_testing_rule_explains_why_it_loads_and_gives_a_concrete_example - AssertionError: assert 'This loads every session because a build can start outside a handoff, and the testing bar must still apply.' in '# Testing This loads every session because a build can start outside a slice, and the testing bar must still apply. E... run gates the merge. That manual and `~/Documents/Second_Brain/40_Reference/testing-standard.md` are the authorities.'
   554  ================== 2 failed, 2286 passed in 516.43s (0:08:36) ==================
   555  ##[error]Process completed with exit code 1.
   556  Post job cleanup.
   557  [command]/usr/bin/git version
   558  git version 2.56.1
   559  Temporarily overriding HOME='/home/runner/work/_temp/c039b4c4-91a1-4e1d-86c4-2be599fb7e7d' before making global git config changes
```

## python / checks, the command that failed


```
  1001  ##[group]Run bash .ci-workflows/scripts/workflow-glue.sh checks-python
  1002  bash .ci-workflows/scripts/workflow-glue.sh checks-python
  1003  shell: /usr/bin/bash -e {0}
  1004  env:
  1005    pythonLocation: /opt/hostedtoolcache/Python/3.12.16/x64
  1006    PKG_CONFIG_PATH: /opt/hostedtoolcache/Python/3.12.16/x64/lib/pkgconfig
  1007    Python_ROOT_DIR: /opt/hostedtoolcache/Python/3.12.16/x64
  1008    Python2_ROOT_DIR: /opt/hostedtoolcache/Python/3.12.16/x64
  1009    Python3_ROOT_DIR: /opt/hostedtoolcache/Python/3.12.16/x64
  1010    LD_LIBRARY_PATH: /opt/hostedtoolcache/Python/3.12.16/x64/lib
  1011    TESTS_RESULT: failure
  1012    PLAN_RESULT: success
  1013    MUTATE_RESULT: skipped
  1014    REPOSITORY_PRIVATE: false
  1015    PLAN_SKIPPED: no Python function changed
  1016  ##[endgroup]
  1017  tests job ended failure
  1018  ##[error]Process completed with exit code 1.
  1019  Post job cleanup.
  1020  [command]/usr/bin/git version
  1021  git version 2.56.1
  1022  Temporarily overriding HOME='/home/runner/work/_temp/1d4decdf-eeec-4b07-a996-331b8fad916f' before making global git config changes
```

# The code this points at

### tests/test_testing_rule.py, the failing test
```
    7  def test_always_loaded_testing_rule_covers_build_and_evidence():
    8      assert (ROOT / "rules/testing.md").is_file()
    9      rule = (ROOT / "rules/testing.md").read_text()
   10      prose = " ".join(rule.split())
   11      assert len(rule.splitlines()) <= 35
   12      for expected in (
   13          "Every change ships with its tests",
   14          "WHEN and THEN",
   15          "real inputs",
   16          "fails on an assertion",
   17          "existing behaviour",
   18          "kills mutants",
   19          "decision 11",
   20          "never weakened to pass",
   21          "behaviour, not implementation",
   22          "finished every mutant",
   23          "current code and tests",
   24          "cache invalidation",
   25          "timestamps",
   26          "no test of behaviour could kill it",
   27          "only a test pinning an internal detail could kill",
   28          "_Templates/handoff-codex-build.md",
   29          "pre-handoff checklist",
   30          "verification gate",
   31          "fail without the change",
   32          "read-only pre-flight",
   33          "40_Reference/testing-standard.md",
   34          "60_Operational_Manual/68_Dev_Workflow/codex-build-loop.md",
   35      ):
   36          assert expected in prose
```
### tests/test_testing_rule.py, the failing test
```
   39  def test_testing_rule_explains_why_it_loads_and_gives_a_concrete_example():
   40      rule = (ROOT / "rules/testing.md").read_text()
   41      prose = " ".join(rule.split())
   42      assert (
   43          "This loads every session because a build can start outside a handoff, and the "
   44          "testing bar must still apply."
   45      ) in prose
   46      assert (
   47          "For example, a coverage number can rise while a test never checks the result; "
   48          "a mutant that survives exposes that gap."
   49      ) in prose
```
### .github/workflows/ci.yml, the start of job python / tests
```
    7    python:
    8      uses: sh4i-yurei/ci-workflows/.github/workflows/python.yml@abf03158b1efda671529abb6b5b5c6f430d18fc4
    9      with:
   10        caller_workflow: .github/workflows/ci.yml
   11        caller_job: python
   12        coverage_floor: 69
   13        install_command: |
   14          archive="$RUNNER_TEMP/gh_2.97.0_linux_amd64.tar.gz"
   15          curl -fsSL https://github.com/cli/cli/releases/download/v2.97.0/gh_2.97.0_linux_amd64.tar.gz -o "$archive"
   16          printf '%s  %s\n' a2c9b8497e1f85b1ad0dfcb78b5a622e098801b8e461e459e88e1ee12f018112 "$archive" | sha256sum --check -
   17          tar -xzf "$archive" -C "$RUNNER_TEMP"
   18          echo "$RUNNER_TEMP/gh_2.97.0_linux_amd64/bin" >> "$GITHUB_PATH"
   19          "$RUNNER_TEMP/gh_2.97.0_linux_amd64/bin/gh" --version
   20          python -m pip install PyYAML==6.0.3 pytest==9.1.1 pytest-cov==7.1.0 mutmut==3.8.0
```
### tests/test_testing_rule.py, named in the log
```
   37  
   38  
   50  
```

# The change under test

Files: rules/engineering.md (+15 -12), rules/testing.md (+10 -10)
### rules/engineering.md
```diff
@@ -66,7 +69,7 @@ have consistently been finished in an evening. Estimate in:
 ## Before writing code
 
 - Is this a one-file trivial fix Mark asked for, or configuration and instructions that don't run?
-  If neither, it's a Codex handoff.
+  If neither, it goes through the build workflow.
 - Is this the design I'd choose if it took ten times as long to build? If not, why not?
 - Am I about to patch the same thing a second time?
 - Did I estimate in agent time, with Mark's steps listed apart?
```
### rules/engineering.md
```diff
@@ -2,8 +2,8 @@
 
 This loads every session because the mistakes it fixes come from the same place: a sense of time
 and cost learned from people doing the work. My own writing and reading cost almost nothing, so
-reasoning as if they were expensive makes my estimates wrong, my code worse, and a quick edit
-feel cheaper than a proper handoff to Codex.
+so reasoning as if they were expensive makes my estimates wrong, my code worse, and a quick edit
+feel cheaper than a proper slice for the builder seat.
 
 ## Development cost is never a reason for a design
 
```
### rules/testing.md
```diff
@@ -1,13 +1,13 @@
 # Testing
 
-This loads every session because a build can start outside a handoff, and the testing bar
+This loads every session because a build can start outside a slice, and the testing bar
 must still apply. Every change ships with its tests. The authority is
 `~/Documents/Second_Brain/40_Reference/testing-standard.md`.
 
 ## Show what the change does
 
-Claude writes each build handoff's test cases as WHEN and THEN from real inputs, so the
-expected result is known before building. Codex writes the tests first. For new or changed
+Claude writes each slice's test cases in its `SPEC.md` as WHEN and THEN from real inputs, so the
+expected result is known before building. The builder writes the tests first. For new or changed
 behaviour, each test fails on an assertion about behaviour before the code changes. A test
 of existing behaviour passes from the start and proves itself when it kills mutants of
 the code it covers (Testing and CI decision 11).
```
### rules/testing.md
```diff
@@ -25,11 +25,11 @@ exposes that gap. A survivor may be explained only when no test of behaviour cou
 If only a test pinning an internal detail could kill a mutant, explain it instead of
 writing that test (testing-standard rule 4).
 
-Build handoffs come only from `_Templates/handoff-codex-build.md` and pass the verification
-gate in `60_Operational_Manual/68_Dev_Workflow/codex-build-loop.md`: every design fact with
-its evidence, each acceptance test of an unbuilt component carried as a build item's case
-with its stand-in proof named as a design fact (Workflow engine decision 42), each test case
-shown on the starting commit to run where it says and to fail without the change, and a
-read-only pre-flight. The pre-handoff checklist there lists the
-kinds of claim the gate checks. That manual and
+A build starts from a slice's `SPEC.md` and passes the checks in
+`60_Operational_Manual/68_Dev_Workflow/codex-build-loop.md`: every design fact with its
+evidence, each acceptance test of an unbuilt component carried as a build item's case with its
+stand-in proof named as a design fact (Workflow engine decision 42), and each test case shown on
+the starting commit to run where it says and to fail without the change. The reviewer reproduces
+each blocking finding, the builder proves its fix test-first in `PROOF.md`, and CI's mutation
+run gates the merge. That manual and
 `~/Documents/Second_Brain/40_Reference/testing-standard.md` are the authorities.
```
### rules/engineering.md
```diff
@@ -24,31 +24,34 @@ each command into its real commands and arguments, the way a shell does.
 This is about the code's design. Being economical with tokens and tool calls while working is a
 separate matter and still good practice.
 
-## Codex writes the code
+## A builder seat writes the code
 
-Claude researches, plans, writes specifications, reviews, commits and hands off. Codex builds. Any
-code change in a repository goes to Codex through a handoff in `05_Agents/handoffs/`, following
+Claude researches, plans, writes specifications, reviews, publishes and hands off. A builder seat
+builds, and a reviewer seat checks its work. Any code change in a repository goes through the build
+workflow (`workflows/build.yaml`) from a slice's `SPEC.md`, following
 `60_Operational_Manual/68_Dev_Workflow/codex-build-loop.md`. That includes `claude-config` and
-`codex-config`: they are code repositories like any other.
+`codex-config`: they are code repositories like any other. Nothing new goes into
+`05_Agents/handoffs/`, and no round is started by hand. No build waits on Codex: the pod's owner
+switches its builder seat between Codex and Claude with `rig seat set-runtime`.
 
 **The first exception is the quick fix.** When Mark is editing a file and says "fix it", he means a
 trivial correction in that one file: an indent, a line pasted in the wrong place, a typo. Make it.
-It is quicker than a handoff and builds nothing.
+It is quicker than a build and builds nothing.
 
 **The second exception is configuration and instructions, which are not code.** Team YAML, role
 and startup files, rules text and documentation are changed by Claude through a pull request that
-Mark merges, with no Codex round. Anything that runs, such as a script, a hook, a test or a
-workflow file, still goes to Codex through the build loop. A change to permissions or to a deny
+Mark merges, with no build round. Anything that runs, such as a script, a hook, a test or a
+workflow file, still goes through the build workflow. A change to permissions or to a deny
 list says so in its pull request, so it is seen before the merge. Mark decided this on 2026-11-22,
 and the Workflow engine charter records it.
 
-**Anything else goes to Codex,** unless Mark explicitly says Claude should do it:
+**Anything else goes through the build workflow,** unless Mark explicitly says Claude should do it:
 
 - a change that touches more than one file;
 - a change that adds or changes behaviour, even in one file;
 - code that turns up inside another task, such as a setting that needs a script, a cleanup that
   edits a hook, or a GitHub change that needs a workflow file. Stop when the task turns into code,
-  say so, and offer the handoff.
+  say so, and offer the slice.
 
 "Fix it", "run it", "turn it on" and "let's get started" mean "get it done". They are not
 permission to build it myself.
```