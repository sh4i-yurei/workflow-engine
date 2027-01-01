# Failed CI run

Repository keepbreathing-infra, commit e7f5cca8485a. Change: test: create exact lock pagination fixture with recursive S3 transfers

- Job `b2-copy` failed at step: B2 copy role integration cases and cleanup

## b2-copy, step B2 copy role integration cases and cleanup


```
     1  ##[group]Run hosts_before=$(sudo sha256sum /etc/hosts | cut -d' ' -f1)
     2  hosts_before=$(sudo sha256sum /etc/hosts | cut -d' ' -f1)
   ...
    21    Python3_ROOT_DIR: /opt/hostedtoolcache/Python/3.14.9/x64
    22    LD_LIBRARY_PATH: /opt/hostedtoolcache/Python/3.14.9/x64/lib
    23  ##[endgroup]
    24  Trying to pull docker.io/amazon/aws-cli@sha256:d557b3524475d70dd3104cf44d96568ee3188897b73a6ece2b37aa50e1af362f...
    25  Getting image source signatures
    26  Copying blob sha256:6e8e7f7070f0a80ba413ca41719a424370f219b5bea5f487a130179e4a05b257
    27  Copying blob sha256:8198e582c6534bf3e35a969f3f99370bacf185a48b705b95c18956f50a538d0e
    28  Copying blob sha256:325afc2fb10882cf1934f3a1702a509ff03e2149f589e8a19b9a3968f27b5cb2
    29  Copying blob sha256:ca8af3af823a79801364a396765815be62ef333e71c5457040669a624d9d7ff2
    30  Copying blob sha256:1f7c19762ebf7138812352bf68309c134811373765b18cc9ff4ec87f01bf7bae
    31  Copying config sha256:b0734d8b5a78590e31c234df44654f59bea2fdbaece5c61302d416bfa50ccdb6
    32  Writing manifest to image destination
    33  PASS preflight refuses missing passwords and credentials before changes
    34  PASS fresh check mode plans files without changing state
    35  PASS first role run copies snapshot and starts timer
    36  PASS second role run and check mode are unchanged
    37  PASS system service copies second snapshot and hides locks
    38  Traceback (most recent call last):
    39    File "<stdin>", line 6, in <module>
    40  AssertionError
    41  ASSERTION FAILED: pagination fixture must retain and hide exactly 1001 keys
    42  b2-copy-weed
    43  Removed '/etc/systemd/system/timers.target.wants/b2-copy@testhost.timer'.
    44  userdel: bstest mail spool (/var/mail/bstest) not found
    45  ##[error]Process completed with exit code 1.
```

# The code this points at

