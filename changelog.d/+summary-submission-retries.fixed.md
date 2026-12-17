🐛(backend) submit summaries in a separate task and retry temporary
storage failures without rerunning transcription. A queue handoff failure
can still leave the summary pending.
