# Stage B Filter & Ignore List — isolated experiment

This directory is a standalone experiment for one fixed TikTok video and the
`Samsung` keyword. It does not import or call the production pipeline,
SQLite, Supabase, HubSpot, Stage A or Stage C.

## Two-run experiment

Run the same command twice from this directory:

```bash
python3 run_mercedes_keyword_test.py
```

1. **First run:** no Ignore List exists yet. The scraper collects top-level
   comments and replies, retains keyword matches, writes the matched-only JSON,
   and creates `test_output/ignore_list_7687260350688857377_samsung.json`.
2. **Second run:** it loads the saved matching comment IDs. After collection,
   matching records whose IDs were saved by the first completed run are
   excluded from the second run's output. Newly discovered matching IDs are
   added to the Ignore List.

The Ignore List stores only matching comment IDs, the fixed video ID, keyword
scope and update timestamp. It does not store non-matching comment text.

## Important performance and correctness boundary

The Ignore List currently filters **after TikTok pages have been fetched**.
It does not reduce top-level or reply API requests, and it does not stop
pagination early. Therefore, a second run is not guaranteed to be faster or
finish under one minute.

Stopping pagination when an old ID appears would risk missing new comments:
this experiment has not established that TikTok's top-level and reply
pagination order is reliably chronological. Replies are also fetched for
parents that may already have matching IDs, because new replies can be added
to an existing parent.

This experiment deliberately preserves repeated matching records within a
single run. It ignores only IDs loaded from a previous completed run; it does
not deduplicate repeated IDs encountered during the current run.

The Ignore List is updated only when top-level pagination completes and every
scheduled reply collection succeeds. If collection is incomplete, the output
is still written for diagnosis, but the Ignore List is not advanced.

## Output

- Timestamped matched-only run JSON files are written under `test_output/`.
- The persistent Ignore List is the `ignore_list_...` JSON file in that
  directory.
- Run JSON includes loaded ID count, ignored matching-record count, newly
  retained matching-record count, and resulting Ignore List size.

To repeat the experiment from a clean first-run state, remove only the
Ignore List file (keep the timestamped run outputs):

```bash
rm test_output/ignore_list_7687260350688857377_samsung.json
```

Do not run this experiment against production data or treat its output as
production leads.
