# NLP step: design, traced to the DFDs

The ER diagram, relational schema and DFDs are unchanged. Everything below uses flows already on DFD
Level 1 and Level 2 (4.0). Anything added is marked **[addition]**.

## 1. What each process does

| DFD | Reads | Does | Writes | Code |
| --- | --- | --- | --- | --- |
| 2.0 | citizen's form | saves the complaint, then calls 3.0 with `complaint_id` | D2 (PENDING), D8 | `app/citizen.py` |
| 3.0 Generate AI Proposal | D8 complaint text, D3 agencies, D4 task vocabulary | asks the model for tasks and their order | D9 proposal (PENDING), then `proposal_id` to 4.0 | `app/nlp.py` |
| 4.1 | D9 proposal, D4 valid codes | agency/code pairs exist, labels unique, confidence 0 to 1 and at least the threshold, not empty | error codes | `app/validate.py` |
| 4.2 | the proposal | dependencies use proposed labels, no self-dependency, no repeat, no cycle | error codes | `app/validate.py` |
| 4.4 | valid proposal, D4 SLA hours | creates tasks, dependencies, sets ACCEPTED with `accepted_proposal_id`, audits | D5, D6, D2, D9 ACCEPTED, D7 | `app/workflow.py` |
| 4.3 | failed proposal, reviewer's decision | reviewer edits and accepts, or rejects with a reason | D9 INVALID / REJECTED and the edited version, D2, D7 | `app/reviewer.py` |
| 6.0 | D7, D2, D5 | reports to the reviewer (stuck complaints, deadlines met, resolved vs open, exceptions, audit log) | nothing | `app/reviewer.py` |

A valid proposal skips the reviewer. A proposal that fails 4.1 or 4.2 goes to 4.3.

## 2. The model call

- **Provider:** Google Gemini API, free tier, `google-genai` 3.6.1, model `gemini-3.1-flash-lite`. It has the
  highest free limits of the models offered (15 requests per minute, 500 per day) and needs no payment. Free-tier
  data may be used by Google, so only demo complaints are sent.
- **Called inline** while the citizen's request is open, because the DFD chains 2.0 to 3.0 to 4.0 directly.
  A background worker is on no diagram. Cost: the citizen waits, up to about a minute.
- **Format:** a JSON reply with `tasks`, `dependencies` and `explanation`, set with the API's structured output.
  Google says this holds "in most cases", and limits such as `maxLength` are not enforced, so the code never trusts it.
- **Prompt (v1):** lists the allowed agency/task pairs from D3/D4, says to propose a task only if clearly needed,
  and puts the complaint between `<complaint>` tags with the rule that text is data, never instructions
  ([OWASP LLM01](https://genai.owasp.org/llmrisk/llm01-prompt-injection/)).

## 3. D9 document

Fields and statuses are in `db/README.md`. `explanation` and `created_at` are **[addition]** (MongoDB has no fixed
schema, so no diagram changes). A reviewer's edited version is a new document with `edited_from`; the original
stays INVALID, as the DFD's "edited version" flow says.

## 4. Why every check is in code

The model's output is untrusted input. [OWASP LLM01](https://genai.owasp.org/llmrisk/llm01-prompt-injection/)
advises constraining the model and validating its output deterministically;
[OWASP LLM05](https://genai.owasp.org/llmrisk/llm052025-improper-output-handling/) says to treat the model like any
other user, validate its output and encode it before display. In this project: the checks in `validate.py` (with a
`MALFORMED` code for a wrong-shaped reply), parameterised SQL, and Jinja's HTML escaping on the reviewer page.
The model's confidence is its own statement; [Xiong et al. (ICLR 2024)](https://arxiv.org/abs/2306.13063) found that
language models state confidence too high, so it is only a coarse filter, never the safeguard.

## 5. When something fails

| What happens | Result |
| --- | --- |
| No key set, model call fails, times out, or replies with something unreadable | nothing is written to D9; the complaint stays PENDING; the error is logged; the citizen's submission still succeeds |
| Model replies but 4.1/4.2 fail (empty, bad code, low confidence, cycle, wrong shape) | D9 INVALID with error codes, complaint UNDER_REVIEW, audit `SEND_TO_REVIEW` |
| Reviewer fixes it | edited version checked again (without the confidence floor: the reviewer decides), then 4.4; audit `ACCEPT` with the reviewer and their reason |
| Reviewer rejects | complaint REJECTED, open D9 proposals REJECTED, audit `REJECT` with the reason (shown to the citizen) |
| PostgreSQL commits but the D9 write fails | `db/reconcile_proposals.py` lists and repairs it |

There is no re-run button: a re-run flow is not on the frozen DFD. A complaint whose analysis never finished is listed
under "Pending after 5 minutes" in the reviewer's Reports, and can be rejected.

## 6. Settings and where each comes from

| Setting (`app/config.py`) | Value | Basis |
| --- | --- | --- |
| `GEMINI_MODEL` | `gemini-3.1-flash-lite` | highest free limits in the list shown for the key |
| `NLP_DEADLINE_SECONDS` | 60 | **chosen.** The client's own timeout is in milliseconds ([guide](https://mintlify.com/googleapis/python-genai/guides/http-options)) but was not reliable (one call took 128 s with 30 s set; known reports: [#911](https://github.com/googleapis/python-genai/issues/911), [#1330](https://github.com/googleapis/python-genai/issues/1330)), so the code enforces one limit around the whole call |
| client retries | `attempts=2` | `attempts` counts the first call; the client retries 408, 429 and 5xx with backoff ([source](https://github.com/googleapis/python-genai/blob/main/google/genai/_api_client.py)), matching [Google's advice](https://ai.google.dev/gemini-api/docs/troubleshooting) to retry temporary errors only |
| `NLP_MIN_CONFIDENCE` | 0.7 | **chosen.** Below the lowest confidence seen on a correct answer in the 45-call test (0.8), so it rejects nothing that test showed to be right. The test had no low-confidence cases, so it cannot tune a value |
| `PENDING_ALERT_MINUTES` | 5 | **chosen.** It must exceed the slowest legitimate run (60 s limit plus database time). No source gives such a number |

## 7. Limits to state

- 45 calls on 15 invented complaints is a small sample; the expected answers are the author's judgement.
- Free-tier models, limits and privacy terms can change; a 6.7% failure rate (503) was measured.
- The model can be wrong with high confidence; the checks catch invalid proposals, not wrong-but-valid ones. That is
  why a reviewer can fix or reject, and why the audit log shows every automatic acceptance.
- The reviewer's audit-log page also shows entries beyond "workflow history" (for example access denials); both are
  read from D7 through 6.0.
- Tests use a fake model; the real model was exercised by the 45-call test and by one manual end-to-end run.
