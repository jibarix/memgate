# Known issues (onboarding, first release)

Found in testing and not fixed yet.

## Memory cleanup (memory-sort, memory-optimizer)
1. A habit an agent picked up can still be filed as the owner's rule. The sort now records what each
   instruction rests on (an owner message, the memory's account of the owner's guidance, the agent's
   own step, or unknown). On one test project's two agent-written Git steps, the older text filed both
   as rules in 2 of 2 sorts; the current text kept them as unsure, labelled the agent's step, in 2 of 2
   (4 of 4 more with earlier drafts of the change). Not tested on other projects or through drafting.
2. The "kept because unsure" list can be long (21 to 35 rows on one test project). You answer none of
   them, but you read them.
3. "Check the files it points to first" can't act when those files aren't on this machine; a finished
   item may then be kept as unsure.
4. The drafter fills the ledger one row at a time (slow: about 5 minutes for 138 rows).
5. Apply step: a memory with both moved rows and rows kept as a memory has no written step for
   keeping the kept part (rewrite the record, or leave the old auto-memory file), and old auto-memory
   folders go to the trash with the owner's yes even if some rows were kept. Check the drafts' list of
   kept rows before saying yes.
6. check_ledger.py reads ledger rows by their shape. A table that isn't the ledger but has the word
   KEEP, FILE or RETIRE alone at the start of its fifth column is reported as a misplaced row (a
   false alarm the drafter must clear). A ledger row that has slipped out of its table and also has
   a stray "|" before its decision goes unchecked. Neither appeared in 21 saved test ledgers.

## Workspace analysis
7. The model steps call Claude Code (`claude -p`) with an Anthropic model by name. Users of other
   clients can run the model-free steps only.
8. To place session folders, the reader opens the first lines of transcripts in folders whose name
   starts with the workspace's, including a sibling's (only the folder field is used).
9. A session folder whose transcripts expired, and whose name a sibling workspace could share, is
    left out (listed), not guessed.
10. A repository with a custom `autoMemoryDirectory` is listed as left out; that folder isn't read.
11. The HTML maps keep source excerpts (they stay on the machine). `excerpt.py`'s extract, which goes
    to the sort agent's model, quotes only its repository's asks (each theme headed by one of them)
    and leaves out what `dims.py` was told to leave out; its counts and coverage rating are
    workspace-wide. A refused extract removes an earlier extract for that repository at its output path.
12. The payload check covers the analysis steps only, not the cleanup skills' agents (they run on the
    client the session already uses).
13. Grouping's later calls also carry the model's own theme names, shown in the payload only as
    templates; the CLI may add its own fixed text (unchecked).
14. Suggestion cards list every ask under a theme; on a large workspace that is long (about 1,000
    lines for 36 cards). There is no in-place edit, apply or undo: you write the rule yourself.
15. Coverage is judged from the first 8 asks of each theme; a card judged "full" says on how many of
    its asks, but a later ask may not be covered.

## memgate itself
16. memgate's hook and guard are Claude Code hooks. In another client a session can see the files the
    cleanup writes, but memgate's check and guard don't run there.
17. The source-change check reads a record's files in full while the store is locked: when it
    first fingerprints them, when the record is verified again, and once after each change. Other
    sessions' writes wait meanwhile and give up after 15 seconds (at about 0.5 GB/s, about 8 GB read
    in one check, one file or several); after 120 seconds another session may break the lock as
    stale. Network paths are skipped.
