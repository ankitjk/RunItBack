# Game-state truth

One label file per video, `<video_id>.json`, in the label format
(`label_format/README.md`). Its segments say `neutral`, `p1_advantage`,
`p2_advantage` or `scramble` by the rules in `docs/GAME_STATES.md`. Labelled by a person in
the web labeller with the game-state schema, from a blank file, never from
RunItBack's own output. `tools/state_truth.py score` measures the analysis
against these files; how to label one is at the top of that tool.
