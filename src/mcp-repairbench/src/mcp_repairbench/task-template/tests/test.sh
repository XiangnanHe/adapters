#!/bin/bash
# Runs the upstream MCP-RepairBench case oracle (repair behavior + preservation checks)
# against the agent's working tree. The oracle is exercised through upstream's own
# runner in "evaluate" mode (--repo-dir), so grading logic is unchanged.
mkdir -p /logs/verifier

cd /tests/case
python /tests/case/repro.py --variant fixed --repo-dir /workspace/repo \
    > /logs/verifier/oracle_output.json 2> /logs/verifier/oracle_stderr.txt
status=$?

if [ "$status" -eq 0 ]; then
  echo 1 > /logs/verifier/reward.txt
else
  echo 0 > /logs/verifier/reward.txt
fi
exit 0