### ansible/tests/b2_copy/run.sh, holds the text "pagination fixture must retain and hide exactly"
```
  219  systemctl start b2-copy@testhost.service || fail 'system service must copy second snapshot'
  220  [[ $(systemctl show b2-copy@testhost.service -p Result --value) == success ]] || fail 'system service must succeed'
  221  restic_hub snapshots --json >"$work/hub-two.json"
  222  restic_b2 snapshots --json >"$work/b2-two.json"
  223  python3 - "$work/hub-two.json" "$work/b2-two.json" <<'PY' || fail 'system service must copy two originals'
  224  import json, sys
  225  hub = json.load(open(sys.argv[1]))
  226  b2 = json.load(open(sys.argv[2]))
  227  assert len(hub) == len(b2) == 2
  228  assert sorted(s['id'] for s in hub) == sorted(s['original'] for s in b2)
  229  PY
  230  aws list-object-versions --bucket b2copy-locked --prefix restic/locks/ >"$work/locks.json"
  231  python3 - "$work/locks.json" <<'PY' || fail 'each lock must have a kept version and latest delete marker'
  232  import json, sys
  233  data = json.load(open(sys.argv[1]))
  234  versions = {v['Key'] for v in data.get('Versions', [])}
  235  markers = {v['Key'] for v in data.get('DeleteMarkers', []) if v['IsLatest']}
  236  assert versions and versions == markers
  237  PY
  238  printf 'PASS system service copies second snapshot and hides locks\n'
  239  
  240  mkdir "$work/fixtures"
  241  for ((n=0; n<1001; n++)); do
  242    printf 'fixture\n' >"$work/fixtures/$(printf '0000%04d' "$n")"
  243  done
  244  aws_cli s3 cp "$work/fixtures" s3://b2copy-locked/restic/locks/ --recursive >"$work/fixture-upload.log"
  245  aws_cli s3 rm s3://b2copy-locked/restic/locks/0000 --recursive >"$work/fixture-hide.log"
  246  aws list-object-versions --bucket b2copy-locked --prefix restic/locks/0000 >"$work/fixture-versions.json"
  247  python3 - "$work/fixture-versions.json" <<'PY' || fail 'pagination fixture must retain and hide exactly 1001 keys'
  248  import json, sys
  249  data = json.load(open(sys.argv[1]))
  250  expected = {f'restic/locks/0000{n:04d}' for n in range(1001)}
  251  versions = {entry['Key'] for entry in data.get('Versions', [])}
  252  markers = {entry['Key'] for entry in data.get('DeleteMarkers', []) if entry['IsLatest']}
  253  assert versions == markers == expected
  254  PY
  255  play "$work/paged.log"
```
### .github/workflows/ci.yml, the failed step of job b2-copy
```
   50            printf '127.0.0.1 s3.us-east-1.seaweedfs.test\n' | sudo tee -a /etc/hosts
   51            if sudo env "PATH=$PATH" "ANSIBLE_COLLECTIONS_PATH=$HOME/.ansible/collections" bash tests/b2_copy/run.sh > /tmp/b2-copy-existing-host.log 2>&1; then
   52              echo 'ASSERTION FAILED: driver accepted hosts entry'; exit 1
   53            fi
   54            grep -Fx 'ASSERTION FAILED: s3.us-east-1.seaweedfs.test is already in /etc/hosts' /tmp/b2-copy-existing-host.log
   55            grep -Fx '127.0.0.1 s3.us-east-1.seaweedfs.test' /etc/hosts
   56            sudo cp -p /tmp/b2-copy-hosts /etc/hosts
   57            sudo cmp /tmp/b2-copy-hosts /etc/hosts
   58        - name: Failure after role cleans up all test resources
   59          run: |
   60            hosts_before=$(sudo sha256sum /etc/hosts | cut -d' ' -f1)
   61            environment_before=$(sudo sha256sum /etc/environment | cut -d' ' -f1)
   62            manager_before=$(systemctl show-environment)
   63            if sudo env "PATH=$PATH" "ANSIBLE_COLLECTIONS_PATH=$HOME/.ansible/collections" TEST_FAIL_AFTER_COPY_ROLE=1 bash tests/b2_copy/run.sh > /tmp/b2-copy-failure.log 2>&1; then
   64              echo 'ASSERTION FAILED: driver accepted deliberate failure'; exit 1
   65            fi
   66            grep -F 'ASSERTION FAILED: b2_copy role play must pass' /tmp/b2-copy-failure.log || { tail -35 /tmp/b2-copy-failure.log; exit 1; }
   67            grep -F 'Deliberate failure after B2 copy' /tmp/b2-copy-failure.log || { tail -35 /tmp/b2-copy-failure.log; exit 1; }
   68            ! grep -E '^CLEANUP FAILED:' /tmp/b2-copy-failure.log
   69            test ! -e /etc/systemd/system/b2-copy@.timer
   70            test ! -e /etc/systemd/system/b2-copy@.service
   71            test -z "$(systemctl list-units --all --no-legend 'b2-copy*')"
   72            ! id bstest
   73            ! sudo losetup --list | grep -F backup.img
   74            ! sudo podman container exists b2-copy-weed
```
### .github/workflows/ci.yml, the failed step of job b2-copy
```
   75            test "$hosts_before" = "$(sudo sha256sum /etc/hosts | cut -d' ' -f1)"
   76            test "$environment_before" = "$(sudo sha256sum /etc/environment | cut -d' ' -f1)"
   77            test "$manager_before" = "$(systemctl show-environment)"
   78        - name: B2 copy role integration cases and cleanup
   79          run: |
   80            hosts_before=$(sudo sha256sum /etc/hosts | cut -d' ' -f1)
   81            environment_before=$(sudo sha256sum /etc/environment | cut -d' ' -f1)
   82            manager_before=$(systemctl show-environment)
   83            sudo env "PATH=$PATH" "ANSIBLE_COLLECTIONS_PATH=$HOME/.ansible/collections" bash tests/b2_copy/run.sh
   84            test ! -e /etc/systemd/system/b2-copy@.timer
   85            test ! -e /etc/systemd/system/b2-copy@.service
   86            test -z "$(systemctl list-units --all --no-legend 'b2-copy*')"
   87            ! id bstest
   88            ! sudo losetup --list | grep -F backup.img
   89            ! sudo podman container exists b2-copy-weed
   90            test "$hosts_before" = "$(sudo sha256sum /etc/hosts | cut -d' ' -f1)"
   91            test "$environment_before" = "$(sudo sha256sum /etc/environment | cut -d' ' -f1)"
   92            test "$manager_before" = "$(systemctl show-environment)"
   93  
```

