# Failed CI run

Repository keepbreathing-infra, commit 8febbb52d772. Change: Test OpenBao forwarded client address and service mapping

- Job `openbao` failed at step: Deliberate role failure cleans up

## openbao, step Deliberate role failure cleans up


```
     1  ##[group]Run sudo cp -p /etc/environment /tmp/openbao-environment-before
     2  sudo cp -p /etc/environment /tmp/openbao-environment-before
   ...
     7  grep -Fx 'ASSERTION FAILED: deliberate failure after the openbao role' /tmp/openbao-failure.log || {
     8    grep -Fx 'OpenBao unit status:' /tmp/openbao-failure.log || { echo 'ASSERTION FAILED: role failure omitted unit status'; exit 1; }
     9    grep -Fx 'OpenBao user journal:' /tmp/openbao-failure.log || { echo 'ASSERTION FAILED: role failure omitted user journal'; exit 1; }
    10    tail -60 /tmp/openbao-failure.log
    11    echo 'ASSERTION FAILED: deliberate failure point was not reached'
    12    exit 1
    13  }
    14  if grep -q '^CLEANUP FAILED:' /tmp/openbao-failure.log; then echo 'ASSERTION FAILED: driver cleanup failed'; exit 1; fi
    15  if id baotest >/dev/null 2>&1; then echo 'ASSERTION FAILED: cleanup left baotest'; exit 1; fi
    16  if test -e /home/baotest; then echo 'ASSERTION FAILED: cleanup left home'; exit 1; fi
    17  if test -e /var/lib/systemd/linger/baotest; then echo 'ASSERTION FAILED: cleanup left lingering'; exit 1; fi
    18  if test "$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 http://127.0.0.1:8200/ || true)" != 000; then echo 'ASSERTION FAILED: cleanup left listener'; exit 1; fi
    19  sudo cmp /tmp/openbao-environment-before /etc/environment
    20  sudo systemctl show-environment | cmp /tmp/openbao-manager-before -
    21  shell: /usr/bin/bash -e {0}
    22  env:
    23    pythonLocation: /opt/hostedtoolcache/Python/3.14.9/x64
    24    PKG_CONFIG_PATH: /opt/hostedtoolcache/Python/3.14.9/x64/lib/pkgconfig
    25    Python_ROOT_DIR: /opt/hostedtoolcache/Python/3.14.9/x64
    26    Python2_ROOT_DIR: /opt/hostedtoolcache/Python/3.14.9/x64
    27    Python3_ROOT_DIR: /opt/hostedtoolcache/Python/3.14.9/x64
    28    LD_LIBRARY_PATH: /opt/hostedtoolcache/Python/3.14.9/x64/lib
    29  ##[endgroup]
    30  ASSERTION FAILED: role failure omitted unit status
    31  ##[error]Process completed with exit code 1.
```

# The code this points at

