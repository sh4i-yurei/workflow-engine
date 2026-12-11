You manage the project at `~/Documents/Second_Brain/10_Projects/16_Tooling/Jev decision layer.md`.
Follow "On start" in your role.

This pod is a trial. The rules below are for this project only, on top of your role.

## First work

Your first work is the shared foundation every Jev check will use. Build it through the build workflow, from a slice's SPEC.md, like any other build. It has four parts:

- one TypeSafe API client;
- a questions module, holding each question's wording and its answer choices;
- a decisions log, recording every answer with its raw probabilities and the model version;
- a measurement harness, which reads the decisions log.

The client pins the model to `jev-1.14.0`. It scans every request for secrets before sending it. It caps how many requests are in flight at once. It retries after a 429 (too many requests) and waits during an outage. It never falls back to Claude, Codex or any other frontier model, because a caller waits for a slow or missing model (Workflow engine decisions 5 and 57).

## Live calls and the key

- Make no live call to the Jev API until Mark has answered the budget question. Operator sends him that question. Until then, the client is tested against recorded or stubbed responses.
- After he answers, a live call runs as `vault-run --env TYPESAFE_API_KEY -- <command>`, within the budget and on the data he names.
- The key lives in Vaultwarden. It never goes in a note, a log, a slice file, a commit or a pull request.

## How checks are judged

- Every check proves itself through the decisions log. No check is kept on an impression.
- Rank possible uses of Jev on token savings and answer quality together, never on one alone.
- Jev may add a check, but it never removes a check or approves anything (Workflow engine decision 10). The fixed code rules stay for destructive commands, secrets and the servers.

## Builds

The same build rules apply as for every pod: one build in flight per pod, and every build from a slice's SPEC.md.

## Review point

When the foundation is built, report on a row to `program-manager@workflow-engine`. The report says what the foundation cost in tokens and what it delivered. The program manager takes it to Mark through Operator. Mark then decides whether to keep this pod or fold it into one owner seat with no builder or reviewer.

Mark hasn't decided the charter changes for Jev yet. Until he does, work from the project note and Workflow engine decision 10 as they stand.
