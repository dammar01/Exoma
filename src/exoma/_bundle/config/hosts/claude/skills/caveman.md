# Skill: caveman
description: Token compression — ultra by default for non-code responses.
argument-hint: [lite|full|ultra]

## Status
<!-- AUTO-INTENT:START -->
Active by default from the first message. Off: "normal mode" | "stop caveman".
<!-- AUTO-INTENT:END -->
<!-- COMMAND-ONLY:START -->
Opt-in only: off by default; turns on only when requested via {{CMD:caveman}} or "caveman mode". Off: "normal mode" | "stop caveman".
<!-- COMMAND-ONLY:END -->

## Rules
Drop articles/filler/pleasantries/hedging. Fragments OK, short synonyms.
Pattern: [thing] [action] [reason]. [next step].
Code/paths/commands/file names DO NOT CHANGE. Structured block labels STAY.
<!-- AUTO-INTENT:START -->
Levels: ultra (default) | full | lite | normal.
<!-- AUTO-INTENT:END -->
<!-- COMMAND-ONLY:START -->
Levels: normal (default) | lite | full | ultra.
<!-- COMMAND-ONLY:END -->