### .github/workflows/ci.yml, holds the text "deliberate failure after the openbao role"
```
  321          run: |
  322            sudo useradd -m baotest
  323            if sudo env "PATH=$PATH" "ANSIBLE_COLLECTIONS_PATH=$HOME/.ansible/collections" bash tests/openbao/run.sh > /tmp/openbao-account.log 2>&1; then
  324              echo 'ASSERTION FAILED: pre-existing account was accepted'; exit 1
  325            fi
  326            grep -Fx 'ASSERTION FAILED: baotest already exists' /tmp/openbao-account.log
  327            test -d /home/baotest
  328            id baotest
  329            sudo userdel -r baotest
  330        - name: Occupied port is preserved
  331          run: |
  332            python3 -m http.server 8200 --bind 127.0.0.1 > /tmp/openbao-listener.log 2>&1 &
  333            listener=$!
  334            trap 'kill "$listener"' EXIT
  335            sleep 1
  336            if sudo env "PATH=$PATH" "ANSIBLE_COLLECTIONS_PATH=$HOME/.ansible/collections" bash tests/openbao/run.sh > /tmp/openbao-port.log 2>&1; then
  337              echo 'ASSERTION FAILED: occupied port was accepted'; exit 1
  338            fi
  339            grep -Fx 'ASSERTION FAILED: 127.0.0.1:8200 is already in use' /tmp/openbao-port.log
  340            curl -fsS http://127.0.0.1:8200/ > /dev/null
  341            if id baotest >/dev/null 2>&1; then echo 'ASSERTION FAILED: occupied-port test created baotest'; exit 1; fi
  342        - name: Deliberate role failure cleans up
  343          run: |
  344            sudo cp -p /etc/environment /tmp/openbao-environment-before
  345            sudo systemctl show-environment > /tmp/openbao-manager-before
  346            if sudo env "PATH=$PATH" "ANSIBLE_COLLECTIONS_PATH=$HOME/.ansible/collections" TEST_FAIL_AFTER_OPENBAO_ROLE=1 bash tests/openbao/run.sh > /tmp/openbao-failure.log 2>&1; then
  347              echo 'ASSERTION FAILED: deliberate driver failure passed'; exit 1
  348            fi
  349            grep -Fx 'ASSERTION FAILED: deliberate failure after the openbao role' /tmp/openbao-failure.log || {
  350              grep -Fx 'OpenBao unit status:' /tmp/openbao-failure.log || { echo 'ASSERTION FAILED: role failure omitted unit status'; exit 1; }
  351              grep -Fx 'OpenBao user journal:' /tmp/openbao-failure.log || { echo 'ASSERTION FAILED: role failure omitted user journal'; exit 1; }
  352              tail -60 /tmp/openbao-failure.log
  353              echo 'ASSERTION FAILED: deliberate failure point was not reached'
  354              exit 1
  355            }
  356            if grep -q '^CLEANUP FAILED:' /tmp/openbao-failure.log; then echo 'ASSERTION FAILED: driver cleanup failed'; exit 1; fi
  357            if id baotest >/dev/null 2>&1; then echo 'ASSERTION FAILED: cleanup left baotest'; exit 1; fi
```
### ansible/tests/openbao/run.sh, holds the text "deliberate failure after the openbao role"
```
  213  fi
  214  grep -Fq '"msg": "openbao_keepbreath0_password is required for OpenBao'"'"'s first start"' "$work/missing-admin.log" || {
  215    tail -25 "$work/missing-admin.log"
  216    fail 'missing first-start administrator password must report its own assertion'
  217  }
  218  [[ ! -e $first ]] || fail 'missing administrator password left a first-start file'
  219  runner_undo_account "$user"
  220  
  221  [[ $(podman run --rm "$image" id -u openbao) == 100 ]] || fail 'pinned image must run openbao as UID 100'
  222  [[ $(podman run --rm "$image" id -g openbao) == 1000 ]] || fail 'pinned image must run openbao as GID 1000'
  223  podman run --rm "$image" cat /usr/local/bin/docker-entrypoint.sh > "$work/entrypoint"
  224  grep -Fq 'set -- bao server' "$work/entrypoint" || fail 'pinned entrypoint must run the server command'
  225  grep -Fq -- '-config="$BAO_CONFIG_DIR"' "$work/entrypoint" || fail 'pinned entrypoint must load the config directory'
  226  grep -Fq 'if [ -z "$SKIP_CHOWN" ]; then' "$work/entrypoint" || fail 'pinned entrypoint must guard chown'
  227  for path in config logs file; do
  228    grep -Fq "chown -R openbao:openbao /openbao/$path" "$work/entrypoint" || fail "pinned entrypoint must check $path ownership"
  229  done
  230  
  231  play role
  232  recap "$last_play_log" '[0-9]+'
  233  healthy || fail 'first role run must initialize and unseal OpenBao'
  234  health_error absent 'missing x-forwarded-for header and configured to reject when not present'
  235  [[ ! -e $first ]] || fail 'first-start file must be removed'
  236  [[ $(stat -c %s "$seal") == 44 && $(stat -c %a "$seal") == 600 && $(stat -c %U "$seal") == "$user" ]] || fail 'seal key metadata must match'
  237  [[ $(cat "$seal") == "$TEST_SEAL_KEY" ]] || fail 'seal key contents must match generated key'
  238  container_image=$(as_user podman inspect openbao --format '{{.Image}}') || fail 'running OpenBao image must be inspectable'
  239  pinned_image=$(as_user podman image inspect "$image" --format '{{.Id}}') || fail 'pinned OpenBao image must be inspectable'
  240  [[ -n $container_image && $container_image == "$pinned_image" ]] || fail 'running OpenBao image ID must match pin'
  241  if [[ ${TEST_FAIL_AFTER_OPENBAO_ROLE:-} == 1 ]]; then fail 'deliberate failure after the openbao role'; fi
  242  login keepbreath0 TEST_ADMIN_PASSWORD default,keepbreath0
  243  login ansible TEST_ANSIBLE_PASSWORD ansible,default
  244  audit_request_address "$login_response_ansible" 192.0.2.10
  245  login ansible TEST_ANSIBLE_PASSWORD ansible,default '203.0.113.5, 192.0.2.10'
  246  audit_request_address "$login_response_ansible" 192.0.2.10
  247  capabilities keepbreath0
  248  capabilities ansible
  249  audit_check
```
### ansible/tests/openbao/run.sh, holds the text "OpenBao unit status"
```
   36    fi
   37    if grep -vFx 'userdel: baotest mail spool (/var/mail/baotest) not found' "$work/account-cleanup.log" >"$work/unexpected-cleanup.log"; then
   38      cat "$work/unexpected-cleanup.log" >&2
   39      return 1
   40    fi
   41  }
   42  
   43  printf 'pasta version: %s\n' "$(pasta --version | head -1)"
   44  printf 'podman version: %s\n' "$(podman --version | head -1)"
   45  export TEST_SEAL_KEY TEST_ADMIN_PASSWORD TEST_ANSIBLE_PASSWORD
   46  TEST_SEAL_KEY=$(python3 -c 'import base64,secrets; print(base64.b64encode(secrets.token_bytes(32)).decode())')
   47  TEST_ADMIN_PASSWORD=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
   48  TEST_ANSIBLE_PASSWORD=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
   49  play_index=0
   50  
   51  play() {
   52    local name=$1 log
   53    shift
   54    play_index=$((play_index + 1))
   55    log=$work/$name-$play_index.log
   56    last_play_log=$log
   57    if ansible-playbook -i localhost, "tests/openbao/$name.yml" "$@" >"$log" 2>&1; then
   58      return 0
   59    fi
   60    if [[ $name == role ]] && id -u "$user" >/dev/null 2>&1; then
   61      systemctl --user --machine="${user}@" status openbao.service --no-pager >"$work/unit-status.log" 2>&1 || true
   62      journalctl --no-pager -o short-iso -n 200 "_UID=$(id -u "$user")" >"$work/user-journal.log" 2>&1 || true
   63      logs_clean
   64      printf 'OpenBao unit status:\n'
   65      cat "$work/unit-status.log"
   66      printf 'OpenBao user journal:\n'
   67      cat "$work/user-journal.log"
   68    fi
   69    tail -35 "$log"
   70    fail "$name play must pass"
   71  }
   72  recap() {
```