# The change under test

Files: .github/workflows/ci.yml (+180 -0), .mutation-survivors.yml (+10 -0), ARCHITECTURE.md (+7 -5), ansible/group_vars/all.yml (+6 -0), ansible/host_vars/hub.yml (+8 -0), ansible/host_vars/vaultserv.yml (+9 -0), ansible/playbooks/b2-copy.yml (+9 -0), ansible/playbooks/vaultserv.yml (+9 -0), ansible/roles/b2_copy/defaults/main.yml (+6 -0), ansible/roles/b2_copy/handlers/main.yml (+15 -0), ansible/roles/b2_copy/meta/argument_specs.yml (+19 -0), ansible/roles/b2_copy/tasks/copy-one.yml (+79 -0), ansible/roles/b2_copy/tasks/main.yml (+181 -0), ansible/roles/b2_copy/tasks/verify-one.yml (+191 -0), ansible/roles/b2_copy/templates/b2-copy-run@.service.j2 (+14 -0), ansible/roles/b2_copy/templates/b2-copy@.service.j2 (+8 -0), ansible/roles/b2_copy/templates/b2-copy@.timer.j2 (+11 -0), ansible/roles/backup_server/defaults/main.yml (+1 -2), ansible/roles/vaultwarden_backup/defaults/main.yml (+6 -0), ansible/roles/vaultwarden_backup/files/verify-restore.py (+116 -0), ansible/roles/vaultwarden_backup/handlers/main.yml (+15 -0), ansible/roles/vaultwarden_backup/meta/argument_specs.yml (+31 -0), ansible/roles/vaultwarden_backup/tasks/main.yml (+108 -0), ansible/roles/vaultwarden_backup/tasks/verify.yml (+228 -0), ansible/roles/vaultwarden_backup/templates/restic.env.j2 (+4 -0), ansible/roles/vaultwarden_backup/templates/vaultwarden-backup-run.service.j2 (+21 -0), ansible/roles/vaultwarden_backup/templates/vaultwarden-backup.service.j2 (+8 -0), ansible/roles/vaultwarden_backup/templates/vaultwarden-backup.timer.j2 (+11 -0), ansible/tests/b2_copy/backup-server.yml (+20 -0), ansible/tests/b2_copy/copy.yml (+26 -0), ansible/tests/b2_copy/missing-password.yml (+7 -0), ansible/tests/b2_copy/run.sh (+307 -0), ansible/tests/backup_server/run.sh (+2 -1), ansible/tests/backup_server/server.yml (+1 -0), ansible/tests/backup_server/verify.yml (+1 -0), ansible/tests/expected_vault_render.json (+6 -4), ansible/tests/lib/runner.sh (+38 -0), ansible/tests/lib/undo.sh (+31 -0), ansible/tests/test_vault_secret.py (+3 -0), ansible/tests/test_vaultwarden_backup_verify.py (+264 -0), ansible/tests/vaultwarden_backup/api.py (+113 -0), ansible/tests/vaultwarden_backup/backup-server.yml (+25 -0), ansible/tests/vaultwarden_backup/missing-repository.yml (+16 -0), ansible/tests/vaultwarden_backup/run.sh (+354 -0), ansible/tests/vaultwarden_backup/vaultwarden.yml (+18 -0), ansible/tests/vaultwarden_backup/verify.yml (+21 -0), pyproject.toml (+2 -2)
### .github/workflows/ci.yml
```diff
@@ -11,6 +11,186 @@ permissions:
   contents: read
 
 jobs:
+  b2-copy:
+    runs-on: ubuntu-latest
+    defaults:
+      run:
+        working-directory: ansible
+    steps:
+      - uses: actions/checkout@v7
+      - uses: actions/setup-python@v7
+        with:
+          python-version: "3.14"
+          cache: pip
+          cache-dependency-path: requirements.txt
+      - run: pip install -r ../requirements.txt
+      - run: ansible-galaxy collection install -r collections/requirements.yml
+      - run: sudo apt-get update && sudo apt-get install -y podman apache2-utils xfsprogs
+      - name: Seed system manager XDG setting for restoration checks
+        run: sudo systemctl set-environment "XDG_RUNTIME_DIR=/run/user/$(id -u)"
+      - name: Refuse existing B2 copy test resources
+        run: |
+          sudo useradd -m bstest
+          if sudo env "PATH=$PATH" "ANSIBLE_COLLECTIONS_PATH=$HOME/.ansible/collections" bash tests/b2_copy/run.sh > /tmp/b2-copy-existing-account.log 2>&1; then
+            echo 'ASSERTION FAILED: driver accepted bstest'; exit 1
+          fi
+          grep -Fx 'ASSERTION FAILED: bstest already exists' /tmp/b2-copy-existing-account.log
+          id bstest
+          test -d /home/bstest
+          sudo userdel -r bstest
+          sudo touch /etc/systemd/system/b2-copy@.timer
+          if sudo env "PATH=$PATH" "ANSIBLE_COLLECTIONS_PATH=$HOME/.ansible/collections" bash tests/b2_copy/run.sh > /tmp/b2-copy-existing-unit.log 2>&1; then
+            echo 'ASSERTION FAILED: driver accepted unit'; exit 1
+          fi
+          grep -Fx 'ASSERTION FAILED: b2-copy units already exist' /tmp/b2-copy-existing-unit.log
+          test -e /etc/systemd/system/b2-copy@.timer
+          ! id bstest
+          sudo rm /etc/systemd/system/b2-copy@.timer
+          sudo cp -p /etc/hosts /tmp/b2-copy-hosts
+          printf '127.0.0.1 s3.us-east-1.seaweedfs.test\n' | sudo tee -a /etc/hosts
+          if sudo env "PATH=$PATH" "ANSIBLE_COLLECTIONS_PATH=$HOME/.ansible/collections" bash tests/b2_copy/run.sh > /tmp/b2-copy-existing-host.log 2>&1; then
+            echo 'ASSERTION FAILED: driver accepted hosts entry'; exit 1
+          fi
+          grep -Fx 'ASSERTION FAILED: s3.us-east-1.seaweedfs.test is already in /etc/hosts' /tmp/b2-copy-existing-host.log
+          grep -Fx '127.0.0.1 s3.us-east-1.seaweedfs.test' /etc/hosts
+          sudo cp -p /tmp/b2-copy-hosts /etc/hosts
+          sudo cmp /tmp/b2-copy-hosts /etc/hosts
+      - name: Failure after role cleans up all test resources
+        run: |
+          hosts_before=$(sudo sha256sum /etc/hosts | cut -d' ' -f1)
+          environment_before=$(sudo sha256sum /etc/environment | cut -d' ' -f1)
+          manager_before=$(systemctl show-environment)
+          if sudo env "PATH=$PATH" "ANSIBLE_COLLECTIONS_PATH=$HOME/.ansible/collections" TEST_FAIL_AFTER_COPY_ROLE=1 bash tests/b2_copy/run.sh > /tmp/b2-copy-failure.log 2>&1; then
+            echo 'ASSERTION FAILED: driver accepted deliberate failure'; exit 1
+          fi
+          grep -F 'ASSERTION FAILED: b2_copy role play must pass' /tmp/b2-copy-failure.log || { tail -35 /tmp/b2-copy-failure.log; exit 1; }
+          grep -F 'Deliberate failure after B2 copy' /tmp/b2-copy-failure.log || { tail -35 /tmp/b2-copy-failure.log; exit 1; }
+          ! grep -E '^CLEANUP FAILED:' /tmp/b2-copy-failure.log
+          test ! -e /etc/systemd/system/b2-copy@.timer
+          test ! -e /etc/systemd/system/b2-copy@.service
+          test -z "$(systemctl list-units --all --no-legend 'b2-copy*')"
+          ! id bstest
+          ! sudo losetup --list | grep -F backup.img
+          ! sudo podman container exists b2-copy-weed
+          test "$hosts_before" = "$(sudo sha256sum /etc/hosts | cut -d' ' -f1)"
+          test "$environment_before" = "$(sudo sha256sum /etc/environment | cut -d' ' -f1)"
+          test "$manager_before" = "$(systemctl show-environment)"
+      - name: B2 copy role integration cases and cleanup
+        run: |
+          hosts_before=$(sudo sha256sum /etc/hosts | cut -d' ' -f1)
+          environment_before=$(sudo sha256sum /etc/environment | cut -d' ' -f1)
+          manager_before=$(systemctl show-environment)
+          sudo env "PATH=$PATH" "ANSIBLE_COLLECTIONS_PATH=$HOME/.ansible/collections" bash tests/b2_copy/run.sh
+          test ! -e /etc/systemd/system/b2-copy@.timer
+          test ! -e /etc/systemd/system/b2-copy@.service
+          test -z "$(systemctl list-units --all --no-legend 'b2-copy*')"
+          ! id bstest
+          ! sudo losetup --list | grep -F backup.img
+          ! sudo podman container exists b2-copy-weed
+          test "$hosts_before" = "$(sudo sha256sum /etc/hosts | cut -d' ' -f1)"
+          test "$environment_before" = "$(sudo sha256sum /etc/environment | cut -d' ' -f1)"
+          test "$manager_before" = "$(systemctl show-environment)"
+
+  vaultwarden-backup:
+    runs-on: ubuntu-latest
+    defaults:
+      run:
+        working-directory: ansible
+    steps:
+      - uses: actions/checkout@v7
+      - uses: actions/setup-python@v7
+        with:
+          python-version: "3.14"
+          cache: pip
+          cache-dependency-path: requirements.txt
+      - run: pip install -r ../requirements.txt
+      - run: ansible-galaxy collection install -r collections/requirements.yml
+      - run: sudo apt-get update && sudo apt-get install -y podman apache2-utils xfsprogs
+      - name: Seed system manager XDG setting for restoration checks
+        run: sudo systemctl set-environment "XDG_RUNTIME_DIR=/run/user/$(id -u)"
+      - name: Existing Vaultwarden test accounts survive driver refusal
+        run: |
+          for account in bstest vwtest; do
+            sudo useradd -m "$account"
+            if sudo env "PATH=$PATH" "ANSIBLE_COLLECTIONS_PATH=$HOME/.ansible/collections" bash tests/vaultwarden_backup/run.sh > "/tmp/$account-existing.log" 2>&1; then
+              echo "Vaultwarden driver accepted existing $account"
+              exit 1
+            fi
+            grep -Fx "ASSERTION FAILED: $account already exists" "/tmp/$account-existing.log" || { echo "ASSERTION FAILED: $account refusal message missing"; exit 1; }
+            id "$account" || { echo "ASSERTION FAILED: $account account removed"; exit 1; }
+            test -d "/home/$account" || { echo "ASSERTION FAILED: $account home removed"; exit 1; }
+            sudo userdel -r "$account"
+          done
+          for unit in vaultwarden-backup.timer vaultwarden-backup.service; do
+            sudo touch "/etc/systemd/system/$unit"
+            if sudo env "PATH=$PATH" "ANSIBLE_COLLECTIONS_PATH=$HOME/.ansible/collections" bash tests/vaultwarden_backup/run.sh > "/tmp/$unit-existing.log" 2>&1; then
+              echo "ASSERTION FAILED: Vaultwarden driver accepted existing $unit"; exit 1
+            fi
+            grep -Fx 'ASSERTION FAILED: vaultwarden-backup units already exist' "/tmp/$unit-existing.log" || { echo "ASSERTION FAILED: $unit refusal message missing"; exit 1; }
+            test -e "/etc/systemd/system/$unit" || { echo "ASSERTION FAILED: $unit was removed"; exit 1; }
+            ! id bstest && ! id vwtest || { echo "ASSERTION FAILED: $unit refusal created an account"; exit 1; }
+            sudo rm "/etc/systemd/system/$unit"
+          done
+      - name: Backup server failure leaves no driver state
+        run: |
+          before_file=$(sudo sha256sum /etc/environment | cut -d' ' -f1)
+          before_manager=$(systemctl show-environment)
+          if sudo env "PATH=$PATH" "ANSIBLE_COLLECTIONS_PATH=$HOME/.ansible/collections" TEST_FAIL_AFTER_BACKUP_SERVER=1 bash tests/vaultwarden_backup/run.sh > /tmp/vw-server-failure.log 2>&1; then
+            echo 'ASSERTION FAILED: backup server failure was accepted'; exit 1
+          fi
+          grep -F 'ASSERTION FAILED: backup server role must pass' /tmp/vw-server-failure.log || { tail -30 /tmp/vw-server-failure.log; exit 1; }
+          if id bstest; then echo 'ASSERTION FAILED: bstest survived cleanup'; exit 1; fi
+          test ! -e /home/bstest || { echo 'ASSERTION FAILED: bstest home survived cleanup'; exit 1; }
+          test ! -e /var/lib/systemd/linger/bstest || { echo 'ASSERTION FAILED: bstest lingering survived cleanup'; exit 1; }
+          ! sudo losetup --list | grep -F 'backup.img' || { echo 'ASSERTION FAILED: loop device survived cleanup'; exit 1; }
+          test "$before_file" = "$(sudo sha256sum /etc/environment | cut -d' ' -f1)" || { echo 'ASSERTION FAILED: /etc/environment changed'; exit 1; }
+          test "$before_manager" = "$(systemctl show-environment)" || { echo 'ASSERTION FAILED: system manager environment changed'; exit 1; }
+      - name: Busy mount reports cleanup failure and restores environment
+        run: |
+          before_file=$(sudo sha256sum /etc/environment | cut -d' ' -f1)
+          before_manager=$(systemctl show-environment)
+          sudo bash -c 'for ((n=0; n<600; n++)); do point=$(findmnt -rn -t xfs -o TARGET | grep -E "/tmp/tmp[^/]*/backup$" | head -1); if [[ -n $point ]]; then cd "$point"; printf "%s\n" "$point" > /tmp/vw-held-mount; echo "$BASHPID" > /tmp/vw-held-mount.pid; exec sleep 600; fi; sleep 0.1; done' &
+          if sudo env "PATH=$PATH" "ANSIBLE_COLLECTIONS_PATH=$HOME/.ansible/collections" TEST_FAIL_AFTER_BACKUP_SERVER=1 bash tests/vaultwarden_backup/run.sh > /tmp/vw-busy-mount.log 2>&1; then
+            echo 'ASSERTION FAILED: busy mount run was accepted'; exit 1
+          fi
+          test -s /tmp/vw-held-mount || { echo 'ASSERTION FAILED: mount holder never entered mount'; tail -30 /tmp/vw-busy-mount.log; exit 1; }
+          test "$(sudo readlink "/proc/$(cat /tmp/vw-held-mount.pid)/cwd")" = "$(cat /tmp/vw-held-mount)" || { echo 'ASSERTION FAILED: mount holder left mount before driver exit'; exit 1; }
+          grep -E '^CLEANUP FAILED:.*unmount' /tmp/vw-busy-mount.log || { tail -30 /tmp/vw-busy-mount.log; exit 1; }
+          if id bstest; then echo 'ASSERTION FAILED: bstest survived busy mount cleanup'; exit 1; fi
+          test "$before_file" = "$(sudo sha256sum /etc/environment | cut -d' ' -f1)" || { echo 'ASSERTION FAILED: /etc/environment changed'; exit 1; }
+          test "$before_manager" = "$(systemctl show-environment)" || { echo 'ASSERTION FAILED: system manager environment changed'; exit 1; }
+          sudo kill "$(cat /tmp/vw-held-mount.pid)"
+          sudo umount "$(cat /tmp/vw-held-mount)"
+      - name: Failed image pull removes Vaultwarden system units
+        run: |
+          before_file=$(sudo sha256sum /etc/environment | cut -d' ' -f1)
+          before_manager=$(systemctl show-environment)
+          if sudo env "PATH=$PATH" "ANSIBLE_COLLECTIONS_PATH=$HOME/.ansible/collections" TEST_FAIL_AT_IMAGE_PULL=1 bash tests/vaultwarden_backup/run.sh > /tmp/vw-image-pull-failure.log 2>&1; then
+            echo 'ASSERTION FAILED: failed image pull was accepted'; exit 1
+          fi
+          grep -F 'TASK [vaultwarden_backup : Vaultwarden backup | Pull the pinned restic image]' /tmp/vw-image-pull-failure.log || { echo 'ASSERTION FAILED: image pull task was not reached'; tail -30 /tmp/vw-image-pull-failure.log; exit 1; }
+          grep -F 'ASSERTION FAILED: Vaultwarden backup role play must pass' /tmp/vw-image-pull-failure.log || { echo 'ASSERTION FAILED: image pull failure was not reported'; tail -30 /tmp/vw-image-pull-failure.log; exit 1; }
+          ! grep -E '^CLEANUP FAILED:' /tmp/vw-image-pull-failure.log || { echo 'ASSERTION FAILED: image pull cleanup failed'; exit 1; }
+          test ! -e /etc/systemd/system/vaultwarden-backup.timer || { echo 'ASSERTION FAILED: Vaultwarden timer file survived image pull cleanup'; exit 1; }
+          test ! -e /etc/systemd/system/vaultwarden-backup.service || { echo 'ASSERTION FAILED: Vaultwarden service file survived image pull cleanup'; exit 1; }
+          test -z "$(systemctl list-units --all --no-legend 'vaultwarden-backup*')" || { echo 'ASSERTION FAILED: Vaultwarden units remain loaded after image pull failure'; exit 1; }
+          ! id vwtest && ! id bstest || { echo 'ASSERTION FAILED: test account survived image pull cleanup'; exit 1; }
+          test "$before_file" = "$(sudo sha256sum /etc/environment | cut -d' ' -f1)" || { echo 'ASSERTION FAILED: /etc/environment changed'; exit 1; }
+          test "$before_manager" = "$(systemctl show-environment)" || { echo 'ASSERTION FAILED: system manager environment changed'; exit 1; }
+      - name: Vaultwarden driver restores the runner environment
+        run: |
+          before_file=$(sudo sha256sum /etc/environment | cut -d' ' -f1)
+          before_manager=$(systemctl show-environment)
+          echo "$before_manager" | grep -E '^XDG_RUNTIME_DIR=' || { echo 'ASSERTION FAILED: system manager lacks XDG_RUNTIME_DIR'; exit 1; }
+          sudo env "PATH=$PATH" "ANSIBLE_COLLECTIONS_PATH=$HOME/.ansible/collections" bash tests/vaultwarden_backup/run.sh
+          after_file=$(sudo sha256sum /etc/environment | cut -d' ' -f1)
+          after_manager=$(systemctl show-environment)
+          test "$before_file" = "$after_file" || { echo 'ASSERTION FAILED: /etc/environment changed'; exit 1; }
+          test "$before_manager" = "$after_manager" || { echo 'ASSERTION FAILED: system manager environment changed'; exit 1; }
+          test ! -e /etc/systemd/system/vaultwarden-backup.timer || { echo 'ASSERTION FAILED: Vaultwarden timer file survived cleanup'; exit 1; }
+          test ! -e /etc/systemd/system/vaultwarden-backup.service || { echo 'ASSERTION FAILED: Vaultwarden service file survived cleanup'; exit 1; }
+          test -z "$(systemctl list-units --all --no-legend 'vaultwarden-backup*')" || { echo 'ASSERTION FAILED: Vaultwarden units remain loaded'; exit 1; }
+
   b2-bucket:
     runs-on: ubuntu-latest
     defaults:
```
### ansible/tests/b2_copy/run.sh
```diff
@@ -0,0 +1,307 @@
+#!/usr/bin/env bash
+set -euo pipefail
+
+fail() { printf 'ASSERTION FAILED: %s\n' "$*" >&2; exit 1; }
+if id -u bstest >/dev/null 2>&1; then fail 'bstest already exists'; fi
+if [[ -e /etc/systemd/system/b2-copy@.timer || -e /etc/systemd/system/b2-copy@.service ]]; then
+  fail 'b2-copy units already exist'
+fi
+if grep -Eq '(^|[[:space:]])s3\.us-east-1\.seaweedfs\.test([[:space:]]|$)' /etc/hosts; then
+  fail 's3.us-east-1.seaweedfs.test is already in /etc/hosts'
+fi
+
+source tests/lib/undo.sh
+source tests/lib/runner.sh
+work=$(mktemp -d)
+point=$work/backup
+manager_xdg=
+bs_uid=
+weed_name=b2-copy-weed
+restic_image=$(python3 -c 'import yaml; print(yaml.safe_load(open("group_vars/all.yml"))["restic_image"])')
+aws_image=$(python3 -c 'import yaml; print(yaml.safe_load(open("group_vars/all.yml"))["aws_cli_image"])')
+weed_image=docker.io/chrislusf/seaweedfs@sha256:57877e32bb90073b37dc109b438ba66e84fd5ed9ced5f5c04f56444ef243ce59
+export TEST_RESTIC_IMAGE=$restic_image TEST_AWS_IMAGE=$aws_image TEST_MOUNT=$point
+export TEST_HUB_PASSWORD=$(python3 -c 'import secrets; print(secrets.token_hex(24))')
+export TEST_B2_PASSWORD=$(python3 -c 'import secrets; print(secrets.token_hex(24))')
+export AWS_ACCESS_KEY_ID=$(python3 -c 'import secrets; print(secrets.token_hex(12))')
+export AWS_SECRET_ACCESS_KEY=$(python3 -c 'import secrets; print(secrets.token_hex(24))')
+export TEST_BCRYPT=$(printf '%s\n' "$TEST_HUB_PASSWORD" | htpasswd -niB testhost | cut -d: -f2-)
+export TEST_VERIFY_PASSWORD=$(python3 -c 'import secrets; print(secrets.token_hex(24))')
+export TEST_VERIFY_RESTIC_PASSWORD=$(python3 -c 'import secrets; print(secrets.token_hex(24))')
+export TEST_VERIFY_BCRYPT=$(printf '%s\n' "$TEST_VERIFY_PASSWORD" | htpasswd -niB verify | cut -d: -f2-)
+cred=/home/bstest/.config/b2/testhost.env
+hub_password=/home/bstest/.config/b2-copy/testhost/hub-password
+b2_password=/home/bstest/.config/b2-copy/testhost/b2-password
+run_unit=/home/bstest/.config/systemd/user/b2-copy-run@.service
+timer=/etc/systemd/system/b2-copy@.timer
+service=/etc/systemd/system/b2-copy@.service
+repository=s3:http://s3.us-east-1.seaweedfs.test:8333/b2copy-locked/restic
+
+as_bs() {
+  (cd "$work" && HOME=/home/bstest USER=bstest LOGNAME=bstest \
+    XDG_RUNTIME_DIR="/run/user/$bs_uid" XDG_CONFIG_HOME=/home/bstest/.config \
+    runuser -u bstest -- "$@")
+}
+restic_hub() {
+  as_bs podman run --rm --network host --security-opt label=disable \
+    --volume "$point/restic/testhost:/repo:rw" \
+    --volume "$work/hub-password:/password:ro" "$restic_image" \
+    --repo /repo --password-file /password "$@"
+}
+restic_b2() {
+  as_bs podman run --rm --network host --security-opt label=disable \
+    --env-file "$cred" --volume "$work/b2-password:/password:ro" "$restic_image" \
+    --password-file /password "$@"
+}
+aws_cli() {
+  as_bs podman run --rm --network host --env-file "$cred" \
+    --volume "$work:$work:ro" \
+    "$aws_image" --endpoint-url http://s3.us-east-1.seaweedfs.test:8333 \
+    --region us-east-1 "$@"
+}
+aws() { aws_cli s3api "$@"; }
+play() {
+  local log=$1
+  shift
+  if ! ansible-playbook -i localhost, tests/b2_copy/copy.yml "$@" >"$log" 2>&1; then
+    tail -35 "$log"
+    as_bs systemctl --user status b2-copy-run@testhost.service --no-pager --full || :
+    journalctl -u b2-copy@testhost.service -n 25 --no-pager || :
+    fail 'b2_copy role play must pass'
+  fi
+  grep -Eq 'localhost[[:space:]]+:.*failed=0' "$log" || fail 'role play recap must report failed=0'
+}
+no_role_files() {
+  [[ ! -e /home/bstest/.config/b2-copy && ! -e $timer && ! -e $service && ! -e $run_unit ]] ||
+    fail 'preflight or check mode created role files'
+}
+undo_scratch() { rm -rf --one-file-system -- "$work"; }
+undo_mount() { if mountpoint -q "$point"; then umount "$point"; fi; }
+undo_bstest() { runner_undo_account bstest; }
+undo_hosts() { cp -p -- "$work/hosts" /etc/hosts; }
+undo_weed() { if podman container exists "$weed_name"; then podman rm -f "$weed_name"; fi; }
... (cut here)
```
48 other parts of the change aren't shown.