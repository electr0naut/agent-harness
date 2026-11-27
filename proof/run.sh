#!/bin/sh
# D26: the proof run, inside a throwaway container with no network and no writable mount. The live
# paths exist only as empty temporary filesystems, seeded here. Everything is printed at the end.
S=/home/ubay/.local/state/agent-harness; W=/srv/lab/agent-harness/work
mkdir -p $S/trusted $W/runs/FXL-9 $S/acceptance-history $S/records/FXL-9 $S/acceptance/fix-lens $S/specs/fix-lens $S/tickets $S/proofs $S/scoring /home/ubay/.local/share/agent-harness
for n in labels decisions-state copies-state state; do echo '{}' > $S/$n.json; done
for n in queue pipeline outbox fix-ledger; do echo '[]' > $S/$n.json; done
echo '{"runner_alerted": "seed"}' > $S/alert-state.json
echo '{"at": "seed", "ok": true, "consecutive_failures": 0, "failing_since": null}' > $W/runner-status.json
echo '{"passed": ["seed"], "runs": []}' > $S/acceptance-history/fix-lens.json
echo seed > $S/records/FXL-9/seed; echo seed > $S/tickets/FXL-9.md; echo seedsha > /home/ubay/.local/share/agent-harness/reviewed-sha
git init -q --bare $S/trusted/fix-lens.git; git init -q --bare $S/decisions.git; git init -q --bare $S/publish.git
snap() { find /home/ubay /srv/lab -mindepth 1 -type f -exec sha256sum {} + | sort -k2; find /home/ubay /srv/lab -mindepth 1 -type d | sort | sed 's/^/dir  /'; }
python3 -m venv /tmp/venv && SP=$(/tmp/venv/bin/python -c 'import sysconfig;print(sysconfig.get_paths()["purelib"])') && cp /plug/livelog.py $SP/ && echo 'import livelog' > $SP/zz_livelog.pth
snap > /tmp/before
cd /kit && : > /out/access.log && PYTHONPATH=/site:/kit/src /tmp/venv/bin/python -B -m pytest -q -p no:cacheprovider -rfEs > /tmp/pytest.log 2>&1; echo "pytest exit $?" > /out/pytest.txt; grep -E "^FAILED|^E  |passed|failed|^SKIPPED" /tmp/pytest.log | tail -60 >> /out/pytest.txt
snap > /tmp/after
if cmp -s /tmp/before /tmp/after; then echo "identical: $(grep -vc '^dir ' /tmp/before) files, $(grep -c '^dir ' /tmp/before) folders, same checksums before and after" > /out/changes.txt; else diff /tmp/before /tmp/after > /out/changes.txt; fi
echo "== pytest"; cat /out/pytest.txt
echo "== files at the live paths"; head -20 /out/changes.txt
echo "== live paths read, written or named to a child process: $(wc -l < /out/access.log)"; head -40 /out/access.log
echo "== python processes logged: $(wc -l < /out/processes.log); started without HOME: $(grep -c '^NOHOME' /out/processes.log)"