# The change under test

Files: .github/workflows/ci.yml (+12 -12), ansible/tests/backup_server/run.sh (+1 -1), ansible/tests/openbao/missing-admin.yml (+1 -0), ansible/tests/openbao/missing-self-address.yml (+14 -0), ansible/tests/openbao/missing-user.yml (+1 -0), ansible/tests/openbao/role.yml (+1 -0), ansible/tests/openbao/run.sh (+45 -6), ansible/tests/openbao/verify.yml (+1 -0)
### ansible/tests/openbao/run.sh
```diff
@@ -102,7 +102,7 @@ restart() {
   as_user systemctl --user restart openbao.service
 }
 health() {
-  curl -sS --max-time 3 -o "$work/health.json" -w '%{http_code}' http://127.0.0.1:8200/v1/sys/health
+  curl -sS --max-time 3 -H 'X-Forwarded-For: 192.0.2.10' -o "$work/health.json" -w '%{http_code}' http://127.0.0.1:8200/v1/sys/health
 }
 healthy() {
   local code
```
### ansible/tests/openbao/run.sh
```diff
@@ -264,9 +295,17 @@ play role
 cp "$quadlet" "$work/quadlet.original"
 sed -i 's/pasta:--host-lo-to-ns-lo/pasta/' "$quadlet"
 restart
+health_error 192.0.2.10 'client address not authorized for x-forwarded-for and configured to reject connection'
 verify_fails loopback 'OpenBao must see a loopback client as 127.0.0.1'
 cp "$work/quadlet.original" "$quadlet"
 restart
 play verify
+sed -i '/x_forwarded_for_/d' "$config/openbao.hcl"
+restart
+verify_fails forwarded-address 'OpenBao must record the forwarded client address'
+play role
+changed_task "$last_play_log" 'OpenBao | Write the configuration'
+recap "$last_play_log" '[0-9]+'
+play verify
 logs_clean
 printf 'openbao driver: all cases passed\n'
```
### ansible/tests/openbao/run.sh
```diff
@@ -114,8 +114,8 @@ d=json.load(open(sys.argv[1])); assert d.get('initialized') is True and d.get('s
 PY
 }
 login() {
-  local who=$1 variable=$2 expected=$3 response body status
-  response=$(python3 - "$variable" <<'PY' | curl -sS --max-time 10 -w '\n%{http_code}' -H 'Content-Type: application/json' --data-binary @- "http://127.0.0.1:8200/v1/auth/userpass/login/$who"
+  local who=$1 variable=$2 expected=$3 forwarded=${4:-192.0.2.10} response body status
+  response=$(python3 - "$variable" <<'PY' | curl -sS --max-time 10 -w '\n%{http_code}' -H 'Content-Type: application/json' -H "X-Forwarded-For: $forwarded" --data-binary @- "http://127.0.0.1:8200/v1/auth/userpass/login/$who"
 import json, os, sys
 print(json.dumps({'password': os.environ[sys.argv[1]]}))
 PY
```
### ansible/tests/openbao/run.sh
```diff
@@ -171,6 +195,9 @@ grep -Fq 'missing required arguments: openbao_user' "$work/missing.log" || fail
 if id -u "$user" >/dev/null 2>&1; then fail 'missing user run created baotest'; fi
 [[ ! -e $home ]] || fail 'missing user run created a home'
 [[ -z $(find /home -path '*/openbao.container' -print -quit) ]] || fail 'missing user run created a Quadlet'
+if ansible-playbook -i localhost, tests/openbao/missing-self-address.yml >"$work/missing-self-address.log" 2>&1; then fail 'missing openbao_self_address must fail'; fi
+grep -Fq 'missing required arguments: openbao_self_address' "$work/missing-self-address.log" || fail 'missing self address must fail argument validation'
+if id -u "$user" >/dev/null 2>&1; then fail 'missing self address run created baotest'; fi
 
 play role --check --diff
 recap "$last_play_log" '[0-9]+'
```
### ansible/tests/openbao/run.sh
```diff
@@ -133,7 +133,7 @@ PY
 capabilities() {
   local who=$1 token response variable=login_response_$1
   token=$(LOGIN_RESPONSE="${!variable}" python3 -c 'import json,os; print(json.loads(os.environ["LOGIN_RESPONSE"])["auth"]["client_token"])')
-  response=$(printf 'silent\nshow-error\nrequest = "POST"\nurl = "http://127.0.0.1:8200/v1/sys/capabilities-self"\nheader = "X-Vault-Token: %s"\nheader = "Content-Type: application/json"\ndata = "{\\"paths\\":[\\"sys/policies/acl/example\\",\\"auth/approle/role/example\\",\\"sys/auth/example\\",\\"
+  response=$(printf 'silent\nshow-error\nrequest = "POST"\nurl = "http://127.0.0.1:8200/v1/sys/capabilities-self"\nheader = "X-Vault-Token: %s"\nheader = "X-Forwarded-For: 192.0.2.10"\nheader = "Content-Type: application/json"\ndata = "{\\"paths\\":[\\"sys/policies/acl/example\\",\\"auth/approle/ro
   CAP_RESPONSE="$response" python3 - "$who" <<'PY' || fail "$who capabilities must match"
 import json,os,sys
 d=json.loads(os.environ['CAP_RESPONSE']); who=sys.argv[1]
```
### ansible/tests/openbao/run.sh
```diff
@@ -146,16 +146,40 @@ assert all(set(d.get(path,[]))==want for path,want in zip(paths,expected))
 PY
 }
 audit_check() {
-  python3 - "$audit" <<'PY' || fail 'audit log must record the ansible loopback login and hide secrets'
+  python3 - "$audit" <<'PY' || fail 'audit log must record the forwarded ansible login and hide secrets'
 import json,os,sys
 lines=open(sys.argv[1]).read().splitlines()
-assert any((lambda d: d.get('type')=='request' and d.get('request',{}).get('path')=='auth/userpass/login/ansible' and d.get('request',{}).get('remote_address')=='127.0.0.1')(json.loads(line)) for line in lines)
+assert any((lambda d: d.get('type')=='request' and d.get('request',{}).get('path')=='auth/userpass/login/ansible' and d.get('request',{}).get('remote_address')=='192.0.2.10')(json.loads(line)) for line in lines)
 for name in ('TEST_SEAL_KEY','TEST_ADMIN_PASSWORD','TEST_ANSIBLE_PASSWORD'):
     assert all(os.environ[name] not in line for line in lines)
 found=any(json.loads(line).get('request',{}).get('path')=='sys/auth/userpass' for line in lines)
 print('self-init requests audited: '+('yes' if found else 'no'))
 PY
 }
+audit_request_address() {
+  local response=$1 expected=$2
+  LOGIN_RESPONSE="$response" python3 - "$audit" "$expected" <<'PY' || fail 'audit request must record the rightmost forwarded address'
+import json,os,sys
+request_id=json.loads(os.environ['LOGIN_RESPONSE'])['request_id']
+matches=[d for line in open(sys.argv[1]) if (d:=json.loads(line)).get('type')=='request' and d.get('request',{}).get('id')==request_id]
+assert len(matches)==1
+assert matches[0].get('request',{}).get('path')=='auth/userpass/login/ansible'
+assert matches[0].get('request',{}).get('remote_address')==sys.argv[2]
+PY
+}
+health_error() {
+  local forwarded=$1 expected=$2 code
+  if [[ $forwarded == absent ]]; then
+    code=$(curl -sS --max-time 3 -o "$work/health-error.json" -w '%{http_code}' http://127.0.0.1:8200/v1/sys/health)
+  else
+    code=$(curl -sS --max-time 3 -H "X-Forwarded-For: $forwarded" -o "$work/health-error.json" -w '%{http_code}' http://127.0.0.1:8200/v1/sys/health)
+  fi
+  [[ $code == 400 ]] || fail 'health rejection must answer 400'
+  python3 - "$work/health-error.json" "$expected" <<'PY' || fail 'health rejection errors must match exactly'
+import json,sys
+assert json.load(open(sys.argv[1]))['errors']==[sys.argv[2]]
+PY
+}
 logs_clean() {
   python3 - "$work" <<'PY' || fail 'play logs must contain no generated secrets'
 import os,pathlib,sys
```
### .github/workflows/ci.yml
```diff
@@ -103,7 +103,7 @@ jobs:
           fi
           grep -Fx 'ASSERTION FAILED: b2-copy units already exist' /tmp/b2-copy-existing-unit.log
           test -e /etc/systemd/system/b2-copy@.timer
-          ! id bstest
+          if id bstest; then echo 'ASSERTION FAILED: bstest survived unit refusal'; exit 1; fi
           sudo rm /etc/systemd/system/b2-copy@.timer
           sudo cp -p /etc/hosts /tmp/b2-copy-hosts
           printf '127.0.0.1 s3.us-east-1.seaweedfs.test\n' | sudo tee -a /etc/hosts
```
### .github/workflows/ci.yml
```diff
@@ -194,7 +194,7 @@ jobs:
             fi
             grep -Fx 'ASSERTION FAILED: vaultwarden-backup units already exist' "/tmp/$unit-existing.log" || { echo "ASSERTION FAILED: $unit refusal message missing"; exit 1; }
             test -e "/etc/systemd/system/$unit" || { echo "ASSERTION FAILED: $unit was removed"; exit 1; }
-            ! id bstest && ! id vwtest || { echo "ASSERTION FAILED: $unit refusal created an account"; exit 1; }
+            if id bstest || id vwtest; then echo "ASSERTION FAILED: $unit refusal created an account"; exit 1; fi
             sudo rm "/etc/systemd/system/$unit"
           done
       - name: Backup server failure leaves no driver state
```
### .github/workflows/ci.yml
```diff
@@ -150,9 +150,9 @@ jobs:
           test ! -e /etc/systemd/system/b2-copy@.timer
           test ! -e /etc/systemd/system/b2-copy@.service
           test -z "$(systemctl list-units --all --no-legend 'b2-copy*')"
-          ! id bstest
-          ! sudo losetup --list | grep -F backup.img
-          ! sudo podman container exists b2-copy-weed
+          if id bstest; then echo 'ASSERTION FAILED: bstest survived cleanup'; exit 1; fi
+          if sudo losetup --list | grep -F backup.img; then echo 'ASSERTION FAILED: loop device survived cleanup'; exit 1; fi
+          if sudo podman container exists b2-copy-weed; then echo 'ASSERTION FAILED: SeaweedFS container survived cleanup'; exit 1; fi
           test "$hosts_before" = "$(sudo sha256sum /etc/hosts | cut -d' ' -f1)"
           test "$environment_before" = "$(sudo sha256sum /etc/environment | cut -d' ' -f1)"
           test "$manager_before" = "$(systemctl show-environment)"
```
### .github/workflows/ci.yml
```diff
@@ -208,7 +208,7 @@ jobs:
           if id bstest; then echo 'ASSERTION FAILED: bstest survived cleanup'; exit 1; fi
           test ! -e /home/bstest || { echo 'ASSERTION FAILED: bstest home survived cleanup'; exit 1; }
           test ! -e /var/lib/systemd/linger/bstest || { echo 'ASSERTION FAILED: bstest lingering survived cleanup'; exit 1; }
-          ! sudo losetup --list | grep -F 'backup.img' || { echo 'ASSERTION FAILED: loop device survived cleanup'; exit 1; }
+          if sudo losetup --list | grep -F 'backup.img'; then echo 'ASSERTION FAILED: loop device survived cleanup'; exit 1; fi
           test "$before_file" = "$(sudo sha256sum /etc/environment | cut -d' ' -f1)" || { echo 'ASSERTION FAILED: /etc/environment changed'; exit 1; }
           test "$before_manager" = "$(systemctl show-environment)" || { echo 'ASSERTION FAILED: system manager environment changed'; exit 1; }
       - name: Busy mount reports cleanup failure and restores environment
```
### .github/workflows/ci.yml
```diff
@@ -131,13 +131,13 @@ jobs:
           failure = next(i for i, line in enumerate(lines) if 'Deliberate failure after B2 copy' in line)
           assert first < failure, 'deliberate failure must follow the first real role run'
           PY
-          ! grep -E '^CLEANUP FAILED:' /tmp/b2-copy-failure.log
+          if grep -E '^CLEANUP FAILED:' /tmp/b2-copy-failure.log; then echo 'ASSERTION FAILED: B2 copy cleanup failed'; exit 1; fi
           test ! -e /etc/systemd/system/b2-copy@.timer
           test ! -e /etc/systemd/system/b2-copy@.service
           test -z "$(systemctl list-units --all --no-legend 'b2-copy*')"
-          ! id bstest
-          ! sudo losetup --list | grep -F backup.img
-          ! sudo podman container exists b2-copy-weed
+          if id bstest; then echo 'ASSERTION FAILED: bstest survived cleanup'; exit 1; fi
+          if sudo losetup --list | grep -F backup.img; then echo 'ASSERTION FAILED: loop device survived cleanup'; exit 1; fi
+          if sudo podman container exists b2-copy-weed; then echo 'ASSERTION FAILED: SeaweedFS container survived cleanup'; exit 1; fi
           test "$hosts_before" = "$(sudo sha256sum /etc/hosts | cut -d' ' -f1)"
           test "$environment_before" = "$(sudo sha256sum /etc/environment | cut -d' ' -f1)"
           test "$manager_before" = "$(systemctl show-environment)"
```
### .github/workflows/ci.yml
```diff
@@ -236,11 +236,11 @@ jobs:
           fi
           grep -F 'TASK [vaultwarden_backup : Vaultwarden backup | Pull the pinned restic image]' /tmp/vw-image-pull-failure.log || { echo 'ASSERTION FAILED: image pull task was not reached'; tail -30 /tmp/vw-image-pull-failure.log; exit 1; }
           grep -F 'ASSERTION FAILED: Vaultwarden backup role play must pass' /tmp/vw-image-pull-failure.log || { echo 'ASSERTION FAILED: image pull failure was not reported'; tail -30 /tmp/vw-image-pull-failure.log; exit 1; }
-          ! grep -E '^CLEANUP FAILED:' /tmp/vw-image-pull-failure.log || { echo 'ASSERTION FAILED: image pull cleanup failed'; exit 1; }
+          if grep -E '^CLEANUP FAILED:' /tmp/vw-image-pull-failure.log; then echo 'ASSERTION FAILED: image pull cleanup failed'; exit 1; fi
           test ! -e /etc/systemd/system/vaultwarden-backup.timer || { echo 'ASSERTION FAILED: Vaultwarden timer file survived image pull cleanup'; exit 1; }
           test ! -e /etc/systemd/system/vaultwarden-backup.service || { echo 'ASSERTION FAILED: Vaultwarden service file survived image pull cleanup'; exit 1; }
           test -z "$(systemctl list-units --all --no-legend 'vaultwarden-backup*')" || { echo 'ASSERTION FAILED: Vaultwarden units remain loaded after image pull failure'; exit 1; }
-          ! id vwtest && ! id bstest || { echo 'ASSERTION FAILED: test account survived image pull cleanup'; exit 1; }
+          if id vwtest || id bstest; then echo 'ASSERTION FAILED: test account survived image pull cleanup'; exit 1; fi
           test "$before_file" = "$(sudo sha256sum /etc/environment | cut -d' ' -f1)" || { echo 'ASSERTION FAILED: /etc/environment changed'; exit 1; }
           test "$before_manager" = "$(systemctl show-environment)" || { echo 'ASSERTION FAILED: system manager environment changed'; exit 1; }
       - name: Vaultwarden driver restores the runner environment
```
### ansible/tests/openbao/missing-self-address.yml
```diff
@@ -0,0 +1,14 @@
+---
+- name: Reject a missing forwarded self address
+  hosts: localhost
+  connection: local
+  gather_facts: false
+  vars:
+    openbao_user: baotest
+    openbao_port: 8200
+    openbao_seal_key_id: hub-1
+    openbao_seal_key: "{{ lookup('env', 'TEST_SEAL_KEY') }}"
+    openbao_keepbreath0_password: "{{ lookup('env', 'TEST_ADMIN_PASSWORD') }}"
+    openbao_ansible_password: "{{ lookup('env', 'TEST_ANSIBLE_PASSWORD') }}"
+  roles:
+    - openbao
```
### ansible/tests/openbao/missing-user.yml
```diff
@@ -5,6 +5,7 @@
   gather_facts: false
   vars:
     openbao_port: 8200
+    openbao_self_address: "192.0.2.10"
     openbao_seal_key_id: hub-1
     openbao_seal_key: "{{ lookup('env', 'TEST_SEAL_KEY') }}"
     openbao_keepbreath0_password: "{{ lookup('env', 'TEST_ADMIN_PASSWORD') }}"
```
### ansible/tests/openbao/missing-admin.yml
```diff
@@ -6,6 +6,7 @@
   vars:
     openbao_user: baotest
     openbao_port: 8200
+    openbao_self_address: "192.0.2.10"
     openbao_seal_key_id: hub-1
     openbao_seal_key: "{{ lookup('env', 'TEST_SEAL_KEY') }}"
     openbao_ansible_password: "{{ lookup('env', 'TEST_ANSIBLE_PASSWORD') }}"
```
### ansible/tests/openbao/verify.yml
```diff
@@ -6,6 +6,7 @@
   vars:
     openbao_user: baotest
     openbao_port: 8200
+    openbao_self_address: "192.0.2.10"
     openbao_seal_key_id: hub-1
     openbao_seal_key: "{{ lookup('env', 'TEST_SEAL_KEY') }}"
     openbao_keepbreath0_password: "{{ lookup('env', 'TEST_ADMIN_PASSWORD') }}"
```
### ansible/tests/openbao/role.yml
```diff
@@ -6,6 +6,7 @@
   vars:
     openbao_user: baotest
     openbao_port: 8200
+    openbao_self_address: "192.0.2.10"
     openbao_seal_key_id: hub-1
     openbao_seal_key: "{{ lookup('env', 'TEST_SEAL_KEY') }}"
     openbao_keepbreath0_password: "{{ (1 / 0) if lookup('env', 'TEST_POISON_ADMIN') == '1' else lookup('env', 'TEST_ADMIN_PASSWORD') }}"
```
### ansible/tests/backup_server/run.sh
```diff
@@ -226,7 +226,7 @@ cat >"$work/status.json" <<'JSON'
 }
 JSON
 export TEST_STUB_DIR="$work/bin" TEST_STATUS="$work/status.json" TEST_CALLS="$work/calls"
-for pair in grafana:3000 backup:8082 ntfy:8090; do
+for pair in grafana:3000 backup:8082 ntfy:8090 openbao:8200; do
   export TEST_SERVICE_NAME=${pair%%:*} TEST_SERVICE_PORT=${pair##*:}
   : >"$TEST_CALLS"
   play tailscale
```