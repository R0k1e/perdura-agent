# Native reply before Inference admission authority

This synthetic checkpoint was captured from the existing native
`test_a_reply_sent_from_code_reaches_the_conversation` at exact producer
commit `a077555ba1cc01080b726dd072b4e4681306e8ad`. The old native Host handled
one Personal request, the model submitted a CodeRun that sent a canonical
reply, and the inference ended with a private note. The capture waited for
both the CodeRun and its old Run to settle before closing the Host. The two
SQLite stores are generation 4. `identities.json` records actual persisted
record identities, request flags, and message counts. The test reads the
configuration reference directly from the retained admission Message.

The capture supplied `/perdura-fixture-home` to the original default File
refusal constructor to generate stable synthetic deny selectors. The
closed databases and retained namespace files were copied with their original
facts. Instance credentials, runtime cache, environment, and token were
excluded. The consumer may configure its own local scripted provider.
